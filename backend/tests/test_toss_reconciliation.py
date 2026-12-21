from __future__ import annotations

import json
from typing import Any, Callable, Dict, List, Optional

import httpx
import pytest
from sqlalchemy import func, select

from app.brokers.paper import PaperBroker
from app.brokers.toss import TossBroker
from app.config import settings
from app.models.trading import OrderJournal, Position
from app.strategy.risk import evaluate_safety_status


def _make_toss_order(
    order_id: str,
    *,
    symbol: str = "005930",
    side: str = "BUY",
    status: str = "PENDING",
    quantity: str = "5",
    price: Optional[str] = "10000",
    filled_quantity: str = "0",
    average_filled_price: Optional[str] = None,
    filled_amount: Optional[str] = None,
    commission: Optional[str] = "0",
    tax: Optional[str] = "0",
    client_order_id: Optional[str] = None,
    execution_override: Any = "__DEFAULT__",
) -> Dict[str, Any]:
    order: Dict[str, Any] = {
        "orderId": order_id,
        "symbol": symbol,
        "side": side,
        "orderType": "LIMIT" if price is not None else "MARKET",
        "timeInForce": "DAY",
        "status": status,
        "price": price,
        "quantity": quantity,
        "orderAmount": None,
        "currency": "KRW",
        "orderedAt": "2026-12-21T09:30:00.000+09:00",
        "canceledAt": "2026-12-21T09:35:00.000+09:00" if status == "CANCELED" else None,
    }
    if client_order_id is not None:
        order["clientOrderId"] = client_order_id
    if execution_override == "__DEFAULT__":
        order["execution"] = {
            "filledQuantity": filled_quantity,
            "averageFilledPrice": average_filled_price,
            "filledAmount": filled_amount,
            "commission": commission,
            "tax": tax,
            "filledAt": "2026-12-21T09:31:00.000+09:00" if float(filled_quantity) > 0 else None,
            "settlementDate": "2026-12-23" if float(filled_quantity) > 0 else None,
        }
    else:
        order["execution"] = execution_override
    return order


def _make_paginated_response(
    orders: List[Dict[str, Any]],
    *,
    next_cursor: Optional[str] = None,
    has_next: bool = False,
) -> Dict[str, Any]:
    return {
        "result": {
            "orders": orders,
            "nextCursor": next_cursor,
            "hasNext": has_next,
        }
    }


def _install_http_mock(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[str, str, Optional[Dict[str, Any]], Optional[str]], httpx.Response],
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
            calls.append({"method": "POST", "url": url, "data": data})
            if url.endswith("/oauth2/token"):
                return httpx.Response(
                    200,
                    json={"access_token": "mock-token", "token_type": "Bearer", "expires_in": 3600},
                )
            return handler("POST", url, None, None)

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
            if url.endswith("/api/v1/accounts"):
                return httpx.Response(
                    200,
                    json={"result": [{"accountNo": "1", "accountSeq": 77, "accountType": "BROKERAGE"}]},
                )
            return handler(method, url, params, content)

    monkeypatch.setattr("app.brokers.toss.httpx.AsyncClient", FakeAsyncClient)
    return calls


def _new_live_broker(monkeypatch: pytest.MonkeyPatch) -> TossBroker:
    monkeypatch.setattr(settings, "ALLOW_LIVE_TRADING", True)
    broker = TossBroker()
    broker.api_key = "mock_key_123"
    broker.api_secret = "mock_secret_456"
    return broker


