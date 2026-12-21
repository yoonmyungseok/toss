from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from pydantic import ValidationError
from app.api.routes import (
    LinkBrokerOrderRequest,
    MarkOrderNotSubmittedRequest,
    link_broker_order,
    list_unresolved_live_orders,
    mark_order_not_submitted,
)
from app.config import settings
from app.models.trading import OrderJournal, Position, SystemLog
from app.strategy.engine import trading_engine


def _make_remote_order(
    order_id: str,
    *,
    symbol: str = "005930",
    side: str = "BUY",
    order_type: str = "LIMIT",
    status: str = "FILLED",
    quantity: str = "3",
    price: Optional[str] = "70000",
    currency: str = "KRW",
    ordered_at: Optional[datetime] = None,
    filled_quantity: str = "3",
    average_filled_price: Optional[str] = "70000",
    filled_amount: Optional[str] = "210000",
    commission: str = "30",
    tax: str = "0",
) -> Dict[str, Any]:
    dt = ordered_at or datetime.now(timezone.utc)
    return {
        "orderId": order_id,
        "symbol": symbol,
        "side": side,
        "orderType": order_type,
        "timeInForce": "DAY",
        "status": status,
        "price": price,
        "quantity": quantity,
        "currency": currency,
        "orderedAt": dt.isoformat(),
        "canceledAt": None,
        "execution": {
            "filledQuantity": filled_quantity,
            "averageFilledPrice": average_filled_price,
            "filledAmount": filled_amount,
            "commission": commission,
            "tax": tax,
            "filledAt": dt.isoformat() if float(filled_quantity) > 0 else None,
            "settlementDate": "2026-12-23" if float(filled_quantity) > 0 else None,
        },
    }


def _install_mock(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[str, str, Optional[Dict[str, Any]]], httpx.Response],
) -> List[Dict[str, Any]]:
    calls: List[Dict[str, Any]] = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url: str, data=None, **kwargs):
            calls.append({"method": "POST", "url": url})
            if url.endswith("/oauth2/token"):
                return httpx.Response(
                    200,
                    json={"access_token": "mock-token", "token_type": "Bearer", "expires_in": 3600},
                )
            return handler("POST", url, None)

        async def request(self, method: str, url: str, headers=None, params=None, content=None):
            calls.append({"method": method, "url": url, "params": params})
            if url.endswith("/api/v1/accounts"):
                return httpx.Response(
                    200,
                    json={"result": [{"accountNo": "1", "accountSeq": 10, "accountType": "BROKERAGE"}]},
                )
            return handler(method, url, params)

    monkeypatch.setattr("app.brokers.toss.httpx.AsyncClient", FakeAsyncClient)
    return calls


def _enable_live_mock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ALLOW_LIVE_TRADING", True)
    broker = trading_engine.toss_broker
    monkeypatch.setattr(broker, "api_key", "mock_api_key")
    monkeypatch.setattr(broker, "api_secret", "mock_api_secret")
    monkeypatch.setattr(broker, "_access_token", None)
    monkeypatch.setattr(broker, "_token_expires_at", 0.0)
    monkeypatch.setattr(broker, "_account_seq", None)


@pytest.mark.asyncio
async def test_list_unresolved_live_orders_filters_and_blocks_write_when_live_disabled(monkeypatch, db_session):
    assert settings.ALLOW_LIVE_TRADING is False
    db_session.add_all(
        [
            OrderJournal(
                mode="live",
                order_id="toss-unk-1",
                symbol="005930",
                name="삼성전자",
                side="BUY",
                order_type="LIMIT",
                quantity=3,
                price=70000.0,
                status="UNKNOWN",
                execution_assumption="응답 유실",
            ),
            OrderJournal(
                mode="live",
                order_id="ORD-CXL-PEND",
                symbol="000660",
                name="SK하이닉스",
                side="SELL",
                order_type="LIMIT",
                quantity=1,
                price=200000.0,
                status="PENDING_CANCEL",
            ),
            OrderJournal(
                mode="live",
                order_id="ORD-DONE",
                symbol="035420",
                name="NAVER",
                side="BUY",
                order_type="LIMIT",
                quantity=1,
                price=200000.0,
                status="FILLED",
            ),
            OrderJournal(
                mode="paper",
                order_id="paper-unk-1",
                symbol="005930",
                name="삼성전자",
                side="BUY",
                order_type="LIMIT",
                quantity=1,
                price=70000.0,
                status="UNKNOWN",
            ),
        ]
    )
    await db_session.commit()

    def fail_if_called(method: str, url: str, params: Optional[Dict[str, Any]]) -> httpx.Response:
        raise AssertionError(f"Unexpected external call: {method} {url}")

    calls = _install_mock(monkeypatch, fail_if_called)

    res = await list_unresolved_live_orders(db=db_session)
    assert res["allow_live_trading"] is False
    assert res["count"] == 2
    by_oid = {o["order_id"]: o for o in res["orders"]}
    assert set(by_oid.keys()) == {"toss-unk-1", "ORD-CXL-PEND"}
    assert by_oid["toss-unk-1"]["can_auto_reconcile"] is False
    assert by_oid["toss-unk-1"]["blocks_new_buy"] is True
    assert by_oid["ORD-CXL-PEND"]["can_auto_reconcile"] is True

    unk_id = by_oid["toss-unk-1"]["journal_id"]
    with pytest.raises(HTTPException) as exc:
        await link_broker_order(
            unk_id,
            LinkBrokerOrderRequest(broker_order_id="ORD-REAL-1", operator_note="테스트 연결"),
            db=db_session,
        )
    assert exc.value.status_code == 403
    assert calls == []


