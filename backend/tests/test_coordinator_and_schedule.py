from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.brokers.base import QuoteData
from app.models.trading import OrderJournal, Position
from app.services.runtime_config import ensure_defaults, get_runtime_config, update_runtime_config
from app.strategy.coordinator import ExecutionCoordinator
from app.strategy.engine import TradingEngine
from app.strategy.market_hours import (
    DEFAULT_KR_HOLIDAYS,
    KST,
    clear_market_calendar_cache,
    get_cached_market_calendar,
    get_market_session_status,
)
from app.strategy.risk import is_new_buy_time_allowed, is_regular_market_open


def _make_candles(days: int = 80, base_price: float = 50000.0):
    candles = []
    end_dt = datetime.now(KST).date() - timedelta(days=1)
    cur = end_dt - timedelta(days=days - 1)
    for i in range(days):
        close = base_price + (i * 150.0)
        candles.append(
            {
                "date": (cur + timedelta(days=i)).isoformat(),
                "open": close - 100.0,
                "high": close + 300.0,
                "low": close - 300.0,
                "close": close,
                "volume": 500_000,
            }
        )
    return candles


@pytest.mark.asyncio
async def test_coordinator_serializes_concurrent_executions_without_double_sell(async_session_factory):
    """임시 파일 SQLite + 독립 세션 3개로 scan/monitor/emergency_sell을 동시 실행해도 직렬 처리되어 이중 매도나 lock 오류가 없음을 검증합니다."""
    async with async_session_factory() as setup_db:
        await ensure_defaults(setup_db)
        cfg = await get_runtime_config(setup_db)
        cfg["universe"]["markets"] = ["KR"]
        await update_runtime_config(setup_db, cfg)

        engine = TradingEngine()
        engine.cached_regime = {"regime": "NEUTRAL"}
        engine.cached_macro = {"summary": "test"}

        # 초기 보유 포지션 1종목(10주) 생성 -> 손절(-10%) 조건 충족 상태
        await engine.paper_broker._ensure_ledger(setup_db)
        buy_res = await engine.paper_broker.place_order(
            setup_db,
            symbol="005930",
            name="삼성전자",
            side="BUY",
            quantity=10,
            price=5000.0,
            market="KR",
            idempotency_key="coord-init-buy",
        )
        assert buy_res.status == "FILLED"

    coordinator = ExecutionCoordinator(engine)
    candles_ok = _make_candles(80, base_price=5000.0)
    universe_mock = {
        "total_discovered": 1,
        "scope_limited": False,
        "limitation_reason": "",
        "data_source": "mock",
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "items": [{"symbol": "000660", "name": "SK하이닉스", "market": "KR", "security_type": "STOCK", "price": 5000.0}],
    }

    async def fake_get_quote(db, symbol: str):
        # 의도적으로 짧은 대기 후 시세 반환 (락이 없으면 동시성 경합 유발)
        await asyncio.sleep(0.02)
        price = 4000.0 if symbol == "005930" else 5000.0
        return QuoteData(
            symbol=symbol,
            name="삼성전자" if symbol == "005930" else "SK하이닉스",
            price=price,
            change_pct=-10.0 if symbol == "005930" else 1.0,
            volume=100_000,
            trading_value=500_000_000.0,
            high=price,
            low=price,
            open_price=price,
            source="mock",
            fetched_at=datetime.now(timezone.utc),
            quote_timestamp=datetime.now(timezone.utc),
        )

    async def _run_monitor():
        async with async_session_factory() as db1:
            return await coordinator.monitor_positions(db1, mode="paper")

    async def _run_emergency():
        async with async_session_factory() as db2:
            return await coordinator.emergency_liquidate_all(db2, "paper")

    async def _run_scan():
        async with async_session_factory() as db3:
            return await coordinator.run_scan_and_trade(db3, force_ignore_hours=True)

    with (
        patch("app.strategy.engine.scan_market_universe", new=AsyncMock(return_value=universe_mock)),
        patch("app.strategy.engine.fetch_stock_news_with_meta", new=AsyncMock(return_value=[])),
        patch("app.strategy.engine.fetch_recent_disclosures", new=AsyncMock(return_value=[])),
        patch("app.strategy.engine.ai_router.explain_candidate", new=AsyncMock(return_value={"status": "미확인", "model": "gemini-test"})),
        patch("app.strategy.engine.send_telegram", new=AsyncMock(return_value=True)),
        patch(
            "app.strategy.engine.get_market_session_status",
            return_value={"is_holiday": False, "is_regular_open": True, "daily_candle_confirmed": False},
        ),
        patch.object(engine.paper_broker, "get_quote", side_effect=fake_get_quote),
        patch.object(engine.paper_broker, "get_daily_candles", new=AsyncMock(return_value=candles_ok)),
        patch.object(engine.paper_broker, "get_health", new=AsyncMock(return_value={"connected": True})),
        patch.object(engine.paper_broker, "refresh_fx_rate", new=AsyncMock(return_value=1350.0)),
    ):
        monitor_res, emergency_res, scan_res = await asyncio.gather(
            _run_monitor(),
            _run_emergency(),
            _run_scan(),
        )

    assert isinstance(monitor_res, list)
    assert isinstance(emergency_res, dict)
    assert isinstance(scan_res, dict)

    async with async_session_factory() as verify_db:
        pos = (await verify_db.execute(select(Position).where(Position.symbol == "005930"))).scalar_one()
        assert pos.quantity == 0

        sell_orders = (
            await verify_db.execute(
                select(OrderJournal).where(
                    OrderJournal.symbol == "005930",
                    OrderJournal.side == "SELL",
                    OrderJournal.status == "FILLED",
                )
            )
        ).scalars().all()
        # 직렬화로 인해 먼저 실행된 쪽만 10주를 매도하고 두 번째 쪽은 잔고 0을 확인하여 이중 매도 없음
        total_sold_qty = sum(o.filled_quantity for o in sell_orders)
        assert total_sold_qty == 10
        assert len(sell_orders) == 1


