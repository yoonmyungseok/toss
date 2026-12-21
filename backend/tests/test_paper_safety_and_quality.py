from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select

from app.brokers.base import QuoteData
from app.brokers.paper import PaperBroker
from app.collectors import opendart
from app.models.trading import AccountSnapshot, OrderJournal, Position, SystemLog
from app.services.runtime_config import ensure_defaults, get_runtime_config, update_runtime_config
from app.strategy.engine import TradingEngine
from app.strategy.indicators import _latest_expected_trading_date, validate_and_normalize_daily_candles
from app.strategy.market_hours import KST, clear_market_calendar_cache
from app.strategy.risk import validate_quote_freshness


def _make_sequential_candles(end_date: date, days: int = 80, base_price: float = 50_000.0):
    candles = []
    start = end_date - timedelta(days=days - 1)
    for i in range(days):
        close = base_price + i * 200.0
        candles.append(
            {
                "date": (start + timedelta(days=i)).isoformat(),
                "open": close - 100.0,
                "high": close + 300.0,
                "low": close - 300.0,
                "close": close,
                "volume": 300_000,
            }
        )
    return candles


@pytest.mark.asyncio
async def test_reconcile_revalidates_buy_vs_sell_safety_guards(async_session_factory):
    """대기 주문 체결 직전 BUY/SELL 구분 재검증(매수중지·서킷브레이커·기업행위·시세누락)을 검증합니다."""
    clear_market_calendar_cache()
    open_kst = datetime(2026, 12, 14, 10, 0, tzinfo=KST)
    async with async_session_factory() as db:
        await ensure_defaults(db)
        paper = PaperBroker()
        await paper._ensure_ledger(db, now=open_kst)

        # 보유 포지션(매도 테스트용) 및 부분/대기 매수·매도 주문 생성
        db.add(
            Position(
                mode="paper",
                market="KR",
                currency="KRW",
                symbol="035420",
                name="NAVER",
                quantity=5,
                avg_price=190_000.0,
                current_price=195_000.0,
                peak_price=200_000.0,
            )
        )
        db.add_all(
            [
                OrderJournal(
                    mode="paper",
                    market="KR",
                    currency="KRW",
                    order_id="PEND-BUY-PAUSE",
                    symbol="005930",
                    name="삼성전자",
                    side="BUY",
                    quantity=2,
                    price=50_000.0,
                    filled_quantity=1,
                    filled_price=50_000.0,
                    status="PARTIAL",
                    applied_to_ledger=True,
                ),
                OrderJournal(
                    mode="paper",
                    market="KR",
                    currency="KRW",
                    order_id="PEND-SELL-ALLOW",
                    symbol="035420",
                    name="NAVER",
                    side="SELL",
                    quantity=5,
                    price=195_000.0,
                    status="PENDING",
                    applied_to_ledger=False,
                ),
            ]
        )
        await db.commit()

        # 1. new_buy_enabled=False + 서킷브레이커 상태 -> PARTIAL BUY는 CANCELLED(기체결 1주 보존), SELL은 정상 체결
        cfg = await get_runtime_config(db)
        cfg["new_buy_enabled"] = False
        cfg["pause_reason"] = "테스트 매수 중지"
        await update_runtime_config(db, cfg)

        fresh_naver = QuoteData(
            symbol="035420",
            name="NAVER",
            price=195_000.0,
            change_pct=0.0,
            volume=100_000,
            trading_value=19_500_000_000.0,
            high=196_000.0,
            low=194_000.0,
            open_price=195_000.0,
            source="mock",
            fetched_at=open_kst,
            quote_timestamp=open_kst,
        )
        with patch.object(paper, "get_quote", new=AsyncMock(return_value=fresh_naver)):
            reconciled = await paper.reconcile_pending_orders(db, now=open_kst)
        assert reconciled == 1

        buy_row = (
            await db.execute(select(OrderJournal).where(OrderJournal.order_id == "PEND-BUY-PAUSE"))
        ).scalar_one()
        sell_row = (
            await db.execute(select(OrderJournal).where(OrderJournal.order_id == "PEND-SELL-ALLOW"))
        ).scalar_one()
        assert buy_row.status == "CANCELLED"
        assert buy_row.filled_quantity == 1  # 기체결분 보존
        assert "매수 중지" in buy_row.reason
        assert sell_row.status == "FILLED"
        assert sell_row.filled_quantity == 5

        # 2. 기업행위 공시 감지 시: PENDING BUY는 취소, PENDING SELL은 보류(PENDING 유지)
        cfg["new_buy_enabled"] = True
        await update_runtime_config(db, cfg)
        db.add(
            Position(
                mode="paper",
                market="KR",
                currency="KRW",
                symbol="000660",
                name="SK하이닉스",
                quantity=3,
                avg_price=180_000.0,
                current_price=180_000.0,
                peak_price=180_000.0,
            )
        )
        db.add_all(
            [
                OrderJournal(
                    mode="paper",
                    market="KR",
                    currency="KRW",
                    order_id="PEND-BUY-CORP",
                    symbol="005930",
                    name="삼성전자",
                    side="BUY",
                    quantity=1,
                    price=50_000.0,
                    status="PENDING",
                ),
                OrderJournal(
                    mode="paper",
                    market="KR",
                    currency="KRW",
                    order_id="PEND-SELL-CORP",
                    symbol="000660",
                    name="SK하이닉스",
                    side="SELL",
                    quantity=3,
                    price=180_000.0,
                    status="PENDING",
                ),
            ]
        )
        await db.commit()

        async def fake_corp_inspect(symbol: str, **_kwargs):
            return {
                "verification_status": "DETECTED",
                "reason": "공시 제목에서 기업행위 키워드 감지(액면분할).",
                "disclosures": ["[공시 2026-12-14] 주식 액면분할 결정"],
            }

        fresh_any = QuoteData(
            symbol="005930",
            name="테스트",
            price=50_000.0,
            change_pct=0.0,
            volume=100_000,
            trading_value=5_000_000_000.0,
            high=50_000.0,
            low=50_000.0,
            open_price=50_000.0,
            source="mock",
            fetched_at=open_kst,
            quote_timestamp=open_kst,
        )
        with (
            patch("app.brokers.paper.inspect_recent_disclosures", side_effect=fake_corp_inspect),
            patch.object(paper, "get_quote", new=AsyncMock(return_value=fresh_any)),
        ):
            reconciled2 = await paper.reconcile_pending_orders(db, now=open_kst)
        assert reconciled2 == 0

        buy_corp = (
            await db.execute(select(OrderJournal).where(OrderJournal.order_id == "PEND-BUY-CORP"))
        ).scalar_one()
        sell_corp = (
            await db.execute(select(OrderJournal).where(OrderJournal.order_id == "PEND-SELL-CORP"))
        ).scalar_one()
        assert buy_corp.status == "CANCELLED"
        assert "CORPORATE_ACTION_HOLD" in buy_corp.reason
        assert sell_corp.status == "PENDING"
        assert "CORPORATE_ACTION_HOLD" in sell_corp.execution_assumption


