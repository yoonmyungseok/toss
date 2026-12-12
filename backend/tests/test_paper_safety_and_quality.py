from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select

from app.brokers.base import QuoteData
from app.brokers.paper import PaperBroker
from app.collectors import opendart
from app.models.trading import AccountSnapshot, OrderJournal, Position
from app.services.runtime_config import ensure_defaults, get_runtime_config, update_runtime_config
from app.strategy.engine import TradingEngine
from app.strategy.indicators import validate_and_normalize_daily_candles
from app.strategy.market_hours import ET, KST, clear_market_calendar_cache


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
        cfg["costs"]["kr_slippage_bps"] = 10.0
        await update_runtime_config(db, cfg)

        engine = TradingEngine()
        engine.cached_regime = {"regime": "NEUTRAL"}
        engine.cached_macro = {"summary": "test"}
        await engine.paper_broker._ensure_ledger(db)

        open_kst = datetime(2026, 12, 14, 10, 0, tzinfo=KST)
        engine.paper_broker.last_success_at = open_kst
        # 전일(2026-12-11) 확정 일봉 종가는 약 20,000원, 장중 현재가는 25,000원으로 차이 설정
        candles = _make_sequential_candles(date(2026, 12, 11), days=80, base_price=4_200.0)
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
            fetched_at=open_kst,
        )
        open_session = {"is_holiday": False, "is_regular_open": True, "daily_candle_confirmed": False, "status_text": "정규장 운영 중"}
        with (
            patch("app.strategy.engine.scan_market_universe", new=AsyncMock(return_value=universe_mock)),
            patch("app.strategy.engine.fetch_stock_news_with_meta", new=AsyncMock(return_value=[])),
            patch("app.strategy.engine.ai_router.explain_candidate", new=AsyncMock(return_value={"status": "미확인", "model": "gemini-test"})),
            patch("app.strategy.engine.get_market_session_status", return_value=open_session),
            patch("app.strategy.risk.get_market_session_status", return_value=open_session),
            patch("app.strategy.risk.get_kst_now", return_value=open_kst),
            patch.object(engine.paper_broker, "get_daily_candles", new=AsyncMock(return_value=candles)),
            patch.object(engine.paper_broker, "get_quote", new=AsyncMock(return_value=intraday_quote)),
            patch.object(engine.paper_broker, "get_health", new=AsyncMock(return_value={"connected": True})),
            patch.object(engine.paper_broker, "refresh_fx_rate", new=AsyncMock(return_value=1350.0)),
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
                source="mock", fetched_at=datetime.now(timezone.utc),
            ))),
            patch.object(engine.paper_broker, "get_daily_candles", new=AsyncMock(return_value=_make_sequential_candles(date(2026, 12, 14), days=30))),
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