@pytest.mark.parametrize(
    "dt_kst, expected_open, expected_buy_allowed",
    [
        # 2026-12-25 성탄절(금요일, 공휴일)
        (datetime(2026, 12, 25, 10, 0, tzinfo=KST), False, False),
        # 2027-02-09 설날 대체공휴일(화요일) & 2028-10-05 추석/개천절 대체공휴일(목요일)
        (datetime(2027, 2, 9, 10, 0, tzinfo=KST), False, False),
        (datetime(2028, 10, 5, 10, 0, tzinfo=KST), False, False),
        # 주말 (토요일 2026-12-12)
        (datetime(2026, 12, 12, 10, 0, tzinfo=KST), False, False),
        # 평일(2026-12-14 월요일) 경계: 08:59:59, 09:00:00, 15:19:59, 15:20:00, 15:29:59, 15:30:00, 15:30:01
        (datetime(2026, 12, 14, 8, 59, 59, tzinfo=KST), False, False),
        (datetime(2026, 12, 14, 9, 0, 0, tzinfo=KST), True, True),
        (datetime(2026, 12, 14, 15, 19, 59, tzinfo=KST), True, True),
        (datetime(2026, 12, 14, 15, 20, 0, tzinfo=KST), True, False),
        (datetime(2026, 12, 14, 15, 29, 59, tzinfo=KST), True, False),
        (datetime(2026, 12, 14, 15, 30, 0, tzinfo=KST), False, False),
        (datetime(2026, 12, 14, 15, 30, 1, tzinfo=KST), False, False),
    ],
)
def test_kr_market_hours_and_holiday_boundaries(dt_kst, expected_open, expected_buy_allowed):
    """공휴일(2026~2028)·주말·개장직전/개장/동시호가/마감직전/마감/마감직후 KST 경계를 검증합니다."""
    session = get_market_session_status("KR", dt_kst)
    open_ok, _ = is_regular_market_open(dt_kst)
    buy_ok, _ = is_new_buy_time_allowed(dt_kst)

    assert session["is_regular_open"] is expected_open
    assert open_ok is expected_open
    assert buy_ok is expected_buy_allowed
    assert "2027-02-09" in DEFAULT_KR_HOLIDAYS