@pytest.mark.asyncio
async def test_intraday_price_separation_and_off_hours_exit_hold(async_session_factory):
    """후보 선정 일봉 종가와 모의 체결가(현재가) 분리 및 장외 자동·긴급 매도 대기를 검증합니다."""
    async with async_session_factory() as db:
        await ensure_defaults(db)
        cfg = await get_runtime_config(db)
        cfg["universe"]["markets"] = ["KR"]
        cfg["universe"]["max_intraday_gap_pct"] = 30.0
        cfg["costs"]["kr_slippage_bps"] = 10.0
        await update_runtime_config(db, cfg)

        engine = TradingEngine()
        engine.cached_regime = {"regime": "NEUTRAL"}
        engine.cached_macro = {"summary": "test"}
        await engine.paper_broker._ensure_ledger(db)

        now_kst = datetime.now(KST)
        today_kst = now_kst.date()
        open_kst = now_kst.replace(hour=10, minute=0, second=0, microsecond=0)
        open_session = {"is_holiday": False, "is_regular_open": True, "daily_candle_confirmed": False, "status_text": "정규장 운영 중"}
        prev_trading_day = _latest_expected_trading_date("KR", now_kst, open_session)
        # 장 시간은 고정하지만 연결 신선도는 실제 테스트 실행 시각에 맞춥니다.
        engine.paper_broker.last_success_at = datetime.now(timezone.utc)
        # 직전 거래일 확정 일봉 종가는 약 20,000원, 장중 현재가는 25,000원으로 차이 설정
        candles = _make_sequential_candles(prev_trading_day, days=80, base_price=4_200.0)
        universe_mock = {
            "total_discovered": 1,
            "scope_limited": False,
            "limitation_reason": "",
            "data_source": "mock",
            "fetched_at": open_kst.isoformat(),
            "items": [{"symbol": "005930", "name": "삼성전자", "market": "KR", "security_type": "STOCK", "price": 20_000.0}],
        }
        intraday_quote = QuoteData(
            symbol="005930",
            name="삼성전자",
            price=25_000.0,
            change_pct=5.0,
            volume=100_000,
            trading_value=2_500_000_000.0,
            high=25_200.0,
            low=24_800.0,
            open_price=24_900.0,
            source="mock",
            fetched_at=datetime.now(timezone.utc),
            quote_timestamp=datetime.now(timezone.utc),
        )
        with (
            patch("app.strategy.engine.scan_market_universe", new=AsyncMock(return_value=universe_mock)),
            patch("app.strategy.engine.fetch_stock_news_with_meta", new=AsyncMock(return_value=[])),
            patch("app.strategy.engine.inspect_recent_disclosures", new=AsyncMock(return_value={"verification_status": "VERIFIED_NONE", "disclosures": []})),
            patch("app.strategy.engine.ai_router.explain_candidate", new=AsyncMock(return_value={"status": "미확인", "model": "gemini-test"})),
            patch("app.strategy.engine.get_market_session_status", return_value=open_session),
            patch("app.strategy.risk.get_market_session_status", return_value=open_session),
            patch("app.strategy.risk.get_kst_now", return_value=open_kst),
            patch.object(engine.paper_broker, "get_daily_candles", new=AsyncMock(return_value=candles)),
            patch.object(engine.paper_broker, "get_quote", new=AsyncMock(return_value=intraday_quote)),
            patch.object(engine.paper_broker, "get_health", new=AsyncMock(return_value={"connected": True})),
            patch.object(engine.paper_broker, "reconcile_pending_orders", new=AsyncMock(return_value=0)),
        ):
            res = await engine.run_scan_and_trade(db)
        assert res["executed"] is True
        assert len(res["orders_placed"]) == 1

        buy_order = (
            await db.execute(select(OrderJournal).where(OrderJournal.symbol == "005930", OrderJournal.side == "BUY"))
        ).scalar_one()
        # 일봉 종가(20,000원)가 아니라 장중 현재가(25,000원) + 슬리피지(10bps = 25,025원)로 체결되어야 함
        assert buy_order.status == "FILLED"
        assert buy_order.filled_price == 25_025.0
        assert "일봉종가" in buy_order.execution_assumption

        # 장 후(16:00 KST)에는 자동 청산과 긴급 매도 모두 즉시 체결되지 않고 PENDING 대기해야 함
        after_hours_session = {"is_holiday": False, "is_regular_open": False, "daily_candle_confirmed": True, "status_text": "정규장 마감"}
        pos = (await db.execute(select(Position).where(Position.symbol == "005930"))).scalar_one()
        pos.avg_price = 30_000.0  # -16.7% 손절 조건 유도
        await db.commit()

        with (
            patch("app.strategy.engine.get_market_session_status", return_value=after_hours_session),
            patch("app.strategy.engine.send_telegram", new=AsyncMock(return_value=True)),
            patch.object(engine.paper_broker, "reconcile_pending_orders", new=AsyncMock(return_value=0)),
            patch.object(engine.paper_broker, "get_quote", new=AsyncMock(return_value=QuoteData(
                symbol="005930", name="삼성전자", price=25_000.0, change_pct=-16.0, volume=100_000,
                trading_value=2_500_000_000.0, high=25_000.0, low=25_000.0, open_price=25_000.0,
                source="mock", fetched_at=datetime.now(timezone.utc), quote_timestamp=datetime.now(timezone.utc),
            ))),
            patch.object(engine.paper_broker, "get_daily_candles", new=AsyncMock(return_value=_make_sequential_candles(today_kst, days=30))),
        ):
            monitor_actions = await engine.monitor_positions(db, mode="paper")
            emerg_res = await engine.emergency_liquidate_all(db, mode="paper")

        assert monitor_actions[0]["status"] == "PENDING"
        assert emerg_res["summary"]["pending"] == 1
        assert emerg_res["summary"]["filled"] == 0


