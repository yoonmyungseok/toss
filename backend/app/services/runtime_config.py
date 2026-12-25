from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.trading import (
    AccountSnapshot,
    RuntimeSetting,
    SettingHistory,
    SettingPreset,
    SystemLog,
)
from app.services.security import sanitize_text_for_logs

py_logger = logging.getLogger("toss_trader")


DEFAULT_RUNTIME_CONFIG: Dict[str, Any] = {
    "trading_mode": "paper",  # 모의 운용 전용 (ALLOW_LIVE_TRADING=False 시 실거래 전환 차단)
    "new_buy_enabled": True,
    "pause_reason": "",
    "paper_capital": {
        "initial_capital_krw": 100_000.0,
    },
    "risk": {
        "daily_loss_limit_pct": -5.0,
        "stop_loss_pct": -5.0,
        "breakeven_trigger_pct": 4.5,    # 고점 수익률 도달 시 본절 보호 활성화 (0이면 비활성화)
        "breakeven_floor_pct": 0.6,      # 본절 보호 하단 수익률 (왕복 거래비용 추정치 상회)
        "trailing_trigger_pct": 7.0,
        "trailing_drop_pct": 2.5,
        "max_positions": 3,
        "max_position_pct": 40.0,        # 종목당 최대 비중(%)
        "max_holding_days": 15,          # 최대 보유 거래일/달력일 기준
        "exit_on_below_ma20": True,      # 추세 이탈(종가 < 20일선) 매도 조건
        "min_cash_reserve_pct": 10.0,
        "stale_quote_seconds": 900,      # 시세 노후화 허용 한도(초)
    },
    "costs": {
        "assumption_note": "수수료·세금·슬리피지는 설정 기반 추정치이며 실제 체결 비용과 다를 수 있습니다.",
        "kr_fee_rate": 0.00015,          # 0.015% 추정
        "kr_sell_tax_rate": 0.0018,      # 0.18% 증권거래세 추정
        "kr_slippage_bps": 10.0,         # 0.10% 슬리피지 추정
    },
    "universe": {
        "markets": ["KR"],
        "scan_top_volume_count": 15,
        "scan_top_surge_count": 10,
        "include_etf": False,            # 초기에는 보통주 중심
        "exclude_managed": True,
        "min_history_days": 60,
        "min_trading_value_krw": 5_000_000_000,
        "max_atr_pct": 8.0,
        "overheat_rsi": 72.0,
        "overheat_disparity_pct": 12.0,
        "min_alpha_score": 50.0,
        "block_overheated": True,
        "max_intraday_gap_pct": 4.0,
        "excluded_symbols": [],
    },
    "ai": {
        "explanation_only": True,        # Gemini는 분석·설명만 수행 (순위/주문/수량 결정 금지)
        "primary_screener": "gemini",
        "primary_decision": "gemini",
        "enable_fallback": True,
        "min_buy_confidence": 0.65,
        "min_call_interval_sec": 3.0,
        "max_calls_per_cycle": 5,
    },
}


DEFAULT_PRESETS = [
    {
        "name": "기본 균형 스윙",
        "description": "10만원 소액 기준 일일 -5% 한도, +7% 트레일링 익절, 최대 3종목",
        "config": DEFAULT_RUNTIME_CONFIG,
    },
    {
        "name": "보수적 방어형",
        "description": "현금 비중 30% 유지, 신뢰도 0.75 이상만 진입, 최대 2종목",
        "config": {
            **DEFAULT_RUNTIME_CONFIG,
            "risk": {
                **DEFAULT_RUNTIME_CONFIG["risk"],
                "stop_loss_pct": -4.0,
                "breakeven_trigger_pct": 3.5,
                "breakeven_floor_pct": 0.6,
                "trailing_trigger_pct": 5.5,
                "trailing_drop_pct": 2.0,
                "max_positions": 2,
                "min_cash_reserve_pct": 30.0,
            },
            "ai": {**DEFAULT_RUNTIME_CONFIG["ai"], "min_buy_confidence": 0.75},
        },
    },
    {
        "name": "공격적 모멘텀",
        "description": "트레일링 활성화 +9% / 하락폭 -3.5%, 신뢰도 0.60 이상 진입",
        "config": {
            **DEFAULT_RUNTIME_CONFIG,
            "risk": {
                **DEFAULT_RUNTIME_CONFIG["risk"],
                "stop_loss_pct": -5.0,
                "breakeven_trigger_pct": 5.5,
                "breakeven_floor_pct": 0.6,
                "trailing_trigger_pct": 9.0,
                "trailing_drop_pct": 3.5,
                "max_positions": 3,
                "min_cash_reserve_pct": 5.0,
            },
            "ai": {**DEFAULT_RUNTIME_CONFIG["ai"], "min_buy_confidence": 0.60},
        },
    },
]


