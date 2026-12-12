from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.brokers.base import QuoteData
from app.collectors.opendart import detect_corporate_action_events
from app.models.trading import CandidateDecision, Position, SystemLog
from app.services.runtime_config import ensure_defaults, get_runtime_config, update_runtime_config
from app.strategy.engine import TradingEngine


def _make_upward_candles(days: int = 80, base_price: float = 50000.0):
    now = datetime.now(timezone.utc)
    candles = []
    for i in range(days):
        close = base_price + i * 250.0
        candles.append(
            {
                "date": (now - timedelta(days=days - i)).strftime("%Y-%m-%d"),
                "open": close - 100.0,
                "high": close + 300.0,
                "low": close - 300.0,
                "close": close,
                "volume": 200_000,
                "trading_value": close * 200_000,
            }
        )
    return candles


def test_detect_corporate_action_events_keywords():
    disclosures = [
        "[공시 2026-04-01] 주식 액면분할 결정 (테스트기업)",
        "[공시 2026-04-02] 주권매매 거래정지 안내",
        {"report_nm": "합병 결정(자회사 흡수합병)", "rcept_dt": "20260403"},
        "[공시 2026-04-04] 분기보고서 제출",
    ]
    events = detect_corporate_action_events(disclosures)
    assert len(events) == 3
    assert events[0]["keyword"] == "액면분할"
    assert events[1]["keyword"] == "거래정지"
    assert events[2]["keyword"] == "합병"
    assert detect_corporate_action_events(["[공시 2026-04-05] 단일판매·공급계약 체결"]) == []
    assert detect_corporate_action_events([]) == []


@pytest.mark.asyncio
async def test_run_scan_and_trade_blocks_corporate_action_split_and_trading_suspended(async_session_factory):
    """액면분할 공시 및 거래정지 종목은 신규 매수를 차단하고 CORPORATE_ACTION_HOLD 경고를 기록합니다."""
    async with async_session_factory() as db:
        await ensure_defaults(db)
        cfg = await get_runtime_config(db)
        cfg["universe"]["markets"] = ["KR"]
        await update_runtime_config(db, cfg)

        engine = TradingEngine()
        engine.cached_regime = {"regime": "NEUTRAL"}
        engine.cached_macro = {"summary": "test"}
        engine.paper_broker.last_success_at = datetime.now(timezone.utc)

        candles_ok = _make_upward_candles(80, base_price=50000.0)
        universe_mock = {
            "total_discovered": 2,
            "scope_limited": False,
            "limitation_reason": "",
            "data_source": "mock",
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "items": [
                {"symbol": "005930", "name": "삼성전자", "market": "KR", "security_type": "STOCK", "price": 70000.0},
                {"symbol": "000660", "name": "SK하이닉스", "market": "KR", "security_type": "STOCK", "price": 180000.0, "trading_suspended": True},
            ],
        }

        async def fake_disclosures(symbol: str, days: int = 14, limit: int = 5):
            if symbol == "005930":
                return ["[공시 2026-04-01] 주식 액면분할 결정 (삼성전자)"]
            return []

        tg_mock = AsyncMock(return_value=True)
        place_order_mock = AsyncMock()

        with (
            patch("app.strategy.engine.scan_market_universe", new=AsyncMock(return_value=universe_mock)),
            patch("app.strategy.engine.fetch_stock_news_with_meta", new=AsyncMock(return_value=[])),
            patch("app.strategy.engine.fetch_recent_disclosures", side_effect=fake_disclosures),
            patch("app.strategy.engine.send_telegram", new=tg_mock),
            patch.object(engine.paper_broker, "get_daily_candles", new=AsyncMock(return_value=candles_ok)),
            patch.object(engine.paper_broker, "get_health", new=AsyncMock(return_value={"connected": True})),
            patch.object(engine.paper_broker, "refresh_fx_rate", new=AsyncMock(return_value=1350.0)),
            patch.object(engine.paper_broker, "reconcile_pending_orders", new=AsyncMock(return_value=0)),
            patch.object(engine.paper_broker, "place_order", new=place_order_mock),
            patch.object(
                engine.paper_broker,
                "get_balance",
                new=AsyncMock(return_value={"cash_krw": 5_000_000.0, "cash_usd": 0.0, "total_equity_krw": 5_000_000.0, "daily_pnl_pct": 0.0}),
            ),
        ):
            res = await engine.run_scan_and_trade(db, force_ignore_hours=True)
            assert res["executed"] is True
            assert res["orders_placed"] == []
            place_order_mock.assert_not_awaited()

        decisions = (await db.execute(select(CandidateDecision))).scalars().all()
        by_sym = {d.symbol: d for d in decisions}
        assert by_sym["005930"].funnel_stage == "CORPORATE_ACTION_HOLD"
        assert by_sym["005930"].final_decision == "SKIP"
        assert "액면분할" in by_sym["005930"].block_reason
        assert by_sym["000660"].funnel_stage == "CORPORATE_ACTION_HOLD"
        assert by_sym["000660"].final_decision == "SKIP"

        logs = (await db.execute(select(SystemLog).where(SystemLog.module == "corporate_action_guard"))).scalars().all()
        assert len(logs) == 2
        assert all(log.level == "WARN" for log in logs)
        assert tg_mock.await_count == 2


