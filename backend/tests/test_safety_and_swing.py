from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.ai.base import ProviderResult
from app.ai.router import AIRouter
from app.brokers.base import OrderResult, QuoteData
from app.brokers.paper import PaperBroker
from app.brokers.toss import TossBroker
from app.config import settings
from app.database import Base
from app.models.trading import OrderJournal, Position, SystemLog
from app.services.runtime_config import get_runtime_config, update_runtime_config
from app.services.security import mask_identifier, sanitize_ai_payload, sanitize_text_for_logs
from app.strategy.backtest import run_split_backtest
from app.strategy.engine import TradingEngine
from app.strategy.market_hours import get_market_session_status, is_market_holiday
from app.strategy.risk import check_position_exit, evaluate_safety_status
from app.strategy.screener import evaluate_candidate


def _make_candles(days: int = 80, base_price: float = 50000.0, volume: int = 500000, trend: float = 0.002):
    candles = []
    price = base_price
    end_dt = datetime.now(timezone.utc).date() - timedelta(days=1)
    start_dt = end_dt - timedelta(days=days - 1)
    for i in range(days):
        price = round(price * (1.0 + trend), 2)
        cur_dt = start_dt + timedelta(days=i)
        candles.append(
            {
                "date": cur_dt.isoformat(),
                "open": price * 0.995,
                "high": price * 1.01,
                "low": price * 0.99,
                "close": price,
                "volume": volume,
            }
        )
    return candles


async def _make_memory_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    return engine, session_factory


@pytest.mark.asyncio
async def test_live_order_structurally_blocked_in_paper_mode():
    """모의 모드 및 ALLOW_LIVE_TRADING=False 상태에서 실주문 API가 절대 호출되지 않음을 검증합니다."""
    engine, session_factory = await _make_memory_db()
    async with session_factory() as db:
        toss = TossBroker()
        toss.api_key = "dummy-test-key"
        toss.api_secret = "dummy-test-secret"
        with patch.object(toss, "_request", new=AsyncMock()) as mock_req:
            with patch.object(settings, "ALLOW_LIVE_TRADING", False):
                res = await toss.place_order(db, "005930", "삼성전자", "BUY", 1, 50000.0)
                assert res.status == "BLOCKED"
                mock_req.assert_not_called()

        paper = PaperBroker(toss)
        with patch.object(toss, "place_order", new=AsyncMock()) as mock_toss_order:
            res_p = await paper.place_order(db, "005930", "삼성전자", "BUY", 1, 50000.0)
            assert res_p.status == "FILLED"
            mock_toss_order.assert_not_called()
    await engine.dispose()


def test_sensitive_data_masking():
    """API 키, 토큰, 계좌번호, 주문 식별자가 로그와 AI 입력에서 제거/마스킹되는지 검증합니다."""
    raw = 'Bearer eyJhbGciOi.abc.def client_secret="my-secret" AIzaSyFakeKey1234567890 accountSeq=12345'
    cleaned = sanitize_text_for_logs(raw)
    assert "eyJhbGciOi" not in cleaned
    assert "my-secret" not in cleaned
    assert "AIzaSyFakeKey" not in cleaned
    assert "12345" not in cleaned
    assert mask_identifier("PAPER-1234567890", keep_prefix=5) == "PAPER***"

    ai_in = sanitize_ai_payload(
        {"symbol": "AAPL", "accountSeq": 999, "api_key": "secret", "orderId": "ord-1", "total_score": 80}
    )
    assert "accountSeq" not in ai_in
    assert "api_key" not in ai_in
    assert "orderId" not in ai_in
    assert ai_in["symbol"] == "AAPL"


@pytest.mark.asyncio
async def test_toss_rate_limit_429_and_auth_failure():
    """토스 Open API 429 호출 제한 시 Retry-After 백오프 및 인증 실패 처리를 검증합니다."""
    engine, session_factory = await _make_memory_db()
    async with session_factory() as db:
        toss = TossBroker()
        toss.api_key = "test-id"
        toss.api_secret = "test-secret"
        toss._access_token = "cached-token"
        toss._token_expires_at = 9999999999.0

        resp_429 = MagicMock(status_code=429, headers={"Retry-After": "0.1"}, text="rate-limit")
        resp_200 = MagicMock(status_code=200, headers={}, json=lambda: {"result": [{"symbol": "AAPL", "lastPrice": "220"}]})

        with patch("httpx.AsyncClient.request", new=AsyncMock(side_effect=[resp_429, resp_200])):
            q = await toss.get_quote(db, "AAPL")
            assert q is not None
            assert q.price == 220.0

        resp_401 = MagicMock(status_code=401, headers={}, text="invalid_token")
        with patch.object(toss, "_ensure_access_token", new=AsyncMock(return_value=None)):
            q_fail = await toss.get_quote(db, "AAPL")
            assert q_fail is None
    await engine.dispose()