_LOG_LEVEL_METHODS = {
    "DEBUG": "debug",
    "INFO": "info",
    "WARN": "warning",
    "WARNING": "warning",
    "ERROR": "error",
    "CRITICAL": "critical",
}


async def log_system(
    db: AsyncSession,
    level: str,
    module: str,
    message: str,
    details: str = "",
) -> None:
    normalized_level = (level or "INFO").strip().upper()
    clean_message = sanitize_text_for_logs(message)
    clean_details = sanitize_text_for_logs(details)

    method_name = _LOG_LEVEL_METHODS.get(normalized_level, "info")
    log_fn = getattr(py_logger, method_name, py_logger.info)
    suffix = f" {clean_details}" if clean_details else ""
    log_fn(f"[{module}] {clean_message}{suffix}")

    entry = SystemLog(level=normalized_level, module=module, message=clean_message, details=clean_details)
    try:
        db.add(entry)
        await db.commit()
    except Exception:
        try:
            await db.rollback()
        except Exception:
            pass
        py_logger.exception(f"[log_system] SystemLog DB 기록 실패 (module={module}, level={normalized_level})")


async def prune_old_system_logs(
    db: AsyncSession,
    retention_days: Optional[int] = None,
) -> int:
    """보관 기간이 지난 SystemLog 레코드를 정리하고 삭제 건수를 반환합니다."""
    keep_days = max(1, int(retention_days if retention_days is not None else settings.SYSTEM_LOG_RETENTION_DAYS))
    cutoff = datetime.now(timezone.utc) - timedelta(days=keep_days)
    result = await db.execute(delete(SystemLog).where(SystemLog.created_at < cutoff))
    await db.commit()
    deleted = int(result.rowcount or 0)
    if deleted > 0:
        py_logger.info("오래된 SystemLog %d건 정리 완료 (기준: %d일 이전)", deleted, keep_days)
    return deleted


async def ensure_defaults(db: AsyncSession) -> None:
    row = await db.get(RuntimeSetting, "system_config")
    if row is None:
        db.add(RuntimeSetting(key="system_config", value_json=json.dumps(DEFAULT_RUNTIME_CONFIG, ensure_ascii=False)))

    existing_presets = (await db.execute(select(SettingPreset.name))).scalars().all()
    for p in DEFAULT_PRESETS:
        if p["name"] not in existing_presets:
            db.add(
                SettingPreset(
                    name=p["name"],
                    description=p["description"],
                    config_json=json.dumps(p["config"], ensure_ascii=False),
                )
            )
    await db.commit()


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    merged = json.loads(json.dumps(base))
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


async def get_runtime_config(db: AsyncSession) -> Dict[str, Any]:
    row = await db.get(RuntimeSetting, "system_config")
    if row is None:
        await ensure_defaults(db)
        return json.loads(json.dumps(DEFAULT_RUNTIME_CONFIG))
    try:
        stored = json.loads(row.value_json)
        merged = _deep_merge(DEFAULT_RUNTIME_CONFIG, stored if isinstance(stored, dict) else {})
        if not settings.ALLOW_LIVE_TRADING:
            merged["trading_mode"] = "paper"
        return merged
    except Exception:
        return json.loads(json.dumps(DEFAULT_RUNTIME_CONFIG))


async def update_runtime_config(
    db: AsyncSession,
    new_config: Dict[str, Any],
    preset_name: str = "",
) -> Dict[str, Any]:
    # [안전 가드] ALLOW_LIVE_TRADING=False일 때는 어떤 경로로도 live 모드 전환 불가
    safe_config = _deep_merge(DEFAULT_RUNTIME_CONFIG, new_config)
    if not settings.ALLOW_LIVE_TRADING:
        safe_config["trading_mode"] = "paper"
    safe_config["ai"]["explanation_only"] = True

    row = await db.get(RuntimeSetting, "system_config")
    old_json = row.value_json if row else json.dumps(DEFAULT_RUNTIME_CONFIG, ensure_ascii=False)
    new_json = json.dumps(safe_config, ensure_ascii=False)

    if row is None:
        db.add(RuntimeSetting(key="system_config", value_json=new_json))
    else:
        row.value_json = new_json

    db.add(
        SettingHistory(
            setting_key="system_config",
            old_value_json=old_json,
            new_value_json=new_json,
            preset_name=preset_name,
        )
    )

    # Mark today's snapshot with config_changed_marker
    latest_snap = (
        await db.execute(select(AccountSnapshot).order_by(AccountSnapshot.id.desc()).limit(1))
    ).scalar_one_or_none()
    if latest_snap:
        latest_snap.config_changed_marker = True

    await db.commit()
    return safe_config
