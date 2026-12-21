from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.brokers.base import QuoteData
from app.models.trading import Position, SystemLog
from app.services.runtime_config import ensure_defaults, get_runtime_config, update_runtime_config
from app.strategy.engine import TradingEngine
from app.strategy.market_hours import KST


def _make_candles(count: int = 80, base_price: float = 50000.0):
    now = datetime.now(KST).date()
    candles = []
    for i in range(count):
        d = now - timedelta(days=count - i)
        close = base_price + i * 100.0
        candles.append({
            "date": d.isoformat(),
            "open": close - 200.0,
            "high": close + 300.0,
            "low": close - 400.0,
            "close": close,
            "volume": 500_000 + i * 10_000,
        })
    return candles


def _make_stale_quote(symbol: str = "364980", name: str = "TIGER 2차전지TOP10", now_utc: datetime | None = None) -> QuoteData:
    now = now_utc or datetime.now(timezone.utc)
    return QuoteData(
        symbol=symbol,
        name=name,
        price=9200.0,
        change_pct=0.0,
        volume=100_000,
        trading_value=920_000_000.0,
        high=9200.0,
        low=9200.0,
        open_price=9200.0,
        source="naver_finance",
        fetched_at=now,
        quote_timestamp=now - timedelta(seconds=32430),
        is_realtime=True,
        price_basis="realtime",
        timestamp_source="naver:localTradedAt",
    )


def _make_fresh_quote(symbol: str = "005930", name: str = "삼성전자", price: float = 50000.0, now_utc: datetime | None = None) -> QuoteData:
    now = now_utc or datetime.now(timezone.utc)
    return QuoteData(
        symbol=symbol,
        name=name,
        price=price,
        change_pct=1.0,
        volume=500_000,
        trading_value=price * 500_000,
        high=price + 300.0,
        low=price - 300.0,
        open_price=price - 100.0,
        source="naver_finance",
        fetched_at=now,
        quote_timestamp=now - timedelta(seconds=5),
        is_realtime=True,
        price_basis="realtime",
        timestamp_source="naver:localTradedAt",
    )


def test_is_opening_grace_window():
    """정규장 open_time 기준 0~120초만 개장 직후 유예 구간으로 판정합니다."""
    engine = TradingEngine()
    session_normal = {"is_regular_open": True, "schedule_valid": True, "open_time": "09:00:00"}
    assert engine._is_opening_grace_window(session_normal, datetime(2026, 12, 18, 9, 0, 30, tzinfo=KST)) is True
    assert engine._is_opening_grace_window(session_normal, datetime(2026, 12, 18, 9, 2, 0, tzinfo=KST)) is True
    assert engine._is_opening_grace_window(session_normal, datetime(2026, 12, 18, 9, 2, 1, tzinfo=KST)) is False
    assert engine._is_opening_grace_window(session_normal, datetime(2026, 12, 18, 8, 59, 59, tzinfo=KST)) is False

    # 지연 개장일(캘린더 기준 10:00 개장)
    session_delayed = {"is_regular_open": True, "schedule_valid": True, "open_time": "10:00:00"}
    assert engine._is_opening_grace_window(session_delayed, datetime(2026, 11, 19, 10, 0, 45, tzinfo=KST)) is True
    assert engine._is_opening_grace_window(session_delayed, datetime(2026, 11, 19, 9, 0, 45, tzinfo=KST)) is False

    # 휴장/미개장
    assert engine._is_opening_grace_window({"is_regular_open": False, "schedule_valid": True, "open_time": "09:00:00"}, datetime(2026, 12, 18, 9, 0, 30, tzinfo=KST)) is False


