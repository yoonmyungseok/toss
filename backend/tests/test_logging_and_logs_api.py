from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.api.routes import list_logs
from app.logging_config import UvicornAccessNoiseFilter, _remove_managed_handlers, setup_logging
from app.models.trading import SystemLog
from app.services.runtime_config import log_system, prune_old_system_logs


def test_setup_logging_creates_daily_rotating_handler_without_duplication(tmp_path: Path):
    root = logging.getLogger()
    try:
        log_path = setup_logging(log_dir=tmp_path, level="INFO", backup_days=14, to_console=False)
        setup_logging(log_dir=tmp_path, level="INFO", backup_days=14, to_console=False)

        assert log_path == tmp_path / "trader.log"
        managed = [h for h in root.handlers if getattr(h, "_toss_trader_handler", False)]
        assert len(managed) == 1
        assert isinstance(managed[0], TimedRotatingFileHandler)
        assert managed[0].backupCount == 14

        test_logger = logging.getLogger("toss_trader.test_rotation")
        test_logger.info("단일 기록 테스트 메시지")
        managed[0].flush()

        content = log_path.read_text(encoding="utf-8")
        assert content.count("단일 기록 테스트 메시지") == 1
    finally:
        _remove_managed_handlers(root)


def test_uvicorn_access_noise_filter():
    flt = UvicornAccessNoiseFilter()

    def _make_record(path: str, status: int) -> logging.LogRecord:
        return logging.LogRecord(
            name="uvicorn.access",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg='%s - "%s %s HTTP/%s" %d',
            args=("127.0.0.1:1234", "GET", path, "1.1", status),
            exc_info=None,
        )

    assert flt.filter(_make_record("/assets/index.js", 200)) is False
    assert flt.filter(_make_record("/health", 200)) is False
    assert flt.filter(_make_record("/assets/missing.js", 404)) is True
    assert flt.filter(_make_record("/api/dashboard/overview?mode=paper", 200)) is True


@pytest.mark.asyncio
async def test_log_system_logs_file_first_masks_secrets_and_survives_db_error(caplog):
    mock_db = AsyncMock()
    mock_db.add = lambda *_args, **_kwargs: None
    mock_db.commit = AsyncMock(side_effect=RuntimeError("database is locked"))
    mock_db.rollback = AsyncMock()

    with caplog.at_level(logging.INFO, logger="toss_trader"):
        await log_system(
            mock_db,
            "WARN",
            "auth",
            "토큰 오류 Bearer secret_token_123",
            "api_key=my_secret_key",
        )

    mock_db.rollback.assert_awaited_once()
    warn_records = [r for r in caplog.records if r.name == "toss_trader" and r.levelno == logging.WARNING]
    assert len(warn_records) == 1
    assert "secret_token_123" not in warn_records[0].message
    assert "my_secret_key" not in warn_records[0].message
    assert "[REDACTED]" in warn_records[0].message


@pytest.mark.asyncio
async def test_prune_old_system_logs_and_search_beyond_recent_100(db_session):
    now = datetime.now(timezone.utc)
    db_session.add(
        SystemLog(
            level="WARN",
            module="risk_guard",
            message="아주 오래된 서킷브레이커 로그",
            details="",
            created_at=now - timedelta(days=120),
        )
    )
    db_session.add(
        SystemLog(
            level="WARN",
            module="risk_guard",
            message="보관 대상 타겟 키워드 로그",
            details="target_needle",
            created_at=now - timedelta(days=5),
        )
    )
    for idx in range(105):
        db_session.add(
            SystemLog(
                level="INFO",
                module="system",
                message=f"일반 로그 {idx}",
                details="",
                created_at=now - timedelta(minutes=105 - idx),
            )
        )
    await db_session.commit()

    # 100건 밖의 오래된 매칭 로그도 DB 쿼리 필터로 검색되어야 함
    found = await list_logs(level=None, q="target_needle", limit=100, db=db_session)
    assert len(found) == 1
    assert found[0]["message"] == "보관 대상 타겟 키워드 로그"

    # 90일 이전 로그만 정리되고 5일 전 로그는 유지되어야 함
    deleted = await prune_old_system_logs(db_session, retention_days=90)
    assert deleted == 1
    remaining_old = await list_logs(level="WARN", q="아주 오래된", limit=100, db=db_session)
    assert remaining_old == []
    remaining_recent = await list_logs(level="WARN", q="target_needle", limit=100, db=db_session)
    assert len(remaining_recent) == 1
