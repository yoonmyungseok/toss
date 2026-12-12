from __future__ import annotations

import logging
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Optional

from app.config import settings

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"
_NOISY_ACCESS_PREFIXES = ("/assets/", "/health", "/favicon.ico")


class UvicornAccessNoiseFilter(logging.Filter):
    """정적 에셋 및 헬스체크의 정상(2xx/3xx) 액세스 로그 노이즈를 억제합니다."""

    def filter(self, record: logging.LogRecord) -> bool:
        path = ""
        status_code: Optional[int] = None

        if isinstance(record.args, tuple) and len(record.args) >= 5:
            path = str(record.args[2] or "")
            try:
                status_code = int(record.args[4])
            except (TypeError, ValueError):
                status_code = None
        else:
            msg = record.getMessage()
            if any(prefix in msg for prefix in _NOISY_ACCESS_PREFIXES):
                if " 200 " in msg or " 304 " in msg:
                    return False
            return True

        if status_code is not None and status_code >= 400:
            return True
        if any(path.startswith(prefix) for prefix in _NOISY_ACCESS_PREFIXES):
            return False
        return True


def _remove_managed_handlers(target_logger: logging.Logger) -> None:
    for handler in list(target_logger.handlers):
        if getattr(handler, "_toss_trader_handler", False):
            target_logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass


def setup_logging(
    log_dir: Optional[Path] = None,
    level: Optional[str] = None,
    backup_days: Optional[int] = None,
    to_console: Optional[bool] = None,
) -> Path:
    """일별 로테이션 파일 로거, uvicorn 타임스탬프 통합 및 노이즈 억제를 설정합니다."""
    target_dir = Path(log_dir) if log_dir is not None else settings.resolved_log_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    log_file = target_dir / "trader.log"

    level_name = (level or settings.LOG_LEVEL or "INFO").strip().upper()
    numeric_level = getattr(logging, level_name, logging.INFO)
    keep_days = max(1, int(backup_days if backup_days is not None else settings.LOG_BACKUP_DAYS))
    console_enabled = settings.LOG_TO_CONSOLE if to_console is None else bool(to_console)

    formatter = logging.Formatter(LOG_FORMAT, datefmt=LOG_DATEFMT)
    root_logger = logging.getLogger()
    _remove_managed_handlers(root_logger)
    root_logger.setLevel(numeric_level)

    file_handler = TimedRotatingFileHandler(
        filename=str(log_file),
        when="midnight",
        interval=1,
        backupCount=keep_days,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    file_handler.setLevel(numeric_level)
    setattr(file_handler, "_toss_trader_handler", True)
    root_logger.addHandler(file_handler)

    if console_enabled:
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        stream_handler.setLevel(numeric_level)
        setattr(stream_handler, "_toss_trader_handler", True)
        root_logger.addHandler(stream_handler)

    # uvicorn 로거를 루트 로거로 통합해 타임스탬프와 일별 로테이션을 동일하게 적용합니다.
    for uv_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uv_logger = logging.getLogger(uv_name)
        uv_logger.handlers.clear()
        uv_logger.propagate = True
        uv_logger.setLevel(numeric_level)

    access_logger = logging.getLogger("uvicorn.access")
    access_logger.filters = [f for f in access_logger.filters if not isinstance(f, UvicornAccessNoiseFilter)]
    access_logger.addFilter(UvicornAccessNoiseFilter())

    # 반복적인 정상 외부 HTTP/스케줄러 노이즈를 억제합니다.
    noisy_level = max(numeric_level, logging.WARNING)
    for noisy_name in ("httpx", "httpcore", "apscheduler.executors.default"):
        logging.getLogger(noisy_name).setLevel(noisy_level)

    return log_file