def test_kr_market_hours_special_schedules_and_invalid_calendar():
    """지연 개장(10:00~16:30)·조기 마감(09:00~13:00)·손상 캘린더 Fail-Closed를 검증합니다."""
    # 1) 지연 개장 (예: 수능일 10:00 ~ 16:30)
    delayed_cal = {
        "today": {
            "date": "2026-12-14",
            "regularMarket": {"openTime": "10:00:00", "closeTime": "16:30:00"},
        }
    }
    assert is_regular_market_open(datetime(2026, 12, 14, 9, 30, tzinfo=KST), toss_calendar=delayed_cal)[0] is False
    assert is_new_buy_time_allowed(datetime(2026, 12, 14, 10, 0, tzinfo=KST), toss_calendar=delayed_cal)[0] is True
    assert is_new_buy_time_allowed(datetime(2026, 12, 14, 16, 19, tzinfo=KST), toss_calendar=delayed_cal)[0] is True
    assert is_regular_market_open(datetime(2026, 12, 14, 16, 20, tzinfo=KST), toss_calendar=delayed_cal)[0] is True
    assert is_new_buy_time_allowed(datetime(2026, 12, 14, 16, 20, tzinfo=KST), toss_calendar=delayed_cal)[0] is False
    assert is_regular_market_open(datetime(2026, 12, 14, 16, 30, tzinfo=KST), toss_calendar=delayed_cal)[0] is False

    # 2) 조기 마감 (09:00 ~ 13:00)
    early_cal = {
        "today": {
            "date": "2026-12-14",
            "regularMarket": {"openTime": "09:00", "closeTime": "13:00"},
        }
    }
    assert is_new_buy_time_allowed(datetime(2026, 12, 14, 12, 49, tzinfo=KST), toss_calendar=early_cal)[0] is True
    assert is_new_buy_time_allowed(datetime(2026, 12, 14, 12, 50, tzinfo=KST), toss_calendar=early_cal)[0] is False
    assert is_regular_market_open(datetime(2026, 12, 14, 13, 0, tzinfo=KST), toss_calendar=early_cal)[0] is False

    # 3) 형식/의미 손상된 캘린더는 Fail-Closed (개장 불가, 확정 일봉 불가)
    for bad_cal in (
        {"today": {"regularMarket": {"openTime": "bad", "closeTime": "15:30"}}},
        {"today": {"regularMarket": {"openTime": "15:30", "closeTime": "09:00"}}},
        {"today": {"regularMarket": {"openTime": "09:00"}}},
        {"today": {"regularMarket": "INVALID"}},
    ):
        sess = get_market_session_status("KR", datetime(2026, 12, 14, 11, 0, tzinfo=KST), toss_calendar=bad_cal)
        assert sess["schedule_valid"] is False
        assert sess["is_regular_open"] is False
        assert sess["daily_candle_confirmed"] is False

    # 4) 캘린더 없음(None) -> 기본 폴백(09:00~15:30) 및 출처 표기
    fallback_sess = get_market_session_status("KR", datetime(2026, 12, 14, 11, 0, tzinfo=KST), toss_calendar=None)
    assert fallback_sess["calendar_source"] == "default_fallback"
    assert fallback_sess["schedule_valid"] is True
    assert fallback_sess["is_regular_open"] is True
    assert "2028-10-05" in DEFAULT_KR_HOLIDAYS


