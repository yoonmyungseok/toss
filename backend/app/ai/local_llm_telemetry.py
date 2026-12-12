from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

import pytz

_KST_TZ = pytz.timezone("Asia/Seoul")


class LocalLLMTelemetry:
    """Tracks daily local Ollama usage with KST midnight reset and inference-only latency."""

    def __init__(self, file_path: Optional[Path] = None) -> None:
        self._lock = threading.Lock()
        self._file_path = file_path or Path("data/local_llm_usage_daily.json")
        self._state: Dict[str, Any] = self._load_or_init()

    @staticmethod
    def _current_kst_date() -> str:
        return datetime.now(_KST_TZ).strftime("%Y-%m-%d")

    def _empty_state(self, kst_date: str) -> Dict[str, Any]:
        return {
            "kst_date": kst_date,
            "tasks": {},
            "error_kinds": {},
            "prompt_chars": 0,
            "response_chars": 0,
        }

    def _load_or_init(self) -> Dict[str, Any]:
        today = self._current_kst_date()
        if self._file_path.exists():
            try:
                data = json.loads(self._file_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("kst_date") == today:
                    return data
            except Exception:
                pass
        return self._empty_state(today)

    def _ensure_today_locked(self) -> None:
        today = self._current_kst_date()
        if self._state.get("kst_date") != today:
            self._state = self._empty_state(today)

    def _persist_locked(self) -> None:
        try:
            self._file_path.parent.mkdir(parents=True, exist_ok=True)
            self._file_path.write_text(json.dumps(self._state, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def record_call(
        self,
        *,
        task: str,
        success: bool,
        inference_latency_sec: float,
        prompt_chars: int = 0,
        response_chars: int = 0,
        error_kind: str = "",
    ) -> None:
        with self._lock:
            self._ensure_today_locked()
            t_info = self._state["tasks"].setdefault(
                task,
                {
                    "calls": 0,
                    "success": 0,
                    "errors": 0,
                    "avg_latency_sec": 0.0,
                    "max_latency_sec": 0.0,
                },
            )
            prev_calls = int(t_info["calls"])
            new_calls = prev_calls + 1
            t_info["calls"] = new_calls
            if success:
                t_info["success"] = int(t_info["success"]) + 1
            else:
                t_info["errors"] = int(t_info["errors"]) + 1
                if error_kind:
                    ek = self._state["error_kinds"]
                    ek[error_kind] = int(ek.get(error_kind, 0)) + 1

            t_info["avg_latency_sec"] = round(
                ((float(t_info["avg_latency_sec"]) * prev_calls) + inference_latency_sec) / new_calls, 4
            )
            t_info["max_latency_sec"] = round(max(float(t_info["max_latency_sec"]), inference_latency_sec), 4)

            self._state["prompt_chars"] = int(self._state.get("prompt_chars", 0)) + max(0, prompt_chars)
            self._state["response_chars"] = int(self._state.get("response_chars", 0)) + max(0, response_chars)
            self._persist_locked()

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            self._ensure_today_locked()
            return json.loads(json.dumps(self._state))
