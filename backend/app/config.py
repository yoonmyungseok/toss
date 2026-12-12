from __future__ import annotations

import ipaddress
from pathlib import Path
import sys
from typing import List, Optional, Sequence
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def is_loopback_host(host: str) -> bool:
    """IPv4/IPv6 루프백 주소(127.0.0.0/8, ::1) 또는 localhost 여부만 True로 판정합니다."""
    cleaned = (host or "").strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1].strip()
    if not cleaned:
        return False
    if cleaned.lower() == "localhost":
        return True
    try:
        ip_obj = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if ip_obj.is_loopback:
        return True
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped:
        return ip_obj.ipv4_mapped.is_loopback
    return False


def extract_cli_bind_hosts(argv: Optional[Sequence[str]] = None) -> List[str]:
    """uvicorn 등 실행 인자에서 --host 바인딩 주소를 추출합니다."""
    args = list(sys.argv[1:] if argv is None else argv)
    hosts: List[str] = []
    idx = 0
    while idx < len(args):
        arg = str(args[idx]).strip()
        if arg == "--host" and idx + 1 < len(args):
            hosts.append(str(args[idx + 1]).strip())
            idx += 2
            continue
        if arg.startswith("--host="):
            hosts.append(arg.split("=", 1)[1].strip())
        idx += 1
    return hosts


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 운용 모드 및 실거래 구조적 차단 가드
    # 기본값은 반드시 모의 운용(paper)이며, ALLOW_LIVE_TRADING=False일 때 실주문 API는 절대 호출되지 않습니다.
    TRADING_MODE: str = "paper"  # "paper" 전용 (실거래 차단)
    ALLOW_LIVE_TRADING: bool = False
    INITIAL_CAPITAL_KRW: float = 100_000.0
    INITIAL_CAPITAL_USD: float = 100.0

    # Toss Securities Open API
    TOSS_API_KEY: str = ""
    TOSS_API_SECRET: str = ""
    TOSS_API_BASE_URL: str = "https://openapi.tossinvest.com"
    TOSS_WS_URL: str = "wss://openapi.tossinvest.com/ws"

    # AI Providers
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-3.5-flash-lite"

    # Local LLM (Ollama)
    OLLAMA_BASE_URL: str = "http://localhost:11434"
    OLLAMA_MODEL: str = "qwen3.5:9b"
    LOCAL_LLM_ENABLED: bool = True
    LOCAL_LLM_TIMEOUT_SEC: float = 25.0
    LOCAL_LLM_NUM_CTX: int = 8192
    LOCAL_LLM_KEEP_ALIVE: str = "5m"

    # AI Routing & Telemetry
    ANALYSIS_24H_PREFER_LOCAL_LLM: bool = False
    AI_TELEMETRY_DIR: str = "data"

    # Telegram
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_CHAT_ID: str = ""

    # External APIs
    DART_API_KEY: str = ""

    # Database & Server
    DATABASE_URL: str = "sqlite+aiosqlite:///./toss_trader.db"
    HOST: str = "127.0.0.1"
    PORT: int = 8000
    DASHBOARD_AUTH_TOKEN: str = ""
    CORS_ORIGINS: str = "http://localhost:5173,http://127.0.0.1:5173"

    # Logging & Retention
    LOG_DIR: str = ""
    LOG_LEVEL: str = "INFO"
    LOG_BACKUP_DAYS: int = 30
    LOG_TO_CONSOLE: bool = True
    SYSTEM_LOG_RETENTION_DAYS: int = 90

    @model_validator(mode="after")
    def validate_security_guard(self) -> "Settings":
        host = (self.HOST or "").strip()
        token = (self.DASHBOARD_AUTH_TOKEN or "").strip()
        if not is_loopback_host(host) and not token:
            raise ValueError(
                f"비루프백 주소(HOST='{host}')로 외부 바인딩할 때는 반드시 DASHBOARD_AUTH_TOKEN을 설정해야 합니다 (Fail-Closed)."
            )
        return self

    def validate_runtime_bind_security(self, cli_argv: Optional[Sequence[str]] = None) -> None:
        """설정된 HOST와 실행 인자(--host) 모두에 대해 비루프백 무인증 바인딩을 차단합니다."""
        self.validate_security_guard()
        token = (self.DASHBOARD_AUTH_TOKEN or "").strip()
        if token:
            return
        for cli_host in extract_cli_bind_hosts(cli_argv):
            if not is_loopback_host(cli_host):
                raise ValueError(
                    f"실행 인자(--host '{cli_host}')로 비루프백 인터페이스에 바인딩할 때는 반드시 DASHBOARD_AUTH_TOKEN을 설정해야 합니다 (Fail-Closed)."
                )

    @property
    def cors_origin_list(self) -> List[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]

    @property
    def resolved_log_dir(self) -> Path:
        raw = (self.LOG_DIR or "").strip()
        if raw:
            p = Path(raw)
            return p if p.is_absolute() else (Path(__file__).resolve().parents[2] / p).resolve()
        return Path(__file__).resolve().parents[2] / "logs"


settings = Settings()