@pytest.mark.asyncio
async def test_link_broker_order_dry_run_and_commit_reconciles(monkeypatch, db_session):
    _enable_live_mock(monkeypatch)
    now_utc = datetime.now(timezone.utc)
    journal = OrderJournal(
        mode="live",
        order_id="toss-recover-1",
        idempotency_key="idem-recover-1",
        symbol="005930",
        name="삼성전자",
        side="BUY",
        order_type="LIMIT",
        quantity=3,
        price=70000.0,
        status="UNKNOWN",
        created_at=now_utc,
    )
    db_session.add(journal)
    await db_session.commit()
    await db_session.refresh(journal)

    remote = _make_remote_order(
        "TOSS-BROKER-ORD-100",
        symbol="005930",
        side="BUY",
        order_type="LIMIT",
        status="FILLED",
        quantity="3",
        price="70000",
        ordered_at=now_utc + timedelta(seconds=5),
        filled_quantity="3",
        average_filled_price="69900",
        filled_amount="209700",
        commission="31",
    )

    def handler(method: str, url: str, params: Optional[Dict[str, Any]]) -> httpx.Response:
        if method == "GET" and url.endswith("/api/v1/orders/TOSS-BROKER-ORD-100"):
            return httpx.Response(200, json={"result": remote})
        if method == "GET" and url.endswith("/api/v1/orders"):
            if (params or {}).get("status") == "OPEN":
                return httpx.Response(200, json={"result": {"orders": [], "nextCursor": None, "hasNext": False}})
            return httpx.Response(200, json={"result": {"orders": [remote], "nextCursor": None, "hasNext": False}})
        return httpx.Response(404, json={})

    _install_mock(monkeypatch, handler)

    # 1) dry_run: 검증 결과만 반환하고 DB 변경 없음
    preview = await link_broker_order(
        journal.id,
        LinkBrokerOrderRequest(
            broker_order_id="TOSS-BROKER-ORD-100",
            operator_note="HTS 주문내역 확인",
            dry_run=True,
        ),
        db=db_session,
    )
    assert preview["dry_run"] is True
    assert preview["linked"] is False
    assert preview["matched"] is True
    assert preview["price_mismatch"] is False
    await db_session.refresh(journal)
    assert journal.order_id == "toss-recover-1"
    assert journal.status == "UNKNOWN"
    assert (await db_session.execute(select(func.count()).select_from(Position).where(Position.mode == "live"))).scalar_one() == 0
    assert (await db_session.execute(select(func.count()).select_from(SystemLog).where(SystemLog.module == "live_order_recovery"))).scalar_one() == 0

    # 2) 확정 연결: order_id 교체 + 감사 로그 + 즉시 체결 동기화
    linked = await link_broker_order(
        journal.id,
        LinkBrokerOrderRequest(
            broker_order_id="TOSS-BROKER-ORD-100",
            operator_note="HTS 주문내역 확인 후 연결",
            dry_run=False,
        ),
        db=db_session,
    )
    assert linked["linked"] is True
    assert linked["previous_order_id"] == "toss-recover-1"
    assert linked["client_order_id"] == "toss-recover-1"
    assert linked["broker_order_id"] == "TOSS-BROKER-ORD-100"
    assert linked["status"] == "FILLED"
    assert linked["filled_quantity"] == 3
    assert linked["filled_price"] == pytest.approx(69900.0)
    assert linked["blocks_new_buy"] is False

    await db_session.refresh(journal)
    assert journal.order_id == "TOSS-BROKER-ORD-100"
    assert journal.client_order_id == "toss-recover-1"

    pos = (await db_session.execute(select(Position).where(Position.mode == "live", Position.symbol == "005930"))).scalar_one()
    assert pos.quantity == 3
    assert pos.avg_price == pytest.approx(69900.0)

    audit = (await db_session.execute(select(SystemLog).where(SystemLog.module == "live_order_recovery"))).scalar_one()
    assert audit.level == "WARN"
    assert "prev_ref=toss-r***" in audit.details
    assert "broker_ref=TOSS-B***" in audit.details
    assert "HTS 주문내역 확인 후 연결" in audit.details


