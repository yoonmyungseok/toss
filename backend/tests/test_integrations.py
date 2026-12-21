from __future__ import annotations

import io
import zipfile
from typing import Any, Dict, List

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.brokers.toss import TossBroker
from app.collectors import opendart
from app.database import Base


@pytest.mark.asyncio
async def test_toss_broker_oauth2_and_endpoints(monkeypatch):
    calls: List[Dict[str, Any]] = []
    token_counter = {"count": 0}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url: str, data=None, **kwargs):
            calls.append({"method": "POST", "url": url, "data": data})
            token_counter["count"] += 1
            return httpx.Response(
                200,
                json={
                    "access_token": f"tok-{token_counter['count']}",
                    "token_type": "Bearer",
                    "expires_in": 86400,
                },
            )

        async def request(self, method: str, url: str, headers=None, params=None, content=None):
            calls.append(
                {
                    "method": method,
                    "url": url,
                    "headers": headers,
                    "params": params,
                    "content": content,
                }
            )
            if url.endswith("/api/v1/prices"):
                return httpx.Response(
                    200,
                    json={"result": [{"symbol": "005930", "lastPrice": "179500"}]},
                )
            if url.endswith("/api/v1/candles"):
                return httpx.Response(
                    200,
                    json={
                        "result": {
                            "candles": [
                                {
                                    "timestamp": "2026-12-11T00:00:00+09:00",
                                    "openPrice": "180000",
                                    "highPrice": "182000",
                                    "lowPrice": "175900",
                                    "closePrice": "179500",
                                    "volume": "1000",
                                }
                            ]
                        }
                    },
                )
            if url.endswith("/api/v1/accounts"):
                return httpx.Response(
                    200,
                    json={"result": [{"accountNo": "123", "accountSeq": 42, "accountType": "BROKERAGE"}]},
                )
            if url.endswith("/api/v1/buying-power"):
                return httpx.Response(200, json={"result": {"currency": "KRW", "cashBuyingPower": "500000"}})
            if url.endswith("/api/v1/holdings"):
                return httpx.Response(
                    200,
                    json={"result": {"marketValue": {"amount": {"value": "179500"}}}},
                )
            if url.endswith("/api/v1/orders"):
                return httpx.Response(200, json={"result": {"orderId": "ORD-999", "clientOrderId": "c1"}})
            return httpx.Response(404, json={})

    monkeypatch.setattr("app.brokers.toss.httpx.AsyncClient", FakeAsyncClient)

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async with Session() as db:
        broker = TossBroker()
        broker.api_key = "tsck_test_key"
        broker.api_secret = "tssk_test_secret"

        q = await broker.get_quote(db, "005930")
        assert q is not None
        assert q.price == 179500.0

        candles = await broker.get_daily_candles(db, "005930", days=10)
        assert len(candles) == 1
        assert candles[0]["close"] == 179500.0

        bal = await broker.get_balance(db)
        assert bal["connected"] is True
        assert bal["cash_krw"] == 500000.0
        assert bal["stock_eval_krw"] == 179500.0
        assert bal["total_equity_krw"] == 679500.0

        monkeypatch.setattr("app.brokers.toss.settings.ALLOW_LIVE_TRADING", True)
        order = await broker.place_order(
            db=db,
            symbol="005930",
            name="삼성전자",
            side="BUY",
            quantity=2,
            price=179500,
            reason="테스트",
        )
        assert order.order_id == "ORD-999"
        assert order.status == "PENDING"
        # Token should be issued only once and reused across all requests
        assert token_counter["count"] == 1

        order_call = next(c for c in calls if c["url"].endswith("/api/v1/orders"))
        assert order_call["headers"]["Authorization"] == "Bearer tok-1"
        assert order_call["headers"]["X-Tossinvest-Account"] == "42"
        assert '"quantity":"2"' in order_call["content"]
        assert '"price":"179500"' in order_call["content"]

    await engine.dispose()


def test_opendart_parse_corp_code_zip():
    xml_bytes = (
        b"<result>"
        b"<list><corp_code>00126380</corp_code><corp_name>\xec\x82\xbc\xec\x84\xb1\xec\xa0\x84\xec\x9e\x90</corp_name><stock_code>005930</stock_code></list>"
        b"<list><corp_code>00999999</corp_code><corp_name>\xeb\xb9\x84\xec\x83\x81\xec\x9e\xa5</corp_name><stock_code> </stock_code></list>"
        b"</result>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("CORPCODE.xml", xml_bytes)
    mapping = opendart._parse_corp_code_zip(buf.getvalue())
    assert mapping == {"005930": "00126380"}


@pytest.mark.asyncio
async def test_opendart_fetch_recent_disclosures(monkeypatch):
    monkeypatch.setattr(opendart.settings, "DART_API_KEY", "test_dart_key_12345")
    monkeypatch.setattr(opendart, "_corp_code_map", {"005930": "00126380"})
    monkeypatch.setattr(opendart, "_corp_code_loaded_at", 9_999_999_999.0)

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url: str, params=None):
            return httpx.Response(
                200,
                json={
                    "status": "000",
                    "list": [
                        {
                            "rcept_dt": "20261209",
                            "report_nm": "타법인주식및출자증권취득결정",
                            "flr_nm": "삼성전자",
                        }
                    ],
                },
            )

    monkeypatch.setattr("app.collectors.opendart.httpx.AsyncClient", FakeAsyncClient)

    items = await opendart.fetch_recent_disclosures("005930", days=14, limit=3)
    assert items == ["[공시 2026-12-09] 타법인주식및출자증권취득결정 (삼성전자)"]