@pytest.mark.asyncio
async def test_kr_daily_candle_xml_fallback_and_validation(monkeypatch, async_session_factory):
    """ET 이름 충돌 수정 후 네이버 XML 일봉 폴백 및 날짜/중복/장중 미확정/최신성 검증을 확인합니다."""
    xml_body = """<?xml version="1.0" encoding="UTF-8" ?>
    <protocol>
      <chartdata symbol="005930" name="삼성전자" count="3" timeframe="day">
        <item data="20261211|55000|56000|54500|55500|100000" />
        <item data="20261210|54000|55000|53500|54500|90000" />
        <item data="20261211|55000|56200|54500|55800|120000" />
      </chartdata>
    </protocol>
    """

    class FakeNaverClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url: str):
            return httpx.Response(200, text=xml_body)

    monkeypatch.setattr("app.brokers.paper.httpx.AsyncClient", FakeNaverClient)
    paper = PaperBroker()
    async with async_session_factory() as db:
        candles = await paper.get_daily_candles(db, "005930", days=10)

    assert len(candles) == 2
    assert candles[0]["date"] == "2026-12-10"
    assert candles[1]["date"] == "2026-12-11"
    assert candles[1]["close"] == 55800.0  # 중복 날짜 최신값 유지

    # 장중(10:00 KST) 당일 미확정 일봉 제외 검증
    intraday_now = datetime(2026, 12, 14, 10, 0, tzinfo=KST)
    candles_with_intraday = candles + [
        {"date": "2026-12-14", "open": 56000, "high": 56500, "low": 55800, "close": 56200, "volume": 50000}
    ]
    res_intraday = validate_and_normalize_daily_candles(
        candles_with_intraday, market="KR", now=intraday_now, confirmed_only=True, enforce_recency=True
    )
    assert res_intraday["valid"] is True
    assert res_intraday["excluded_unconfirmed_count"] == 1
    assert res_intraday["last_confirmed_date"] == "2026-12-11"

    # 오래된 일봉 최신성 부족 시 보류 판정
    stale_check = validate_and_normalize_daily_candles(
        [{"date": "2026-11-01", "open": 50000, "high": 51000, "low": 49000, "close": 50500, "volume": 10000}],
        market="KR",
        now=intraday_now,
        confirmed_only=True,
        enforce_recency=True,
    )
    assert stale_check["valid"] is False
    assert stale_check["is_stale"] is True


@pytest.mark.asyncio
async def test_opendart_inspection_distinguishes_verification_states(monkeypatch):
    """OpenDART 점검이 미설정·매핑누락·공시없음·수집범위초과·오류·해외시장을 정확히 구분함을 검증합니다."""
    # 1. 해외 시장
    us_res = await opendart.inspect_recent_disclosures("AAPL", market="US")
    assert us_res["verification_status"] == "UNSUPPORTED_MARKET"
    assert us_res["keyword_only_check"] is True

    # 2. DART_API_KEY 미설정
    monkeypatch.setattr(opendart.settings, "DART_API_KEY", "")
    unconf = await opendart.inspect_recent_disclosures("005930", market="KR")
    assert unconf["verification_status"] == "UNCONFIGURED"
    assert "DART_API_KEY" in unconf["follow_up_action"]

    # 3. 종목 매핑 누락
    monkeypatch.setattr(opendart.settings, "DART_API_KEY", "test_key_1234")
    monkeypatch.setattr(opendart, "_corp_code_map", {"005930": "00126380"})
    monkeypatch.setattr(opendart, "_corp_code_loaded_at", 9_999_999_999.0)
    monkeypatch.setattr(opendart, "_last_error", None)
    unmapped = await opendart.inspect_recent_disclosures("999999", market="KR")
    assert unmapped["verification_status"] == "UNMAPPED"

    # 4. 공시 없음(013) vs 수집 범위 초과(total_count > len(list))
    class FakeClient013:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None):
            return httpx.Response(200, json={"status": "013", "message": "조회된 데이타가 없습니다."})

    monkeypatch.setattr("app.collectors.opendart.httpx.AsyncClient", FakeClient013)
    none_res = await opendart.inspect_recent_disclosures("005930", market="KR")
    assert none_res["verification_status"] == "VERIFIED_NONE"
    assert none_res["confirmed_complete"] is True

    class FakeClientTruncated:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None):
            return httpx.Response(
                200,
                json={
                    "status": "000",
                    "total_count": 25,
                    "total_page": 3,
                    "list": [{"rcept_dt": "20261211", "report_nm": "분기보고서", "flr_nm": "삼성전자"}],
                },
            )

    monkeypatch.setattr("app.collectors.opendart.httpx.AsyncClient", FakeClientTruncated)
    trunc_res = await opendart.inspect_recent_disclosures("005930", market="KR", limit=1)
    assert trunc_res["verification_status"] == "TRUNCATED"
    assert trunc_res["truncated"] is True
    assert trunc_res["confirmed_complete"] is False