@pytest.mark.asyncio
async def test_link_broker_order_validation_guards(monkeypatch, db_session):
    _enable_live_mock(monkeypatch)
    now_utc = datetime.now(timezone.utc)
    j1 = OrderJournal(
        mode="live",
        order_id="toss-guard-1",
        symbol="005930",
        name="삼성전자",
        side="BUY",
        order_type="LIMIT",
        quantity=3,
        price=70000.0,
        status="SUBMITTING",
        created_at=now_utc,
    )
    j_dup = OrderJournal(
        mode="live",
        order_id="ORD-ALREADY-USED",
        symbol="000660",
        name="SK하이닉스",
        side="BUY",
        order_type="LIMIT",
        quantity=1,
        price=200000.0,
        status="FILLED",
        created_at=now_utc,
    )
    db_session.add_all([j1, j_dup])
    await db_session.commit()
    await db_session.refresh(j1)
    await db_session.refresh(j_dup)

    # 로컬 toss- 접두어 거부
    with pytest.raises(HTTPException) as exc:
        await link_broker_order(
            j1.id,
            LinkBrokerOrderRequest(broker_order_id="toss-local-id", operator_note="오입력"),
            db=db_session,
        )
    assert exc.value.status_code == 422

    # 이미 사용 중인 orderId 거부 (409)
    with pytest.raises(HTTPException) as exc:
        await link_broker_order(
            j1.id,
            LinkBrokerOrderRequest(broker_order_id="ORD-ALREADY-USED", operator_note="중복"),
            db=db_session,
        )
    assert exc.value.status_code == 409

    # 이미 종료된 저널 거부 (409)
    with pytest.raises(HTTPException) as exc:
        await link_broker_order(
            j_dup.id,
            LinkBrokerOrderRequest(broker_order_id="ORD-NEW-1", operator_note="종료건"),
            db=db_session,
        )
    assert exc.value.status_code == 409

    remote_state: Dict[str, Any] = {
        "order": _make_remote_order("ORD-MISMATCH", symbol="000660", quantity="3", price="70000", ordered_at=now_utc)
    }

    def handler(method: str, url: str, params: Optional[Dict[str, Any]]) -> httpx.Response:
        if method == "GET" and url.endswith("/api/v1/orders/ORD-MISMATCH"):
            return httpx.Response(200, json={"result": remote_state["order"]})
        if method == "GET" and url.endswith("/api/v1/orders"):
            if (params or {}).get("status") == "OPEN":
                return httpx.Response(200, json={"result": {"orders": [], "nextCursor": None, "hasNext": False}})
            return httpx.Response(200, json={"result": {"orders": [remote_state["order"]], "nextCursor": None, "hasNext": False}})
        return httpx.Response(404, json={})

    _install_mock(monkeypatch, handler)

    # 종목 불일치 -> 422
    with pytest.raises(HTTPException) as exc:
        await link_broker_order(
            j1.id,
            LinkBrokerOrderRequest(broker_order_id="ORD-MISMATCH", operator_note="불일치 테스트"),
            db=db_session,
        )
    assert exc.value.status_code == 422

    # 시각 차이 초과(15분 초과) -> 422
    remote_state["order"] = _make_remote_order(
        "ORD-MISMATCH",
        symbol="005930",
        quantity="3",
        price="70000",
        ordered_at=now_utc - timedelta(minutes=30),
    )
    with pytest.raises(HTTPException) as exc:
        await link_broker_order(
            j1.id,
            LinkBrokerOrderRequest(broker_order_id="ORD-MISMATCH", operator_note="시각초과 테스트"),
            db=db_session,
        )
    assert exc.value.status_code == 422

    # 지정가 가격 불일치 -> confirm 없이 거부, dry_run에서는 경고 플래그, confirm=True에서는 성공
    remote_state["order"] = _make_remote_order(
        "ORD-MISMATCH",
        symbol="005930",
        quantity="3",
        price="69500",
        ordered_at=now_utc,
        filled_quantity="3",
        average_filled_price="69500",
        filled_amount="208500",
    )
    preview = await link_broker_order(
        j1.id,
        LinkBrokerOrderRequest(broker_order_id="ORD-MISMATCH", operator_note="가격차이 미리보기", dry_run=True),
        db=db_session,
    )
    assert preview["price_mismatch"] is True
    assert preview["requires_price_mismatch_confirmation"] is True

    with pytest.raises(HTTPException) as exc:
        await link_broker_order(
            j1.id,
            LinkBrokerOrderRequest(broker_order_id="ORD-MISMATCH", operator_note="가격차이 미확인"),
            db=db_session,
        )
    assert exc.value.status_code == 422

    confirmed = await link_broker_order(
        j1.id,
        LinkBrokerOrderRequest(
            broker_order_id="ORD-MISMATCH",
            operator_note="가격차이 확인 연결",
            confirm_price_mismatch=True,
        ),
        db=db_session,
    )
    assert confirmed["linked"] is True
    assert confirmed["status"] == "FILLED"