@pytest.mark.asyncio
async def test_opendart_and_telegram_health_tracking_and_system_log(monkeypatch, db_session):
    from sqlalchemy import select
    from app.models.trading import SystemLog
    from app.notifications import telegram
    from app.strategy import engine as engine_mod

    monkeypatch.setattr(opendart.settings, "DART_API_KEY", "test_dart_key_12345")
    monkeypatch.setattr(opendart, "_corp_code_map", {"005930": "00126380"})
    monkeypatch.setattr(opendart, "_corp_code_loaded_at", 9_999_999_999.0)

    class ErrOpenDartClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url: str, params=None):
            return httpx.Response(200, json={"status": "020", "message": "요청 제한 초과"})

    monkeypatch.setattr("app.collectors.opendart.httpx.AsyncClient", ErrOpenDartClient)
    items = await opendart.fetch_recent_disclosures("005930", days=14, limit=3)
    assert items == []
    dart_health = opendart.get_opendart_health()
    assert dart_health["configured"] is True
    assert dart_health["ok"] is False
    assert "020" in (dart_health["last_error"] or "")
    assert dart_health["last_error_at"] is not None

    monkeypatch.setattr(telegram.settings, "TELEGRAM_BOT_TOKEN", "bot-token-test")
    monkeypatch.setattr(telegram.settings, "TELEGRAM_CHAT_ID", "chat-id-test")

    class ErrTelegramClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url: str, json=None):
            return httpx.Response(502, text="Bad Gateway")

    monkeypatch.setattr("app.notifications.telegram.httpx.AsyncClient", ErrTelegramClient)
    sent = await engine_mod._notify_telegram(db_session, "hello", context="unit_test")
    assert sent is False
    tg_health = telegram.get_telegram_health()
    assert tg_health["configured"] is True
    assert tg_health["ok"] is False
    assert "502" in (tg_health["last_error"] or "")
    assert tg_health["last_error_at"] is not None

    logs = (
        await db_session.execute(
            select(SystemLog).where(SystemLog.module == "telegram", SystemLog.level == "WARN")
        )
    ).scalars().all()
    assert len(logs) >= 1
    assert "502" in logs[-1].details


@pytest.mark.asyncio
async def test_overview_integration_health_and_strategy_funnel_stages(db_session):
    from app.api.routes import get_dashboard_overview, get_strategy_funnel
    from app.models.trading import CandidateDecision
    from app.services.runtime_config import ensure_defaults

    await ensure_defaults(db_session)
    for stage in (
        "QUANT_EXCLUDED",
        "QUANT_EXCLUDED",
        "QUANT_SELECTED",
        "PAPER_PENDING",
        "PAPER_PARTIAL",
        "PAPER_FILLED",
    ):
        db_session.add(
            CandidateDecision(
                mode="paper",
                market="KR",
                currency="KRW",
                security_type="STOCK",
                symbol="005930",
                name="삼성전자",
                scan_source="volume",
                price=70000.0,
                change_pct=1.2,
                alpha_score=80.0,
                final_decision="BUY" if stage != "QUANT_EXCLUDED" else "SKIP",
                confidence=0.8,
                funnel_stage=stage,
                selection_status="SELECTED" if stage != "QUANT_EXCLUDED" else "EXCLUDED",
            )
        )
    await db_session.commit()

    funnel_res = await get_strategy_funnel(mode="paper", days=14, db=db_session)
    by_stage = {row["stage"]: row["count"] for row in funnel_res["funnel"]}
    assert by_stage["SCANNED"] == 6
    assert by_stage["QUANT_EXCLUDED"] == 2
    assert by_stage["QUANT_SELECTED"] == 4
    assert by_stage["PAPER_PENDING"] == 1
    assert by_stage["PAPER_PARTIAL"] == 1
    assert by_stage["PAPER_FILLED"] == 1

    overview = await get_dashboard_overview(mode="paper", db=db_session)
    assert "integration_health" in overview
    assert set(overview["integration_health"].keys()) == {"opendart", "telegram"}


