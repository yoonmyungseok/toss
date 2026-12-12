from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import Boolean, DateTime, Float, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class AccountSnapshot(Base):
    __tablename__ = "account_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mode: Mapped[str] = mapped_column(String(16), index=True)  # paper | live
    date_str: Mapped[str] = mapped_column(String(10), index=True)  # YYYY-MM-DD
    cash_krw: Mapped[float] = mapped_column(Float, default=100_000.0)
    stock_eval_krw: Mapped[float] = mapped_column(Float, default=0.0)
    total_equity_krw: Mapped[float] = mapped_column(Float, default=100_000.0)
    cash_usd: Mapped[float] = mapped_column(Float, default=100.0)
    stock_eval_usd: Mapped[float] = mapped_column(Float, default=0.0)
    total_equity_usd: Mapped[float] = mapped_column(Float, default=100.0)
    fx_rate_krw_per_usd: Mapped[float] = mapped_column(Float, default=1350.0)
    fx_updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    daily_start_equity_krw: Mapped[float] = mapped_column(Float, default=100_000.0)
    daily_pnl_krw: Mapped[float] = mapped_column(Float, default=0.0)
    daily_pnl_pct: Mapped[float] = mapped_column(Float, default=0.0)
    realized_pnl_krw: Mapped[float] = mapped_column(Float, default=0.0)
    win_count: Mapped[int] = mapped_column(Integer, default=0)
    loss_count: Mapped[int] = mapped_column(Integer, default=0)
    config_changed_marker: Mapped[bool] = mapped_column(Boolean, default=False)
    circuit_breaker_triggered: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Position(Base):
    __tablename__ = "positions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mode: Mapped[str] = mapped_column(String(16), index=True)
    market: Mapped[str] = mapped_column(String(8), default="KR", index=True)  # KR | US
    currency: Mapped[str] = mapped_column(String(8), default="KRW")  # KRW | USD
    security_type: Mapped[str] = mapped_column(String(32), default="STOCK")
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    name: Mapped[str] = mapped_column(String(64))
    quantity: Mapped[int] = mapped_column(Integer, default=0)
    avg_price: Mapped[float] = mapped_column(Float, default=0.0)
    current_price: Mapped[float] = mapped_column(Float, default=0.0)
    peak_price: Mapped[float] = mapped_column(Float, default=0.0)
    stop_loss_pct: Mapped[float] = mapped_column(Float, default=-5.0)
    trailing_trigger_pct: Mapped[float] = mapped_column(Float, default=7.0)
    trailing_drop_pct: Mapped[float] = mapped_column(Float, default=2.5)
    trailing_active: Mapped[bool] = mapped_column(Boolean, default=False)
    max_holding_days: Mapped[int] = mapped_column(Integer, default=15)
    entry_reason: Mapped[str] = mapped_column(Text, default="")
    last_stop_check_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class OrderJournal(Base):
    __tablename__ = "order_journals"
    __table_args__ = (
        Index(
            "uq_order_mode_idem",
            "mode",
            "idempotency_key",
            unique=True,
            sqlite_where=text("idempotency_key != ''"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mode: Mapped[str] = mapped_column(String(16), index=True)
    market: Mapped[str] = mapped_column(String(8), default="KR", index=True)
    currency: Mapped[str] = mapped_column(String(8), default="KRW")
    order_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(64), default="", index=True)
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    name: Mapped[str] = mapped_column(String(64))
    side: Mapped[str] = mapped_column(String(8))  # BUY | SELL
    order_type: Mapped[str] = mapped_column(String(16), default="MARKET")
    quantity: Mapped[int] = mapped_column(Integer)
    price: Mapped[float] = mapped_column(Float)
    filled_quantity: Mapped[int] = mapped_column(Integer, default=0)
    filled_price: Mapped[float] = mapped_column(Float, default=0.0)
    fee_krw: Mapped[float] = mapped_column(Float, default=0.0)
    tax_krw: Mapped[float] = mapped_column(Float, default=0.0)
    realized_pnl_krw: Mapped[float] = mapped_column(Float, default=0.0)
    status: Mapped[str] = mapped_column(String(16), default="PENDING", index=True)
    applied_to_ledger: Mapped[bool] = mapped_column(Boolean, default=False)
    slippage_bps: Mapped[float] = mapped_column(Float, default=0.0)
    execution_assumption: Mapped[str] = mapped_column(Text, default="")
    reason: Mapped[str] = mapped_column(Text, default="")
    ai_provider: Mapped[str] = mapped_column(String(32), default="")
    eligible_after: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class CandidateDecision(Base):
    __tablename__ = "candidate_decisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mode: Mapped[str] = mapped_column(String(16), index=True)
    market: Mapped[str] = mapped_column(String(8), default="KR", index=True)
    currency: Mapped[str] = mapped_column(String(8), default="KRW")
    security_type: Mapped[str] = mapped_column(String(32), default="STOCK")
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    name: Mapped[str] = mapped_column(String(64))
    scan_source: Mapped[str] = mapped_column(String(32))  # VOLUME | SURGE | NEWS | HOLDING
    price: Mapped[float] = mapped_column(Float, default=0.0)
    change_pct: Mapped[float] = mapped_column(Float, default=0.0)
    alpha_score: Mapped[float] = mapped_column(Float, default=0.0)
    groq_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    final_decision: Mapped[str] = mapped_column(String(16), default="HOLD")  # BUY | HOLD | SELL | SKIP
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    funnel_stage: Mapped[str] = mapped_column(String(32), default="SCANNED")
    selection_status: Mapped[str] = mapped_column(String(16), default="EXCLUDED")  # SELECTED | EXCLUDED
    score_breakdown_json: Mapped[str] = mapped_column(Text, default="{}")
    data_source: Mapped[str] = mapped_column(String(64), default="")
    data_timestamp: Mapped[str] = mapped_column(String(64), default="")
    gemini_explanation_json: Mapped[str] = mapped_column(Text, default="{}")
    block_reason: Mapped[str] = mapped_column(String(256), default="")
    reasoning: Mapped[str] = mapped_column(Text, default="")
    ai_provider: Mapped[str] = mapped_column(String(32), default="")
    eligible_after: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class AITelemetry(Base):
    __tablename__ = "ai_telemetry"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(32), index=True)  # gemini | ollama | toss
    operation: Mapped[str] = mapped_column(String(64))
    model: Mapped[str] = mapped_column(String(64), default="")
    latency_ms: Mapped[float] = mapped_column(Float, default=0.0)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    success: Mapped[bool] = mapped_column(Boolean, default=True)
    fallback_used: Mapped[bool] = mapped_column(Boolean, default=False)
    error_message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class SystemLog(Base):
    __tablename__ = "system_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    level: Mapped[str] = mapped_column(String(16), index=True)  # INFO | WARN | ERROR | CRITICAL
    module: Mapped[str] = mapped_column(String(64), index=True)
    message: Mapped[str] = mapped_column(Text)
    details: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class RuntimeSetting(Base):
    __tablename__ = "runtime_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value_json: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class SettingHistory(Base):
    __tablename__ = "setting_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    setting_key: Mapped[str] = mapped_column(String(64), index=True)
    old_value_json: Mapped[str] = mapped_column(Text, default="{}")
    new_value_json: Mapped[str] = mapped_column(Text, default="{}")
    preset_name: Mapped[str] = mapped_column(String(64), default="")
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class SettingPreset(Base):
    __tablename__ = "setting_presets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    description: Mapped[str] = mapped_column(String(256), default="")
    config_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Report(Base):
    __tablename__ = "reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    report_type: Mapped[str] = mapped_column(String(32), index=True)  # DAILY_QUANT | MARKET_REVIEW | STOCK_24H
    symbol: Mapped[Optional[str]] = mapped_column(String(16), nullable=True, index=True)
    stock_name: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    title: Mapped[str] = mapped_column(String(256))
    content_md: Mapped[str] = mapped_column(Text)
    model_used: Mapped[str] = mapped_column(String(64), default="qwen3.5:9b")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
