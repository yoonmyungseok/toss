from __future__ import annotations

import json
from typing import AsyncGenerator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.websockets import WebSocketDisconnect

from app.config import Settings, settings
from app.database import get_db
from app.main import app
from app.models.trading import SettingPreset
from app.services.runtime_config import ensure_defaults


@pytest.fixture
def api_client(
    async_engine,
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> TestClient:
    """테스트용 임시 SQLite DB에 바인딩된 TestClient를 제공합니다."""

    async def _override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with async_session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    monkeypatch.setattr("app.database.engine", async_engine)
    monkeypatch.setattr("app.database.AsyncSessionLocal", async_session_factory)
    monkeypatch.setattr("app.main.AsyncSessionLocal", async_session_factory)
    monkeypatch.setattr(settings, "HOST", "127.0.0.1")
    monkeypatch.setattr(settings, "DASHBOARD_AUTH_TOKEN", "")
    monkeypatch.setattr(settings, "ALLOW_LIVE_TRADING", False)

    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


def test_config_defaults_and_fail_closed_guard() -> None:
    local_cfg = Settings(_env_file=None)
    assert local_cfg.HOST == "127.0.0.1"
    assert local_cfg.DASHBOARD_AUTH_TOKEN == ""

    for loopback_host in ("127.0.0.1", "127.0.1.1", "::1", "[::1]", "localhost", "LOCALHOST"):
        cfg = Settings(_env_file=None, HOST=loopback_host, DASHBOARD_AUTH_TOKEN="")
        assert cfg.HOST == loopback_host

    for non_loopback_host in ("0.0.0.0", "::", "192.168.0.10", "10.0.0.5", "2001:db8::1", "my-mac.local", ""):
        with pytest.raises(ValueError, match="DASHBOARD_AUTH_TOKEN"):
            Settings(_env_file=None, HOST=non_loopback_host, DASHBOARD_AUTH_TOKEN="")

        remote_cfg = Settings(_env_file=None, HOST=non_loopback_host, DASHBOARD_AUTH_TOKEN="strong-token")
        assert remote_cfg.HOST == non_loopback_host
        assert remote_cfg.DASHBOARD_AUTH_TOKEN == "strong-token"

    # HOST=127.0.0.1이어도 실행 인자(--host)가 비루프백이고 토큰이 없으면 차단
    local_cfg.validate_runtime_bind_security(["--host", "127.0.0.1"])
    local_cfg.validate_runtime_bind_security(["--host=::1"])
    with pytest.raises(ValueError, match="DASHBOARD_AUTH_TOKEN"):
        local_cfg.validate_runtime_bind_security(["--host", "192.168.0.10", "--port", "8000"])
    with pytest.raises(ValueError, match="DASHBOARD_AUTH_TOKEN"):
        local_cfg.validate_runtime_bind_security(["--host=0.0.0.0"])

    # 토큰이 있으면 실행 인자 비루프백 바인딩 허용
    remote_with_token = Settings(_env_file=None, HOST="127.0.0.1", DASHBOARD_AUTH_TOKEN="strong-token")
    remote_with_token.validate_runtime_bind_security(["--host", "192.168.0.10"])


def test_rest_api_requires_bearer_token_when_configured(
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "DASHBOARD_AUTH_TOKEN", "test-secret-token")

    # /health는 인증 없이 접근 가능
    assert api_client.get("/health").status_code == 200

    # 무토큰 및 오토큰 요청은 401 차단
    assert api_client.get("/api/settings").status_code == 401
    assert api_client.post("/api/control/pause", json={"reason": "test"}).status_code == 401
    assert api_client.put("/api/settings", json={"new_buy_enabled": False}).status_code == 401
    assert (
        api_client.get(
            "/api/settings",
            headers={"Authorization": "Bearer wrong-token"},
        ).status_code
        == 401
    )

    # 유효한 Bearer 토큰 요청은 통과
    resp = api_client.get(
        "/api/settings",
        headers={"Authorization": "Bearer test-secret-token"},
    )
    assert resp.status_code == 200
    assert resp.json()["trading_mode"] == "paper"


def test_websocket_live_auth_rejects_4401_and_accepts_valid_token(
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "DASHBOARD_AUTH_TOKEN", "ws-secret-token")

    # 무토큰 WS 차단 (4401)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with api_client.websocket_connect("/ws/live"):
            pass
    assert exc_info.value.code == 4401

    # 오토큰 WS 차단 (4401)
    with pytest.raises(WebSocketDisconnect) as exc_info_bad:
        with api_client.websocket_connect("/ws/live?token=invalid"):
            pass
    assert exc_info_bad.value.code == 4401

    # 쿼리 토큰으로 정상 연결 및 하트비트 수신
    with api_client.websocket_connect("/ws/live?token=ws-secret-token") as ws:
        msg = ws.receive_json()
        assert msg["type"] == "heartbeat"
        assert msg["mode"] == "paper"

    # Sec-WebSocket-Protocol 헤더로 정상 연결
    with api_client.websocket_connect(
        "/ws/live",
        subprotocols=["ws-secret-token"],
    ) as ws:
        msg = ws.receive_json()
        assert msg["type"] == "heartbeat"


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"risk": {"daily_loss_limit_pct": -999}},
        {"risk": {"stop_loss_pct": 10}},
        {"risk": {"breakeven_trigger_pct": -1.0}},
        {"risk": {"breakeven_floor_pct": -0.5}},
        {"risk": {"breakeven_trigger_pct": 3.0, "breakeven_floor_pct": 3.0}},
        {"risk": {"trailing_trigger_pct": 0.2}},
        {"risk": {"trailing_drop_pct": 25.0}},
        {"risk": {"max_positions": 0}},
        {"risk": {"max_positions": 21}},
        {"risk": {"min_cash_reserve_pct": -5.0}},
        {"risk": {"min_cash_reserve_pct": 95.0}},
        {"costs": {"kr_fee_rate": -0.0001}},
        {"costs": {"kr_sell_tax_rate": -0.001}},
        {"costs": {"kr_slippage_bps": -1.0}},
    ],
)
def test_put_settings_rejects_out_of_range_values_with_422(
    api_client: TestClient,
    bad_payload: dict,
) -> None:
    resp = api_client.put("/api/settings", json=bad_payload)
    assert resp.status_code == 422