@pytest.mark.asyncio
async def test_gemini_failure_marks_unconfirmed_without_blocking():
    """Gemini 실패 시 설명을 '미확인'으로 표시하고 모의 운용은 계속됨을 검증합니다."""
    engine, session_factory = await _make_memory_db()
    async with session_factory() as db:
        router = AIRouter()
        fail_res = ProviderResult(value=None, error_kind="timeout", error_code="408", provider="gemini", model="gemini-test")
        with patch.object(router.gemini, "generate_json", return_value=fail_res):
            expl = await router.explain_candidate(
                db,
                candidate={"symbol": "005930", "name": "삼성전자", "market": "KR", "total_score": 78},
                news_items=[{"title": "테스트 뉴스", "source": "네이버", "published_at": "2026-12-12"}],
                disclosures=[],
                min_interval_sec=0.0,
            )
            assert expl["status"] == "미확인"
            assert expl["sources"][0]["source"] == "네이버"
    await engine.dispose()


def test_market_hours_holiday():
    """국내 정규장 운영 시간 및 휴장일 판정을 검증합니다."""
    kr_open_utc = datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc)  # 10:00 KST (월)
    kr_closed_utc = datetime(2026, 12, 14, 7, 0, tzinfo=timezone.utc)  # 16:00 KST (월)
    s_open = get_market_session_status("KR", kr_open_utc)
    s_closed = get_market_session_status("KR", kr_closed_utc)
    assert s_open["is_regular_open"] is True
    assert s_closed["is_regular_open"] is False
    assert "09:00 ~ 15:30 KST" in s_open["session_kst_desc"]

    # 토스 캘린더 integrated=None 이면 휴장일
    hol, reason = is_market_holiday("KR", datetime(2026, 12, 14).date(), toss_calendar={"integrated": None})
    assert hol is True
    assert "휴장" in reason


def test_screener_filters_and_exclusions():
    """후보 탐색기가 거래정지, 데이터 부족, ETF 설정, 유동성 부족을 정확히 제외하는지 검증합니다."""
    candles_ok = _make_candles(80, base_price=60000.0, volume=500000)

    # 1. 정상 보통주
    ok = evaluate_candidate({"symbol": "005930", "name": "삼성전자", "market": "KR", "security_type": "STOCK"}, candles_ok)
    assert ok["selected"] is True
    assert ok["total_score"] > 0

    # 2. 거래정지
    susp = evaluate_candidate({"symbol": "000001", "name": "정지종목", "market": "KR", "trading_suspended": True}, candles_ok)
    assert susp["selected"] is False
    assert "거래정지" in susp["selection_reason"]

    # 3. ETF 제외 기본값
    etf = evaluate_candidate({"symbol": "069500", "name": "KODEX 200", "market": "KR", "security_type": "ETF"}, candles_ok)
    assert etf["selected"] is False
    assert "상품 유형" in etf["selection_reason"]

    # 4. 데이터 부족
    short = evaluate_candidate({"symbol": "005930", "name": "삼성전자", "market": "KR"}, _make_candles(20))
    assert short["selected"] is False
    assert "이력 부족" in short["selection_reason"]


