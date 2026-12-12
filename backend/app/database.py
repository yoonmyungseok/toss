from __future__ import annotations

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import settings


class Base(DeclarativeBase):
    pass


engine = create_async_engine(
    settings.DATABASE_URL,
    echo=False,
    future=True,
    connect_args={"timeout": 30},
)


@event.listens_for(engine.sync_engine, "connect")
def _set_sqlite_pragma(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL;")
    cursor.execute("PRAGMA synchronous=NORMAL;")
    cursor.execute("PRAGMA foreign_keys=ON;")
    cursor.close()


AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


def _migrate_missing_columns(sync_conn) -> None:
    """기존 SQLite DB와의 호환성을 위해 새로 추가된 컬럼이 없으면 안전하게 추가합니다."""
    migrations = {
        "account_snapshots": [
            ("cash_usd", "FLOAT DEFAULT 100.0"),
            ("stock_eval_usd", "FLOAT DEFAULT 0.0"),
            ("total_equity_usd", "FLOAT DEFAULT 100.0"),
            ("fx_rate_krw_per_usd", "FLOAT DEFAULT 1350.0"),
            ("fx_updated_at", "DATETIME"),
            ("circuit_breaker_triggered", "BOOLEAN DEFAULT 0"),
        ],
        "positions": [
            ("market", "VARCHAR(8) DEFAULT 'KR'"),
            ("currency", "VARCHAR(8) DEFAULT 'KRW'"),
            ("security_type", "VARCHAR(32) DEFAULT 'STOCK'"),
            ("max_holding_days", "INTEGER DEFAULT 15"),
        ],
        "order_journals": [
            ("market", "VARCHAR(8) DEFAULT 'KR'"),
            ("currency", "VARCHAR(8) DEFAULT 'KRW'"),
            ("idempotency_key", "VARCHAR(64) DEFAULT ''"),
            ("applied_to_ledger", "BOOLEAN DEFAULT 0"),
            ("slippage_bps", "FLOAT DEFAULT 0.0"),
            ("execution_assumption", "TEXT DEFAULT ''"),
            ("eligible_after", "DATETIME"),
        ],
        "candidate_decisions": [
            ("market", "VARCHAR(8) DEFAULT 'KR'"),
            ("currency", "VARCHAR(8) DEFAULT 'KRW'"),
            ("security_type", "VARCHAR(32) DEFAULT 'STOCK'"),
            ("selection_status", "VARCHAR(16) DEFAULT 'EXCLUDED'"),
            ("score_breakdown_json", "TEXT DEFAULT '{}'"),
            ("data_source", "VARCHAR(64) DEFAULT ''"),
            ("data_timestamp", "VARCHAR(64) DEFAULT ''"),
            ("gemini_explanation_json", "TEXT DEFAULT '{}'"),
            ("eligible_after", "DATETIME"),
        ],
    }
    for table, cols in migrations.items():
        rows = sync_conn.exec_driver_sql(f"PRAGMA table_info({table});").fetchall()
        existing = {row[1] for row in rows}
        for col_name, col_def in cols:
            if col_name not in existing:
                sync_conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def};")

    sync_conn.exec_driver_sql(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_order_mode_idem "
        "ON order_journals(mode, idempotency_key) "
        "WHERE idempotency_key != '';"
    )


async def init_db() -> None:
    from app.models import trading  # noqa: F401

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_migrate_missing_columns)


async def get_db():
    async with AsyncSessionLocal() as session:
        yield session