@pytest.mark.asyncio
async def test_monitor_positions_opening_grace_info_then_reset(async_session_factory):
    """개장 직후 1회차 시세 노후화는 INFO로 보류하고, 다음 주기 정상화 시 실패 카운트를 초기화합니다."""
    now_kst = datetime(2026, 12, 18, 9, 0, 30, tzinfo=KST)
    now_utc = now_kst.astimezone(timezone.utc)
    async with async_session_factory() as db:
        await ensure_defaults(db)
        db.add(
            Position(
                mode="paper", market="KR", currency="KRW", symbol="364980", name="TIGER 2차전지TOP10",
                quantity=10, avg_price=9200.0, current_price=9200.0, peak_price=9200.0,
            )
        )
        await db.commit()

        engine = TradingEngine()
        session_mock = {"is_regular_open": True, "schedule_valid": True, "open_time": "09:00:00", "is_holiday": False}

        with (
            patch("app.strategy.engine.get_cached_market_calendar", new=AsyncMock(return_value=None)),
            patch("app.strategy.engine.get_market_session_status", return_value=session_mock),
            patch("app.strategy.engine.inspect_recent_disclosures", new=AsyncMock(return_value={"verification_status": "VERIFIED_NONE", "disclosures": []})),
            patch.object(engine.paper_broker, "reconcile_pending_orders", new=AsyncMock(return_value=0)),
            patch.object(engine.paper_broker, "get_quote", new=AsyncMock(return_value=_make_stale_quote(now_utc=now_utc))),
            patch("app.strategy.engine.datetime") as mock_dt,
        ):
            mock_dt.now.return_value = now_utc
            mock_dt.combine = datetime.combine
            actions = await engine.monitor_positions(db, mode="paper")

        assert len(actions) == 1
        assert actions[0]["status"] == "HOLD_QUOTE_UNAVAILABLE"
        assert "1회차" in actions[0]["reason"]
        assert engine._opening_quote_fail_counts.get(("2026-12-18", "364980")) == 1

        logs = (await db.execute(select(SystemLog).where(SystemLog.module == "risk_guard"))).scalars().all()
        assert len(logs) == 1
        assert logs[0].level == "INFO"

        # 2회차에 신선한 시세가 오면 실패 카운트가 제거됩니다.
        with (
            patch("app.strategy.engine.get_cached_market_calendar", new=AsyncMock(return_value=None)),
            patch("app.strategy.engine.get_market_session_status", return_value=session_mock),
            patch("app.strategy.engine.inspect_recent_disclosures", new=AsyncMock(return_value={"verification_status": "VERIFIED_NONE", "disclosures": []})),
            patch.object(engine.paper_broker, "reconcile_pending_orders", new=AsyncMock(return_value=0)),
            patch.object(engine.paper_broker, "get_quote", new=AsyncMock(return_value=_make_fresh_quote("364980", "TIGER 2차전지TOP10", 9200.0, now_utc=now_utc))),
            patch.object(engine.paper_broker, "get_daily_candles", new=AsyncMock(return_value=_make_candles(40, 9000.0))),
            patch("app.strategy.engine.datetime") as mock_dt,
        ):
            mock_dt.now.return_value = now_utc
            mock_dt.combine = datetime.combine
            await engine.monitor_positions(db, mode="paper")

        assert ("2026-12-18", "364980") not in engine._opening_quote_fail_counts