@pytest.mark.asyncio
async def test_pending_buy_realtime_pnl_circuit_breaker_sticky_and_uncertain_hold(async_session_factory):
    """오래된 스냅샷(0%)에서도 보유 종목 실시간 급락 시 대기 매수를 취소하고, 가격 미확인 시 보류하며, 회복·재시작 후에도 당일 서킷브레이커가 유지됨을 검증합니다."""
    clear_market_calendar_cache()
    open_kst = datetime(2026, 12, 14, 10, 0, tzinfo=KST)
    today_str = open_kst.strftime("%Y-%m-%d")

    async with async_session_factory() as db:
        await ensure_defaults(db)
        cfg = await get_runtime_config(db)
        cfg["risk"]["daily_loss_limit_pct"] = -5.0
        await update_runtime_config(db, cfg)

        # 스냅샷은 아직 0.0%이지만, 보유 종목(005930)이 급락한 상황 구성
        db.add(
            AccountSnapshot(
                mode="paper",
                date_str=today_str,
                cash_krw=50_000.0,
                stock_eval_krw=50_000.0,
                total_equity_krw=100_000.0,
                daily_start_equity_krw=100_000.0,
                daily_pnl_krw=0.0,
                daily_pnl_pct=0.0,
                circuit_breaker_triggered=False,
            )
        )
        db.add(
            Position(
                mode="paper",
                market="KR",
                currency="KRW",
                symbol="005930",
                name="삼성전자",
                quantity=1,
                avg_price=50_000.0,
                current_price=50_000.0,
                peak_price=50_000.0,
            )
        )
        db.add(
            OrderJournal(
                mode="paper",
                market="KR",
                currency="KRW",
                order_id="PEND-BUY-UNCERTAIN",
                symbol="000660",
                name="SK하이닉스",
                side="BUY",
                quantity=1,
                price=10_000.0,
                status="PENDING",
            )
        )
        await db.commit()

        paper = PaperBroker()
        # 1. 보유 종목 시세 미확인(quote_timestamp=None) 시 대기 매수는 취소되지 않고 안전 보류
        async def quote_uncertain(_db, sym: str):
            if sym == "005930":
                return QuoteData(
                    symbol="005930", name="삼성전자", price=44_000.0, change_pct=-12.0,
                    volume=100, trading_value=1000.0, high=50_000.0, low=44_000.0, open_price=50_000.0,
                    source="naver_finance", fetched_at=open_kst, quote_timestamp=None,
                )
            return QuoteData(
                symbol=sym, name=sym, price=10_000.0, change_pct=0.0,
                volume=100, trading_value=1000.0, high=10_000.0, low=10_000.0, open_price=10_000.0,
                source="mock", fetched_at=open_kst, quote_timestamp=open_kst,
            )

        with patch.object(paper, "get_quote", side_effect=quote_uncertain):
            assert await paper.reconcile_pending_orders(db, now=open_kst) == 0
        pend1 = (await db.execute(select(OrderJournal).where(OrderJournal.order_id == "PEND-BUY-UNCERTAIN"))).scalar_one()
        assert pend1.status == "PENDING"
        assert "평가 불가" in pend1.execution_assumption

        # 2. 보유 종목 실시간 시세가 44,000원(-6% 전체 손실)으로 확정되면 서킷브레이커 발동 -> 대기 매수 취소 및 Sticky 영속화
        async def quote_drop(_db, sym: str):
            price = 44_000.0 if sym == "005930" else 10_000.0
            return QuoteData(
                symbol=sym, name=sym, price=price, change_pct=-12.0 if sym == "005930" else 0.0,
                volume=100, trading_value=1000.0, high=price, low=price, open_price=price,
                source="mock", fetched_at=open_kst, quote_timestamp=open_kst,
            )

        with patch.object(paper, "get_quote", side_effect=quote_drop):
            await paper.reconcile_pending_orders(db, now=open_kst)

        await db.refresh(pend1)
        assert pend1.status == "CANCELLED"
        assert "서킷브레이커" in pend1.reason or "일일 손실 한도" in pend1.reason

        snap = (await db.execute(select(AccountSnapshot).order_by(AccountSnapshot.id.desc()).limit(1))).scalar_one()
        assert snap.circuit_breaker_triggered is True
        assert snap.daily_pnl_pct <= -5.0

        # 3. 이후 가격이 55,000원으로 회복되고 프로세스 재시작(새 PaperBroker) 후 신규 대기 매수가 있어도 당일 Sticky로 취소
        db.add(
            OrderJournal(
                mode="paper",
                market="KR",
                currency="KRW",
                order_id="PEND-BUY-AFTER-RECOVER",
                symbol="000660",
                name="SK하이닉스",
                side="BUY",
                quantity=1,
                price=10_000.0,
                status="PENDING",
            )
        )
        await db.commit()

        restarted_paper = PaperBroker()
        async def quote_recover(_db, sym: str):
            price = 55_000.0 if sym == "005930" else 10_000.0
            return QuoteData(
                symbol=sym, name=sym, price=price, change_pct=10.0 if sym == "005930" else 0.0,
                volume=100, trading_value=1000.0, high=price, low=price, open_price=price,
                source="mock", fetched_at=open_kst + timedelta(minutes=10), quote_timestamp=open_kst + timedelta(minutes=10),
            )

        with patch.object(restarted_paper, "get_quote", side_effect=quote_recover):
            await restarted_paper.reconcile_pending_orders(db, now=open_kst + timedelta(minutes=10))

        pend2 = (await db.execute(select(OrderJournal).where(OrderJournal.order_id == "PEND-BUY-AFTER-RECOVER"))).scalar_one()
        assert pend2.status == "CANCELLED"


@pytest.mark.asyncio
async def test_quote_origin_timestamp_and_daily_fallback_rejection(async_session_factory):
    """조회 시각(fetched_at)이 최신이어도 원본 시각이 없거나 미국 일봉 종가 폴백이면 실시간 시세로 판정되지 않음을 검증합니다."""
    now_dt = datetime(2026, 12, 14, 14, 30, tzinfo=timezone.utc)

    # 1. 원본 시각 없는 시세 -> 거부
    no_origin = QuoteData(
        symbol="005930", name="삼성전자", price=50_000.0, change_pct=0.0,
        volume=100, trading_value=1000.0, high=50_000.0, low=50_000.0, open_price=50_000.0,
        source="naver_finance", fetched_at=now_dt, quote_timestamp=None, timestamp_source="unconfirmed",
    )
    ok1, reason1 = validate_quote_freshness(no_origin, now=now_dt, stale_seconds=900)
    assert ok1 is False
    assert "quote_timestamp" in reason1

    # 2. 일봉 종가 폴백 -> fetched_at이 방금 전이어도 비실시간으로 거부
    daily_fallback = QuoteData(
        symbol="005930", name="삼성전자", price=50_000.0, change_pct=1.0,
        volume=100, trading_value=5_000_000.0, high=51_000.0, low=49_000.0, open_price=49_500.0,
        source="naver_finance_fallback", fetched_at=now_dt, quote_timestamp=now_dt - timedelta(days=1),
        is_realtime=False, price_basis="daily_close_fallback", timestamp_source="naver_daily_candle_bar",
    )
    ok2, reason2 = validate_quote_freshness(daily_fallback, now=now_dt, stale_seconds=900)
    assert ok2 is False
    assert "일봉 종가 폴백" in reason2

    # 미래 시각과 의미가 확인되지 않은 공급자 필드는 체결 근거가 될 수 없습니다.
    from dataclasses import replace
    future = replace(no_origin, quote_timestamp=now_dt + timedelta(minutes=1), timestamp_source="mock")
    assert validate_quote_freshness(future, now=now_dt)[0] is False
    unverified = replace(no_origin, quote_timestamp=now_dt, timestamp_source="unverified:toss:updatedAt")
    assert validate_quote_freshness(unverified, now=now_dt)[0] is False

    # 3. monitor_positions에서도 원본 시각 없는 시세면 자동 청산 점검 보류
    async with async_session_factory() as db:
        await ensure_defaults(db)
        db.add(
            Position(
                mode="paper", market="KR", currency="KRW", symbol="005930", name="삼성전자",
                quantity=2, avg_price=60_000.0, current_price=60_000.0, peak_price=60_000.0,
            )
        )
        await db.commit()
        tr_engine = TradingEngine()
        with (
            patch.object(tr_engine.paper_broker, "reconcile_pending_orders", new=AsyncMock(return_value=0)),
            patch.object(tr_engine.paper_broker, "get_quote", new=AsyncMock(return_value=replace(no_origin, fetched_at=datetime.now(timezone.utc)))),
            patch("app.strategy.engine.inspect_recent_disclosures", new=AsyncMock(return_value={"verification_status": "VERIFIED_NONE", "disclosures": []})),
        ):
            actions = await tr_engine.monitor_positions(db, mode="paper")
        assert len(actions) == 1
        assert actions[0]["status"] == "HOLD_QUOTE_UNAVAILABLE"
        assert "quote_timestamp" in actions[0]["reason"]


