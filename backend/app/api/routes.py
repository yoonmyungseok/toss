from __future__ import annotations

import hmac
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.gemini_telemetry import BUCKET_DAILY_LIMITS, model_bucket
from app.brokers.paper import PENDING_ORDER_POLICY
from app.collectors.opendart import get_opendart_health
from app.config import settings
from app.database import get_db
from app.notifications.telegram import get_telegram_health
from app.models.trading import (
    AccountSnapshot,
    AITelemetry,
    CandidateDecision,
    OrderJournal,
    Position,
    Report,
    SettingHistory,
    SettingPreset,
    SystemLog,
)
from app.services.runtime_config import get_runtime_config, log_system, update_runtime_config
from app.services.security import mask_identifier, sanitize_text_for_logs
from app.strategy.coordinator import execution_coordinator
from app.strategy.engine import trading_engine
from app.strategy.market_hours import KST, get_cached_market_calendar, get_market_session_status
from app.strategy.risk import evaluate_safety_status

def is_valid_dashboard_token(token: Optional[str]) -> bool:
    """대시보드 인증 토큰이 설정된 경우 상수 시간 비교로 검증합니다."""
    expected = (settings.DASHBOARD_AUTH_TOKEN or "").strip()
    if not expected:
        return True
    if not token:
        return False
    return hmac.compare_digest(token.strip(), expected)