@pytest.mark.asyncio
async def test_monitor_positions_opening_grace_escalates_on_second_failure(async_session_factory):
    """개장 직후에도 2회 연속 실패하면 WARN으로 격상하고, 유예 구간 밖에서는 즉시 WARN을 기록합니다."""
    now_kst = datetime(2026, 12, 18, 9, 1, 0, tzinfo=KST)
    now_utc = now_kst.astimezone(timezone.utc)
    async with async_session_factory() as db:
        await ensure_defaults(db)
        db.add(
            Position(
                mode="paper", market="KR", currency="KRW", symbol="364980", name="TIGER 2차전지TOP10",
                quantity=10, avg_price=9200.0, current_price=9200.0, peak_price=9200.0,
            )
        )
        await db.commit()

        engine = TradingEngine()
        session_mock = {"is_regular_open": True, "schedule_valid": True, "open_time": "09:00:00", "is_holiday": False}

        with (
            patch("app.strategy.engine.get_cached_market_calendar", new=AsyncMock(return_value=None)),
            patch("app.strategy.engine.get_market_session_status", return_value=session_mock),
            patch("app.strategy.engine.inspect_recent_disclosures", new=AsyncMock(return_value={"verification_status": "VERIFIED_NONE", "disclosures": []})),
            patch.object(engine.paper_broker, "reconcile_pending_orders", new=AsyncMock(return_value=0)),
            patch.object(engine.paper_broker, "get_quote", new=AsyncMock(return_value=_make_stale_quote(now_utc=now_utc))),
            patch("app.strategy.engine.datetime") as mock_dt,
        ):
            mock_dt.now.return_value = now_utc
            mock_dt.combine = datetime.combine
            await engine.monitor_positions(db, mode="paper")
            await engine.monitor_positions(db, mode="paper")

        logs = (await db.execute(select(SystemLog).where(SystemLog.module == "risk_guard").order_by(SystemLog.id.asc()))).scalars().all()
        assert [lg.level for lg in logs] == ["INFO", "WARN"]
        assert "2회 연속 실패" in logs[1].details

        # 유예 구간(open + 120초) 이후에는 카운트 초기화 및 즉시 WARN
        after_utc = datetime(2026, 12, 18, 9, 5, 0, tzinfo=KST).astimezone(timezone.utc)
        with (
            patch("app.strategy.engine.get_cached_market_calendar", new=AsyncMock(return_value=None)),
            patch("app.strategy.engine.get_market_session_status", return_value=session_mock),
            patch("app.strategy.engine.inspect_recent_disclosures", new=AsyncMock(return_value={"verification_status": "VERIFIED_NONE", "disclosures": []})),
            patch.object(engine.paper_broker, "reconcile_pending_orders", new=AsyncMock(return_value=0)),
            patch.object(engine.paper_broker, "get_quote", new=AsyncMock(return_value=_make_stale_quote(now_utc=after_utc))),
            patch("app.strategy.engine.datetime") as mock_dt,
        ):
            mock_dt.now.return_value = after_utc
            mock_dt.combine = datetime.combine
            await engine.monitor_positions(db, mode="paper")

        logs_after = (await db.execute(select(SystemLog).where(SystemLog.module == "risk_guard").order_by(SystemLog.id.asc()))).scalars().all()
        assert logs_after[-1].level == "WARN"
        assert ("2026-12-18", "364980") not in engine._opening_quote_fail_counts