@pytest.mark.asyncio
async def test_market_calendar_daily_memory_and_db_cache(async_session_factory):
    """TossBroker.get_market_calendar 결과가 일일 1회만 호출되고 메모리·DB 캐시에서 재사용됨을 검증합니다."""
    clear_market_calendar_cache()
    target = date(2026, 12, 14)
    mock_cal = {
        "today": {
            "date": "2026-12-14",
            "integrated": None,
            "regularMarket": None,
        }
    }

    class FakeTossBroker:
        def __init__(self):
            self.calls = 0

        def _is_configured(self) -> bool:
            return True

        async def get_market_calendar(self, db, market: str = "KR", date_str: str = ""):
            self.calls += 1
            return mock_cal

    fake_toss = FakeTossBroker()
    async with async_session_factory() as db1:
        cal1 = await get_cached_market_calendar(db1, fake_toss, "KR", target)
        cal2 = await get_cached_market_calendar(db1, fake_toss, "KR", target)
        assert cal1 == mock_cal
        assert cal2 == mock_cal
        assert fake_toss.calls == 1

    # 메모리 캐시를 비워도 DB 캐시에서 조회되어 API 재호출 없음
    clear_market_calendar_cache()
    async with async_session_factory() as db2:
        cal3 = await get_cached_market_calendar(db2, fake_toss, "KR", target)
        assert cal3 == mock_cal
        assert fake_toss.calls == 1

        # 토스 캘린더 결과가 risk 함수와 session status에 동일 반영됨
        dt_open = datetime(2026, 12, 14, 10, 0, tzinfo=KST)
        assert is_regular_market_open(dt_open, toss_calendar=cal3)[0] is False
        assert is_new_buy_time_allowed(dt_open, toss_calendar=cal3)[0] is False


@pytest.mark.asyncio
async def test_run_scan_and_trade_blocks_stale_symbol_quote(async_session_factory):
    """run_scan_and_trade에서 매수 대상 종목의 quote.fetched_at이 stale_quote_seconds를 초과하면 매수를 차단합니다."""
    async with async_session_factory() as db:
        await ensure_defaults(db)
        cfg = await get_runtime_config(db)
        cfg["universe"]["markets"] = ["KR"]
        cfg["risk"]["stale_quote_seconds"] = 300
        await update_runtime_config(db, cfg)

        engine = TradingEngine()
        engine.cached_regime = {"regime": "NEUTRAL"}
        engine.cached_macro = {"summary": "test"}
        engine.paper_broker.last_success_at = datetime.now(timezone.utc)

        candles_ok = _make_candles(80, base_price=50000.0)
        universe_mock = {
            "total_discovered": 1,
            "scope_limited": False,
            "limitation_reason": "",
            "data_source": "mock",
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "items": [{"symbol": "005930", "name": "삼성전자", "market": "KR", "security_type": "STOCK", "price": 50000.0}],
        }
        stale_quote = QuoteData(
            symbol="005930",
            name="삼성전자",
            price=50000.0,
            change_pct=1.0,
            volume=100_000,
            trading_value=5_000_000_000.0,
            high=50500.0,
            low=49500.0,
            open_price=49800.0,
            source="mock",
            fetched_at=datetime.now(timezone.utc) - timedelta(seconds=600),
        )

        with (
            patch("app.strategy.engine.scan_market_universe", new=AsyncMock(return_value=universe_mock)),
            patch("app.strategy.engine.fetch_stock_news_with_meta", new=AsyncMock(return_value=[])),
            patch("app.strategy.engine.fetch_recent_disclosures", new=AsyncMock(return_value=[])),
            patch("app.strategy.engine.ai_router.explain_candidate", new=AsyncMock(return_value={"status": "미확인", "model": "gemini-test"})),
            patch.object(engine.paper_broker, "get_quote", new=AsyncMock(return_value=stale_quote)),
            patch.object(engine.paper_broker, "get_daily_candles", new=AsyncMock(return_value=candles_ok)),
            patch.object(engine.paper_broker, "get_health", new=AsyncMock(return_value={"connected": True})),
            patch.object(engine.paper_broker, "refresh_fx_rate", new=AsyncMock(return_value=1350.0)),
            patch.object(engine.paper_broker, "reconcile_pending_orders", new=AsyncMock(return_value=0)),
            patch.object(
                engine.paper_broker,
                "get_balance",
                new=AsyncMock(return_value={"cash_krw": 1_000_000.0, "cash_usd": 0.0, "total_equity_krw": 1_000_000.0, "daily_pnl_pct": 0.0}),
            ),
        ):
            res = await engine.run_scan_and_trade(db, force_ignore_hours=True)
            assert res["executed"] is True
            assert len(res["orders_placed"]) == 0
