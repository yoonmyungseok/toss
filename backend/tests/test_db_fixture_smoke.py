from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.models.trading import AccountSnapshot


@pytest.mark.asyncio
async def test_temp_sqlite_file_fixture_persists_across_sessions(
    temp_db_path: Path,
    async_engine: AsyncEngine,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """tmp_path 기반 임시 파일 SQLite 엔진과 독립 AsyncSession 팩토리 동작을 검증합니다."""
    assert temp_db_path.name == "test_trader.db"
    assert temp_db_path.exists()
    assert async_engine.url.database == str(temp_db_path)
    assert ":memory:" not in str(async_engine.url)

    async with async_session_factory() as writer_session:
        writer_session.add(
            AccountSnapshot(
                mode="paper",
                date_str="2026-12-12",
                cash_krw=100_000.0,
                total_equity_krw=100_000.0,
            )
        )
        await writer_session.commit()

    async with async_session_factory() as reader_session:
        result = await reader_session.execute(
            select(AccountSnapshot).where(AccountSnapshot.date_str == "2026-12-12")
        )
        snapshot = result.scalar_one()
        assert snapshot.mode == "paper"
        assert snapshot.cash_krw == 100_000.0


@pytest.mark.asyncio
async def test_db_session_fixture_wal_and_query(db_session: AsyncSession) -> None:
    """db_session fixture가 WAL 모드로 정상 쿼리되는지 검증합니다."""
    journal_mode = (await db_session.execute(text("PRAGMA journal_mode;"))).scalar_one()
    assert str(journal_mode).lower() == "wal"
    ping = (await db_session.execute(text("SELECT 1;"))).scalar_one()
    assert ping == 1


@pytest.mark.asyncio
async def test_production_db_access_is_blocked_during_tests(tmp_path: Path) -> None:
    """테스트 실행 중 운영 DB(toss_trader.db)에 연결·초기화하려 하면 즉시 실패하는지 검증합니다."""
    from sqlalchemy.ext.asyncio import create_async_engine

    from app import database as app_database
    from app.config import settings

    assert Path(str(app_database.engine.url.database or "")).name != "toss_trader.db"
    assert Path(settings.DATABASE_URL.replace("sqlite+aiosqlite:///", "")).name != "toss_trader.db"

    prod_like_engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'toss_trader.db'}")
    try:
        with pytest.raises(RuntimeError, match="운영 DB"):
            await app_database.init_db(prod_like_engine)
    finally:
        await prod_like_engine.dispose()
