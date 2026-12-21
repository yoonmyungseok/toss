from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import database
from app.models.trading import AccountSnapshot, OrderJournal


@pytest.mark.asyncio
async def test_init_db_migrates_legacy_schema_and_enforces_idempotency_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """구버전 SQLite 스키마에 init_db() 실행 시 누락 컬럼/인덱스가 추가되고 중복 키가 차단되는지 검증합니다."""
    legacy_db_path = tmp_path / "legacy_trader.db"

    # 1. 구버전 스키마 생성 (circuit_breaker_triggered, eligible_after, uq_order_mode_idem 누락)
    with sqlite3.connect(legacy_db_path) as conn:
        conn.execute(
            """
            CREATE TABLE account_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mode VARCHAR(16),
                date_str VARCHAR(10),
                cash_krw FLOAT DEFAULT 100000.0,
                stock_eval_krw FLOAT DEFAULT 0.0,
                total_equity_krw FLOAT DEFAULT 100000.0,
                daily_start_equity_krw FLOAT DEFAULT 100000.0,
                daily_pnl_krw FLOAT DEFAULT 0.0,
                daily_pnl_pct FLOAT DEFAULT 0.0,
                realized_pnl_krw FLOAT DEFAULT 0.0,
                win_count INTEGER DEFAULT 0,
                loss_count INTEGER DEFAULT 0,
                config_changed_marker BOOLEAN DEFAULT 0,
                created_at DATETIME
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE order_journals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mode VARCHAR(16),
                order_id VARCHAR(64) UNIQUE,
                symbol VARCHAR(16),
                name VARCHAR(64),
                side VARCHAR(8),
                order_type VARCHAR(16) DEFAULT 'MARKET',
                quantity INTEGER,
                price FLOAT,
                filled_quantity INTEGER DEFAULT 0,
                filled_price FLOAT DEFAULT 0.0,
                fee_krw FLOAT DEFAULT 0.0,
                tax_krw FLOAT DEFAULT 0.0,
                realized_pnl_krw FLOAT DEFAULT 0.0,
                status VARCHAR(16) DEFAULT 'PENDING',
                reason TEXT DEFAULT '',
                ai_provider VARCHAR(32) DEFAULT '',
                created_at DATETIME,
                updated_at DATETIME
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE candidate_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mode VARCHAR(16),
                symbol VARCHAR(16),
                name VARCHAR(64),
                scan_source VARCHAR(32),
                price FLOAT DEFAULT 0.0,
                change_pct FLOAT DEFAULT 0.0,
                alpha_score FLOAT DEFAULT 0.0,
                final_decision VARCHAR(16) DEFAULT 'HOLD',
                confidence FLOAT DEFAULT 0.0,
                funnel_stage VARCHAR(32) DEFAULT 'SCANNED',
                block_reason VARCHAR(256) DEFAULT '',
                reasoning TEXT DEFAULT '',
                ai_provider VARCHAR(32) DEFAULT '',
                created_at DATETIME
            );
            """
        )
        conn.commit()

    test_engine = create_async_engine(
        f"sqlite+aiosqlite:///{legacy_db_path}",
        echo=False,
        future=True,
        connect_args={"timeout": 30},
    )
    test_session_factory = async_sessionmaker(
        bind=test_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    monkeypatch.setattr(database, "engine", test_engine)
    monkeypatch.setattr(database, "AsyncSessionLocal", test_session_factory)

    try:
        # 2. init_db() 실행 -> 누락 컬럼 및 부분 유니크 인덱스 자동 마이그레이션
        await database.init_db()

        async with test_session_factory() as session:
            acct_cols = {
                row[1]
                for row in (await session.execute(text("PRAGMA table_info(account_snapshots);"))).fetchall()
            }
            order_cols = {
                row[1]
                for row in (await session.execute(text("PRAGMA table_info(order_journals);"))).fetchall()
            }
            candidate_cols = {
                row[1]
                for row in (await session.execute(text("PRAGMA table_info(candidate_decisions);"))).fetchall()
            }
            order_indexes = {
                row[1]: row[2]
                for row in (await session.execute(text("PRAGMA index_list(order_journals);"))).fetchall()
            }

            assert "circuit_breaker_triggered" in acct_cols
            assert "client_order_id" in order_cols
            assert "eligible_after" in order_cols
            assert "eligible_after" in candidate_cols
            assert "uq_order_mode_idem" in order_indexes
            assert order_indexes["uq_order_mode_idem"] == 1

            # 3. 기본값 및 신규 컬럼 저장 확인
            snapshot = AccountSnapshot(mode="paper", date_str="2026-12-12")
            session.add(snapshot)
            await session.commit()
            await session.refresh(snapshot)
            assert snapshot.circuit_breaker_triggered is False

            # 4. 빈 idempotency_key('') 다건 삽입 허용 확인 (부분 유니크 인덱스 조건)
            session.add(
                OrderJournal(
                    mode="paper",
                    order_id="ord-empty-1",
                    idempotency_key="",
                    symbol="005930",
                    name="삼성전자",
                    side="BUY",
                    quantity=1,
                    price=70000.0,
                )
            )
            session.add(
                OrderJournal(
                    mode="paper",
                    order_id="ord-empty-2",
                    idempotency_key="",
                    symbol="005930",
                    name="삼성전자",
                    side="BUY",
                    quantity=1,
                    price=70000.0,
                )
            )
            await session.commit()

            # 5. 서로 다른 mode에 동일 idempotency_key는 허용, 동일 (mode, idempotency_key)는 IntegrityError
            eligible_dt = datetime(2026, 12, 13, 0, 0, tzinfo=timezone.utc)
            session.add(
                OrderJournal(
                    mode="paper",
                    order_id="ord-idem-1",
                    idempotency_key="idem-key-001",
                    symbol="005930",
                    name="삼성전자",
                    side="BUY",
                    quantity=1,
                    price=70000.0,
                    eligible_after=eligible_dt,
                )
            )
            session.add(
                OrderJournal(
                    mode="live",
                    order_id="ord-idem-2",
                    idempotency_key="idem-key-001",
                    symbol="005930",
                    name="삼성전자",
                    side="BUY",
                    quantity=1,
                    price=70000.0,
                )
            )
            await session.commit()

            session.add(
                OrderJournal(
                    mode="paper",
                    order_id="ord-idem-dup",
                    idempotency_key="idem-key-001",
                    symbol="005930",
                    name="삼성전자",
                    side="BUY",
                    quantity=1,
                    price=70000.0,
                )
            )
            with pytest.raises(IntegrityError):
                await session.commit()
            await session.rollback()
    finally:
        await test_engine.dispose()
