import pytest
from datetime import datetime
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes import _build_telemetry_summary
from app.brokers.paper import PaperBroker
from app.database import Base
from app.models.trading import AITelemetry
from app.services.runtime_config import DEFAULT_RUNTIME_CONFIG, ensure_defaults
from app.strategy.risk import (
    KST,
    calculate_order_quantity,
    check_position_exit,
    evaluate_safety_status,
)


def test_stop_loss_and_trailing_take_profit():
    # Hard stop-loss at -5%
    sell, reason, trailing, peak = check_position_exit(
        avg_price=10000, current_price=9490, peak_price=10200, trailing_active=False
    )
    assert sell is True
    assert "손절" in reason

    # Activate trailing at +7%
    sell, _, trailing, peak = check_position_exit(
        avg_price=10000, current_price=10750, peak_price=10000, trailing_active=False
    )
    assert sell is False
    assert trailing is True
    assert peak == 10750

    # Trigger trailing exit when pullback >= 2.5% from peak
    sell, reason, trailing, peak = check_position_exit(
        avg_price=10000, current_price=10450, peak_price=10750, trailing_active=True
    )
    assert sell is True
    assert "트레일링 익절" in reason


def test_daily_loss_circuit_breaker_and_quantity():
    market_open_dt = datetime(2026, 12, 11, 10, 30, tzinfo=KST)
    safety = evaluate_safety_status(
        config=DEFAULT_RUNTIME_CONFIG,
        balance={"daily_pnl_pct": -5.1},
        open_positions_count=0,
        broker_connected=True,
        now=market_open_dt,
    )
    assert safety["new_buy_allowed"] is False
    assert any("일일 누적 손실 한도" in r for r in safety["block_reasons"])

    qty = calculate_order_quantity(
        available_cash=100_000,
        total_equity=100_000,
        stock_price=25_000,
        open_positions_count=0,
        max_positions=3,
        min_cash_reserve_pct=10.0,
    )
    assert qty == 1


@pytest.mark.asyncio
async def test_paper_broker_buy_and_sell():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async with Session() as db:
        await ensure_defaults(db)
        broker = PaperBroker()
        buy_res = await broker.place_order(
            db=db, symbol="005930", name="삼성전자", side="BUY", quantity=1, price=50000, reason="테스트 매수"
        )
        assert buy_res.status == "FILLED"

        bal = await broker.get_balance(db)
        assert bal["cash_krw"] < 50000
        assert bal["stock_eval_krw"] == 50000

        sell_res = await broker.place_order(
            db=db, symbol="005930", name="삼성전자", side="SELL", quantity=1, price=55000, reason="테스트 익절"
        )
        assert sell_res.status == "FILLED"
        assert sell_res.realized_pnl_krw > 4800

    await engine.dispose()


@pytest.mark.asyncio
async def test_telemetry_summary_aggregation(monkeypatch):
    async def _fake_ollama() -> bool:
        return False

    monkeypatch.setattr("app.api.routes._check_ollama_online", _fake_ollama)

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async with Session() as db:
        db.add_all(
            [
                AITelemetry(
                    provider="gemini",
                    operation="screen_candidates",
                    model="gemini-3.5-flash-lite",
                    latency_ms=1200.0,
                    prompt_tokens=1000,
                    completion_tokens=200,
                    success=True,
                ),
                AITelemetry(
                    provider="gemini",
                    operation="decide_trade",
                    model="gemini-3.5-flash-lite",
                    latency_ms=1800.0,
                    prompt_tokens=0,
                    completion_tokens=0,
                    success=False,
                    fallback_used=True,
                    error_message="HTTP 429: rate limit exceeded",
                ),
                AITelemetry(
                    provider="ollama",
                    operation="daily_quant_report",
                    model="qwen3.5:9b",
                    latency_ms=4500.0,
                    prompt_tokens=500,
                    completion_tokens=300,
                    success=True,
                ),
            ]
        )
        await db.commit()

        telemetry, meta = await _build_telemetry_summary(db)
        assert "reference_date" in meta
        assert set(telemetry.keys()) == {"gemini", "ollama", "toss"}

        gemini = telemetry["gemini"]
        assert gemini["today_calls"] == 2
        assert gemini["today_success"] == 1
        assert gemini["today_errors"] == 1
        assert gemini["rate_limit_429"] == 1
        assert gemini["today_tokens"] == 1200
        assert gemini["recent_event"]["operation"] == "decide_trade"
        assert gemini["models"][0]["model"] == "gemini-3.5-flash-lite"
        assert gemini["models"][0]["errors"] == 1

        ollama = telemetry["ollama"]
        assert ollama["online"] is False
        assert ollama["today_calls"] == 1
        assert ollama["operations"][0]["operation"] == "daily_quant_report"
        assert ollama["today_prompt_tokens"] == 500
        assert ollama["today_completion_tokens"] == 300

    await engine.dispose()
