from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import func, select

from app.brokers.base import QuoteData
from app.brokers.paper import PaperBroker
from app.models.trading import AccountSnapshot, OrderJournal, Position
from app.strategy.engine import TradingEngine
from app.strategy.market_hours import KST


@pytest.mark.asyncio
async def test_sticky_circuit_breaker_after_prev_day_profit_and_restart(async_session_factory):
    """전일 +10% 수익 이월 후 당일 -5.5% 손실 시 서킷브레이커가 발동하고, 재시작 및 당일 회복 후에도 유지됨을 검증합니다."""
    now_kst = datetime.now(KST)
    yesterday_kst = now_kst - timedelta(days=1)

    async with async_session_factory() as db:
        paper = PaperBroker()
        # 1. 전일 원장 생성 (초기 자본 100,000원)
        snap_yday = await paper._ensure_ledger(db, now=yesterday_kst)
        assert snap_yday.date_str == yesterday_kst.strftime("%Y-%m-%d")
        assert snap_yday.daily_start_equity_krw == 100_000.0

        # 전일 10주 @ 5,000원 매수 후 종가 6,000원 상승 (+10,000원 = +10% 평가이익)
        res_buy = await paper.place_order(
            db, "005930", "삼성전자", "BUY", 10, 5_000.0,
            market="KR", idempotency_key="cb-day1-buy",
        )
        assert res_buy.status == "FILLED"

        pos = (await db.execute(select(Position).where(Position.symbol == "005930"))).scalar_one()
        pos.current_price = 6_000.0
        # place_order가 오늘 날짜로 스냅샷을 생성했으므로, 전일 마감 상태를 시뮬레이션하기 위해 date_str을 전일로 설정
        snap_yday = (
            await db.execute(
                select(AccountSnapshot)
                .where(AccountSnapshot.mode == "paper")
                .order_by(AccountSnapshot.id.desc())
                .limit(1)
            )
        ).scalar_one()
        snap_yday.date_str = yesterday_kst.strftime("%Y-%m-%d")
        await paper._refresh_snapshot_totals(db, snap_yday)
        await db.commit()

        assert snap_yday.total_equity_krw > 109_900.0

        # 2. 당일(KST) 롤오버: 전일 최종 total_equity_krw가 daily_start_equity_krw로 이월
        snap_today = await paper._ensure_ledger(db, now=now_kst)
        assert snap_today.date_str == now_kst.strftime("%Y-%m-%d")
        assert snap_today.circuit_breaker_triggered is False
        assert snap_today.daily_start_equity_krw == pytest.approx(snap_yday.total_equity_krw, rel=1e-6)

        # 3. 당일 -5.5% 손실 발생 (보유 10주 평가손실 반영)
        target_equity = snap_today.daily_start_equity_krw * 0.945  # -5.5%
        new_price = (target_equity - snap_today.cash_krw) / 10.0
        pos.current_price = new_price
        await paper._refresh_snapshot_totals(db, snap_today)
        await db.commit()
        assert snap_today.daily_pnl_pct <= -5.4

        engine1 = TradingEngine()
        loss_quote = QuoteData(
            symbol="005930",
            name="삼성전자",
            price=new_price,
            change_pct=-5.5,
            volume=100_000,
            trading_value=new_price * 100_000,
            high=6_000.0,
            low=new_price,
            open_price=6_000.0,
            source="mock",
            fetched_at=datetime.now(timezone.utc),
            quote_timestamp=datetime.now(timezone.utc),
        )
        with (
            patch.object(engine1.paper_broker, "reconcile_pending_orders", new=AsyncMock(return_value=0)),
            patch.object(engine1.paper_broker, "get_quote", new=AsyncMock(return_value=loss_quote)),
            patch.object(engine1.paper_broker, "get_health", new=AsyncMock(return_value={"connected": True})),
            patch("app.strategy.engine.get_cached_market_calendar", new=AsyncMock(return_value=None)),
        ):
            res1 = await engine1.run_scan_and_trade(db, force_ignore_hours=True)
            assert res1["executed"] is False
            assert res1["safety"]["new_buy_allowed"] is False

        await db.refresh(snap_today)
        assert snap_today.circuit_breaker_triggered is True

    # 4. 프로세스 재시작 시뮬레이션 (새 세션 + 새 TradingEngine) 및 당일 장중 수익 회복(-1.0%)
    async with async_session_factory() as db_restarted:
        pos2 = (await db_restarted.execute(select(Position).where(Position.symbol == "005930"))).scalar_one()
        snap_restarted = (
            await db_restarted.execute(
                select(AccountSnapshot)
                .where(AccountSnapshot.mode == "paper")
                .order_by(AccountSnapshot.id.desc())
                .limit(1)
            )
        ).scalar_one()
        assert snap_restarted.circuit_breaker_triggered is True

        # 당일 -1.0% 수준으로 회복해도 Sticky 잠금 유지로 신규 매수 차단
        recovered_equity = snap_restarted.daily_start_equity_krw * 0.99
        recovered_price = (recovered_equity - snap_restarted.cash_krw) / 10.0
        pos2.current_price = recovered_price
        await db_restarted.commit()

        engine2 = TradingEngine()
        recovered_quote = QuoteData(
            symbol="005930",
            name="삼성전자",
            price=recovered_price,
            change_pct=-1.0,
            volume=100_000,
            trading_value=recovered_price * 100_000,
            high=6_000.0,
            low=recovered_price,
            open_price=6_000.0,
            source="mock",
            fetched_at=datetime.now(timezone.utc),
            quote_timestamp=datetime.now(timezone.utc),
        )
        with (
            patch.object(engine2.paper_broker, "reconcile_pending_orders", new=AsyncMock(return_value=0)),
            patch.object(engine2.paper_broker, "get_quote", new=AsyncMock(return_value=recovered_quote)),
            patch.object(engine2.paper_broker, "get_health", new=AsyncMock(return_value={"connected": True})),
            patch("app.strategy.engine.get_cached_market_calendar", new=AsyncMock(return_value=None)),
        ):
            res2 = await engine2.run_scan_and_trade(db_restarted, force_ignore_hours=True)
            assert res2["executed"] is False
            assert res2["safety"]["new_buy_allowed"] is False
            assert any("서킷브레이커" in r for r in res2["safety"]["block_reasons"])


