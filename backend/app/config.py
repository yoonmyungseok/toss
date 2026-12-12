from __future__ import annotations

from pathlib import Path
from typing import List
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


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
        if host in {"0.0.0.0", "::"} and not token:
            raise ValueError(
                "HOST='0.0.0.0'으로 외부 바인딩할 때는 반드시 DASHBOARD_AUTH_TOKEN을 설정해야 합니다 (Fail-Closed)."
            )
        return self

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
