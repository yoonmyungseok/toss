from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import AsyncGenerator

_SESSION_TMP_DB = Path(tempfile.gettempdir()) / f"toss_trader_pytest_{os.getpid()}.db"
os.environ.setdefault("HOST", "127.0.0.1")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_SESSION_TMP_DB}"

import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app import database as app_database
from app.database import Base, _migrate_missing_columns
from app.models import trading  # noqa: F401


@pytest.fixture(scope="session", autouse=True)
def _cleanup_session_temp_db():
    """세션 종료 시 pytest 프로세스용 임시 DB 파일을 정리합니다."""
    try:
        yield
    finally:
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{_SESSION_TMP_DB}{suffix}")
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass


@pytest.fixture(autouse=True)
def _isolate_global_db_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """모든 테스트에서 전역 database.engine/AsyncSessionLocal이 운영 DB를 가리키지 않도록 격리합니다."""
    isolated_path = tmp_path / "isolated_global.db"
    isolated_engine = create_async_engine(
        f"sqlite+aiosqlite:///{isolated_path}",
        echo=False,
        future=True,
        connect_args={"timeout": 30},
    )
    isolated_factory = async_sessionmaker(
        bind=isolated_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    monkeypatch.setattr(app_database, "engine", isolated_engine)
    monkeypatch.setattr(app_database, "AsyncSessionLocal", isolated_factory)
    yield
    isolated_engine.sync_engine.dispose()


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