async def verify_api_auth(authorization: Optional[str] = Header(default=None)) -> None:
    """DASHBOARD_AUTH_TOKEN 설정 시 모든 /api/* 요청의 Bearer 토큰을 검증합니다."""
    expected = (settings.DASHBOARD_AUTH_TOKEN or "").strip()
    if not expected:
        return
    if not authorization:
        raise HTTPException(
            status_code=401,
            detail="인증 토큰이 필요합니다.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not is_valid_dashboard_token(token):
        raise HTTPException(
            status_code=401,
            detail="유효하지 않은 인증 토큰입니다.",
            headers={"WWW-Authenticate": "Bearer"},
        )


router = APIRouter(prefix="/api", dependencies=[Depends(verify_api_auth)])

_KST_TZ = timezone(timedelta(hours=9))


def _calc_quota_reset(tz_name: str, tz_label: str, now_utc: datetime) -> Dict[str, str]:
    """Calculate next midnight reset time in the given timezone and format in KST."""
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc
    local_now = now_utc.astimezone(tz)
    next_midnight = (local_now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    reset_kst = next_midnight.astimezone(_KST_TZ)
    diff_sec = max(0, int((next_midnight.astimezone(timezone.utc) - now_utc).total_seconds()))
    hours, rem = divmod(diff_sec, 3600)
    minutes = rem // 60
    return {
        "tz_label": tz_label,
        "label": f"{reset_kst.strftime('%H:%M')} KST",
        "remaining_text": f"{hours}시간 {minutes}분 후 리셋",
    }


def _is_key_configured(value: str) -> bool:
    return bool(value and not value.startswith("your_"))


async def _build_telemetry_summary(db: AsyncSession) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """Aggregate detailed per-provider, per-model, and per-operation telemetry."""
    now_utc = datetime.now(timezone.utc)
    now_kst = now_utc.astimezone(_KST_TZ)
    today_kst_start = now_kst.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    one_min_ago = now_utc - timedelta(minutes=1)
    one_sec_ago = now_utc - timedelta(seconds=1)

    # All-time aggregates
    all_rows = (
        await db.execute(
            select(
                AITelemetry.provider,
                func.count(AITelemetry.id).label("calls"),
                func.avg(AITelemetry.latency_ms).label("avg_latency"),
                func.sum(AITelemetry.prompt_tokens + AITelemetry.completion_tokens).label("tokens"),
                func.sum(case((AITelemetry.success == False, 1), else_=0)).label("errors"),  # noqa: E712
                func.sum(case((AITelemetry.fallback_used == True, 1), else_=0)).label("fallbacks"),  # noqa: E712
            ).group_by(AITelemetry.provider)
        )
    ).all()
    all_map = {r.provider: r for r in all_rows}

    # Today (KST) aggregates
    today_rows = (
        await db.execute(
            select(
                AITelemetry.provider,
                func.count(AITelemetry.id).label("calls"),
                func.sum(case((AITelemetry.success == True, 1), else_=0)).label("success_cnt"),  # noqa: E712
                func.sum(case((AITelemetry.success == False, 1), else_=0)).label("error_cnt"),  # noqa: E712
                func.sum(case((AITelemetry.fallback_used == True, 1), else_=0)).label("fallback_cnt"),  # noqa: E712
                func.sum(case((AITelemetry.error_message.contains("429"), 1), else_=0)).label("rate_429"),
                func.sum(AITelemetry.prompt_tokens).label("prompt_tokens"),
                func.sum(AITelemetry.completion_tokens).label("completion_tokens"),
                func.avg(AITelemetry.latency_ms).label("avg_latency"),
                func.max(AITelemetry.latency_ms).label("max_latency"),
            )
            .where(AITelemetry.created_at >= today_kst_start)
            .group_by(AITelemetry.provider)
        )
    ).all()
    today_map = {r.provider: r for r in today_rows}

    # Recent 1m / 1s call counts
    min_rows = (
        await db.execute(
            select(AITelemetry.provider, func.count(AITelemetry.id))
            .where(AITelemetry.created_at >= one_min_ago)
            .group_by(AITelemetry.provider)
        )
    ).all()
    min_map = {r[0]: int(r[1]) for r in min_rows}

    sec_rows = (
        await db.execute(
            select(AITelemetry.provider, func.count(AITelemetry.id))
            .where(AITelemetry.created_at >= one_sec_ago)
            .group_by(AITelemetry.provider)
        )
    ).all()
    sec_map = {r[0]: int(r[1]) for r in sec_rows}

    # Today per-model breakdown
    model_rows = (
        await db.execute(
            select(
                AITelemetry.provider,
                AITelemetry.model,
                func.count(AITelemetry.id).label("calls"),
                func.sum(case((AITelemetry.success == True, 1), else_=0)).label("success_cnt"),  # noqa: E712
                func.sum(case((AITelemetry.success == False, 1), else_=0)).label("error_cnt"),  # noqa: E712
                func.sum(AITelemetry.prompt_tokens + AITelemetry.completion_tokens).label("tokens"),
                func.avg(AITelemetry.latency_ms).label("avg_latency"),
            )
            .where(AITelemetry.created_at >= today_kst_start)
            .group_by(AITelemetry.provider, AITelemetry.model)
            .order_by(func.count(AITelemetry.id).desc())
        )
    ).all()
    models_by_provider: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in model_rows:
        model_name = r.model or "default"
        calls_cnt = int(r.calls or 0)
        models_by_provider[r.provider].append(
            {
                "model": model_name,
                "calls": calls_cnt,
                "success": int(r.success_cnt or 0),
                "errors": int(r.error_cnt or 0),
                "tokens": int(r.tokens or 0),
                "avg_latency_ms": round(float(r.avg_latency or 0.0), 1),
            }
        )

    # Today per-operation breakdown
    op_rows = (
        await db.execute(
            select(
                AITelemetry.provider,
                AITelemetry.operation,
                func.count(AITelemetry.id).label("calls"),
                func.sum(case((AITelemetry.success == False, 1), else_=0)).label("error_cnt"),  # noqa: E712
                func.avg(AITelemetry.latency_ms).label("avg_latency"),
            )
            .where(AITelemetry.created_at >= today_kst_start)
            .group_by(AITelemetry.provider, AITelemetry.operation)
            .order_by(func.count(AITelemetry.id).desc())
        )
    ).all()
    ops_by_provider: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in op_rows:
        ops_by_provider[r.provider].append(
            {
                "operation": r.operation,
                "calls": int(r.calls or 0),
                "errors": int(r.error_cnt or 0),
                "avg_latency_ms": round(float(r.avg_latency or 0.0), 1),
            }
        )

    toss_configured = _is_key_configured(settings.TOSS_API_KEY) and _is_key_configured(settings.TOSS_API_SECRET)
    provider_specs: Dict[str, Dict[str, Any]] = {
        "gemini": {
            "daily_limit": 0,
            "daily_token_limit": 0,
            "primary_model": settings.GEMINI_MODEL,
            "configured": _is_key_configured(settings.GEMINI_API_KEY),
            "online": _is_key_configured(settings.GEMINI_API_KEY),
            "endpoint": "generativelanguage.googleapis.com",
            "timeout_s": 25,
            "quota_reset": _calc_quota_reset("America/Los_Angeles", "PT", now_utc),
        },
        "toss": {
            "daily_limit": 0,
            "daily_token_limit": 0,
            "primary_model": "open-api",
            "configured": toss_configured,
            "online": toss_configured,
            "endpoint": settings.TOSS_API_BASE_URL.replace("https://", "").replace("http://", ""),
            "timeout_s": 10,
            "quota_reset": _calc_quota_reset("Asia/Seoul", "KST", now_utc),
        },
    }

    telemetry: Dict[str, Any] = {}
    for p, spec in provider_specs.items():
        all_r = all_map.get(p)
        today_r = today_map.get(p)

        all_calls = int(all_r.calls) if all_r else 0
        all_errors = int(all_r.errors or 0) if all_r else 0
        all_fallbacks = int(all_r.fallbacks or 0) if all_r else 0
        all_tokens = int(all_r.tokens or 0) if all_r else 0
        all_avg_lat = round(float(all_r.avg_latency or 0.0), 1) if all_r else 0.0

        t_calls = int(today_r.calls) if today_r else 0
        t_success = int(today_r.success_cnt or 0) if today_r else 0
        t_errors = int(today_r.error_cnt or 0) if today_r else 0
        t_fallbacks = int(today_r.fallback_cnt or 0) if today_r else 0
        t_429 = int(today_r.rate_429 or 0) if today_r else 0
        t_prompt_tok = int(today_r.prompt_tokens or 0) if today_r else 0
        t_comp_tok = int(today_r.completion_tokens or 0) if today_r else 0
        t_tokens = t_prompt_tok + t_comp_tok
        t_avg_lat = round(float(today_r.avg_latency or 0.0), 1) if today_r else 0.0
        t_max_lat = round(float(today_r.max_latency or 0.0), 1) if today_r else 0.0

        # Latest event & latest today error
        latest_row = (
            await db.execute(
                select(AITelemetry)
                .where(AITelemetry.provider == p)
                .order_by(AITelemetry.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        recent_event = None
        recent_latency_ms = 0.0
        if latest_row:
            recent_latency_ms = round(float(latest_row.latency_ms or 0.0), 1)
            created_utc = latest_row.created_at
            if created_utc.tzinfo is None:
                created_utc = created_utc.replace(tzinfo=timezone.utc)
            recent_event = {
                "operation": latest_row.operation,
                "model": latest_row.model,
                "success": bool(latest_row.success),
                "latency_ms": recent_latency_ms,
                "error_message": latest_row.error_message,
                "time_kst": created_utc.astimezone(_KST_TZ).strftime("%H:%M:%S"),
            }

        latest_err_row = (
            await db.execute(
                select(AITelemetry.error_message)
                .where(
                    AITelemetry.provider == p,
                    AITelemetry.created_at >= today_kst_start,
                    AITelemetry.success == False,  # noqa: E712
                )
                .order_by(AITelemetry.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

        daily_limit = spec["daily_limit"]
        token_limit = spec["daily_token_limit"]
        usage_pct = round((t_calls / daily_limit * 100.0), 1) if daily_limit > 0 else 0.0
        token_usage_pct = round((t_tokens / token_limit * 100.0), 1) if token_limit > 0 else 0.0
        success_rate_pct = round((t_success / t_calls * 100.0), 1) if t_calls > 0 else 100.0

        # Ensure primary model is visible even if 0 calls today
        p_models = list(models_by_provider.get(p, []))
        if not any(m["model"] == spec["primary_model"] for m in p_models):
            p_models.append(
                {
                    "model": spec["primary_model"],
                    "calls": 0,
                    "success": 0,
                    "errors": 0,
                    "tokens": 0,
                    "avg_latency_ms": 0.0,
                }
            )
        for m in p_models:
            # 모델별 한도는 호출 안전장치와 같은 기준을 사용합니다.
            model_limit = BUCKET_DAILY_LIMITS[model_bucket(m["model"])] if p == "gemini" else daily_limit
            m["daily_limit"] = model_limit
            m["usage_pct"] = round((m["calls"] / model_limit * 100.0), 1) if model_limit > 0 else 0.0

        telemetry[p] = {
            "calls": all_calls,
            "today_calls": t_calls,
            "today_success": t_success,
            "today_errors": t_errors,
            "today_fallbacks": t_fallbacks,
            "today_prompt_tokens": t_prompt_tok,
            "today_completion_tokens": t_comp_tok,
            "today_tokens": t_tokens,
            "daily_limit": daily_limit,
            "daily_token_limit": token_limit,
            "usage_pct": min(100.0, usage_pct),
            "token_usage_pct": min(100.0, token_usage_pct),
            "success_rate_pct": success_rate_pct,
            "rate_limit_429": t_429,
            "errors": all_errors,
            "fallbacks": all_fallbacks,
            "avg_latency_ms": all_avg_lat,
            "today_avg_latency_ms": t_avg_lat,
            "recent_latency_ms": recent_latency_ms,
            "max_latency_ms": t_max_lat,
            "total_tokens": all_tokens,
            "calls_last_1m": min_map.get(p, 0),
            "calls_last_1s": sec_map.get(p, 0),
            "configured": spec["configured"],
            "online": spec["online"],
            "primary_model": spec["primary_model"],
            "endpoint": spec["endpoint"],
            "timeout_s": spec["timeout_s"],
            "quota_reset": spec["quota_reset"],
            "top_error": (latest_err_row or "")[:120],
            "recent_event": recent_event,
            "models": p_models,
            "operations": ops_by_provider.get(p, []),
        }

    meta = {"reference_date": now_kst.strftime("%Y-%m-%d")}
    return telemetry, meta


class ModeSwitchReq(BaseModel):
    mode: str  # paper | live


class PauseReq(BaseModel):
    reason: str = "사용자 수동 일시정지"


class EmergencySellReq(BaseModel):
    mode: str
    confirm_text: str


class PaperCapitalSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    initial_capital_krw: Optional[float] = Field(default=None, ge=0.0)


class RiskConfigSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    daily_loss_limit_pct: Optional[float] = Field(default=None, ge=-20.0, le=-0.5)
    stop_loss_pct: Optional[float] = Field(default=None, ge=-20.0, le=-0.5)
    breakeven_trigger_pct: Optional[float] = Field(default=None, ge=0.0, le=30.0)
    breakeven_floor_pct: Optional[float] = Field(default=None, ge=0.0, le=15.0)
    trailing_trigger_pct: Optional[float] = Field(default=None, ge=1.0, le=50.0)
    trailing_drop_pct: Optional[float] = Field(default=None, ge=0.5, le=20.0)
    max_positions: Optional[int] = Field(default=None, ge=1, le=20)
    max_position_pct: Optional[float] = Field(default=None, ge=1.0, le=100.0)
    max_holding_days: Optional[int] = Field(default=None, ge=1, le=365)
    exit_on_below_ma20: Optional[bool] = None
    min_cash_reserve_pct: Optional[float] = Field(default=None, ge=0.0, le=90.0)
    stale_quote_seconds: Optional[int] = Field(default=None, ge=30, le=86400)

    @model_validator(mode="after")
    def validate_breakeven_bounds(self) -> "RiskConfigSchema":
        if (
            self.breakeven_trigger_pct is not None
            and self.breakeven_floor_pct is not None
            and self.breakeven_trigger_pct > 0
            and self.breakeven_floor_pct >= self.breakeven_trigger_pct
        ):
            raise ValueError("본절 보호 하단 수익률(breakeven_floor_pct)은 발동 기준(breakeven_trigger_pct)보다 작아야 합니다.")
        return self


class CostsConfigSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assumption_note: Optional[str] = None
    kr_fee_rate: Optional[float] = Field(default=None, ge=0.0, le=0.1)
    kr_sell_tax_rate: Optional[float] = Field(default=None, ge=0.0, le=0.1)
    kr_slippage_bps: Optional[float] = Field(default=None, ge=0.0, le=1000.0)


class UniverseConfigSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    markets: Optional[List[str]] = None
    scan_top_volume_count: Optional[int] = Field(default=None, ge=1, le=100)
    scan_top_surge_count: Optional[int] = Field(default=None, ge=1, le=100)
    include_etf: Optional[bool] = None
    exclude_managed: Optional[bool] = None
    min_history_days: Optional[int] = Field(default=None, ge=1, le=500)
    min_trading_value_krw: Optional[float] = Field(default=None, ge=0.0)
    max_atr_pct: Optional[float] = Field(default=None, ge=0.1, le=50.0)
    overheat_rsi: Optional[float] = Field(default=None, ge=50.0, le=100.0)
    overheat_disparity_pct: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    min_alpha_score: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    block_overheated: Optional[bool] = None
    max_intraday_gap_pct: Optional[float] = Field(default=None, ge=0.0, le=50.0)
    excluded_symbols: Optional[List[str]] = None


class AIConfigSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    explanation_only: Optional[bool] = None
    primary_screener: Optional[str] = None
    primary_decision: Optional[str] = None
    enable_fallback: Optional[bool] = None
    min_buy_confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    min_call_interval_sec: Optional[float] = Field(default=None, ge=0.0, le=300.0)
    max_calls_per_cycle: Optional[int] = Field(default=None, ge=1, le=50)


class RuntimeConfigUpdateSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trading_mode: Optional[Literal["paper", "live"]] = None
    new_buy_enabled: Optional[bool] = None
    pause_reason: Optional[str] = None
    paper_capital: Optional[PaperCapitalSchema] = None
    risk: Optional[RiskConfigSchema] = None
    costs: Optional[CostsConfigSchema] = None
    universe: Optional[UniverseConfigSchema] = None
    ai: Optional[AIConfigSchema] = None

    @model_validator(mode="after")
    def enforce_paper_mode_when_live_blocked(self) -> "RuntimeConfigUpdateSchema":
        if not settings.ALLOW_LIVE_TRADING and self.trading_mode is not None:
            self.trading_mode = "paper"
        return self

    def to_config_dict(self) -> Dict[str, Any]:
        data = self.model_dump(exclude_none=True)
        if not settings.ALLOW_LIVE_TRADING:
            data["trading_mode"] = "paper"
        return data


class PresetCreateReq(BaseModel):
    name: str
    description: str = ""
    config: RuntimeConfigUpdateSchema


class BacktestReq(BaseModel):
    symbol: str = "005930"
    days: int = 14
    candidate_risk: Dict[str, Any]


class ReportGenReq(BaseModel):
    symbol: Optional[str] = None


def _iso_utc(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


@router.get("/dashboard/overview")
async def get_dashboard_overview(
    mode: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    cfg = await get_runtime_config(db)
    requested_mode = mode or cfg.get("trading_mode", "paper")
    active_mode = "paper" if not settings.ALLOW_LIVE_TRADING else requested_mode
    broker = trading_engine.get_broker(active_mode)

    if trading_engine.cached_regime is None or trading_engine.cached_macro is None:
        await trading_engine.refresh_market_context()

    balance = await broker.get_balance(db)
    health = await broker.get_health()

    positions = (
        await db.execute(
            select(Position).where(Position.mode == active_mode, Position.quantity > 0).order_by(Position.id.desc())
        )
    ).scalars().all()

    safety = evaluate_safety_status(
        config=cfg,
        balance=balance,
        open_positions_count=len(positions),
        broker_connected=health.get("connected", False),
    )

    candidates = (
        await db.execute(
            select(CandidateDecision)
            .where(CandidateDecision.mode == active_mode)
            .order_by(CandidateDecision.id.desc())
            .limit(20)
        )
    ).scalars().all()

    orders = (
        await db.execute(
            select(OrderJournal)
            .where(OrderJournal.mode == active_mode)
            .order_by(OrderJournal.id.desc())
            .limit(25)
        )
    ).scalars().all()

    # AI & Toss API telemetry summary
    telemetry, telemetry_meta = await _build_telemetry_summary(db)

    logs = (
        await db.execute(
            select(SystemLog)
            .where(SystemLog.level.in_(["WARN", "ERROR", "CRITICAL"]))
            .order_by(SystemLog.id.desc())
            .limit(30)
        )
    ).scalars().all()

    snapshots = (
        await db.execute(
            select(AccountSnapshot)
            .where(AccountSnapshot.mode == active_mode)
            .order_by(AccountSnapshot.id.asc())
            .limit(60)
        )
    ).scalars().all()

    pending_orders = sum(1 for o in orders if o.status in ("PENDING", "PARTIAL"))
    now_utc = datetime.now(timezone.utc)
    kr_calendar = await get_cached_market_calendar(
        db,
        trading_engine.toss_broker,
        "KR",
        now_utc.astimezone(KST).date(),
    )
    market_sessions = {
        "KR": get_market_session_status("KR", now_utc, toss_calendar=kr_calendar),
    }

    def _safe_json(raw: str, default: Any) -> Any:
        try:
            return json.loads(raw) if raw else default
        except Exception:
            return default

    integration_health = {
        "opendart": get_opendart_health(),
        "telegram": get_telegram_health(),
    }

    return {
        "timestamp": now_utc.isoformat(),
        "active_mode": active_mode,
        "configured_mode": cfg.get("trading_mode", "paper"),
        "live_trading_blocked": not settings.ALLOW_LIVE_TRADING,
        "paper_disclaimer": "모의 운용 전용(실주문 차단). 모의 체결 가격·수수료·세금·슬리피지는 설정 기반 추정치이며 실제 체결과 다릅니다.",
        "connection_health": health,
        "integration_health": integration_health,
        "market_sessions": market_sessions,
        "universe_meta": trading_engine.last_universe_meta,
        "cost_assumptions": cfg.get("costs", {}),
        "pending_order_policy": PENDING_ORDER_POLICY,
        "safety": {**safety, "pending_orders": pending_orders},
        "balance": balance,
        "market_regime": trading_engine.cached_regime,
        "macro_briefing": trading_engine.cached_macro,
        "positions": [
            {
                "id": p.id,
                "market": p.market or "KR",
                "currency": p.currency or "KRW",
                "security_type": p.security_type or "STOCK",
                "symbol": p.symbol,
                "name": p.name,
                "quantity": p.quantity,
                "avg_price": p.avg_price,
                "current_price": p.current_price,
                "peak_price": p.peak_price,
                "pnl_krw": round((p.current_price - p.avg_price) * p.quantity, 0),
                "pnl_pct": round(((p.current_price / p.avg_price - 1.0) * 100.0) if p.avg_price > 0 else 0.0, 2),
                "holding_days": max(0, (now_utc - (p.opened_at.replace(tzinfo=timezone.utc) if p.opened_at.tzinfo is None else p.opened_at)).days),
                "max_holding_days": p.max_holding_days or int(cfg.get("risk", {}).get("max_holding_days", 15)),
                "stop_loss_pct": p.stop_loss_pct,
                "breakeven_active": bool(
                    not p.trailing_active
                    and float(cfg.get("risk", {}).get("breakeven_trigger_pct", 4.5)) > 0
                    and p.avg_price > 0
                    and ((max(p.peak_price, p.current_price) / p.avg_price - 1.0) * 100.0)
                    >= float(cfg.get("risk", {}).get("breakeven_trigger_pct", 4.5)) - 1e-9
                ),
                "breakeven_trigger_pct": float(cfg.get("risk", {}).get("breakeven_trigger_pct", 4.5)),
                "breakeven_floor_pct": float(cfg.get("risk", {}).get("breakeven_floor_pct", 0.6)),
                "trailing_active": p.trailing_active,
                "trailing_trigger_pct": cfg.get("risk", {}).get("trailing_trigger_pct", 7.0),
                "trailing_drop_pct": p.trailing_drop_pct,
                "peak_drawdown_pct": round(((p.current_price / p.peak_price - 1.0) * 100.0) if p.peak_price > 0 else 0.0, 2),
                # SQLite에서 시간대가 제거된 검사 시각도 UTC로 명시합니다.
                "last_stop_check_at": _iso_utc(p.last_stop_check_at),
                "entry_reason": p.entry_reason,
                "exit_conditions": (
                    f"손절 {p.stop_loss_pct}%"
                    + (
                        f" / 본절 +{float(cfg.get('risk', {}).get('breakeven_trigger_pct', 4.5))}%→+{float(cfg.get('risk', {}).get('breakeven_floor_pct', 0.6))}%"
                        if float(cfg.get("risk", {}).get("breakeven_trigger_pct", 4.5)) > 0
                        else ""
                    )
                    + f" / 트레일링 +{cfg.get('risk', {}).get('trailing_trigger_pct', 7.0)}%(-{p.trailing_drop_pct}%) / 최대 {p.max_holding_days or 15}일 / 20일선 이탈"
                ),
            }
            for p in positions
        ],
        "candidates": [
            {
                "id": c.id,
                "market": c.market or "KR",
                "currency": c.currency or "KRW",
                "security_type": c.security_type or "STOCK",
                "symbol": c.symbol,
                "name": c.name,
                "scan_source": c.scan_source,
                "price": c.price,
                "change_pct": c.change_pct,
                "alpha_score": c.alpha_score,
                "final_decision": c.final_decision,
                "selection_status": c.selection_status or ("SELECTED" if c.final_decision == "BUY" else "EXCLUDED"),
                "score_breakdown": _safe_json(c.score_breakdown_json, {}),
                "data_source": c.data_source or "market_data",
                "data_timestamp": c.data_timestamp or c.created_at.isoformat(),
                "gemini_explanation": _safe_json(c.gemini_explanation_json, {}),
                "confidence": c.confidence,
                "funnel_stage": c.funnel_stage,
                "block_reason": c.block_reason,
                "reasoning": c.reasoning,
                "ai_provider": c.ai_provider,
                "created_at": c.created_at.isoformat(),
            }
            for c in candidates
        ],
        "orders": [
            {
                "id": o.id,
                "market": o.market or "KR",
                "currency": o.currency or "KRW",
                "order_id": mask_identifier(o.order_id, keep_prefix=5),
                "symbol": o.symbol,
                "name": o.name,
                "side": o.side,
                "order_type": o.order_type,
                "quantity": o.quantity,
                "filled_quantity": o.filled_quantity,
                "filled_price": o.filled_price,
                "fee_krw": o.fee_krw,
                "tax_krw": o.tax_krw,
                "slippage_bps": o.slippage_bps,
                "execution_assumption": o.execution_assumption,
                "realized_pnl_krw": o.realized_pnl_krw,
                "status": o.status,
                "reason": o.reason,
                "ai_provider": o.ai_provider,
                "eligible_after": o.eligible_after.isoformat() if o.eligible_after else None,
                "created_at": o.created_at.isoformat(),
            }
            for o in orders
        ],
        "telemetry": telemetry,
        "telemetry_meta": telemetry_meta,
        "logs": [
            {
                "id": lg.id,
                "level": lg.level,
                "module": lg.module,
                "message": sanitize_text_for_logs(lg.message),
                "details": sanitize_text_for_logs(lg.details),
                "created_at": _iso_utc(lg.created_at),
            }
            for lg in logs
        ],
        "equity_curve": [
            {
                "date": s.date_str,
                "total_equity_krw": s.total_equity_krw,
                "daily_start_equity_krw": s.daily_start_equity_krw,
                "daily_pnl_krw": s.daily_pnl_krw,
                "daily_pnl_pct": s.daily_pnl_pct,
                "realized_pnl_krw": s.realized_pnl_krw,
                "win_count": s.win_count,
                "loss_count": s.loss_count,
                "config_changed": s.config_changed_marker,
            }
            for s in snapshots
        ],
    }


@router.post("/control/mode")
async def switch_mode(req: ModeSwitchReq, db: AsyncSession = Depends(get_db)):
    if req.mode not in ("paper", "live"):
        raise HTTPException(status_code=400, detail="mode는 paper 또는 live여야 합니다.")
    if req.mode == "live" and not settings.ALLOW_LIVE_TRADING:
        raise HTTPException(
            status_code=403,
            detail="초기 모의 운용 범위에서는 실거래(live) 전환 및 실주문 API 호출이 구조적으로 차단되어 있습니다.",
        )
    cfg = await get_runtime_config(db)
    cfg["trading_mode"] = req.mode
    await update_runtime_config(db, cfg, preset_name=f"mode:{req.mode}")
    await log_system(db, "WARN", "remote_control", f"운용 모드 전환 -> {req.mode.upper()}")
    return {"trading_mode": req.mode}


@router.post("/control/pause")
async def pause_buying(req: PauseReq, db: AsyncSession = Depends(get_db)):
    cfg = await get_runtime_config(db)
    cfg["new_buy_enabled"] = False
    cfg["pause_reason"] = req.reason
    await update_runtime_config(db, cfg)
    await log_system(db, "WARN", "remote_control", "신규 매수 일시중지", req.reason)
    return {"new_buy_enabled": False}


@router.post("/control/resume")
async def resume_buying(db: AsyncSession = Depends(get_db)):
    cfg = await get_runtime_config(db)
    cfg["new_buy_enabled"] = True
    cfg["pause_reason"] = ""
    await update_runtime_config(db, cfg)
    await log_system(db, "INFO", "remote_control", "신규 매수 재개")
    return {"new_buy_enabled": True}


@router.post("/control/emergency-sell")
async def emergency_sell(req: EmergencySellReq, db: AsyncSession = Depends(get_db)):
    if req.mode not in ("paper", "live"):
        raise HTTPException(status_code=400, detail="mode는 paper 또는 live여야 합니다.")
    if req.mode == "live" and not settings.ALLOW_LIVE_TRADING:
        raise HTTPException(
            status_code=403,
            detail="초기 모의 운용 범위에서는 실거래(live) 긴급 매도가 구조적으로 차단되어 있습니다.",
        )
    if req.confirm_text != "전량매도":
        raise HTTPException(status_code=400, detail="확인 문구('전량매도')가 일치하지 않습니다.")
    return await execution_coordinator.emergency_liquidate_all(db, req.mode)


@router.post("/control/run-scan")
async def manual_run_scan(ignore_hours: bool = Query(True), db: AsyncSession = Depends(get_db)):
    return await execution_coordinator.run_scan_and_trade(db, force_ignore_hours=ignore_hours)


@router.post("/control/monitor-positions")
async def manual_monitor_positions(db: AsyncSession = Depends(get_db)):
    actions = await execution_coordinator.monitor_positions(db)
    return {"actions": actions}


@router.get("/settings")
async def get_settings(db: AsyncSession = Depends(get_db)):
    return await get_runtime_config(db)


@router.put("/settings")
async def put_settings(payload: RuntimeConfigUpdateSchema, db: AsyncSession = Depends(get_db)):
    updated = await update_runtime_config(db, payload.to_config_dict())
    await log_system(db, "INFO", "settings", "공통 설정 업데이트")
    return updated


@router.get("/settings/history")
async def get_settings_history(db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(SettingHistory).order_by(SettingHistory.id.desc()).limit(30))).scalars().all()
    return [
        {
            "id": r.id,
            "setting_key": r.setting_key,
            "preset_name": r.preset_name,
            "new_value": json.loads(r.new_value_json),
            "changed_at": r.changed_at.isoformat(),
        }
        for r in rows
    ]


@router.get("/settings/presets")
async def get_presets(db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(SettingPreset).order_by(SettingPreset.id.asc()))).scalars().all()
    return [
        {
            "id": r.id,
            "name": r.name,
            "description": r.description,
            "config": json.loads(r.config_json),
        }
        for r in rows
    ]


@router.post("/settings/presets")
async def save_preset(req: PresetCreateReq, db: AsyncSession = Depends(get_db)):
    config_dict = req.config.to_config_dict()
    existing = (await db.execute(select(SettingPreset).where(SettingPreset.name == req.name))).scalar_one_or_none()
    if existing:
        existing.description = req.description
        existing.config_json = json.dumps(config_dict, ensure_ascii=False)
    else:
        db.add(
            SettingPreset(
                name=req.name,
                description=req.description,
                config_json=json.dumps(config_dict, ensure_ascii=False),
            )
        )
    await db.commit()
    return {"status": "saved", "name": req.name}


@router.post("/settings/presets/{name}/apply")
async def apply_preset(name: str, db: AsyncSession = Depends(get_db)):
    preset = (await db.execute(select(SettingPreset).where(SettingPreset.name == name))).scalar_one_or_none()
    if not preset:
        raise HTTPException(status_code=404, detail="프리셋을 찾을 수 없습니다.")
    cfg = json.loads(preset.config_json)
    updated = await update_runtime_config(db, cfg, preset_name=name)
    await log_system(db, "INFO", "settings", f"프리셋 적용: {name}")
    return updated


@router.post("/backtest/compare")
async def compare_backtest(req: BacktestReq, db: AsyncSession = Depends(get_db)):
    return await trading_engine.run_backtest_comparison(
        db=db, candidate_risk=req.candidate_risk, days=req.days, symbol=req.symbol
    )


def _infer_blocker_hint(reason: str) -> str:
    low = reason.lower()
    if "신뢰도" in reason or "confidence" in low:
        return "ai.min_buy_confidence"
    if "슬롯" in reason or "최대" in reason or "max_positions" in low:
        return "risk.max_positions"
    if "손실 한도" in reason or "서킷" in reason:
        return "risk.daily_loss_limit_pct"
    if "rsi" in low or "이격" in reason or "기술" in reason or "거래대금" in reason:
        return "strategy / screening"
    return "ai / risk gate"


def _kst_session_bucket(dt: datetime) -> str:
    kst_dt = dt.astimezone(timezone(timedelta(hours=9))) if dt.tzinfo else dt.replace(tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=9)))
    h = kst_dt.hour
    if h < 10:
        return "09시 장초반"
    if h < 12:
        return "10~11시 오전"
    if h < 14:
        return "12~13시 점심"
    if h < 15:
        return "14시 오후"
    return "15시 장마감"


@router.get("/analytics/funnel")
async def get_strategy_funnel(
    mode: str = Query("paper"),
    days: int = Query(14, ge=0),
    db: AsyncSession = Depends(get_db),
):
    cutoff: Optional[datetime] = None
    if days > 0:
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)

    cand_stmt = select(CandidateDecision).where(CandidateDecision.mode == mode)
    order_stmt = select(OrderJournal).where(
        OrderJournal.mode == mode,
        OrderJournal.side == "SELL",
        OrderJournal.status == "FILLED",
    )
    if cutoff is not None:
        cand_stmt = cand_stmt.where(CandidateDecision.created_at >= cutoff)
        order_stmt = order_stmt.where(OrderJournal.created_at >= cutoff)

    candidates = (await db.execute(cand_stmt)).scalars().all()
    stage_counts = Counter(c.funnel_stage for c in candidates)

    blocker_counts = Counter(
        (c.block_reason or "").strip()
        for c in candidates
        if (c.block_reason or "").strip()
    )
    total_candidates = len(candidates)
    blockers = [
        {
            "reason": reason,
            "count": cnt,
            "pct": round((cnt / total_candidates * 100.0) if total_candidates else 0.0, 1),
            "config_hint": _infer_blocker_hint(reason),
        }
        for reason, cnt in blocker_counts.most_common(10)
    ]

    orders = (await db.execute(order_stmt)).scalars().all()
    wins = sum(1 for o in orders if o.realized_pnl_krw >= 0)
    losses = sum(1 for o in orders if o.realized_pnl_krw < 0)
    gross_profit = sum(o.realized_pnl_krw for o in orders if o.realized_pnl_krw > 0)
    gross_loss = abs(sum(o.realized_pnl_krw for o in orders if o.realized_pnl_krw < 0))
    total_pnl = sum(o.realized_pnl_krw for o in orders)
    total_fee = sum(o.fee_krw for o in orders)
    total_tax = sum(o.tax_krw for o in orders)
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (round(gross_profit, 2) if gross_profit > 0 else 0.0)

    exit_groups: Dict[str, List[OrderJournal]] = defaultdict(list)
    time_groups: Dict[str, List[OrderJournal]] = defaultdict(list)
    for o in orders:
        exit_key = (o.reason or "기타 청산").strip()
        exit_groups[exit_key].append(o)
        time_groups[_kst_session_bucket(o.created_at)].append(o)

    exit_reasons = []
    for reason, items in sorted(exit_groups.items(), key=lambda kv: len(kv[1]), reverse=True):
        w = sum(1 for x in items if x.realized_pnl_krw >= 0)
        pnl_sum = sum(x.realized_pnl_krw for x in items)
        exit_reasons.append(
            {
                "reason": reason,
                "count": len(items),
                "wins": w,
                "win_rate_pct": round(w / len(items) * 100.0, 1),
                "total_pnl_krw": round(pnl_sum, 0),
                "avg_pnl_krw": round(pnl_sum / len(items), 0),
            }
        )

    session_order = ["09시 장초반", "10~11시 오전", "12~13시 점심", "14시 오후", "15시 장마감"]
    time_buckets = []
    for bucket in session_order:
        items = time_groups.get(bucket, [])
        w = sum(1 for x in items if x.realized_pnl_krw >= 0)
        pnl_sum = sum(x.realized_pnl_krw for x in items)
        time_buckets.append(
            {
                "bucket": bucket,
                "count": len(items),
                "win_rate_pct": round((w / len(items) * 100.0) if items else 0.0, 1),
                "total_pnl_krw": round(pnl_sum, 0),
            }
        )

    quant_selected_total = (
        stage_counts.get("QUANT_SELECTED", 0)
        + stage_counts.get("PAPER_PENDING", 0)
        + stage_counts.get("PAPER_PARTIAL", 0)
        + stage_counts.get("PAPER_FILLED", 0)
    )

    return {
        "days": days,
        "funnel": [
            {"stage": "SCANNED", "label": "후보 스캔", "count": sum(stage_counts.values())},
            {"stage": "QUANT_EXCLUDED", "label": "정량 제외", "count": stage_counts.get("QUANT_EXCLUDED", 0)},
            {"stage": "QUANT_SELECTED", "label": "정량 선정", "count": quant_selected_total},
            {"stage": "PAPER_PENDING", "label": "주문 대기", "count": stage_counts.get("PAPER_PENDING", 0)},
            {"stage": "PAPER_PARTIAL", "label": "부분 체결", "count": stage_counts.get("PAPER_PARTIAL", 0)},
            {"stage": "PAPER_FILLED", "label": "체결 완료", "count": stage_counts.get("PAPER_FILLED", 0)},
        ],
        "stage_counts": dict(stage_counts),
        "kpi": {
            "total_closed_trades": len(orders),
            "win_rate_pct": round((wins / len(orders) * 100.0) if orders else 0.0, 1),
            "wins": wins,
            "losses": losses,
            "profit_factor": profit_factor,
            "total_fee_krw": round(total_fee, 0),
            "total_tax_krw": round(total_tax, 0),
            "total_realized_pnl_krw": round(total_pnl, 0),
            "net_pnl_krw": round(total_pnl, 0),
        },
        "blockers": blockers,
        "exit_reasons": exit_reasons,
        "time_buckets": time_buckets,
    }


_LIVE_LINKABLE_STATUSES = ("UNKNOWN", "SUBMITTING")
_LIVE_UNRESOLVED_DISPLAY_STATUSES = ("UNKNOWN", "SUBMITTING", "PENDING_CANCEL", "PENDING_REPLACE")
_LINK_ORDER_TIME_WINDOW_SECONDS = 900.0  # 15분 초과 차이 시 오연결 가능성으로 거부
_MARK_NOT_SUBMITTED_MIN_AGE_SECONDS = 600.0  # clientOrderId 멱등성 유효기간(10분)과 동일 기준


class LinkBrokerOrderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    broker_order_id: str = Field(..., min_length=4, max_length=128)
    operator_note: str = Field(..., min_length=2, max_length=300)
    dry_run: bool = False
    confirm_price_mismatch: bool = False


class MarkOrderNotSubmittedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operator_note: str = Field(..., min_length=5, max_length=300)
    confirm_not_found_in_broker: Literal[True]


def _parse_iso_utc(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _to_float(raw: Any) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(str(raw).replace(",", "").strip())
    except ValueError:
        return None
    if val != val or val in (float("inf"), float("-inf")):
        return None
    return val


@router.get("/live-orders/unresolved")
async def list_unresolved_live_orders(db: AsyncSession = Depends(get_db)):
    """미해결 실주문(UNKNOWN/SUBMITTING/PENDING_CANCEL/PENDING_REPLACE) 목록과 진단 정보를 반환합니다."""
    rows = (
        await db.execute(
            select(OrderJournal)
            .where(
                OrderJournal.mode == "live",
                OrderJournal.status.in_(_LIVE_UNRESOLVED_DISPLAY_STATUSES),
            )
            .order_by(OrderJournal.id.desc())
        )
    ).scalars().all()
    items = []
    for r in rows:
        oid = str(r.order_id or "").strip()
        is_local_cid = oid.startswith("toss-")
        can_auto = not is_local_cid and r.status in ("PENDING_CANCEL", "PENDING_REPLACE", "UNKNOWN", "SUBMITTING")
        if r.status in _LIVE_LINKABLE_STATUSES and is_local_cid:
            action = "토스증권 앱 주문내역에서 동일 종목·방향·수량·시각의 브로커 orderId를 확인해 수동 연결하세요."
        elif r.status in _LIVE_LINKABLE_STATUSES:
            action = "브로커 orderId가 이미 기록되어 있으나 조회 확인이 완료되지 않았습니다. 재조회 결과와 원장을 확인하세요."
        else:
            action = "취소/정정 처리 대기 중입니다. 다음 체결 동기화에서 최종 상태를 확인하세요."
        items.append(
            {
                "journal_id": r.id,
                "order_id": oid,
                "client_order_id": str(getattr(r, "client_order_id", "") or ""),
                "idempotency_key": r.idempotency_key,
                "symbol": r.symbol,
                "name": r.name,
                "side": r.side,
                "order_type": r.order_type,
                "quantity": r.quantity,
                "price": r.price,
                "filled_quantity": r.filled_quantity,
                "filled_price": r.filled_price,
                "status": r.status,
                "diagnosis": r.execution_assumption or "",
                "can_auto_reconcile": can_auto,
                "blocks_new_buy": True,
                "operator_action": action,
                "created_at": _iso_utc(r.created_at),
                "updated_at": _iso_utc(r.updated_at),
            }
        )
    return {
        "allow_live_trading": bool(settings.ALLOW_LIVE_TRADING),
        "count": len(items),
        "orders": items,
    }


@router.post("/live-orders/{journal_id}/link-broker-order")
async def link_broker_order(
    journal_id: int,
    req: LinkBrokerOrderRequest,
    db: AsyncSession = Depends(get_db),
):
    """미해결 UNKNOWN/SUBMITTING 실주문에 브로커 orderId를 단건 조회 검증 후 안전하게 수동 연결합니다."""
    if not settings.ALLOW_LIVE_TRADING:
        raise HTTPException(
            status_code=403,
            detail="실거래가 비활성화(ALLOW_LIVE_TRADING=False)되어 있어 실주문 수동 연결이 차단되었습니다.",
        )

    broker_order_id = req.broker_order_id.strip()
    if (
        not broker_order_id
        or broker_order_id.startswith("toss-")
        or any(ch.isspace() or ord(ch) < 32 for ch in broker_order_id)
    ):
        raise HTTPException(
            status_code=422,
            detail="유효한 브로커 orderId가 아닙니다(공백·제어문자·로컬 toss- 접두어 불가).",
        )

    async def _execute_link() -> Dict[str, Any]:
        journal = (
            await db.execute(select(OrderJournal).where(OrderJournal.id == journal_id))
        ).scalar_one_or_none()
        if journal is None:
            raise HTTPException(status_code=404, detail="해당 주문 저널을 찾을 수 없습니다.")
        if journal.mode != "live":
            raise HTTPException(status_code=409, detail="실거래(live) 주문 저널만 수동 연결할 수 있습니다.")
        if journal.status not in _LIVE_LINKABLE_STATUSES:
            raise HTTPException(
                status_code=409,
                detail=f"현재 상태({journal.status})는 수동 연결 대상(UNKNOWN/SUBMITTING)이 아닙니다.",
            )

        dup = (
            await db.execute(
                select(OrderJournal).where(
                    OrderJournal.order_id == broker_order_id,
                    OrderJournal.id != journal.id,
                )
            )
        ).scalar_one_or_none()
        if dup is not None:
            raise HTTPException(
                status_code=409,
                detail=f"입력한 broker_order_id는 이미 다른 주문 저널(id={dup.id})에 연결되어 있습니다.",
            )

        broker = trading_engine.toss_broker
        if not broker._is_configured():
            raise HTTPException(status_code=503, detail="토스증권 API 키가 설정되지 않아 브로커 주문을 확인할 수 없습니다.")

        remote = await broker._fetch_order_detail(db, broker_order_id)
        if not isinstance(remote, dict):
            raise HTTPException(
                status_code=422,
                detail="브로커 단건 상세 조회에서 해당 orderId를 확인하지 못했습니다.",
            )

        remote_oid = str(remote.get("orderId") or "").strip()
        if remote_oid and remote_oid != broker_order_id:
            raise HTTPException(
                status_code=422,
                detail="브로커 응답의 orderId가 요청한 broker_order_id와 일치하지 않습니다.",
            )

        mismatches: List[str] = []
        remote_symbol = str(remote.get("symbol") or "").strip().upper()
        if remote_symbol != str(journal.symbol or "").strip().upper():
            mismatches.append(f"symbol 불일치(local={journal.symbol}, broker={remote_symbol})")

        remote_side = str(remote.get("side") or "").strip().upper()
        if remote_side != str(journal.side or "").strip().upper():
            mismatches.append(f"side 불일치(local={journal.side}, broker={remote_side})")

        remote_qty = _to_float(remote.get("quantity"))
        if remote_qty is None or abs(remote_qty - float(journal.quantity or 0)) > 1e-9:
            mismatches.append(f"quantity 불일치(local={journal.quantity}, broker={remote.get('quantity')})")

        remote_currency = str(remote.get("currency") or "").strip().upper()
        if remote_currency and remote_currency != str(journal.currency or "KRW").strip().upper():
            mismatches.append(f"currency 불일치(local={journal.currency}, broker={remote_currency})")

        remote_type = str(remote.get("orderType") or "").strip().upper()
        if remote_type != str(journal.order_type or "").strip().upper():
            mismatches.append(f"orderType 불일치(local={journal.order_type}, broker={remote_type})")

        ordered_at = _parse_iso_utc(remote.get("orderedAt"))
        journal_created = journal.created_at
        if journal_created is not None and journal_created.tzinfo is None:
            journal_created = journal_created.replace(tzinfo=timezone.utc)
        time_diff_sec: Optional[float] = None
        if ordered_at is not None and journal_created is not None:
            time_diff_sec = abs((ordered_at - journal_created).total_seconds())
            if time_diff_sec > _LINK_ORDER_TIME_WINDOW_SECONDS:
                mismatches.append(
                    f"orderedAt 시각 차이 초과({int(time_diff_sec)}초 > {int(_LINK_ORDER_TIME_WINDOW_SECONDS)}초)"
                )

        price_mismatch = False
        remote_price = _to_float(remote.get("price"))
        if (
            str(journal.order_type or "").upper() == "LIMIT"
            and remote_price is not None
            and remote_price > 0
            and abs(remote_price - float(journal.price or 0.0)) > 1e-6
        ):
            price_mismatch = True

        exec_obj = remote.get("execution") if isinstance(remote.get("execution"), dict) else {}
        broker_summary = {
            "order_id": remote_oid or broker_order_id,
            "symbol": remote_symbol,
            "side": remote_side,
            "order_type": remote_type,
            "status": str(remote.get("status") or "").strip().upper(),
            "quantity": remote.get("quantity"),
            "price": remote.get("price"),
            "currency": remote_currency,
            "ordered_at": remote.get("orderedAt"),
            "filled_quantity": exec_obj.get("filledQuantity"),
            "average_filled_price": exec_obj.get("averageFilledPrice"),
            "filled_amount": exec_obj.get("filledAmount"),
        }

        if mismatches:
            raise HTTPException(
                status_code=422,
                detail={
                    "message": "브로커 주문 정보가 로컬 저널과 일치하지 않아 연결을 거부했습니다.",
                    "mismatches": mismatches,
                    "broker_order": broker_summary,
                },
            )

        if req.dry_run:
            return {
                "dry_run": True,
                "linked": False,
                "journal_id": journal.id,
                "previous_order_id": journal.order_id,
                "broker_order_id": broker_order_id,
                "matched": True,
                "price_mismatch": price_mismatch,
                "time_diff_seconds": round(time_diff_sec, 1) if time_diff_sec is not None else None,
                "requires_price_mismatch_confirmation": price_mismatch and not req.confirm_price_mismatch,
                "broker_order": broker_summary,
            }

        if price_mismatch and not req.confirm_price_mismatch:
            raise HTTPException(
                status_code=422,
                detail={
                    "message": "LIMIT 주문 가격이 저널과 다릅니다. confirm_price_mismatch=true로 확인 후 연결하세요.",
                    "local_price": journal.price,
                    "broker_price": remote_price,
                    "broker_order": broker_summary,
                },
            )

        previous_order_id = journal.order_id
        if not str(getattr(journal, "client_order_id", "") or "").strip() and str(previous_order_id or "").startswith("toss-"):
            journal.client_order_id = previous_order_id
        journal.order_id = broker_order_id
        journal.execution_assumption = (
            f"운영자 수동 연결 완료({previous_order_id} -> {broker_order_id}) — 체결 동기화 대기"
        )
        await db.commit()

        await log_system(
            db,
            "WARN",
            "live_order_recovery",
            f"실주문 수동 연결 완료 (journal_id={journal.id}, symbol={journal.symbol})",
            sanitize_text_for_logs(
                f"prev_ref={mask_identifier(previous_order_id, keep_prefix=6)}, "
                f"broker_ref={mask_identifier(broker_order_id, keep_prefix=6)}, "
                f"note={req.operator_note.strip()}, broker_status={broker_summary['status']}, "
                f"price_mismatch={price_mismatch}"
            ),
        )

        reconciled_count = await broker.reconcile_live_orders(db)
        await db.refresh(journal)
        return {
            "dry_run": False,
            "linked": True,
            "journal_id": journal.id,
            "previous_order_id": previous_order_id,
            "client_order_id": str(getattr(journal, "client_order_id", "") or ""),
            "broker_order_id": broker_order_id,
            "reconciled_count": reconciled_count,
            "status": journal.status,
            "filled_quantity": journal.filled_quantity,
            "filled_price": journal.filled_price,
            "blocks_new_buy": journal.status in ("PENDING", "PARTIAL", "PARTIAL_FILLED", "PENDING_CANCEL", "PENDING_REPLACE", "SUBMITTING", "UNKNOWN"),
            "diagnosis": journal.execution_assumption,
            "broker_order": broker_summary,
        }

    return await execution_coordinator.run_with_lock(_execute_link)


@router.post("/live-orders/{journal_id}/mark-not-submitted")
async def mark_order_not_submitted(
    journal_id: int,
    req: MarkOrderNotSubmittedRequest,
    db: AsyncSession = Depends(get_db),
):
    """브로커에서 미접수가 최종 확인된 UNKNOWN/SUBMITTING 실주문을 최소 경과 시간(10분) 이후 수동 종결합니다."""
    if not settings.ALLOW_LIVE_TRADING:
        raise HTTPException(
            status_code=403,
            detail="실거래가 비활성화(ALLOW_LIVE_TRADING=False)되어 있어 미접수 수동 종결이 차단되었습니다.",
        )

    async def _execute_mark() -> Dict[str, Any]:
        journal = (
            await db.execute(select(OrderJournal).where(OrderJournal.id == journal_id))
        ).scalar_one_or_none()
        if journal is None:
            raise HTTPException(status_code=404, detail="해당 주문 저널을 찾을 수 없습니다.")
        if journal.mode != "live":
            raise HTTPException(status_code=409, detail="실거래(live) 주문 저널만 수동 종결할 수 있습니다.")
        if journal.status not in _LIVE_LINKABLE_STATUSES:
            raise HTTPException(
                status_code=409,
                detail=f"현재 상태({journal.status})는 미접수 수동 종결 대상(UNKNOWN/SUBMITTING)이 아닙니다.",
            )
        if int(journal.filled_quantity or 0) > 0 or bool(journal.applied_to_ledger):
            raise HTTPException(
                status_code=409,
                detail="체결 수량이 있거나 장부에 반영된 주문은 미접수로 수동 종결할 수 없습니다.",
            )

        created_at = journal.created_at
        if created_at is None:
            raise HTTPException(
                status_code=409,
                detail="주문 생성 시각을 확인할 수 없어 최소 경과 시간(10분) 가드를 통과할 수 없습니다.",
            )
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        elapsed_sec = (datetime.now(timezone.utc) - created_at.astimezone(timezone.utc)).total_seconds()
        if elapsed_sec < _MARK_NOT_SUBMITTED_MIN_AGE_SECONDS:
            remain_sec = int(_MARK_NOT_SUBMITTED_MIN_AGE_SECONDS - elapsed_sec)
            raise HTTPException(
                status_code=409,
                detail=(
                    f"최소 경과 시간(10분) 미만으로 수동 종결할 수 없습니다 "
                    f"(현재 {max(0, int(elapsed_sec))}초 경과, {max(1, remain_sec)}초 후 가능)."
                ),
            )

        previous_status = journal.status
        order_ref = mask_identifier(str(journal.order_id or ""), keep_prefix=6)
        journal.status = "REJECTED"
        journal.execution_assumption = (
            f"운영자 미접수 확정 수동 종결 (이전={previous_status}, 경과={int(elapsed_sec)}초)"
        )
        await db.commit()

        await log_system(
            db,
            "WARN",
            "live_order_recovery",
            f"실주문 미접수 확정 수동 종결 (journal_id={journal.id}, symbol={journal.symbol})",
            sanitize_text_for_logs(
                f"order_ref={order_ref}, prev_status={previous_status}, "
                f"elapsed_sec={int(elapsed_sec)}, note={req.operator_note.strip()}"
            ),
        )
        await db.refresh(journal)
        return {
            "journal_id": journal.id,
            "previous_status": previous_status,
            "status": journal.status,
            "elapsed_seconds": int(elapsed_sec),
            "blocks_new_buy": False,
            "diagnosis": journal.execution_assumption,
        }

    return await execution_coordinator.run_with_lock(_execute_mark)


@router.get("/reports")
async def list_reports(
    report_type: Optional[str] = Query(None),
    symbol: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(Report).order_by(Report.id.desc()).limit(50)
    if report_type:
        stmt = stmt.where(Report.report_type == report_type)
    if symbol:
        stmt = stmt.where(Report.symbol == symbol)
    rows = (await db.execute(stmt)).scalars().all()
    return [
        {
            "id": r.id,
            "report_type": r.report_type,
            "symbol": r.symbol,
            "stock_name": r.stock_name,
            "title": r.title,
            "content_md": r.content_md,
            "model_used": r.model_used,
            # SQLite가 제거한 시간대 정보를 UTC로 복원합니다.
            "created_at": _iso_utc(r.created_at),
        }
        for r in rows
    ]


@router.post("/reports/generate")
async def generate_reports(req: ReportGenReq, db: AsyncSession = Depends(get_db)):
    reps = await trading_engine.generate_ai_reports(db, target_symbol=req.symbol)
    return {"generated": len(reps), "ids": [r.id for r in reps]}


@router.get("/logs")
async def list_logs(
    level: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    limit: int = Query(100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(SystemLog)
    if level:
        stmt = stmt.where(SystemLog.level == level.upper())
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                SystemLog.message.ilike(pattern),
                SystemLog.details.ilike(pattern),
                SystemLog.module.ilike(pattern),
            )
        )
    stmt = stmt.order_by(SystemLog.id.desc()).limit(limit)
    rows = (await db.execute(stmt)).scalars().all()
    return [
        {
            "id": r.id,
            "level": r.level,
            "module": r.module,
            "message": sanitize_text_for_logs(r.message),
            "details": sanitize_text_for_logs(r.details),
            "created_at": _iso_utc(r.created_at),
        }
        for r in rows
    ]