@pytest.mark.asyncio
async def test_partial_fills_at_different_prices_to_filled_and_idempotent_replay(monkeypatch, db_session):
    """서로 다른 가격의 부분 체결 2회 → 완전 체결 및 재조회/재시작 중복 반영 차단을 검증합니다."""
    stage = {"step": 1}

    def handler(method: str, url: str, params: Optional[Dict[str, Any]], content: Optional[str]) -> httpx.Response:
        if method == "POST" and url.endswith("/api/v1/orders"):
            return httpx.Response(200, json={"result": {"orderId": "ORD-PART-1"}})
        if method == "GET" and url.endswith("/api/v1/orders"):
            status_group = (params or {}).get("status")
            if stage["step"] == 1:
                if status_group == "OPEN":
                    return httpx.Response(
                        200,
                        json=_make_paginated_response(
                            [
                                _make_toss_order(
                                    "ORD-PART-1",
                                    status="PARTIAL_FILLED",
                                    quantity="5",
                                    price="11000",
                                    filled_quantity="2",
                                    average_filled_price="10000",
                                    filled_amount="20000",
                                    commission="30",
                                    tax="0",
                                )
                            ]
                        ),
                    )
                return httpx.Response(200, json=_make_paginated_response([]))
            # step >= 2: 나머지 3주가 11,000원에 체결 -> 총 5주, 총액 53,000, 평균 10,600, 총 수수료 80
            if status_group == "OPEN":
                return httpx.Response(200, json=_make_paginated_response([]))
            return httpx.Response(
                200,
                json=_make_paginated_response(
                    [
                        _make_toss_order(
                            "ORD-PART-1",
                            status="FILLED",
                            quantity="5",
                            price="11000",
                            filled_quantity="5",
                            average_filled_price="10600",
                            filled_amount="53000",
                            commission="80",
                            tax="0",
                        )
                    ]
                ),
            )
        return httpx.Response(404, json={})

    _install_http_mock(monkeypatch, handler)
    broker = _new_live_broker(monkeypatch)

    placed = await broker.place_order(
        db_session, "005930", "삼성전자", "BUY", 5, price=11000.0, idempotency_key="idem-part-1"
    )
    assert placed.order_id == "ORD-PART-1"
    assert placed.status == "PENDING"
    placed_row = (await db_session.execute(select(OrderJournal).where(OrderJournal.order_id == "ORD-PART-1"))).scalar_one()
    assert placed_row.client_order_id.startswith("toss-")

    # 1차 부분 체결: 2주 @ 10,000
    assert await broker.reconcile_live_orders(db_session) == 1
    pos = (await db_session.execute(select(Position).where(Position.mode == "live", Position.symbol == "005930"))).scalar_one()
    row = (await db_session.execute(select(OrderJournal).where(OrderJournal.order_id == "ORD-PART-1"))).scalar_one()
    assert pos.quantity == 2
    assert pos.avg_price == pytest.approx(10000.0)
    assert row.status == "PARTIAL_FILLED"
    assert row.filled_quantity == 2
    assert row.fee_krw == pytest.approx(30.0)

    # 동일 1차 응답 재조회 -> 변화 없음
    assert await broker.reconcile_live_orders(db_session) == 0
    await db_session.refresh(pos)
    await db_session.refresh(row)
    assert pos.quantity == 2
    assert row.fee_krw == pytest.approx(30.0)

    # 2차 부분 체결(완전 체결): 누적 5주 @ 10,600 (추가 3주 @ 11,000)
    stage["step"] = 2
    assert await broker.reconcile_live_orders(db_session) == 1
    await db_session.refresh(pos)
    await db_session.refresh(row)
    assert pos.quantity == 5
    assert pos.avg_price == pytest.approx(10600.0)
    assert row.status == "FILLED"
    assert row.filled_quantity == 5
    assert row.filled_price == pytest.approx(10600.0)
    assert row.fee_krw == pytest.approx(80.0)
    assert row.applied_to_ledger is True

    # 재시작 시뮬레이션(새 TossBroker 인스턴스) 후 재조회 -> 중복 반영 없음
    restarted_broker = _new_live_broker(monkeypatch)
    assert await restarted_broker.reconcile_live_orders(db_session) == 0
    await db_session.refresh(pos)
    await db_session.refresh(row)
    assert pos.quantity == 5
    assert pos.avg_price == pytest.approx(10600.0)
    assert row.fee_krw == pytest.approx(80.0)