@pytest.mark.asyncio
async def test_paper_partial_fill_idempotency_and_reconcile():
    """부분 체결, 재시작 후 재조정, 중복 이벤트 멱등성을 검증합니다."""
    engine, session_factory = await _make_memory_db()
    async with session_factory() as db:
        paper = PaperBroker()
        # 1. 국내 주식 부분 체결 (4주 중 50% -> 2주 체결)
        res1 = await paper.place_order(
            db, "005930", "삼성전자", "BUY", 4, 10_000.0,
            market="KR", idempotency_key="idem-kr-1", fill_ratio=0.5,
        )
        assert res1.status == "PARTIAL"
        assert res1.quantity == 2

        # 2. 동일 idempotency_key 재요청 시 중복 반영 차단
        res_dup = await paper.place_order(
            db, "005930", "삼성전자", "BUY", 4, 10_000.0,
            market="KR", idempotency_key="idem-kr-1", fill_ratio=0.5,
        )
        assert "중복" in res_dup.message

        # 3. 재시작 후 미체결 잔여 수량 재조정 (국내 정규장 개장 시각 + 스냅샷 기준일 일치 + 신선한 시세)
        kr_open_utc = datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc)  # 10:00 KST (월)
        snap = await paper._ensure_ledger(db)
        snap.date_str = "2026-12-14"
        await db.commit()

        mock_quote = QuoteData(
            symbol="005930",
            name="삼성전자",
            price=10_000.0,
            change_pct=0.0,
            volume=100_000,
            trading_value=1_000_000_000.0,
            high=10_000.0,
            low=10_000.0,
            open_price=10_000.0,
            source="mock",
            fetched_at=kr_open_utc,
            quote_timestamp=kr_open_utc,
            is_realtime=True,
            price_basis="realtime",
        )
        with patch.object(paper, "get_quote", new=AsyncMock(return_value=mock_quote)):
            reconciled = await paper.reconcile_pending_orders(db, now=kr_open_utc)
            assert reconciled == 1

        bal = await paper.get_balance(db)
        assert bal["cash_krw"] < 100000.0
    await engine.dispose()


def test_stale_quote_and_gap_down_exit():
    """시세 노후화 시 신규 매수 보류 및 갭 하락 손절 처리를 검증합니다."""
    safety = evaluate_safety_status(
        config={"new_buy_enabled": True, "risk": {"daily_loss_limit_pct": -5.0, "max_positions": 3}},
        balance={"daily_pnl_pct": 0.0},
        open_positions_count=0,
        broker_connected=True,
        now=datetime(2026, 12, 14, 10, 0, tzinfo=timezone(timedelta(hours=9))) if False else None,
        quote_stale=True,
    )
    assert safety["new_buy_allowed"] is False
    assert any("오래되어" in r for r in safety["block_reasons"])

    # 갭 하락(-12%) 시 손절 트리거
    sell, reason, _, _ = check_position_exit(10000.0, 8800.0, 10000.0, False, stop_loss_pct=-5.0)
    assert sell is True
    assert "갭 하락" in reason


def test_backtest_split_and_insufficient_data():
    """백테스트 학습/검증 분리 및 데이터 부족 시 검증 불가 사유 반환을 검증합니다."""
    short_res = run_split_backtest(
        symbol="005930",
        market="KR",
        candles=_make_candles(30),
        initial_cash=100000.0,
        risk_cfg={},
        cost_cfg={},
        screener_cfg={"min_history_days": 60},
    )
    assert short_res["verifiable"] is False
    assert "부족" in short_res["insufficient_data_reason"]
    assert len(short_res["limitations"]) >= 3

    long_res = run_split_backtest(
        symbol="005930",
        market="KR",
        candles=_make_candles(150, base_price=50000.0, volume=500000),
        initial_cash=100000.0,
        risk_cfg={},
        cost_cfg={},
        screener_cfg={"min_history_days": 60},
    )
    assert long_res["verifiable"] is True
    assert long_res["train_period"]["bars"] > 0
    assert long_res["validation_period"]["bars"] > 0