@pytest.mark.asyncio
async def test_partial_sell_reconcile_updates_pnl_win_loss_weighted_price_and_trailing(async_session_factory):
    """부분 매도(PARTIAL) 후 reconcile_pending_orders 잔여 체결 시 실현손익·승패·가중평균가·trailing_active 초기화를 검증합니다."""
    now_kst = datetime.now(KST)

    async with async_session_factory() as db:
        paper = PaperBroker()
        await paper._ensure_ledger(db, now=now_kst)

        # 1. 10주 @ 5,000원 매수 후 trailing_active=True 설정
        buy_res = await paper.place_order(
            db, "005930", "삼성전자", "BUY", 10, 5_000.0,
            market="KR", idempotency_key="sell-test-buy-1",
        )
        assert buy_res.status == "FILLED"
        pos = (await db.execute(select(Position).where(Position.symbol == "005930"))).scalar_one()
        pos.trailing_active = True
        await db.commit()

        # 2. 10주 중 40%(4주) 부분 매도 @ 6,000원 (슬리피지 10bps)
        sell_res = await paper.place_order(
            db, "005930", "삼성전자", "SELL", 10, 6_000.0,
            market="KR", idempotency_key="sell-test-partial-1", slippage_bps=10.0, fill_ratio=0.4,
        )
        assert sell_res.status == "PARTIAL"
        assert sell_res.quantity == 4
        partial_exec_price = sell_res.filled_price  # round(6000 * 0.999) = 5994

        await db.refresh(pos)
        assert pos.quantity == 6
        assert pos.trailing_active is True  # 잔여 수량이 있으므로 유지

        snap = (await db.execute(select(AccountSnapshot).order_by(AccountSnapshot.id.desc()).limit(1))).scalar_one()
        assert snap.win_count == 1
        assert snap.loss_count == 0
        pnl_after_partial = snap.realized_pnl_krw

        # 3. 조건 미충족 시 PENDING/PARTIAL 유지 확인 (휴장)
        with patch(
            "app.brokers.paper.get_market_session_status",
            return_value={"is_holiday": True, "is_regular_open": False},
        ):
            assert await paper.reconcile_pending_orders(db, now=now_kst) == 0

        # 4. 정규장 개장 + 신선한 시세(7,000원)로 잔여 6주 체결
        fresh_quote = QuoteData(
            symbol="005930", name="삼성전자", price=7_000.0, change_pct=5.0,
            volume=100_000, trading_value=700_000_000.0, high=7_000.0, low=6_800.0,
            open_price=6_900.0, source="mock", fetched_at=now_kst, quote_timestamp=now_kst,
        )
        with (
            patch("app.brokers.paper.get_market_session_status", return_value={"is_holiday": False, "is_regular_open": True}),
            patch.object(paper, "get_quote", new=AsyncMock(return_value=fresh_quote)),
        ):
            reconciled = await paper.reconcile_pending_orders(db, now=now_kst)
            assert reconciled == 1

        row = (
            await db.execute(select(OrderJournal).where(OrderJournal.idempotency_key == "sell-test-partial-1"))
        ).scalar_one()
        await db.refresh(pos)
        await db.refresh(snap)

        rem_exec_price = round(7_000.0 * (1.0 - 0.001), 0)  # 6993
        expected_weighted = round(((partial_exec_price * 4) + (rem_exec_price * 6)) / 10, 4)

        assert row.status == "FILLED"
        assert row.filled_quantity == 10
        assert row.filled_price == pytest.approx(expected_weighted, rel=1e-6)
        assert snap.realized_pnl_krw > pnl_after_partial
        assert row.realized_pnl_krw == pytest.approx(round(snap.realized_pnl_krw, 0), abs=1.0)
        assert snap.win_count == 2
        assert snap.loss_count == 0
        assert pos.quantity == 0
        assert pos.trailing_active is False