@pytest.mark.asyncio
async def test_cancel_unfilled_and_cancel_after_partial_fill(monkeypatch, db_session):
    """전량 미체결 취소는 보유 수량 불변, 부분 체결 후 취소는 체결분만 반영합니다."""
    db_session.add_all(
        [
            OrderJournal(
                mode="live",
                order_id="ORD-CXL-ZERO",
                symbol="005930",
                name="삼성전자",
                side="BUY",
                order_type="LIMIT",
                quantity=5,
                price=70000.0,
                status="PENDING",
            ),
            OrderJournal(
                mode="live",
                order_id="ORD-CXL-PART",
                symbol="000660",
                name="SK하이닉스",
                side="BUY",
                order_type="LIMIT",
                quantity=5,
                price=200000.0,
                status="PENDING",
            ),
        ]
    )
    await db_session.commit()

    def handler(method: str, url: str, params: Optional[Dict[str, Any]], content: Optional[str]) -> httpx.Response:
        if method == "GET" and url.endswith("/api/v1/orders"):
            if (params or {}).get("status") == "OPEN":
                return httpx.Response(200, json=_make_paginated_response([]))
            return httpx.Response(
                200,
                json=_make_paginated_response(
                    [
                        _make_toss_order(
                            "ORD-CXL-ZERO",
                            symbol="005930",
                            status="CANCELED",
                            quantity="5",
                            price="70000",
                            filled_quantity="0",
                            average_filled_price=None,
                            filled_amount=None,
                            commission="0",
                            tax="0",
                        ),
                        _make_toss_order(
                            "ORD-CXL-PART",
                            symbol="000660",
                            status="CANCELED",
                            quantity="5",
                            price="200000",
                            filled_quantity="2",
                            average_filled_price="199500",
                            filled_amount="399000",
                            commission="60",
                            tax="0",
                        ),
                    ]
                ),
            )
        return httpx.Response(404, json={})

    _install_http_mock(monkeypatch, handler)
    broker = _new_live_broker(monkeypatch)
    assert await broker.reconcile_live_orders(db_session) == 2

    zero_row = (await db_session.execute(select(OrderJournal).where(OrderJournal.order_id == "ORD-CXL-ZERO"))).scalar_one()
    part_row = (await db_session.execute(select(OrderJournal).where(OrderJournal.order_id == "ORD-CXL-PART"))).scalar_one()
    assert zero_row.status == "CANCELED"
    assert zero_row.filled_quantity == 0
    assert zero_row.applied_to_ledger is False
    assert (await db_session.execute(select(Position).where(Position.mode == "live", Position.symbol == "005930"))).scalar_one_or_none() is None

    pos_hynix = (await db_session.execute(select(Position).where(Position.mode == "live", Position.symbol == "000660"))).scalar_one()
    assert part_row.status == "CANCELED"
    assert part_row.filled_quantity == 2
    assert part_row.applied_to_ledger is True
    assert pos_hynix.quantity == 2
    assert pos_hynix.avg_price == pytest.approx(199500.0)


@pytest.mark.asyncio
async def test_unknown_and_submitting_recovery_rules_no_heuristic_no_reorder(monkeypatch, db_session):
    """식별자 없는 UNKNOWN/SUBMITTING은 추정 매칭·재주문 없이 미해결 상태와 신규 매수 차단을 유지합니다."""
    db_session.add_all(
        [
            OrderJournal(
                mode="live",
                order_id="toss-no-cid-0001",
                idempotency_key="idem-no-cid",
                symbol="005930",
                name="삼성전자",
                side="BUY",
                order_type="LIMIT",
                quantity=3,
                price=70000.0,
                status="UNKNOWN",
            ),
            OrderJournal(
                mode="live",
                order_id="toss-submitting-1",
                idempotency_key="idem-submitting",
                symbol="005930",
                name="삼성전자",
                side="BUY",
                order_type="LIMIT",
                quantity=3,
                price=70000.0,
                status="SUBMITTING",
            ),
            OrderJournal(
                mode="live",
                order_id="toss-ambig-cid-1",
                idempotency_key="idem-ambig",
                symbol="035420",
                name="NAVER",
                side="BUY",
                order_type="LIMIT",
                quantity=1,
                price=200000.0,
                status="UNKNOWN",
            ),
        ]
    )
    await db_session.commit()

    def handler(method: str, url: str, params: Optional[Dict[str, Any]], content: Optional[str]) -> httpx.Response:
        if method == "GET" and url.endswith("/api/v1/orders"):
            if (params or {}).get("status") == "OPEN":
                return httpx.Response(200, json=_make_paginated_response([]))
            return httpx.Response(
                200,
                json=_make_paginated_response(
                    [
                        # 종목·수량·가격이 동일하지만 clientOrderId 없음 -> 추정 매칭 금지
                        _make_toss_order(
                            "ORD-REMOTE-SAME-SYM",
                            symbol="005930",
                            status="FILLED",
                            quantity="3",
                            price="70000",
                            filled_quantity="3",
                            average_filled_price="70000",
                            filled_amount="210000",
                        ),
                        # 동일 clientOrderId가 서로 다른 orderId 2건에 매칭 -> 모호함으로 연결 보류
                        _make_toss_order(
                            "ORD-AMBIG-A",
                            symbol="035420",
                            status="FILLED",
                            quantity="1",
                            price="200000",
                            filled_quantity="1",
                            average_filled_price="200000",
                            filled_amount="200000",
                            client_order_id="toss-ambig-cid-1",
                        ),
                        _make_toss_order(
                            "ORD-AMBIG-B",
                            symbol="035420",
                            status="FILLED",
                            quantity="1",
                            price="200000",
                            filled_quantity="1",
                            average_filled_price="200000",
                            filled_amount="200000",
                            client_order_id="toss-ambig-cid-1",
                        ),
                    ]
                ),
            )
        return httpx.Response(404, json={})

    calls = _install_http_mock(monkeypatch, handler)
    broker = _new_live_broker(monkeypatch)
    await broker.reconcile_live_orders(db_session)

    # POST /api/v1/orders 재주문 호출이 전혀 없어야 함
    assert not any(c["method"] == "POST" and "/api/v1/orders" in c["url"] for c in calls)

    rows = (await db_session.execute(select(OrderJournal).where(OrderJournal.mode == "live"))).scalars().all()
    assert {r.order_id: r.status for r in rows} == {
        "toss-no-cid-0001": "UNKNOWN",
        "toss-submitting-1": "SUBMITTING",
        "toss-ambig-cid-1": "UNKNOWN",
    }
    assert all("운영자 확인" in r.execution_assumption for r in rows)
    assert (await db_session.execute(select(func.count()).select_from(Position).where(Position.mode == "live"))).scalar_one() == 0

    safety = evaluate_safety_status(
        config={"new_buy_enabled": True, "risk": {"max_positions": 3, "daily_loss_limit_pct": -5.0}},
        balance={"total_equity_krw": 1_000_000, "daily_pnl_pct": 0.0, "circuit_breaker_triggered": False},
        open_positions_count=0,
        broker_connected=True,
        quote_stale=False,
        order_state_uncertain=len(rows) > 0,
        ignore_market_hours=True,
    )
    assert safety["new_buy_allowed"] is False