@pytest.mark.asyncio
async def test_pending_buy_holds_on_first_run_after_date_change(async_session_factory):
    """전일 스냅샷에서 시작하면 기준 자산 생성 전에 대기 매수를 체결하지 않습니다."""
    now = datetime(2026, 12, 14, 10, 0, tzinfo=KST)
    async with async_session_factory() as db:
        await ensure_defaults(db)
        db.add(AccountSnapshot(mode="paper", date_str="2026-12-11", cash_krw=50000,
                               stock_eval_krw=50000, total_equity_krw=100000,
                               daily_start_equity_krw=100000, daily_pnl_pct=0))
        db.add(Position(mode="paper", market="KR", currency="KRW", symbol="005930",
                        name="보유", quantity=1, avg_price=50000, current_price=50000, peak_price=50000))
        order = OrderJournal(mode="paper", market="KR", currency="KRW", order_id="DATE-BOUNDARY",
                             symbol="000660", name="대기", side="BUY", quantity=1, price=10000, status="PENDING")
        db.add(order)
        await db.commit()
        paper = PaperBroker()
        with patch.object(paper, "get_quote", new=AsyncMock(return_value=None)):
            assert await paper.reconcile_pending_orders(db, now=now) == 0
        await db.refresh(order)
        assert order.status == "PENDING"
        assert "당일 시작 자산" in order.execution_assumption
        snap = (await db.execute(select(AccountSnapshot).order_by(AccountSnapshot.id.desc()).limit(1))).scalar_one()
        assert snap.date_str == "2026-12-14"


@pytest.mark.asyncio
async def test_multiple_pending_buys_enforce_max_slots_with_partial_and_additional_buy(async_session_factory):
    """여러 대기 매수(기존 보유 추가매수·부분체결·신규진입 다수) 동시 처리 시 최대 보유 슬롯(max_positions)을 초과하지 않음을 검증합니다."""
    clear_market_calendar_cache()
    open_kst = datetime(2026, 12, 14, 10, 0, tzinfo=KST)

    async with async_session_factory() as db:
        await ensure_defaults(db)
        cfg = await get_runtime_config(db)
        cfg["risk"]["max_positions"] = 3
        await update_runtime_config(db, cfg)

        db.add(
            AccountSnapshot(
                mode="paper",
                date_str=open_kst.strftime("%Y-%m-%d"),
                cash_krw=500_000.0,
                stock_eval_krw=20_000.0,
                total_equity_krw=520_000.0,
                daily_start_equity_krw=520_000.0,
            )
        )
        # 현재 2종목 보유 중 (005930, 000660) -> 남은 신규 슬롯은 1개
        db.add_all(
            [
                Position(mode="paper", market="KR", currency="KRW", symbol="005930", name="삼성전자", quantity=1, avg_price=10_000.0, current_price=10_000.0, peak_price=10_000.0),
                Position(mode="paper", market="KR", currency="KRW", symbol="000660", name="SK하이닉스", quantity=1, avg_price=10_000.0, current_price=10_000.0, peak_price=10_000.0),
            ]
        )
        # 대기 매수 3건:
        # 1) 기존 보유 005930 추가 매수 -> 허용 (슬롯 추가 소비 없음)
        # 2) 신규 035420 매수 -> 허용 (3/3 슬롯 점유)
        # 3) 신규 051910 매수 -> 슬롯 초과로 CANCELLED 되어야 함
        t0 = open_kst - timedelta(minutes=5)
        db.add_all(
            [
                OrderJournal(mode="paper", market="KR", currency="KRW", order_id="BUY-ADD-1", symbol="005930", name="삼성전자", side="BUY", quantity=1, price=10_000.0, status="PENDING", created_at=t0),
                OrderJournal(mode="paper", market="KR", currency="KRW", order_id="BUY-NEW-1", symbol="035420", name="NAVER", side="BUY", quantity=1, price=10_000.0, status="PENDING", created_at=t0 + timedelta(seconds=1)),
                OrderJournal(mode="paper", market="KR", currency="KRW", order_id="BUY-NEW-2", symbol="051910", name="LG화학", side="BUY", quantity=1, price=10_000.0, status="PENDING", created_at=t0 + timedelta(seconds=2)),
            ]
        )
        await db.commit()

        paper = PaperBroker()
        async def fake_quote(_db, sym: str):
            return QuoteData(
                symbol=sym, name=sym, price=10_000.0, change_pct=0.0,
                volume=100, trading_value=1_000_000.0, high=10_000.0, low=10_000.0, open_price=10_000.0,
                source="mock", fetched_at=open_kst, quote_timestamp=open_kst,
            )

        with patch.object(paper, "get_quote", side_effect=fake_quote):
            reconciled = await paper.reconcile_pending_orders(db, now=open_kst)

        assert reconciled == 2
        orders = {o.order_id: o for o in (await db.execute(select(OrderJournal))).scalars().all()}
        assert orders["BUY-ADD-1"].status == "FILLED"
        assert orders["BUY-NEW-1"].status == "FILLED"
        assert orders["BUY-NEW-2"].status == "CANCELLED"
        assert "최대 보유 슬롯 도달" in orders["BUY-NEW-2"].reason

        held_after = (await db.execute(select(Position).where(Position.mode == "paper", Position.quantity > 0))).scalars().all()
        assert len(held_after) == 3


