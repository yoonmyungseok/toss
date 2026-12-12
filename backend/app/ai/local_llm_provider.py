from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional

import requests

from app.ai.base import (
    ProviderResult,
    parse_json_from_text,
    sanitize_error_code,
    strip_thinking_and_fences,
    truncate_prompt,
    validate_required_schema,
)
from app.ai.local_llm_telemetry import LocalLLMTelemetry

MAX_LOCAL_LLM_PROMPT_CHARS = 18000

# Global serialization lock to prevent concurrent Ollama inference from causing OOM/swap
_INFERENCE_SERIAL_LOCK = threading.Lock()


class LocalLLMProvider:
    """Requests-based Ollama /api/chat client (read-only observer & final fallback)."""

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:11434",
        model: str = "qwen3.5:9b",
        enabled: bool = True,
        num_ctx: int = 8192,
        keep_alive: str = "5m",
        default_timeout: float = 25.0,
        health_ttl_sec: float = 60.0,
        telemetry: Optional[LocalLLMTelemetry] = None,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.base_url = (base_url or "http://127.0.0.1:11434").rstrip("/")
        self.model = (model or "qwen3.5:9b").strip()
        self.enabled = enabled
        self.num_ctx = max(1024, int(num_ctx))
        self.keep_alive = keep_alive or "5m"
        self._default_timeout = float(default_timeout)
        self._health_ttl_sec = float(health_ttl_sec)
        self.telemetry = telemetry or LocalLLMTelemetry()
        self._session = session or requests.Session()

        self._health_lock = threading.Lock()
        self._cached_available: Optional[bool] = None
        self._cached_at: float = 0.0

    def is_available(self, *, force: bool = False) -> bool:
        """Check /api/tags (1.5s timeout) and cache availability for health_ttl_sec (default 60s)."""
        if not self.enabled:
            return False

        now = time.monotonic()
        with self._health_lock:
            if not force and self._cached_available is not None and (now - self._cached_at) < self._health_ttl_sec:
                return self._cached_available

        available = False
        try:
            resp = self._session.get(f"{self.base_url}/api/tags", timeout=1.5)
            if resp.status_code == 200:
                data = resp.json()
                models = data.get("models") or []
                if len(models) > 0:
                    installed_names = {str(m.get("name", "")).strip() for m in models if isinstance(m, dict)}
                    if self.model in installed_names:
                        available = True
                    elif ":" not in self.model and f"{self.model}:latest" in installed_names:
                        available = True
        except Exception:
            available = False

        with self._health_lock:
            self._cached_available = available
            self._cached_at = time.monotonic()
        return available

    def invalidate_health_cache(self) -> None:
        with self._health_lock:
            self._cached_available = None
            self._cached_at = 0.0

    def _call_chat(
        self,
        prompt: str,
        *,
        system_prompt: str = "",
        task: str = "report",
        json_mode: bool = False,
        schema: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> ProviderResult:
        if not self.enabled:
            return ProviderResult(
                provider="ollama",
                model=self.model,
                error_kind="unavailable",
                error_code="LOCAL_LLM_DISABLED",
            )

        if not self.is_available():
            return ProviderResult(
                provider="ollama",
                model=self.model,
                error_kind="unavailable",
                error_code="OLLAMA_UNAVAILABLE",
            )

        req_timeout = float(timeout or self._default_timeout)
        trimmed_prompt = truncate_prompt(prompt, MAX_LOCAL_LLM_PROMPT_CHARS)
        messages: List[Dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": truncate_prompt(system_prompt, 4000)})
        messages.append({"role": "user", "content": trimmed_prompt})

        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "think": False,
            "keep_alive": self.keep_alive,
            "options": {
                "num_ctx": self.num_ctx,
            },
        }
        if json_mode:
            payload["format"] = "json"

        url = f"{self.base_url}/api/chat"
        prompt_chars = len(trimmed_prompt) + len(system_prompt or "")

        with _INFERENCE_SERIAL_LOCK:
            inf_start = time.perf_counter()
            try:
                resp = self._session.post(url, json=payload, timeout=req_timeout)
                inf_latency = time.perf_counter() - inf_start
            except requests.Timeout:
                inf_latency = time.perf_counter() - inf_start
                self.telemetry.record_call(
                    task=task,
                    success=False,
                    inference_latency_sec=inf_latency,
                    prompt_chars=prompt_chars,
                    error_kind="timeout",
                )
                return ProviderResult(
                    provider="ollama",
                    model=self.model,
                    error_kind="timeout",
                    error_code="TIMEOUT",
                    latency_sec=inf_latency,
                )
            except requests.RequestException:
                inf_latency = time.perf_counter() - inf_start
                self.invalidate_health_cache()
                self.telemetry.record_call(
                    task=task,
                    success=False,
                    inference_latency_sec=inf_latency,
                    prompt_chars=prompt_chars,
                    error_kind="network_error",
                )
                return ProviderResult(
                    provider="ollama",
                    model=self.model,
                    error_kind="network_error",
                    error_code="REQUEST_ERROR",
                    latency_sec=inf_latency,
                )

        if resp.status_code != 200:
            self.telemetry.record_call(
                task=task,
                success=False,
                inference_latency_sec=inf_latency,
                prompt_chars=prompt_chars,
                error_kind="http_error",
            )
            return ProviderResult(
                provider="ollama",
                model=self.model,
                error_kind="http_error",
                status_code=resp.status_code,
                error_code=sanitize_error_code(resp.text, resp.status_code),
                latency_sec=inf_latency,
            )

        try:
            data = resp.json()
            raw_text = str(data.get("message", {}).get("content", ""))
        except Exception:
            self.telemetry.record_call(
                task=task,
                success=False,
                inference_latency_sec=inf_latency,
                prompt_chars=prompt_chars,
                error_kind="parse_error",
            )
            return ProviderResult(
                provider="ollama",
                model=self.model,
                error_kind="parse_error",
                status_code=200,
                error_code="INVALID_RESPONSE",
                latency_sec=inf_latency,
            )

        p_tok = int(data.get("prompt_eval_count", 0) or 0)
        c_tok = int(data.get("eval_count", 0) or 0)
        cleaned_text = strip_thinking_and_fences(raw_text)

        if not json_mode:
            self.telemetry.record_call(
                task=task,
                success=True,
                inference_latency_sec=inf_latency,
                prompt_chars=prompt_chars,
                response_chars=len(cleaned_text),
            )
            return ProviderResult(
                provider="ollama",
                value=cleaned_text,
                model=self.model,
                status_code=200,
                latency_sec=inf_latency,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
            )

        parsed = parse_json_from_text(raw_text)
        if parsed is None:
            self.telemetry.record_call(
                task=task,
                success=False,
                inference_latency_sec=inf_latency,
                prompt_chars=prompt_chars,
                response_chars=len(cleaned_text),
                error_kind="parse_error",
            )
            return ProviderResult(
                provider="ollama",
                model=self.model,
                error_kind="parse_error",
                status_code=200,
                error_code="INVALID_JSON",
                latency_sec=inf_latency,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
            )

        schema_err = validate_required_schema(parsed, schema)
        if schema_err:
            self.telemetry.record_call(
                task=task,
                success=False,
                inference_latency_sec=inf_latency,
                prompt_chars=prompt_chars,
                response_chars=len(cleaned_text),
                error_kind="schema_error",
            )
            return ProviderResult(
                provider="ollama",
                model=self.model,
                error_kind="schema_error",
                status_code=200,
                error_code=schema_err,
                latency_sec=inf_latency,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
            )

        self.telemetry.record_call(
            task=task,
            success=True,
            inference_latency_sec=inf_latency,
            prompt_chars=prompt_chars,
            response_chars=len(cleaned_text),
        )
        return ProviderResult(
            provider="ollama",
            value=parsed,
            model=self.model,
            status_code=200,
            latency_sec=inf_latency,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
        )

    def generate_json(
        self,
        prompt: str,
        *,
        system_prompt: str = "",
        schema: Optional[Dict[str, Any]] = None,
        task: str = "report",
        timeout: Optional[float] = None,
    ) -> ProviderResult:
        return self._call_chat(
            prompt,
            system_prompt=system_prompt,
            task=task,
            json_mode=True,
            schema=schema,
            timeout=timeout,
        )

    def generate_text(
        self,
        prompt: str,
        *,
        system_prompt: str = "",
        task: str = "report",
        timeout: Optional[float] = None,
    ) -> ProviderResult:
        return self._call_chat(
            prompt,
            system_prompt=system_prompt,
            task=task,
            json_mode=False,
            schema=None,
            timeout=timeout,
        )