@pytest.mark.asyncio
async def test_post_order_409_distinguishes_in_progress_vs_rejected(monkeypatch, db_session):
    """HTTP 409 request-in-progress는 UNKNOWN으로, 확정 거절은 REJECTED로 구분합니다."""
    mode = {"code": "request-in-progress"}

    def handler(method: str, url: str, params: Optional[Dict[str, Any]], content: Optional[str]) -> httpx.Response:
        if method == "POST" and url.endswith("/api/v1/orders"):
            return httpx.Response(
                409,
                json={"error": {"requestId": "req-1", "code": mode["code"], "message": "conflict"}},
            )
        return httpx.Response(404, json={})

    _install_http_mock(monkeypatch, handler)
    broker = _new_live_broker(monkeypatch)

    res_in_prog = await broker.place_order(
        db_session, "005930", "삼성전자", "BUY", 1, price=70000.0, idempotency_key="idem-409-prog"
    )
    assert res_in_prog.status == "UNKNOWN"

    mode["code"] = "opposite-pending-order-exists"
    res_opp = await broker.place_order(
        db_session, "005930", "삼성전자", "BUY", 1, price=70000.0, idempotency_key="idem-409-opp"
    )
    assert res_opp.status == "REJECTED"


@pytest.mark.asyncio
async def test_pagination_transient_error_missing_execution_and_stale_replay(monkeypatch, db_session):
    """페이지네이션 다음 페이지 조회, 일시적 오류, 체결 필드 누락, 과거 응답 역행 방지를 검증합니다."""
    db_session.add_all(
        [
            OrderJournal(
                mode="live",
                order_id="ORD-PAGE-2",
                symbol="005930",
                name="삼성전자",
                side="BUY",
                order_type="LIMIT",
                quantity=2,
                price=70000.0,
                status="PENDING",
            ),
            OrderJournal(
                mode="live",
                order_id="ORD-BAD-EXEC",
                symbol="000660",
                name="SK하이닉스",
                side="BUY",
                order_type="LIMIT",
                quantity=2,
                price=200000.0,
                status="PENDING",
            ),
            OrderJournal(
                mode="live",
                order_id="ORD-REGRESS",
                symbol="035420",
                name="NAVER",
                side="BUY",
                order_type="LIMIT",
                quantity=5,
                price=200000.0,
                filled_quantity=3,
                filled_price=199000.0,
                status="PARTIAL_FILLED",
                applied_to_ledger=True,
            ),
        ]
    )
    db_session.add(
        Position(
            mode="live",
            market="KR",
            currency="KRW",
            symbol="035420",
            name="NAVER",
            quantity=3,
            avg_price=199000.0,
            current_price=199000.0,
            peak_price=199000.0,
        )
    )
    await db_session.commit()

    phase = {"transient_fail": True}

    def handler(method: str, url: str, params: Optional[Dict[str, Any]], content: Optional[str]) -> httpx.Response:
        if method == "GET" and url.endswith("/api/v1/orders"):
            if phase["transient_fail"]:
                return httpx.Response(500, json={"error": {"code": "internal-error", "message": "temporary"}})
            status_group = (params or {}).get("status")
            cursor = (params or {}).get("cursor")
            if status_group == "OPEN":
                return httpx.Response(200, json=_make_paginated_response([]))
            if status_group == "CLOSED" and not cursor:
                return httpx.Response(
                    200,
                    json=_make_paginated_response(
                        [
                            # 체결가 누락 -> 주문가로 대체하거나 FILLED 확정 금지
                            _make_toss_order(
                                "ORD-BAD-EXEC",
                                symbol="000660",
                                status="FILLED",
                                quantity="2",
                                price="200000",
                                filled_quantity="2",
                                average_filled_price=None,
                                filled_amount=None,
                            ),
                            # 과거 응답 역행 (3주 반영됨 -> 1주 수신) -> 장부 훼손 금지
                            _make_toss_order(
                                "ORD-REGRESS",
                                symbol="035420",
                                status="PARTIAL_FILLED",
                                quantity="5",
                                price="200000",
                                filled_quantity="1",
                                average_filled_price="199000",
                                filled_amount="199000",
                            ),
                        ],
                        next_cursor="CURSOR-2",
                        has_next=True,
                    ),
                )
            if status_group == "CLOSED" and cursor == "CURSOR-2":
                return httpx.Response(
                    200,
                    json=_make_paginated_response(
                        [
                            _make_toss_order(
                                "ORD-PAGE-2",
                                symbol="005930",
                                status="FILLED",
                                quantity="2",
                                price="70000",
                                filled_quantity="2",
                                average_filled_price="69500",
                                filled_amount="139000",
                                commission="20",
                            )
                        ],
                        next_cursor=None,
                        has_next=False,
                    ),
                )
        return httpx.Response(404, json={})

    _install_http_mock(monkeypatch, handler)
    broker = _new_live_broker(monkeypatch)

    # 1) 일시적 500 오류 -> 아무 주문도 잘못 종료되지 않음
    await broker.reconcile_live_orders(db_session)
    page2 = (await db_session.execute(select(OrderJournal).where(OrderJournal.order_id == "ORD-PAGE-2"))).scalar_one()
    bad_exec = (await db_session.execute(select(OrderJournal).where(OrderJournal.order_id == "ORD-BAD-EXEC"))).scalar_one()
    regress = (await db_session.execute(select(OrderJournal).where(OrderJournal.order_id == "ORD-REGRESS"))).scalar_one()
    assert page2.status == "PENDING"
    assert bad_exec.status == "PENDING"
    assert regress.filled_quantity == 3

    # 2) 복구 후 2페이지 종료 주문만 정확히 반영, 비정상/역행 주문은 보호
    phase["transient_fail"] = False
    await broker.reconcile_live_orders(db_session)
    await db_session.refresh(page2)
    await db_session.refresh(bad_exec)
    await db_session.refresh(regress)
    assert page2.status == "FILLED"
    assert page2.filled_quantity == 2
    assert page2.filled_price == pytest.approx(69500.0)
    assert bad_exec.status == "PENDING"
    assert bad_exec.filled_quantity == 0
    assert bad_exec.filled_price == 0.0
    assert regress.filled_quantity == 3
    pos_naver = (await db_session.execute(select(Position).where(Position.mode == "live", Position.symbol == "035420"))).scalar_one()
    assert pos_naver.quantity == 3