@pytest.mark.asyncio
async def test_corporate_action_unconfirmed_logs_reason_and_followup_without_blocking(async_session_factory):
    """DART 미설정 등 기업행위 미확인 시 파이프라인을 차단하지 않으면서 SystemLog에 사유와 조치를 기록함을 검증합니다."""
    async with async_session_factory() as db:
        await ensure_defaults(db)
        db.add(
            Position(
                mode="paper", market="KR", currency="KRW", symbol="005930", name="삼성전자",
                quantity=1, avg_price=50_000.0, current_price=50_000.0, peak_price=50_000.0,
            )
        )
        await db.commit()

        now_utc = datetime.now(timezone.utc)
        fresh_q = QuoteData(
            symbol="005930", name="삼성전자", price=51_000.0, change_pct=2.0,
            volume=100, trading_value=5_100_000.0, high=51_000.0, low=50_000.0, open_price=50_000.0,
            source="mock", fetched_at=now_utc, quote_timestamp=now_utc,
        )
        unconf_res = {
            "verification_status": "UNCONFIGURED",
            "reason": "DART_API_KEY가 설정되지 않아 공시 기반 기업행위 확인이 미확인 상태입니다.",
            "follow_up_action": "backend/.env에 DART_API_KEY를 설정하거나 토스증권·전자공시(DART)에서 기업행위를 직접 확인하세요.",
            "disclosures": [],
        }

        tr_engine = TradingEngine()
        with (
            patch.object(tr_engine.paper_broker, "reconcile_pending_orders", new=AsyncMock(return_value=0)),
            patch.object(tr_engine.paper_broker, "get_quote", new=AsyncMock(return_value=fresh_q)),
            patch.object(tr_engine.paper_broker, "get_daily_candles", new=AsyncMock(return_value=[])),
            patch("app.strategy.engine.inspect_recent_disclosures", new=AsyncMock(return_value=unconf_res)),
        ):
            actions = await tr_engine.monitor_positions(db, mode="paper")

        assert actions == []  # DART 미설정만으로 자동 청산 점검을 차단하지 않음
        logs = (
            await db.execute(select(SystemLog).where(SystemLog.module == "corporate_action_guard"))
        ).scalars().all()
        assert any("UNCONFIGURED" in l.message and "DART_API_KEY" in l.details for l in logs)


@pytest.mark.asyncio
async def test_monitor_positions_deduplicates_unmapped_corporate_action_info_log(async_session_factory):
    """보유 종목 모니터링을 반복 실행해도 동일 날짜·종목·미확인 상태의 corporate_action_guard INFO 로그는 일 1회만 남는다."""
    async with async_session_factory() as db:
        await ensure_defaults(db)
        db.add(
            Position(
                mode="paper",
                market="KR",
                currency="KRW",
                symbol="364980",
                name="TIGER 2차전지TOP10",
                quantity=10,
                avg_price=9200.0,
                current_price=9200.0,
                peak_price=9200.0,
            )
        )
        await db.commit()

        now_utc = datetime.now(timezone.utc)
        fresh_q = QuoteData(
            symbol="364980",
            name="TIGER 2차전지TOP10",
            price=9200.0,
            change_pct=0.0,
            volume=1000,
            trading_value=9_200_000.0,
            high=9250.0,
            low=9150.0,
            open_price=9180.0,
            is_realtime=True,
            quote_timestamp=now_utc,
            fetched_at=now_utc,
            source="toss_open_api",
        )
        unmapped_res = {
            "verification_status": "UNMAPPED",
            "reason": "DART corp_code 매핑이 없는 종목(ETF 등)입니다.",
            "follow_up_action": "운용사·거래소 공시를 확인하세요.",
            "disclosures": [],
        }

        tr_engine = TradingEngine()
        with (
            patch.object(tr_engine.paper_broker, "reconcile_pending_orders", new=AsyncMock(return_value=0)),
            patch.object(tr_engine.paper_broker, "get_quote", new=AsyncMock(return_value=fresh_q)),
            patch.object(tr_engine.paper_broker, "get_daily_candles", new=AsyncMock(return_value=[])),
            patch("app.strategy.engine.inspect_recent_disclosures", new=AsyncMock(return_value=unmapped_res)),
        ):
            await tr_engine.monitor_positions(db, mode="paper")
            await tr_engine.monitor_positions(db, mode="paper")
            await tr_engine.monitor_positions(db, mode="paper")

        logs = (
            await db.execute(select(SystemLog).where(SystemLog.module == "corporate_action_guard"))
        ).scalars().all()
        assert len(logs) == 1
        assert "UNMAPPED" in logs[0].message


@pytest.mark.asyncio
async def test_monitor_positions_prevents_duplicate_pending_sell_and_escapes_telegram_html(async_session_factory):
    """장외 시간/보류로 PENDING 매도가 남아 있으면 중복 매도 주문을 생성하지 않고, 텔레그램 HTML 특수문자를 이스케이프한다."""
    sent_messages: list[str] = []

    async def fake_send_telegram(msg: str) -> bool:
        sent_messages.append(msg)
        return True

    async with async_session_factory() as db:
        await ensure_defaults(db)
        db.add(
            AccountSnapshot(
                mode="paper",
                date_str=datetime.now(KST).strftime("%Y-%m-%d"),
                cash_krw=50_000.0,
                total_equity_krw=100_000.0,
                daily_start_equity_krw=100_000.0,
            )
        )
        db.add(
            Position(
                mode="paper",
                market="KR",
                currency="KRW",
                symbol="005930",
                name="삼성전자<테스트>",
                quantity=2,
                avg_price=60_000.0,
                current_price=50_000.0,
                peak_price=60_000.0,
            )
        )
        await db.commit()

        now_utc = datetime.now(timezone.utc)
        fresh_q = QuoteData(
            symbol="005930",
            name="삼성전자<테스트>",
            price=50_000.0,
            change_pct=-16.67,
            volume=100,
            trading_value=5_000_000.0,
            high=51_000.0,
            low=49_000.0,
            open_price=51_000.0,
            source="mock",
            fetched_at=now_utc,
            quote_timestamp=now_utc,
        )
        closed_session = {
            "market": "KR",
            "is_holiday": False,
            "is_regular_open": False,
            "status_text": "정규장 마감",
            "daily_candle_confirmed": True,
        }

        tr_engine = TradingEngine()
        with (
            patch.object(tr_engine.paper_broker, "reconcile_pending_orders", new=AsyncMock(return_value=0)),
            patch.object(tr_engine.paper_broker, "get_quote", new=AsyncMock(return_value=fresh_q)),
            patch.object(tr_engine.paper_broker, "get_daily_candles", new=AsyncMock(return_value=[])),
            patch("app.strategy.engine.get_market_session_status", return_value=closed_session),
            patch("app.strategy.engine.inspect_recent_disclosures", new=AsyncMock(return_value={"verification_status": "VERIFIED_NONE", "disclosures": []})),
            patch("app.strategy.engine.send_telegram", side_effect=fake_send_telegram),
        ):
            a1 = await tr_engine.monitor_positions(db, mode="paper")
            a2 = await tr_engine.monitor_positions(db, mode="paper")

        orders = (
            await db.execute(select(OrderJournal).where(OrderJournal.mode == "paper", OrderJournal.symbol == "005930"))
        ).scalars().all()
        assert len(orders) == 1
        assert orders[0].status == "PENDING"
        assert a1[0]["status"] == "PENDING"
        assert a2[0]["status"] == "PENDING_EXISTS"
        assert len(sent_messages) == 1
        assert "&lt;=" in sent_messages[0]
        assert "삼성전자&lt;테스트&gt;" in sent_messages[0]