@pytest.mark.asyncio
async def test_force_ignore_hours_does_not_bypass_safety_guards():
    """force_ignore_hours=True여도 안전장치(매수중지/시세노후/미체결주문)는 우회되지 않고, 장외에는 PENDING만 접수됨을 검증합니다."""
    engine, session_factory = await _make_memory_db()
    candles_ok = _make_candles(80, base_price=50000.0, volume=500000)
    universe_mock = {
        "total_discovered": 1,
        "scope_limited": False,
        "limitation_reason": "",
        "data_source": "mock",
        "fetched_at": "2026-12-12T10:00:00+09:00",
        "items": [{"symbol": "005930", "name": "삼성전자", "market": "KR", "security_type": "STOCK", "price": 50000.0}],
    }

    async with session_factory() as db:
        tr_engine = TradingEngine()
        tr_engine.cached_regime = {"regime": "NEUTRAL"}
        tr_engine.cached_macro = {"summary": "test"}

        with (
            patch("app.strategy.engine.scan_market_universe", new=AsyncMock(return_value=universe_mock)),
            patch("app.strategy.engine.fetch_stock_news_with_meta", new=AsyncMock(return_value=[])),
            patch("app.strategy.engine.fetch_recent_disclosures", new=AsyncMock(return_value=[])),
            patch("app.strategy.engine.ai_router.explain_candidate", new=AsyncMock(return_value={"status": "미확인", "model": "gemini-test"})),
            patch.object(tr_engine.paper_broker, "get_daily_candles", new=AsyncMock(return_value=candles_ok)),
            patch.object(
                tr_engine.paper_broker,
                "get_quote",
                new=AsyncMock(
                    return_value=QuoteData(
                        symbol="005930",
                        name="삼성전자",
                        price=50000.0,
                        change_pct=0.5,
                        volume=500000,
                        trading_value=25_000_000_000.0,
                        high=50500.0,
                        low=49500.0,
                        open_price=49800.0,
                        source="mock",
                        fetched_at=datetime.now(timezone.utc),
                        quote_timestamp=datetime.now(timezone.utc),
                        is_realtime=True,
                        price_basis="realtime",
                    )
                ),
            ),
            patch.object(tr_engine.paper_broker, "get_health", new=AsyncMock(return_value={"connected": True})),
            patch.object(tr_engine.paper_broker, "reconcile_pending_orders", new=AsyncMock(return_value=0)),
            patch.object(
                tr_engine.paper_broker,
                "get_balance",
                new=AsyncMock(return_value={"cash_krw": 1_000_000.0, "total_equity_krw": 1_000_000.0, "daily_pnl_pct": 0.0}),
            ),
        ):
            # 1. new_buy_enabled=False -> 매수 0건
            cfg = await get_runtime_config(db)
            cfg["universe"]["markets"] = ["KR"]
            cfg["new_buy_enabled"] = False
            await update_runtime_config(db, cfg)
            res_disabled = await tr_engine.run_scan_and_trade(db, force_ignore_hours=True)
            assert res_disabled["safety"]["new_buy_allowed"] is False
            assert len(res_disabled["orders_placed"]) == 0

            # 2. quote_stale=True -> 매수 0건
            cfg["new_buy_enabled"] = True
            await update_runtime_config(db, cfg)
            tr_engine.paper_broker.last_success_at = datetime.now(timezone.utc) - timedelta(seconds=3600)
            res_stale = await tr_engine.run_scan_and_trade(db, force_ignore_hours=True)
            assert res_stale["safety"]["new_buy_allowed"] is False
            assert len(res_stale["orders_placed"]) == 0

            # 3. pending_orders > 0 -> 매수 0건
            tr_engine.paper_broker.last_success_at = datetime.now(timezone.utc)
            db.add(
                OrderJournal(
                    mode="paper",
                    market="KR",
                    currency="KRW",
                    order_id="PAPER-EXISTING-PEND",
                    symbol="000660",
                    name="SK하이닉스",
                    side="BUY",
                    quantity=1,
                    price=100000.0,
                    status="PENDING",
                )
            )
            await db.commit()
            res_pending = await tr_engine.run_scan_and_trade(db, force_ignore_hours=True)
            assert res_pending["safety"]["new_buy_allowed"] is False
            assert len(res_pending["orders_placed"]) == 0

            # 4. 모든 안전장치 통과 + 장 외 시간(휴장) + force_ignore_hours=True -> PENDING으로만 접수
            pend_row = (
                await db.execute(select(OrderJournal).where(OrderJournal.order_id == "PAPER-EXISTING-PEND"))
            ).scalar_one()
            pend_row.status = "CANCELLED"
            await db.commit()

            with patch(
                "app.strategy.engine.get_market_session_status",
                return_value={"is_holiday": True, "is_regular_open": False},
            ):
                res_after_hours = await tr_engine.run_scan_and_trade(db, force_ignore_hours=True)
                assert res_after_hours["safety"]["new_buy_allowed"] is True
                assert len(res_after_hours["orders_placed"]) == 1
                assert res_after_hours["orders_placed"][0]["status"] == "PENDING"

    await engine.dispose()


