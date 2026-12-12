from __future__ import annotations

import os
from pathlib import Path
from typing import AsyncGenerator

os.environ.setdefault("HOST", "127.0.0.1")

import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.database import Base, _migrate_missing_columns
from app.models import trading  # noqa: F401


@pytest.fixture
def temp_db_path(tmp_path: Path) -> Path:
    """테스트마다 격리된 임시 파일 SQLite 경로를 반환합니다."""
    return tmp_path / "test_trader.db"


@pytest_asyncio.fixture
async def async_engine(temp_db_path: Path) -> AsyncGenerator[AsyncEngine, None]:
    """tmp_path 기반 임시 파일 SQLite 비동기 엔진을 생성하고 스키마를 초기화합니다."""
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{temp_db_path}",
        echo=False,
        future=True,
        connect_args={"timeout": 30},
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_migrate_missing_columns)

    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
def async_session_factory(async_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """임시 파일 SQLite 엔진에 바인딩된 독립 AsyncSession 팩토리를 반환합니다."""
    return async_sessionmaker(
        bind=async_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )


@pytest_asyncio.fixture
async def db_session(
    async_session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[AsyncSession, None]:
    """단일 테스트용 AsyncSession을 제공합니다."""
    async with async_session_factory() as session:
        yield session