@pytest.mark.asyncio
async def test_idempotency_key_blocks_duplicate_order_on_temp_sqlite(async_session_factory):
    """동일 idempotency_key 중복 호출 시 세션을 재시작해도 원장 중복 반영을 차단함을 검증합니다."""
    idem_key = "swing-KR-005930-20261212-1000"

    async with async_session_factory() as db1:
        paper = PaperBroker()
        res1 = await paper.place_order(
            db1, "005930", "삼성전자", "BUY", 5, 10_000.0,
            market="KR", idempotency_key=idem_key,
        )
        assert res1.status == "FILLED"
        bal1 = await paper.get_balance(db1)

    async with async_session_factory() as db2:
        paper2 = PaperBroker()
        res2 = await paper2.place_order(
            db2, "005930", "삼성전자", "BUY", 5, 10_000.0,
            market="KR", idempotency_key=idem_key,
        )
        assert res2.order_id == res1.order_id
        assert "중복" in res2.message

        bal2 = await paper2.get_balance(db2)
        assert bal2["cash_krw"] == bal1["cash_krw"]

        order_count = (
            await db2.execute(
                select(func.count()).select_from(OrderJournal).where(OrderJournal.idempotency_key == idem_key)
            )
        ).scalar_one()
        assert order_count == 1