@pytest.mark.asyncio
async def test_emergency_liquidate_cancels_buys_and_aggregates_statuses():
    """긴급 전량 매도 시 신규 매수 자동 중지, 대기/부분체결 매수 주문 취소, 상태별 집계 및 알림을 검증합니다."""
    engine, session_factory = await _make_memory_db()
    async with session_factory() as db:
        cfg = await get_runtime_config(db)
        cfg["new_buy_enabled"] = True
        cfg["pause_reason"] = ""
        await update_runtime_config(db, cfg)

        # 대기/부분체결/기체결 매수 주문 생성
        db.add_all(
            [
                OrderJournal(mode="paper", order_id="BUY-PEND-1", symbol="111111", name="테스트1", side="BUY", quantity=1, price=1000.0, status="PENDING"),
                OrderJournal(mode="paper", order_id="BUY-PART-1", symbol="222222", name="테스트2", side="BUY", quantity=2, price=1000.0, status="PARTIAL"),
                OrderJournal(mode="paper", order_id="BUY-FILL-1", symbol="333333", name="테스트3", side="BUY", quantity=1, price=1000.0, status="FILLED"),
                Position(mode="paper", market="KR", currency="KRW", symbol="005930", name="삼성전자", quantity=2, avg_price=50000.0, current_price=51000.0),
                Position(mode="paper", market="KR", currency="KRW", symbol="000660", name="SK하이닉스", quantity=1, avg_price=100000.0, current_price=99000.0),
                Position(mode="paper", market="KR", currency="KRW", symbol="035420", name="NAVER", quantity=1, avg_price=200000.0, current_price=198000.0),
            ]
        )
        await db.commit()

        tr_engine = TradingEngine()
        mock_place = AsyncMock(
            side_effect=[
                OrderResult(order_id="SELL-1", symbol="005930", name="삼성전자", side="SELL", quantity=2, filled_price=51000.0, fee_krw=0.0, tax_krw=0.0, realized_pnl_krw=2000.0, status="FILLED", message="체결"),
                OrderResult(order_id="SELL-2", symbol="000660", name="SK하이닉스", side="SELL", quantity=1, filled_price=0.0, fee_krw=0.0, tax_krw=0.0, realized_pnl_krw=0.0, status="PENDING", message="대기"),
                OrderResult(order_id="SELL-3", symbol="035420", name="NAVER", side="SELL", quantity=1, filled_price=0.0, fee_krw=0.0, tax_krw=0.0, realized_pnl_krw=0.0, status="REJECTED", message="거부"),
            ]
        )
        mock_tg = AsyncMock(return_value=True)

        with (
            patch.object(tr_engine.paper_broker, "place_order", new=mock_place),
            patch("app.strategy.engine.send_telegram", new=mock_tg),
        ):
            res = await tr_engine.emergency_liquidate_all(db, "paper")

        # 1. 신규 매수 자동 중지 확인
        updated_cfg = await get_runtime_config(db)
        assert updated_cfg["new_buy_enabled"] is False
        assert "긴급 전량 매도" in updated_cfg["pause_reason"]

        # 2. 대기/부분체결 BUY 주문 CANCELLED 전환 확인 (FILLED 주문은 유지)
        orders = {
            o.order_id: o.status
            for o in (await db.execute(select(OrderJournal))).scalars().all()
        }
        assert orders["BUY-PEND-1"] == "CANCELLED"
        assert orders["BUY-PART-1"] == "CANCELLED"
        assert orders["BUY-FILL-1"] == "FILLED"

        # 3. 상태별 집계 확인
        assert res["summary"] == {
            "filled": 1,
            "partial": 0,
            "pending": 1,
            "rejected": 1,
            "cancelled_buys": 2,
        }
        assert len(res["liquidated"]) == 3

        # 4. Telegram 및 SystemLog에 대기/부분체결/실패 건수 명시 확인
        mock_tg.assert_awaited_once()
        tg_msg = mock_tg.call_args.args[0]
        assert "대기 1건" in tg_msg
        assert "부분체결 0건" in tg_msg
        assert "실패 1건" in tg_msg

        logs = (await db.execute(select(SystemLog).where(SystemLog.module == "remote_control"))).scalars().all()
        assert any("대기 1건" in l.details and "실패 1건" in l.details for l in logs)

    await engine.dispose()