@pytest.mark.asyncio
async def test_toss_broker_tick_size_and_live_order_reconcile(async_session_factory, monkeypatch):
    """TossBroker 호가 단위 정규화, 멱등성 중복 차단, 체결 동기화(Position/AccountSnapshot)를 검증한다."""
    from app.brokers.toss import TossBroker, normalize_kr_tick_price
    from app.config import settings

    assert normalize_kr_tick_price(55_123.0) == 55_100
    assert normalize_kr_tick_price(15_237.0) == 15_230

    monkeypatch.setattr(settings, "ALLOW_LIVE_TRADING", True)
    broker = TossBroker()
    broker.api_key = "test_key"
    broker.api_secret = "test_secret"

    async def fake_request(db, method, path, operation, **kwargs):
        if path == "/api/v1/orders" and method == "POST":
            return {"result": {"orderId": "TOSS-ORD-1"}}
        if path == "/api/v1/orders" and method == "GET":
            status_group = (kwargs.get("params") or {}).get("status")
            if status_group == "OPEN":
                return {"result": {"orders": [], "nextCursor": None, "hasNext": False}}
            if status_group == "CLOSED":
                return {
                    "result": {
                        "orders": [
                            {
                                "orderId": "TOSS-ORD-1",
                                "symbol": "005930",
                                "side": "BUY",
                                "orderType": "LIMIT",
                                "timeInForce": "DAY",
                                "status": "FILLED",
                                "price": "55100",
                                "quantity": "2",
                                "currency": "KRW",
                                "orderedAt": "2026-12-21T09:30:00.000+09:00",
                                "canceledAt": None,
                                "execution": {
                                    "filledQuantity": "2",
                                    "averageFilledPrice": "55100",
                                    "filledAmount": "110200",
                                    "commission": "16",
                                    "tax": "0",
                                    "filledAt": "2026-12-21T09:30:10.000+09:00",
                                    "settlementDate": "2026-12-23",
                                },
                            }
                        ],
                        "nextCursor": None,
                        "hasNext": False,
                    }
                }
        if path == "/api/v1/buying-power":
            return {"result": {"cashBuyingPower": "100000"}}
        if path == "/api/v1/holdings":
            return {"result": {"marketValue": "110200"}}
        return None

    async with async_session_factory() as db:
        with patch.object(broker, "_request", side_effect=fake_request):
            r1 = await broker.place_order(
                db, "005930", "삼성전자", "BUY", 2, price=55_123.0, idempotency_key="live-idem-1"
            )
            r2 = await broker.place_order(
                db, "005930", "삼성전자", "BUY", 2, price=55_123.0, idempotency_key="live-idem-1"
            )
            assert r1.status == "PENDING"
            assert r1.filled_price == 55_100.0
            assert r2.order_id == r1.order_id

            reconciled = await broker.reconcile_live_orders(db)
            assert reconciled == 1
            pos = (await db.execute(select(Position).where(Position.mode == "live", Position.symbol == "005930"))).scalar_one()
            assert pos.quantity == 2
            assert pos.avg_price == 55_100.0

            bal = await broker.get_balance(db)
            assert bal["total_equity_krw"] == 210_200.0
            assert "daily_pnl_pct" in bal
            assert "circuit_breaker_triggered" in bal


def test_screener_blocks_overheated_and_low_score():
    """과열 종목 무조건 차단(block_overheated) 및 최소 정량 점수(min_alpha_score) 하한선을 검증한다."""
    from app.strategy.screener import evaluate_candidate

    # 급등 추세(trend=40)지만 RSI·이격도 과열 상태인 일봉 생성
    base_date = date(2026, 12, 16)
    overheated_candles = _make_sequential_candles(base_date, days=80, base_price=10_000.0)
    for i in range(5):
        idx = len(overheated_candles) - 5 + i
        overheated_candles[idx]["close"] = overheated_candles[idx]["close"] * (1.0 + 0.04 * (i + 1))
        overheated_candles[idx]["high"] = overheated_candles[idx]["close"] * 1.01
        overheated_candles[idx]["volume"] = 600_000

    res = evaluate_candidate(
        {"symbol": "389260", "name": "대명에너지", "market": "KR", "security_type": "STOCK"},
        overheated_candles,
        config={
            "min_history_days": 60,
            "min_trading_value_krw": 1_000_000_000,
            "max_atr_pct": 15.0,
            "overheat_rsi": 72.0,
            "overheat_disparity_pct": 12.0,
            "block_overheated": True,
            "min_alpha_score": 50.0,
        },
        now=datetime(2026, 12, 17, 0, 5, tzinfo=timezone.utc),
        enforce_recency=False,
    )
    assert res["selected"] is False
    assert "단기 과열" in res["selection_reason"]

    # 과열은 아니지만 유동성 점수가 낮아 최소 점수 기준(90점)에 미달하는 경우
    low_score_candles = _make_sequential_candles(base_date, days=80, base_price=10_000.0)
    for c in low_score_candles:
        c["volume"] = 1_500
    res_low = evaluate_candidate(
        {"symbol": "000001", "name": "저득점테스트", "market": "KR", "security_type": "STOCK"},
        low_score_candles,
        config={
            "min_history_days": 60,
            "min_trading_value_krw": 35_000_000,
            "max_atr_pct": 15.0,
            "block_overheated": True,
            "min_alpha_score": 90.0,
        },
        now=datetime(2026, 12, 17, 0, 5, tzinfo=timezone.utc),
        enforce_recency=False,
    )
    assert res_low["selected"] is False
    assert "정량 점수 미달" in res_low["selection_reason"]