@pytest.mark.asyncio
async def test_allow_live_false_blocks_all_external_calls_and_paper_works(monkeypatch, db_session):
    """ALLOW_LIVE_TRADING=False 시 외부 호출 0회, PaperBroker 정상 동작을 확인합니다."""
    assert settings.ALLOW_LIVE_TRADING is False

    def fail_if_called(method: str, url: str, params: Optional[Dict[str, Any]], content: Optional[str]) -> httpx.Response:
        raise AssertionError(f"Unexpected external call: {method} {url}")

    calls = _install_http_mock(monkeypatch, fail_if_called)
    broker = TossBroker()
    broker.api_key = "mock_key_123"
    broker.api_secret = "mock_secret_456"

    blocked = await broker.place_order(db_session, "005930", "삼성전자", "BUY", 1, price=70000.0)
    assert blocked.status == "BLOCKED"
    assert await broker.reconcile_live_orders(db_session) == 0
    assert calls == []

    paper = PaperBroker(broker)
    p_res = await paper.place_order(
        db_session,
        symbol="005930",
        name="삼성전자",
        side="BUY",
        quantity=1,
        price=70000.0,
        reason="모의 회귀 테스트",
        market="KR",
        idempotency_key="paper-regression-check-1",
    )
    assert p_res.status in ("FILLED", "PENDING", "PARTIAL")
    assert json.loads(json.dumps({"ok": True}))["ok"] is True