@pytest.mark.asyncio
async def test_paper_quote_falls_back_to_naver_when_toss_timestamp_unverified(tmp_path):
    from unittest.mock import MagicMock
    from app.brokers.base import QuoteData
    from app.brokers.paper import PaperBroker
    from app.brokers.toss import TossBroker

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'test_quote_fallback.db'}"
    engine = create_async_engine(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    toss = TossBroker()
    paper = PaperBroker(toss_broker=toss)

    unverified_toss_quote = QuoteData(
        symbol="228790",
        name="TIGER 화장품",
        price=4015.0,
        change_pct=1.2,
        volume=100000,
        trading_value=401_500_000.0,
        high=4050.0,
        low=3980.0,
        open_price=3990.0,
        source="toss_open_api",
        fetched_at=datetime.now(timezone.utc),
        quote_timestamp=datetime.now(timezone.utc),
        is_realtime=True,
        price_basis="realtime",
        timestamp_source="unverified:toss:updatedAt",
    )

    naver_resp = MagicMock()
    naver_resp.status_code = 200
    naver_resp.json.return_value = {
        "closePrice": "4,020",
        "fluctuationsRatio": "1.35",
        "stockName": "TIGER 화장품",
        "localTradedAt": "2026-12-16T09:05:10+09:00",
        "accumulatedTradingVolume": "120,000",
        "accumulatedTradingValue": "482",
    }

    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = False
    mock_client.get.return_value = naver_resp

    async with session_factory() as db:
        with (
            patch.object(toss, "_is_configured", return_value=True),
            patch.object(toss, "get_quote", new=AsyncMock(return_value=unverified_toss_quote)),
            patch("app.brokers.paper.httpx.AsyncClient", return_value=mock_client),
        ):
            q = await paper.get_quote(db, "228790")
            assert q is not None
            assert q.source == "naver_finance"
            assert q.timestamp_source == "naver:localTradedAt"
            assert q.price == 4020.0

        # 거래정지 시세는 폴백하지 않고 그대로 반환해야 함
        suspended_toss_quote = QuoteData(
            symbol="228790",
            name="TIGER 화장품",
            price=4015.0,
            change_pct=0.0,
            volume=0,
            trading_value=0.0,
            high=4015.0,
            low=4015.0,
            open_price=4015.0,
            source="toss_open_api",
            fetched_at=datetime.now(timezone.utc),
            quote_timestamp=None,
            is_realtime=True,
            price_basis="realtime",
            timestamp_source="unconfirmed",
            trading_suspended=True,
        )
        with (
            patch.object(toss, "_is_configured", return_value=True),
            patch.object(toss, "get_quote", new=AsyncMock(return_value=suspended_toss_quote)),
        ):
            q_susp = await paper.get_quote(db, "228790")
            assert q_susp is not None
            assert q_susp.trading_suspended is True
            assert q_susp.source == "toss_open_api"

    await engine.dispose()


@pytest.mark.asyncio
async def test_scan_recovers_from_idle_stale_last_success_via_probe(tmp_path):
    from app.brokers.base import QuoteData
    from app.strategy.engine import TradingEngine

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'test_stale_probe.db'}"
    engine = create_async_engine(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    tr_engine = TradingEngine()
    tr_engine.cached_regime = {"regime": "NEUTRAL", "detail": "test"}

    async def fake_get_quote(db, symbol):
        tr_engine.paper_broker.last_success_at = datetime.now(timezone.utc)
        return QuoteData(
            symbol=symbol,
            name="삼성전자",
            price=60000.0,
            change_pct=0.5,
            volume=1000000,
            trading_value=60_000_000_000.0,
            high=60500.0,
            low=59500.0,
            open_price=59800.0,
            source="naver_finance",
            fetched_at=datetime.now(timezone.utc),
            quote_timestamp=datetime.now(timezone.utc),
            is_realtime=True,
            price_basis="realtime",
            timestamp_source="naver:localTradedAt",
        )

    async with session_factory() as db:
        await get_runtime_config(db)
        tr_engine.paper_broker.last_success_at = datetime.now(timezone.utc) - timedelta(seconds=1800)

        with (
            patch.object(tr_engine.paper_broker, "get_quote", side_effect=fake_get_quote),
            patch.object(tr_engine.paper_broker, "reconcile_pending_orders", new=AsyncMock(return_value=0)),
            patch.object(
                tr_engine.paper_broker,
                "get_balance",
                new=AsyncMock(return_value={"cash_krw": 1_000_000.0, "total_equity_krw": 1_000_000.0, "daily_pnl_pct": 0.0}),
            ),
            patch("app.strategy.engine.scan_market_universe", new=AsyncMock(return_value={
                "items": [],
                "total_discovered": 0,
                "scope_limited": True,
                "limitation_reason": "test",
                "data_source": "test",
                "fetched_at": datetime.now(timezone.utc).isoformat(),
            })),
        ):
            res = await tr_engine.run_scan_and_trade(db, force_ignore_hours=True)
            assert res["executed"] is True
            assert res["safety"]["new_buy_allowed"] is True

    await engine.dispose()


def test_breakeven_protection_and_peak_trailing_activation():
    """본절 보호(4.5%/+0.6%) 및 고점 수익률(peak_pnl_pct) 기준 트레일링 활성화 경계 조건을 검증합니다."""
    # 1) 고점이 본절 발동선(+4.5%) 미만이면 본절 보호 미발동
    sell, _, trailing, _ = check_position_exit(
        avg_price=10000.0,
        current_price=10050.0,  # +0.5%
        peak_price=10440.0,     # +4.4%
        trailing_active=False,
        breakeven_trigger_pct=4.5,
        breakeven_floor_pct=0.6,
    )
    assert sell is False
    assert trailing is False

    # 2) 고점 +4.5% 이상 도달했으나 현재 수익률이 하단(+0.6%) 초과면 보유 유지
    sell, _, trailing, _ = check_position_exit(
        avg_price=10000.0,
        current_price=10100.0,  # +1.0%
        peak_price=10500.0,     # +5.0%
        trailing_active=False,
        breakeven_trigger_pct=4.5,
        breakeven_floor_pct=0.6,
    )
    assert sell is False
    assert trailing is False

    # 3) 고점 +5.81% 도달 후 하단(+0.6%) 이하 하락 시 본절 보호 청산
    sell, reason, trailing, _ = check_position_exit(
        avg_price=10000.0,
        current_price=10060.0,  # +0.6%
        peak_price=10581.0,     # +5.81%
        trailing_active=False,
        breakeven_trigger_pct=4.5,
        breakeven_floor_pct=0.6,
    )
    assert sell is True
    assert "본절 보호" in reason
    assert trailing is False

    # 4) breakeven_trigger_pct=0 이면 본절 보호 비활성화
    sell, _, _, _ = check_position_exit(
        avg_price=10000.0,
        current_price=10020.0,
        peak_price=10581.0,
        trailing_active=False,
        breakeven_trigger_pct=0.0,
        breakeven_floor_pct=0.6,
    )
    assert sell is False

    # 5) 폴링 간격 사이 고점 +7.2% 도달 후 현재가 +6.8%로 내려온 경우에도 peak_pnl_pct 기준으로 트레일링 활성화
    sell, _, trailing, peak = check_position_exit(
        avg_price=10000.0,
        current_price=10680.0,  # +6.8% (< 7.0%)
        peak_price=10720.0,     # +7.2% (>= 7.0%)
        trailing_active=False,
        trailing_trigger_pct=7.0,
        trailing_drop_pct=2.5,
        breakeven_trigger_pct=4.5,
        breakeven_floor_pct=0.6,
    )
    assert sell is False
    assert trailing is True
    assert peak == 10720.0

    # 6) 고점 +7.2% 도달 후 고점 대비 -2.5% 이상 하락 시 본절 보호가 아닌 트레일링 익절 발동
    sell, reason, trailing, _ = check_position_exit(
        avg_price=10000.0,
        current_price=10440.0,  # 고점 대비 -2.61%
        peak_price=10720.0,
        trailing_active=False,
        trailing_trigger_pct=7.0,
        trailing_drop_pct=2.5,
        breakeven_trigger_pct=4.5,
        breakeven_floor_pct=0.6,
    )
    assert sell is True
    assert "트레일링 익절" in reason
    assert trailing is True

    # 7) 갭 하락으로 손절선(-5.0%) 하회 시 손절이 최우선
    sell, reason, _, _ = check_position_exit(
        avg_price=10000.0,
        current_price=9490.0,
        peak_price=10550.0,
        trailing_active=False,
        stop_loss_pct=-5.0,
        breakeven_trigger_pct=4.5,
        breakeven_floor_pct=0.6,
    )
    assert sell is True
    assert "손절" in reason