def test_save_preset_rejects_invalid_config_with_422(api_client: TestClient) -> None:
    resp = api_client.post(
        "/api/settings/presets",
        json={
            "name": "잘못된 프리셋",
            "description": "범위 초과 테스트",
            "config": {"risk": {"stop_loss_pct": 10}},
        },
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_settings_and_preset_force_paper_mode_when_live_blocked(
    api_client: TestClient,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with async_session_factory() as session:
        await ensure_defaults(session)

    put_resp = api_client.put(
        "/api/settings",
        json={
            "trading_mode": "live",
            "risk": {"daily_loss_limit_pct": -6.0, "stop_loss_pct": -4.0},
        },
    )
    assert put_resp.status_code == 200
    assert put_resp.json()["trading_mode"] == "paper"
    assert put_resp.json()["risk"]["daily_loss_limit_pct"] == -6.0

    preset_resp = api_client.post(
        "/api/settings/presets",
        json={
            "name": "실전시도프리셋",
            "description": "ALLOW_LIVE_TRADING=False 시 paper 강제 확인",
            "config": {"trading_mode": "live", "risk": {"max_positions": 2}},
        },
    )
    assert preset_resp.status_code == 200

    async with async_session_factory() as session:
        row = (
            await session.execute(
                select(SettingPreset).where(SettingPreset.name == "실전시도프리셋")
            )
        ).scalar_one()
        saved_cfg = json.loads(row.config_json)
        assert saved_cfg["trading_mode"] == "paper"


@pytest.mark.asyncio
async def test_funnel_no_double_fee_deduction_and_overview_mode_clamped(async_session_factory, monkeypatch):
    """전략 퍼널 순손익이 수수료/세금을 이중 차감하지 않고, ALLOW_LIVE_TRADING=False 시 ?mode=live와 프리셋이 paper로 고정된다."""
    import json
    from app.api.routes import apply_preset, get_dashboard_overview, get_strategy_funnel
    from app.config import settings
    from app.models.trading import OrderJournal, SettingPreset

    monkeypatch.setattr(settings, "ALLOW_LIVE_TRADING", False)
    async with async_session_factory() as db:
        db.add(
            OrderJournal(
                mode="paper",
                market="KR",
                currency="KRW",
                order_id="PAPER-FUNNEL-1",
                symbol="005930",
                name="삼성전자",
                side="SELL",
                quantity=1,
                price=60_000.0,
                filled_quantity=1,
                filled_price=60_000.0,
                fee_krw=9.0,
                tax_krw=108.0,
                realized_pnl_krw=9_883.0,
                status="FILLED",
                applied_to_ledger=True,
            )
        )
        db.add(
            SettingPreset(
                name="test-live-preset",
                description="test",
                config_json=json.dumps({"trading_mode": "live"}),
            )
        )
        await db.commit()

        funnel = await get_strategy_funnel(mode="paper", days=14, db=db)
        assert funnel["kpi"]["total_realized_pnl_krw"] == 9_883.0
        assert funnel["kpi"]["net_pnl_krw"] == 9_883.0

        applied = await apply_preset("test-live-preset", db=db)
        assert applied["trading_mode"] == "paper"

        overview = await get_dashboard_overview(mode="live", db=db)
        assert overview["active_mode"] == "paper"