@pytest.mark.asyncio
async def test_intraday_gap_up_guard_blocks_chase(async_session_factory):
    """확정 일봉 종가 대비 장중 시세가 급등 상한(max_intraday_gap_pct)을 넘으면 매수를 보류한다."""
    from app.models.trading import CandidateDecision

    async with async_session_factory() as db:
        await ensure_defaults(db)
        cfg = await get_runtime_config(db)
        cfg["universe"]["markets"] = ["KR"]
        cfg["universe"]["min_alpha_score"] = 30.0
        cfg["universe"]["block_overheated"] = False
        cfg["universe"]["max_intraday_gap_pct"] = 4.0
        await update_runtime_config(db, cfg)

        engine = TradingEngine()
        engine.cached_regime = {"regime": "NEUTRAL"}
        engine.cached_macro = {"summary": "test"}
        await engine.paper_broker._ensure_ledger(db)
        engine.paper_broker.last_success_at = datetime.now(timezone.utc)

        now_utc = datetime.now(timezone.utc)
        open_kst = now_utc.astimezone(KST).replace(hour=10, minute=0, second=0, microsecond=0)
        candles = _make_sequential_candles(open_kst.date() - timedelta(days=1), days=80, base_price=4_200.0)
        daily_close = float(candles[-1]["close"])
        gap_quote = QuoteData(
            symbol="005930",
            name="삼성전자",
            price=round(daily_close * 1.08, 0),
            change_pct=8.0,
            volume=100_000,
            trading_value=2_500_000_000.0,
            high=round(daily_close * 1.09, 0),
            low=daily_close,
            open_price=round(daily_close * 1.06, 0),
            source="mock",
            fetched_at=now_utc,
            quote_timestamp=now_utc,
        )
        universe_mock = {
            "total_discovered": 1,
            "scope_limited": False,
            "limitation_reason": "",
            "data_source": "mock",
            "fetched_at": open_kst.isoformat(),
            "items": [{"symbol": "005930", "name": "삼성전자", "market": "KR", "security_type": "STOCK", "price": daily_close}],
        }
        open_session = {"is_holiday": False, "is_regular_open": True, "daily_candle_confirmed": False, "status_text": "정규장 운영 중"}
        with (
            patch("app.strategy.engine.scan_market_universe", new=AsyncMock(return_value=universe_mock)),
            patch("app.strategy.engine.fetch_stock_news_with_meta", new=AsyncMock(return_value=[])),
            patch("app.strategy.engine.inspect_recent_disclosures", new=AsyncMock(return_value={"verification_status": "VERIFIED_NONE", "disclosures": []})),
            patch("app.strategy.engine.ai_router.explain_candidate", new=AsyncMock(return_value={"status": "미확인", "model": "gemini-test"})),
            patch("app.strategy.engine.get_market_session_status", return_value=open_session),
            patch("app.strategy.risk.get_market_session_status", return_value=open_session),
            patch("app.strategy.risk.get_kst_now", return_value=open_kst),
            patch.object(engine.paper_broker, "get_daily_candles", new=AsyncMock(return_value=candles)),
            patch.object(engine.paper_broker, "get_quote", new=AsyncMock(return_value=gap_quote)),
            patch.object(engine.paper_broker, "get_health", new=AsyncMock(return_value={"connected": True})),
            patch.object(engine.paper_broker, "reconcile_pending_orders", new=AsyncMock(return_value=0)),
        ):
            res = await engine.run_scan_and_trade(db)

        assert res["executed"] is True
        assert len(res["orders_placed"]) == 0
        cand_row = (
            await db.execute(select(CandidateDecision).where(CandidateDecision.symbol == "005930").order_by(CandidateDecision.id.desc()).limit(1))
        ).scalar_one()
        assert cand_row.final_decision == "SKIP"
        assert "장중 추격 급등 제한" in cand_row.block_reason


@pytest.mark.asyncio
async def test_daily_quant_report_fills_review_when_ai_returns_unconfirmed(async_session_factory):
    """거래·보유 내역이 있는데 AI가 '미확인'을 반환해도 일일 보고서 매매 복기·개선점이 정량 요약으로 채워진다."""
    from app.models.trading import CandidateDecision

    async with async_session_factory() as db:
        await ensure_defaults(db)
        engine = TradingEngine()
        engine.cached_regime = {"regime": "NEUTRAL_SWING"}
        await engine.paper_broker._ensure_ledger(db)

        db.add(
            OrderJournal(
                mode="paper",
                order_id="PAPER-REP-1",
                symbol="403870",
                name="HPSP",
                side="BUY",
                order_type="NEXT_OPEN_SIM",
                quantity=7,
                price=42_793.0,
                filled_quantity=7,
                filled_price=42_793.0,
                status="FILLED",
                reason="정량 스윙 점수 65.35점",
            )
        )
        db.add(
            Position(
                mode="paper",
                symbol="403870",
                name="HPSP",
                quantity=7,
                avg_price=42_793.0,
                current_price=43_600.0,
                peak_price=43_650.0,
            )
        )
        db.add(
            CandidateDecision(
                mode="paper",
                symbol="373220",
                name="LG에너지솔루션",
                scan_source="toss_scan",
                alpha_score=74.2,
                final_decision="SKIP",
                selection_status="SELECTED",
                funnel_stage="QUANT_SELECTED",
                block_reason="",
            )
        )
        await db.commit()

        with (
            patch(
                "app.strategy.engine.ai_router.generate_structured_report",
                new=AsyncMock(return_value=({"market_regime": "NEUTRAL_SWING", "trade_review": "미확인", "improvements": "미확인"}, "gemini-3.5-flash-lite", "")),
            ),
            patch.object(engine.paper_broker, "get_balance", new=AsyncMock(return_value={"total_equity_krw": 1_012_804.0, "daily_pnl_pct": 1.28})),
            patch.object(engine.paper_broker, "get_quote", new=AsyncMock(return_value=QuoteData(symbol="403870", name="HPSP", price=43_600.0, change_pct=1.8, volume=1000, trading_value=1e9, high=43_650.0, low=42_000.0, open_price=42_100.0, source="mock", fetched_at=datetime.now(timezone.utc)))),
            patch.object(engine.paper_broker, "get_daily_candles", new=AsyncMock(return_value=_make_sequential_candles(date.today(), days=30))),
            patch("app.strategy.engine.fetch_stock_news", new=AsyncMock(return_value=[])),
            patch("app.strategy.engine.fetch_recent_disclosures", new=AsyncMock(return_value=[])),
        ):
            reports = await engine.generate_ai_reports(db)

        daily_rep = next(r for r in reports if r.report_type == "DAILY_QUANT")
        assert "## 3. 매매 복기\n미확인" not in daily_rep.content_md
        assert "## 4. 개선점 및 확인 필요 사항\n미확인" not in daily_rep.content_md
        assert "HPSP" in daily_rep.content_md
        assert "LG에너지솔루션" in daily_rep.content_md


@pytest.mark.asyncio
async def test_toss_stock_info_ttl_cache(async_session_factory):
    """TossBroker.get_stock_info는 120초 TTL 내 반복 조회 시 API를 재호출하지 않는다."""
    from app.brokers.toss import TossBroker

    broker = TossBroker()
    calls = 0

    async def fake_request(db, method, path, operation, **kwargs):
        nonlocal calls
        calls += 1
        return {"result": [{"symbol": "005930", "krxTradingSuspended": False}]}

    async with async_session_factory() as db:
        with patch.object(broker, "_request", side_effect=fake_request):
            r1 = await broker.get_stock_info(db, ["005930"])
            r2 = await broker.get_stock_info(db, ["005930"])
            assert calls == 1
            assert len(r1) == 1 and r1[0]["symbol"] == "005930"
            assert len(r2) == 1 and r2[0]["symbol"] == "005930"