@pytest.mark.asyncio
async def test_mark_order_not_submitted_guards_and_audit(monkeypatch, db_session):
    """미접수 수동 종결 API의 ALLOW_LIVE_TRADING, 확인 플래그, 체결 여부, 10분 경과, 감사 로그 가드를 검증합니다."""
    now_utc = datetime.now(timezone.utc)
    j_recent = OrderJournal(
        mode="live",
        order_id="toss-mns-recent",
        client_order_id="toss-mns-recent",
        symbol="005930",
        name="삼성전자",
        side="BUY",
        order_type="LIMIT",
        quantity=2,
        price=70000.0,
        status="UNKNOWN",
        created_at=now_utc - timedelta(minutes=3),
    )
    j_filled = OrderJournal(
        mode="live",
        order_id="toss-mns-filled",
        client_order_id="toss-mns-filled",
        symbol="000660",
        name="SK하이닉스",
        side="BUY",
        order_type="LIMIT",
        quantity=2,
        price=200000.0,
        filled_quantity=1,
        filled_price=200000.0,
        applied_to_ledger=True,
        status="UNKNOWN",
        created_at=now_utc - timedelta(minutes=15),
    )
    j_ready = OrderJournal(
        mode="live",
        order_id="toss-mns-ready",
        client_order_id="toss-mns-ready",
        symbol="035420",
        name="NAVER",
        side="BUY",
        order_type="LIMIT",
        quantity=1,
        price=200000.0,
        status="SUBMITTING",
        created_at=now_utc - timedelta(minutes=12),
    )
    db_session.add_all([j_recent, j_filled, j_ready])
    await db_session.commit()
    for row in (j_recent, j_filled, j_ready):
        await db_session.refresh(row)

    # confirm_not_found_in_broker=False 거부
    with pytest.raises(ValidationError):
        MarkOrderNotSubmittedRequest(operator_note="미접수 확인 완료", confirm_not_found_in_broker=False)  # type: ignore[arg-type]

    # ALLOW_LIVE_TRADING=False 차단 (403)
    assert settings.ALLOW_LIVE_TRADING is False
    with pytest.raises(HTTPException) as exc:
        await mark_order_not_submitted(
            j_ready.id,
            MarkOrderNotSubmittedRequest(operator_note="미접수 확인 완료", confirm_not_found_in_broker=True),
            db=db_session,
        )
    assert exc.value.status_code == 403

    _enable_live_mock(monkeypatch)

    # 최소 경과 시간 10분 미만 차단 (409)
    with pytest.raises(HTTPException) as exc:
        await mark_order_not_submitted(
            j_recent.id,
            MarkOrderNotSubmittedRequest(operator_note="미접수 확인 완료", confirm_not_found_in_broker=True),
            db=db_session,
        )
    assert exc.value.status_code == 409
    assert "10분" in str(exc.value.detail)
    await db_session.refresh(j_recent)
    assert j_recent.status == "UNKNOWN"

    # 체결 수량/장부 반영 주문 차단 (409)
    with pytest.raises(HTTPException) as exc:
        await mark_order_not_submitted(
            j_filled.id,
            MarkOrderNotSubmittedRequest(operator_note="체결건 오종결 시도", confirm_not_found_in_broker=True),
            db=db_session,
        )
    assert exc.value.status_code == 409
    await db_session.refresh(j_filled)
    assert j_filled.status == "UNKNOWN"

    # 10분 경과 + 미체결 + 확인 플래그 -> REJECTED 종결 및 마스킹 감사 로그
    res = await mark_order_not_submitted(
        j_ready.id,
        MarkOrderNotSubmittedRequest(operator_note="HTS 주문내역 미접수 최종 확인", confirm_not_found_in_broker=True),
        db=db_session,
    )
    assert res["previous_status"] == "SUBMITTING"
    assert res["status"] == "REJECTED"
    assert res["elapsed_seconds"] >= 600
    assert res["blocks_new_buy"] is False

    await db_session.refresh(j_ready)
    assert j_ready.status == "REJECTED"

    audit = (
        await db_session.execute(
            select(SystemLog)
            .where(SystemLog.module == "live_order_recovery")
            .order_by(SystemLog.id.desc())
            .limit(1)
        )
    ).scalar_one()
    assert audit.level == "WARN"
    assert "order_ref=toss-m***" in audit.details
    assert "prev_status=SUBMITTING" in audit.details
    assert "HTS 주문내역 미접수 최종 확인" in audit.details
