from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Optional

import pytz

_PT_TZ = pytz.timezone("America/Los_Angeles")

BUCKET_DAILY_LIMITS: Dict[str, int] = {
    "flash-lite": 500,
    "flash": 20,
}

SAFETY_THRESHOLD_RATIO = 0.95
EMERGENCY_THRESHOLD_RATIO = 0.98


def model_bucket(model: str) -> str:
    """Map Gemini model name to its RPD quota bucket."""
    low = (model or "").lower()
    if "flash-lite" in low:
        return "flash-lite"
    return "flash"


def seconds_until_pt_midnight(now: Optional[datetime] = None) -> float:
    """Return seconds remaining until next US Pacific Time midnight (16:00 KST)."""
    cur_pt = (now or datetime.now(_PT_TZ)).astimezone(_PT_TZ)
    next_midnight = (cur_pt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(60.0, (next_midnight - cur_pt).total_seconds())


class GeminiTelemetry:
    """Tracks daily Gemini RPD buckets with PT midnight reset and 95%/98% safety gates."""

    def __init__(self, file_path: Optional[Path] = None) -> None:
        self._lock = threading.Lock()
        self._file_path = file_path or Path("data/gemini_usage_daily.json")
        self._state: Dict[str, Any] = self._load_or_init()

    @staticmethod
    def _current_pt_date() -> str:
        return datetime.now(_PT_TZ).strftime("%Y-%m-%d")

    def _empty_state(self, pt_date: str) -> Dict[str, Any]:
        return {
            "pt_date": pt_date,
            "buckets": {
                "flash-lite": {"calls": 0, "success": 0, "errors": 0, "limit": BUCKET_DAILY_LIMITS["flash-lite"]},
                "flash": {"calls": 0, "success": 0, "errors": 0, "limit": BUCKET_DAILY_LIMITS["flash"]},
            },
            "models": {},
            "prompt_tokens": 0,
            "completion_tokens": 0,
        }

    def _load_or_init(self) -> Dict[str, Any]:
        today = self._current_pt_date()
        if self._file_path.exists():
            try:
                data = json.loads(self._file_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("pt_date") == today:
                    return data
            except Exception:
                pass
        return self._empty_state(today)

    def _ensure_today_locked(self) -> None:
        today = self._current_pt_date()
        if self._state.get("pt_date") != today:
            self._state = self._empty_state(today)

    def _persist_locked(self) -> None:
        try:
            self._file_path.parent.mkdir(parents=True, exist_ok=True)
            self._file_path.write_text(json.dumps(self._state, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def can_call_model_safety(self, model: str) -> bool:
        """Normal calls are blocked at 95% of bucket RPD to preserve emergency headroom."""
        return self._can_call(model, SAFETY_THRESHOLD_RATIO)

    def can_call_model_emergency(self, model: str) -> bool:
        """Emergency liquidation/safety calls are allowed up to 98% of bucket RPD."""
        return self._can_call(model, EMERGENCY_THRESHOLD_RATIO)

    def _can_call(self, model: str, ratio: float) -> bool:
        bucket = model_bucket(model)
        with self._lock:
            self._ensure_today_locked()
            b_info = self._state["buckets"].setdefault(
                bucket, {"calls": 0, "success": 0, "errors": 0, "limit": BUCKET_DAILY_LIMITS.get(bucket, 20)}
            )
            limit = int(b_info.get("limit", BUCKET_DAILY_LIMITS.get(bucket, 20)))
            used = int(b_info.get("calls", 0))
            return used < int(limit * ratio)

    def record_call(
        self,
        model: str,
        *,
        success: bool,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
    ) -> None:
        bucket = model_bucket(model)
        with self._lock:
            self._ensure_today_locked()
            b_info = self._state["buckets"].setdefault(
                bucket, {"calls": 0, "success": 0, "errors": 0, "limit": BUCKET_DAILY_LIMITS.get(bucket, 20)}
            )
            b_info["calls"] = int(b_info.get("calls", 0)) + 1
            if success:
                b_info["success"] = int(b_info.get("success", 0)) + 1
            else:
                b_info["errors"] = int(b_info.get("errors", 0)) + 1

            m_info = self._state["models"].setdefault(model, {"calls": 0, "success": 0, "errors": 0})
            m_info["calls"] = int(m_info.get("calls", 0)) + 1
            if success:
                m_info["success"] = int(m_info.get("success", 0)) + 1
            else:
                m_info["errors"] = int(m_info.get("errors", 0)) + 1

            self._state["prompt_tokens"] = int(self._state.get("prompt_tokens", 0)) + max(0, prompt_tokens)
            self._state["completion_tokens"] = int(self._state.get("completion_tokens", 0)) + max(0, completion_tokens)
            self._persist_locked()

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            self._ensure_today_locked()
            return json.loads(json.dumps(self._state))