@pytest.mark.asyncio
async def test_run_scan_and_trade_reevaluates_held_positions_and_triggers_sticky_cb(async_session_factory):
    """저장된 보유 가격이 정상(+0.5%)이어도 최신 시세가 -6% 하락이면 일반 신규 매수를 차단하고 당일 Sticky 서킷브레이커를 유지합니다."""
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock, patch

    from app.brokers.base import QuoteData
    from app.models.trading import AccountSnapshot, Position
    from app.services.runtime_config import ensure_defaults, get_runtime_config, update_runtime_config
    from app.strategy.engine import TradingEngine

    now_utc = datetime.now(timezone.utc)
    async with async_session_factory() as db:
        await ensure_defaults(db)
        cfg = await get_runtime_config(db)
        cfg["universe"]["markets"] = ["KR"]
        cfg["risk"]["daily_loss_limit_pct"] = -5.0
        await update_runtime_config(db, cfg)

        paper = PaperBroker()
        await paper._ensure_ledger(db, now=now_utc)
        buy_res = await paper.place_order(
            db,
            symbol="005930",
            name="삼성전자",
            side="BUY",
            quantity=5,
            price=10_000.0,
            market="KR",
            idempotency_key="held-reeval-buy",
        )
        assert buy_res.status == "FILLED"

        # 저장된 Position.current_price를 일시적 상승 가격(10,100원)으로 유지
        pos = (await db.execute(select(Position).where(Position.symbol == "005930"))).scalar_one()
        pos.current_price = 10_100.0
        await db.commit()

        engine = TradingEngine()
        engine.cached_regime = {"regime": "NEUTRAL"}
        engine.cached_macro = {"summary": "test"}
        engine.paper_broker.last_success_at = now_utc

        drop_quote = QuoteData(
            symbol="005930",
            name="삼성전자",
            price=8_800.0,  # -6,000원 평가손 -> -6.0% <= -5.0%
            change_pct=-12.0,
            volume=100_000,
            trading_value=880_000_000.0,
            high=10_000.0,
            low=8_700.0,
            open_price=10_000.0,
            source="mock",
            fetched_at=datetime.now(timezone.utc),
            quote_timestamp=datetime.now(timezone.utc),
        )
        with (
            patch.object(engine.paper_broker, "get_quote", new=AsyncMock(return_value=drop_quote)),
            patch.object(engine.paper_broker, "get_health", new=AsyncMock(return_value={"connected": True})),
            patch("app.strategy.engine.get_cached_market_calendar", new=AsyncMock(return_value=None)),
        ):
            res = await engine.run_scan_and_trade(db, force_ignore_hours=True)

        assert res["executed"] is False
        assert res["safety"]["new_buy_allowed"] is False
        assert res["safety"]["daily_pnl_pct"] <= -5.0
        snap = (await db.execute(select(AccountSnapshot).order_by(AccountSnapshot.id.desc()).limit(1))).scalar_one()
        assert snap.circuit_breaker_triggered is True

    # 재시작 후 시세가 회복되어도 당일 Sticky 서킷브레이커가 유지됨
    async with async_session_factory() as db2:
        engine2 = TradingEngine()
        engine2.cached_regime = {"regime": "NEUTRAL"}
        engine2.cached_macro = {"summary": "test"}
        engine2.paper_broker.last_success_at = datetime.now(timezone.utc)
        recover_quote = QuoteData(
            symbol="005930",
            name="삼성전자",
            price=10_200.0,
            change_pct=2.0,
            volume=100_000,
            trading_value=1_020_000_000.0,
            high=10_200.0,
            low=9_900.0,
            open_price=10_000.0,
            source="mock",
            fetched_at=datetime.now(timezone.utc),
            quote_timestamp=datetime.now(timezone.utc),
        )
        with (
            patch.object(engine2.paper_broker, "get_quote", new=AsyncMock(return_value=recover_quote)),
            patch.object(engine2.paper_broker, "get_health", new=AsyncMock(return_value={"connected": True})),
            patch("app.strategy.engine.get_cached_market_calendar", new=AsyncMock(return_value=None)),
        ):
            res2 = await engine2.run_scan_and_trade(db2, force_ignore_hours=True)

        assert res2["executed"] is False
        assert res2["safety"]["new_buy_allowed"] is False
        assert any("서킷브레이커" in r for r in res2["safety"]["block_reasons"])


@pytest.mark.asyncio
async def test_run_scan_and_trade_holds_new_buys_when_held_quote_missing(async_session_factory):
    """보유 종목 시세를 확인할 수 없으면(누락/노후화) 신규 매수를 보류하고 사유를 기록합니다."""
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock, patch

    from app.models.trading import SystemLog
    from app.services.runtime_config import ensure_defaults
    from app.strategy.engine import TradingEngine

    now_utc = datetime.now(timezone.utc)
    async with async_session_factory() as db:
        await ensure_defaults(db)
        paper = PaperBroker()
        await paper._ensure_ledger(db, now=now_utc)
        buy_res = await paper.place_order(
            db, "005930", "삼성전자", "BUY", 2, 10_000.0, market="KR", idempotency_key="held-missing-quote"
        )
        assert buy_res.status == "FILLED"

        engine = TradingEngine()
        engine.cached_regime = {"regime": "NEUTRAL"}
        engine.cached_macro = {"summary": "test"}
        engine.paper_broker.last_success_at = now_utc

        empty_universe = {
            "total_discovered": 0,
            "scope_limited": False,
            "limitation_reason": "",
            "data_source": "mock",
            "fetched_at": now_utc.isoformat(),
            "items": [],
        }
        with (
            patch.object(engine.paper_broker, "get_quote", new=AsyncMock(return_value=None)),
            patch.object(engine.paper_broker, "get_health", new=AsyncMock(return_value={"connected": True})),
            patch("app.strategy.engine.get_cached_market_calendar", new=AsyncMock(return_value=None)),
            patch("app.strategy.engine.scan_market_universe", new=AsyncMock(return_value=empty_universe)),
        ):
            res = await engine.run_scan_and_trade(db, force_ignore_hours=True)

        assert res["safety"]["new_buy_allowed"] is False
        assert any("보유 종목(005930)" in r for r in res["safety"]["block_reasons"])
        logs = (
            await db.execute(select(SystemLog).where(SystemLog.module == "risk_guard"))
        ).scalars().all()
        assert any("일일 손익 확정 불가" in log.message for log in logs)