@pytest.mark.asyncio
async def test_run_scan_and_trade_retries_once_during_opening_grace(async_session_factory):
    """run_scan_and_trade는 개장 직후 유예 구간에서 1회 재조회 후 성공 시 매수를 진행하고, 실패 시 WARN 및 보류합니다."""
    now_utc = datetime(2026, 12, 18, 9, 0, 40, tzinfo=KST).astimezone(timezone.utc)
    async with async_session_factory() as db:
        await ensure_defaults(db)
        cfg = await get_runtime_config(db)
        cfg["universe"]["markets"] = ["KR"]
        cfg["risk"]["stale_quote_seconds"] = 300
        await update_runtime_config(db, cfg)

        engine = TradingEngine()
        engine.cached_regime = {"regime": "NEUTRAL"}
        engine.cached_macro = {"summary": "test"}
        engine.paper_broker.last_success_at = now_utc

        candles_ok = _make_candles(80, base_price=50000.0)
        universe_mock = {
            "total_discovered": 1,
            "scope_limited": False,
            "limitation_reason": "",
            "data_source": "mock",
            "fetched_at": now_utc.isoformat(),
            "items": [{"symbol": "005930", "name": "삼성전자", "market": "KR", "security_type": "STOCK", "price": 50000.0}],
        }
        stale_q = _make_stale_quote("005930", "삼성전자", now_utc=now_utc)
        fresh_q = _make_fresh_quote("005930", "삼성전자", price=candles_ok[-1]["close"], now_utc=now_utc)
        session_mock = {"is_regular_open": True, "schedule_valid": True, "open_time": "09:00:00", "is_holiday": False}

        # 1) 1차 stale -> 재조회 fresh
        mock_get_quote = AsyncMock(side_effect=[stale_q, fresh_q])
        mock_sleep = AsyncMock(return_value=None)
        with (
            patch("app.strategy.engine.asyncio.sleep", new=mock_sleep),
            patch("app.strategy.engine.get_cached_market_calendar", new=AsyncMock(return_value=None)),
            patch("app.strategy.engine.get_market_session_status", return_value=session_mock),
            patch("app.strategy.engine.scan_market_universe", new=AsyncMock(return_value=universe_mock)),
            patch("app.strategy.engine.fetch_stock_news_with_meta", new=AsyncMock(return_value=[])),
            patch("app.strategy.engine.fetch_recent_disclosures", new=AsyncMock(return_value=[])),
            patch("app.strategy.engine.ai_router.explain_candidate", new=AsyncMock(return_value={"status": "미확인", "model": "gemini-test"})),
            patch.object(engine.paper_broker, "get_quote", new=mock_get_quote),
            patch.object(engine.paper_broker, "get_daily_candles", new=AsyncMock(return_value=candles_ok)),
            patch.object(engine.paper_broker, "get_health", new=AsyncMock(return_value={"connected": True})),
            patch.object(engine.paper_broker, "reconcile_pending_orders", new=AsyncMock(return_value=0)),
            patch.object(
                engine.paper_broker,
                "get_balance",
                new=AsyncMock(return_value={"cash_krw": 1_000_000.0, "total_equity_krw": 1_000_000.0, "daily_pnl_pct": 0.0}),
            ),
            patch("app.strategy.engine.datetime") as mock_dt,
        ):
            mock_dt.now.return_value = now_utc
            mock_dt.combine = datetime.combine
            await engine.run_scan_and_trade(db, force_ignore_hours=True)

        assert mock_get_quote.call_count == 2
        retry_sleeps = [c for c in mock_sleep.await_args_list if c.args == (2.0,)]
        assert len(retry_sleeps) == 1
        logs_retry_ok = (await db.execute(select(SystemLog).where(SystemLog.module == "risk_guard"))).scalars().all()
        assert len(logs_retry_ok) == 0

        # 2) 1차 stale -> 재조회 stale => WARN 기록 및 매수 보류
        mock_get_quote_fail = AsyncMock(side_effect=[stale_q, stale_q])
        mock_sleep_fail = AsyncMock(return_value=None)
        with (
            patch("app.strategy.engine.asyncio.sleep", new=mock_sleep_fail),
            patch("app.strategy.engine.get_cached_market_calendar", new=AsyncMock(return_value=None)),
            patch("app.strategy.engine.get_market_session_status", return_value=session_mock),
            patch("app.strategy.engine.scan_market_universe", new=AsyncMock(return_value=universe_mock)),
            patch("app.strategy.engine.fetch_stock_news_with_meta", new=AsyncMock(return_value=[])),
            patch("app.strategy.engine.fetch_recent_disclosures", new=AsyncMock(return_value=[])),
            patch("app.strategy.engine.ai_router.explain_candidate", new=AsyncMock(return_value={"status": "미확인", "model": "gemini-test"})),
            patch.object(engine.paper_broker, "get_quote", new=mock_get_quote_fail),
            patch.object(engine.paper_broker, "get_daily_candles", new=AsyncMock(return_value=candles_ok)),
            patch.object(engine.paper_broker, "get_health", new=AsyncMock(return_value={"connected": True})),
            patch.object(engine.paper_broker, "reconcile_pending_orders", new=AsyncMock(return_value=0)),
            patch.object(
                engine.paper_broker,
                "get_balance",
                new=AsyncMock(return_value={"cash_krw": 1_000_000.0, "total_equity_krw": 1_000_000.0, "daily_pnl_pct": 0.0}),
            ),
            patch("app.strategy.engine.datetime") as mock_dt,
        ):
            mock_dt.now.return_value = now_utc
            mock_dt.combine = datetime.combine
            res = await engine.run_scan_and_trade(db, force_ignore_hours=True)

        assert mock_get_quote_fail.call_count == 2
        retry_sleeps_fail = [c for c in mock_sleep_fail.await_args_list if c.args == (2.0,)]
        assert len(retry_sleeps_fail) == 1
        assert len(res["orders_placed"]) == 0
        logs_retry_fail = (await db.execute(select(SystemLog).where(SystemLog.module == "risk_guard"))).scalars().all()
        assert len(logs_retry_fail) == 1
        assert logs_retry_fail[0].level == "WARN"