@pytest.mark.asyncio
async def test_toss_broker_presend_journal_unknown_recovery_and_idempotency(monkeypatch, db_session):
    """가짜 TossBroker에서 전송 전 저널 영속화, 응답 유실 시 UNKNOWN 전환, 중복 전송 차단, 재조회 복구를 검증합니다."""
    from sqlalchemy import func, select
    from app.brokers.toss import TossBroker
    from app.config import settings
    from app.models.trading import OrderJournal

    broker = TossBroker()
    broker.api_key = "fake-live-key"
    broker.api_secret = "fake-live-secret"

    # 기본값 ALLOW_LIVE_TRADING=False에서는 구조적으로 BLOCKED
    assert settings.ALLOW_LIVE_TRADING is False
    blocked_res = await broker.place_order(db_session, "005930", "삼성전자", "BUY", 1, 70000.0)
    assert blocked_res.status == "BLOCKED"

    # 격리된 가짜 브로커 테스트에서만 ALLOW_LIVE_TRADING=True 패치 (실제 네트워크 호출 없음)
    monkeypatch.setattr(settings, "ALLOW_LIVE_TRADING", True)

    seen_pre_send_status = []

    async def fake_timeout_request(db, method, path, operation, **kwargs):
        if method == "POST" and path == "/api/v1/orders":
            # 전송 시점에 이미 DB에 SUBMITTING 상태로 영속화되어 있어야 함
            rows = (await db.execute(select(OrderJournal).where(OrderJournal.mode == "live"))).scalars().all()
            seen_pre_send_status.extend([r.status for r in rows])
            broker._last_http_status = None
            broker._last_request_ambiguous = True
            broker.last_error = "ReadTimeout"
            return None
        return None

    monkeypatch.setattr(broker, "_request", fake_timeout_request)
    res_unknown = await broker.place_order(
        db_session,
        "005930",
        "삼성전자",
        "BUY",
        2,
        70000.0,
        idempotency_key="live-idem-timeout-1",
    )
    assert seen_pre_send_status == ["SUBMITTING"]
    assert res_unknown.status == "UNKNOWN"

    # 동일 idempotency_key 재호출 시 UNKNOWN 상태에서도 중복 전송 차단
    res_dup = await broker.place_order(
        db_session,
        "005930",
        "삼성전자",
        "BUY",
        2,
        70000.0,
        idempotency_key="live-idem-timeout-1",
    )
    assert res_dup.order_id == res_unknown.order_id
    assert res_dup.status == "UNKNOWN"
    cnt = (
        await db_session.execute(
            select(func.count()).select_from(OrderJournal).where(OrderJournal.idempotency_key == "live-idem-timeout-1")
        )
    ).scalar_one()
    assert cnt == 1

    # 재조회(reconcile_live_orders)에서 공식 응답(result.orders/execution)에 clientOrderId가 단일 일치하면 FILLED로 복구
    async def fake_reconcile_request(db, method, path, operation, **kwargs):
        if method == "GET" and path == "/api/v1/orders":
            status_group = (kwargs.get("params") or {}).get("status")
            if status_group == "OPEN":
                return {"result": {"orders": [], "nextCursor": None, "hasNext": False}}
            if status_group == "CLOSED":
                return {
                    "result": {
                        "orders": [
                            {
                                "orderId": "TOSS-ORD-999",
                                "clientOrderId": res_unknown.order_id,
                                "symbol": "005930",
                                "side": "BUY",
                                "orderType": "LIMIT",
                                "timeInForce": "DAY",
                                "status": "FILLED",
                                "price": "70000",
                                "quantity": "2",
                                "currency": "KRW",
                                "orderedAt": "2026-12-21T09:30:00.000+09:00",
                                "canceledAt": None,
                                "execution": {
                                    "filledQuantity": "2",
                                    "averageFilledPrice": "70000",
                                    "filledAmount": "140000",
                                    "commission": "21",
                                    "tax": "0",
                                    "filledAt": "2026-12-21T09:30:05.000+09:00",
                                    "settlementDate": "2026-12-23",
                                },
                            }
                        ],
                        "nextCursor": None,
                        "hasNext": False,
                    }
                }
        return None

    monkeypatch.setattr(broker, "_request", fake_reconcile_request)
    reconciled = await broker.reconcile_live_orders(db_session)
    assert reconciled == 1
    row = (
        await db_session.execute(select(OrderJournal).where(OrderJournal.idempotency_key == "live-idem-timeout-1"))
    ).scalar_one()
    assert row.status == "FILLED"
    assert row.order_id == "TOSS-ORD-999"
    assert row.filled_quantity == 2

    # 4xx 확정 거절은 UNKNOWN이 아닌 REJECTED로 기록됨
    async def fake_400_request(db, method, path, operation, **kwargs):
        broker._last_http_status = 400
        broker._last_request_ambiguous = False
        broker.last_error = "HTTP 400: invalid order"
        return None

    monkeypatch.setattr(broker, "_request", fake_400_request)
    res_400 = await broker.place_order(
        db_session,
        "005930",
        "삼성전자",
        "BUY",
        1,
        70000.0,
        idempotency_key="live-idem-400-1",
    )
    assert res_400.status == "REJECTED"