@pytest.mark.asyncio
async def test_held_positions_daily_loss_boundary_exact_minus_5_pct(async_session_factory):
    """보유 종목 최신 평가액이 정확히 -5.0% 경계에 도달하면 차단되고 -4.9%는 허용됨을 검증합니다."""
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock, patch

    from app.brokers.base import QuoteData
    from app.services.runtime_config import ensure_defaults
    from app.strategy.risk import evaluate_safety_status

    now_utc = datetime.now(timezone.utc)
    async with async_session_factory() as db:
        await ensure_defaults(db)
        paper = PaperBroker()
        await paper._ensure_ledger(db, now=now_utc)
        # 초기 자산 100,000원 -> 10,000원 x 5주 매수 (수수료 7원 포함)
        buy_res = await paper.place_order(
            db, "005930", "삼성전자", "BUY", 5, 10_000.0, market="KR", idempotency_key="boundary-buy"
        )
        assert buy_res.status == "FILLED"

        # 5주 * 9,000원 = 45,000원 + 현금 49,993원 = 94,993원 -> -5.01% (<= -5.0% 차단)
        q_hit = QuoteData(
            symbol="005930",
            name="삼성전자",
            price=9_000.0,
            change_pct=-10.0,
            volume=10_000,
            trading_value=90_000_000.0,
            high=9_100.0,
            low=8_900.0,
            open_price=9_000.0,
            source="mock",
            fetched_at=now_utc,
            quote_timestamp=now_utc,
        )
        with patch.object(paper, "get_quote", new=AsyncMock(return_value=q_hit)):
            eval_hit = await paper.evaluate_held_positions_realtime_pnl(db, now=now_utc)
        assert eval_hit["uncertain_reason"] == ""
        assert eval_hit["daily_pnl_pct"] <= -5.0
        bal_hit = await paper.get_balance(db)
        safety_hit = evaluate_safety_status(
            {"new_buy_enabled": True, "risk": {"daily_loss_limit_pct": -5.0, "max_positions": 3}},
            bal_hit,
            1,
            True,
            ignore_market_hours=True,
        )
        assert safety_hit["new_buy_allowed"] is False

        # 5주 * 9,020원 = 45,100원 + 현금 49,993원 = 95,093원 -> -4.91% (> -5.0% 허용)
        q_ok = QuoteData(
            symbol="005930",
            name="삼성전자",
            price=9_020.0,
            change_pct=-9.8,
            volume=10_000,
            trading_value=90_200_000.0,
            high=9_100.0,
            low=9_000.0,
            open_price=9_020.0,
            source="mock",
            fetched_at=now_utc,
            quote_timestamp=now_utc,
        )
        with patch.object(paper, "get_quote", new=AsyncMock(return_value=q_ok)):
            eval_ok = await paper.evaluate_held_positions_realtime_pnl(db, now=now_utc)
        assert eval_ok["daily_pnl_pct"] > -5.0
        bal_ok = await paper.get_balance(db)
        safety_ok = evaluate_safety_status(
            {"new_buy_enabled": True, "risk": {"daily_loss_limit_pct": -5.0, "max_positions": 3}},
            bal_ok,
            1,
            True,
            ignore_market_hours=True,
        )
        assert safety_ok["new_buy_allowed"] is True