@pytest.mark.asyncio
async def test_monitor_positions_holds_stop_loss_on_corporate_action_and_suspension(async_session_factory):
    """액면분할·거래정지 공시 또는 토스 trading_suspended 감지 시 자동 손절을 보류(CORPORATE_ACTION_HOLD)합니다."""
    async with async_session_factory() as db:
        await ensure_defaults(db)
        db.add_all(
            [
                Position(
                    mode="paper",
                    market="KR",
                    currency="KRW",
                    symbol="005930",
                    name="삼성전자",
                    quantity=10,
                    avg_price=70000.0,
                    current_price=35000.0,  # -50% (액면분할 미보정 시 손절 조건 도달)
                    peak_price=72000.0,
                ),
                Position(
                    mode="paper",
                    market="KR",
                    currency="KRW",
                    symbol="035720",
                    name="카카오",
                    quantity=5,
                    avg_price=50000.0,
                    current_price=40000.0,  # -20% (손절 조건 도달)
                    peak_price=51000.0,
                ),
            ]
        )
        await db.commit()

        engine = TradingEngine()
        now = datetime.now(timezone.utc)

        async def fake_quote(_db, symbol: str):
            if symbol == "005930":
                return QuoteData(
                    symbol="005930",
                    name="삼성전자",
                    price=35000.0,
                    change_pct=-50.0,
                    volume=100_000,
                    trading_value=3_500_000_000.0,
                    high=36000.0,
                    low=34000.0,
                    open_price=35500.0,
                    source="mock",
                    fetched_at=now,
                )
            return QuoteData(
                symbol="035720",
                name="카카오",
                price=40000.0,
                change_pct=-20.0,
                volume=0,
                trading_value=0.0,
                high=40000.0,
                low=40000.0,
                open_price=40000.0,
                source="mock",
                fetched_at=now,
            )

        async def fake_disclosures(symbol: str, days: int = 14, limit: int = 5):
            if symbol == "005930":
                return ["[공시 2026-04-01] 주식 액면분할 결정"]
            if symbol == "035720":
                return ["[공시 2026-04-01] 주권매매 거래정지 안내"]
            return []

        tg_mock = AsyncMock(return_value=True)
        place_order_mock = AsyncMock()

        with (
            patch("app.strategy.engine.fetch_recent_disclosures", side_effect=fake_disclosures),
            patch("app.strategy.engine.send_telegram", new=tg_mock),
            patch.object(engine.paper_broker, "reconcile_pending_orders", new=AsyncMock(return_value=0)),
            patch.object(engine.paper_broker, "get_quote", side_effect=fake_quote),
            patch.object(engine.paper_broker, "place_order", new=place_order_mock),
        ):
            actions = await engine.monitor_positions(db, mode="paper")

        assert len(actions) == 2
        assert all(a["status"] == "CORPORATE_ACTION_HOLD" for a in actions)
        place_order_mock.assert_not_awaited()

        logs = (await db.execute(select(SystemLog).where(SystemLog.module == "corporate_action_guard"))).scalars().all()
        assert len(logs) == 2
        assert all(log.level == "WARN" for log in logs)
        assert any("임의 수량 보정" in log.details for log in logs)
        assert tg_mock.await_count == 2
