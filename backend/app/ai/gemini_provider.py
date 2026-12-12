from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, List, Optional, Set

import requests

from app.ai.base import (
    ProviderResult,
    parse_json_from_text,
    sanitize_error_code,
    validate_required_schema,
)
from app.ai.gemini_telemetry import GeminiTelemetry, seconds_until_pt_midnight

py_logger = logging.getLogger("toss_trader")

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"

TRADING_MODELS: List[str] = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-4-hydrogen",
]

MACRO_FALLBACK_MODELS: List[str] = [
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-4-hydrogen",
]

BRIEFING_FALLBACK_MODELS: List[str] = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]

ALLOWED_GEMINI_MODELS: Set[str] = set(TRADING_MODELS) | set(MACRO_FALLBACK_MODELS) | set(BRIEFING_FALLBACK_MODELS) | {
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
}


def _thinking_config_for(model: str) -> Optional[Dict[str, Any]]:
    low = (model or "").lower()
    if "gemini-4" in low or "hydrogen" in low:
        return {"thinkingLevel": "low"}
    if "3.7" in low or "thinking" in low or "2.5" in low:
        return {"thinkingBudget": 0}
    return None


def _is_daily_quota_429(resp_text: str) -> bool:
    low = (resp_text or "").lower()
    return any(tok in low for tok in ("per_day", "perday", "daily", "rpd", "quota_exceeded", "limit: 0"))


class GeminiProvider:
    """Requests-based Google Gemini REST client with quota guard, cooldowns, and purpose routing."""

    def __init__(
        self,
        api_key: str,
        *,
        preferred_model: str = "",
        telemetry: Optional[GeminiTelemetry] = None,
        default_timeout: float = 20.0,
        session: Optional[requests.Session] = None,
    ) -> None:
        self._api_key = (api_key or "").strip()
        self._preferred_model = (preferred_model or "").strip()
        self.telemetry = telemetry or GeminiTelemetry()
        self._default_timeout = default_timeout
        self._session = session or requests.Session()

        self._lock = threading.Lock()
        self._cooldown_until: Dict[str, float] = {}
        self._blacklisted_models: Set[str] = set()
        self._discovered_models: Optional[Set[str]] = None

    @property
    def is_configured(self) -> bool:
        return bool(self._api_key and not self._api_key.startswith("your_"))

    def _discover_available_models(self) -> Optional[Set[str]]:
        with self._lock:
            if self._discovered_models is not None:
                return self._discovered_models

        if not self.is_configured:
            return None

        try:
            resp = self._session.get(
                f"{GEMINI_API_BASE}/models",
                headers={"x-goog-api-key": self._api_key},
                timeout=3.0,
            )
            if resp.status_code != 200:
                return None
            payload = resp.json()
            supported: Set[str] = set()
            for item in payload.get("models", []):
                methods = item.get("supportedGenerationMethods") or []
                if "generateContent" not in methods:
                    continue
                name = str(item.get("name", "")).removeprefix("models/")
                if name and name in ALLOWED_GEMINI_MODELS:
                    supported.add(name)
            with self._lock:
                self._discovered_models = supported
            return supported
        except Exception:
            return None

    def models_for(self, purpose: str = "trading") -> List[str]:
        if purpose == "macro":
            base = list(MACRO_FALLBACK_MODELS)
        elif purpose == "briefing":
            base = list(BRIEFING_FALLBACK_MODELS)
        else:
            base = list(TRADING_MODELS)

        if self._preferred_model and self._preferred_model not in base and self._preferred_model in ALLOWED_GEMINI_MODELS:
            base.insert(0, self._preferred_model)

        discovered = self._discover_available_models()
        if discovered:
            filtered = [m for m in base if m in discovered]
            if filtered:
                return filtered
        return base

    def _is_in_cooldown(self, model: str) -> bool:
        now = time.monotonic()
        with self._lock:
            if model in self._blacklisted_models:
                return True
            until = self._cooldown_until.get(model, 0.0)
            return now < until

    def _set_cooldown(self, model: str, seconds: float, *, blacklist: bool = False) -> None:
        with self._lock:
            if blacklist:
                self._blacklisted_models.add(model)
            self._cooldown_until[model] = max(self._cooldown_until.get(model, 0.0), time.monotonic() + seconds)

    def _build_payload(
        self,
        prompt: str,
        system_prompt: str,
        model: str,
        *,
        json_mode: bool,
        include_thinking: bool,
    ) -> Dict[str, Any]:
        gen_cfg: Dict[str, Any] = {"temperature": 0.2, "maxOutputTokens": 2048}
        if json_mode:
            gen_cfg["responseMimeType"] = "application/json"
        if include_thinking:
            t_cfg = _thinking_config_for(model)
            if t_cfg:
                gen_cfg["thinkingConfig"] = t_cfg

        body: Dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": gen_cfg,
        }
        if system_prompt:
            body["systemInstruction"] = {"parts": [{"text": system_prompt}]}
        return body

    def _call_single_model(
        self,
        model: str,
        prompt: str,
        system_prompt: str,
        *,
        json_mode: bool,
        timeout: float,
    ) -> ProviderResult:
        url = f"{GEMINI_API_BASE}/models/{model}:generateContent"
        headers = {
            "x-goog-api-key": self._api_key,
            "Content-Type": "application/json",
        }

        include_thinking = _thinking_config_for(model) is not None
        for attempt in range(2):
            body = self._build_payload(
                prompt,
                system_prompt,
                model,
                json_mode=json_mode,
                include_thinking=include_thinking,
            )
            start = time.perf_counter()
            try:
                resp = self._session.post(url, headers=headers, json=body, timeout=timeout)
                latency = time.perf_counter() - start
            except requests.Timeout:
                latency = time.perf_counter() - start
                self._set_cooldown(model, 600.0)
                self.telemetry.record_call(model, success=False)
                return ProviderResult(
                    provider="gemini",
                    model=model,
                    error_kind="timeout",
                    error_code="TIMEOUT",
                    latency_sec=latency,
                )
            except requests.RequestException:
                latency = time.perf_counter() - start
                self.telemetry.record_call(model, success=False)
                return ProviderResult(
                    provider="gemini",
                    model=model,
                    error_kind="network_error",
                    error_code="REQUEST_ERROR",
                    latency_sec=latency,
                )

            if resp.status_code == 400 and include_thinking and attempt == 0:
                include_thinking = False
                py_logger.info("Gemini %s HTTP 400 with thinkingConfig; retrying once without thinkingConfig", model)
                continue

            if resp.status_code == 429:
                if _is_daily_quota_429(resp.text):
                    self._set_cooldown(model, seconds_until_pt_midnight())
                else:
                    retry_after = resp.headers.get("Retry-After", "")
                    try:
                        cd = max(10.0, float(retry_after))
                    except Exception:
                        cd = 300.0
                    self._set_cooldown(model, cd)
                self.telemetry.record_call(model, success=False)
                return ProviderResult(
                    provider="gemini",
                    model=model,
                    error_kind="rate_limit",
                    status_code=429,
                    error_code=sanitize_error_code(resp.text, 429),
                    latency_sec=latency,
                )

            if resp.status_code == 404:
                self._set_cooldown(model, 86400.0, blacklist=True)
                self.telemetry.record_call(model, success=False)
                return ProviderResult(
                    provider="gemini",
                    model=model,
                    error_kind="http_error",
                    status_code=404,
                    error_code=sanitize_error_code(resp.text, 404),
                    latency_sec=latency,
                )

            if resp.status_code in (500, 502, 503, 504):
                self._set_cooldown(model, 300.0)
                self.telemetry.record_call(model, success=False)
                return ProviderResult(
                    provider="gemini",
                    model=model,
                    error_kind="http_error",
                    status_code=resp.status_code,
                    error_code=sanitize_error_code(resp.text, resp.status_code),
                    latency_sec=latency,
                )

            if resp.status_code != 200:
                self.telemetry.record_call(model, success=False)
                return ProviderResult(
                    provider="gemini",
                    model=model,
                    error_kind="http_error",
                    status_code=resp.status_code,
                    error_code=sanitize_error_code(resp.text, resp.status_code),
                    latency_sec=latency,
                )

            try:
                data = resp.json()
                candidates = data.get("candidates") or []
                text = candidates[0]["content"]["parts"][0]["text"]
            except Exception:
                self.telemetry.record_call(model, success=False)
                return ProviderResult(
                    provider="gemini",
                    model=model,
                    error_kind="parse_error",
                    status_code=200,
                    error_code="EMPTY_CANDIDATES",
                    latency_sec=latency,
                )

            meta = data.get("usageMetadata") or {}
            p_tok = int(meta.get("promptTokenCount", 0) or 0)
            c_tok = int(meta.get("candidatesTokenCount", 0) or 0)
            self.telemetry.record_call(model, success=True, prompt_tokens=p_tok, completion_tokens=c_tok)
            return ProviderResult(
                provider="gemini",
                value=text,
                model=model,
                latency_sec=latency,
                status_code=200,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
            )

        return ProviderResult(provider="gemini", model=model, error_kind="http_error", error_code="RETRY_EXHAUSTED")

    def _run_with_routing(
        self,
        prompt: str,
        *,
        system_prompt: str = "",
        purpose: str = "trading",
        json_mode: bool = True,
        schema: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        emergency: bool = False,
    ) -> ProviderResult:
        if not self.is_configured:
            return ProviderResult(provider="gemini", error_kind="not_configured", error_code="GEMINI_API_KEY_MISSING")

        req_timeout = float(timeout or self._default_timeout)
        budget = max(req_timeout * 3.5, 28.0) if purpose == "macro" else max(req_timeout * 2.0, 22.0)
        deadline = time.monotonic() + budget

        last_err = ProviderResult(provider="gemini", error_kind="quota_guard", error_code="NO_ELIGIBLE_MODEL")
        for model in self.models_for(purpose):
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                return ProviderResult(
                    provider="gemini",
                    model=last_err.model,
                    error_kind="deadline_exceeded",
                    error_code="DEADLINE_EXCEEDED",
                    status_code=last_err.status_code,
                )

            if self._is_in_cooldown(model):
                last_err = ProviderResult(provider="gemini", model=model, error_kind="cooldown", error_code="IN_COOLDOWN")
                continue

            allowed = (
                self.telemetry.can_call_model_emergency(model)
                if emergency
                else self.telemetry.can_call_model_safety(model)
            )
            if not allowed:
                last_err = ProviderResult(provider="gemini", model=model, error_kind="quota_guard", error_code="RPD_95_LIMIT")
                continue

            res = self._call_single_model(
                model,
                prompt,
                system_prompt,
                json_mode=json_mode,
                timeout=min(req_timeout, remaining),
            )
            if not res.ok:
                last_err = res
                continue

            if not json_mode:
                return res

            parsed = parse_json_from_text(str(res.value))
            if parsed is None:
                last_err = ProviderResult(
                    provider="gemini",
                    model=model,
                    error_kind="parse_error",
                    status_code=200,
                    error_code="INVALID_JSON",
                    latency_sec=res.latency_sec,
                    prompt_tokens=res.prompt_tokens,
                    completion_tokens=res.completion_tokens,
                )
                continue

            schema_err = validate_required_schema(parsed, schema)
            if schema_err:
                last_err = ProviderResult(
                    provider="gemini",
                    model=model,
                    error_kind="schema_error",
                    status_code=200,
                    error_code=schema_err,
                    latency_sec=res.latency_sec,
                    prompt_tokens=res.prompt_tokens,
                    completion_tokens=res.completion_tokens,
                )
                continue

            return ProviderResult(
                provider="gemini",
                value=parsed,
                model=model,
                status_code=200,
                latency_sec=res.latency_sec,
                prompt_tokens=res.prompt_tokens,
                completion_tokens=res.completion_tokens,
            )

        return last_err

    def generate_json(
        self,
        prompt: str,
        *,
        system_prompt: str = "",
        schema: Optional[Dict[str, Any]] = None,
        task: str = "trading",
        timeout: Optional[float] = None,
        emergency: bool = False,
    ) -> ProviderResult:
        purpose = task if task in ("trading", "macro", "briefing") else "trading"
        return self._run_with_routing(
            prompt,
            system_prompt=system_prompt,
            purpose=purpose,
            json_mode=True,
            schema=schema,
            timeout=timeout,
            emergency=emergency,
        )

    def generate_text(
        self,
        prompt: str,
        *,
        system_prompt: str = "",
        task: str = "briefing",
        timeout: Optional[float] = None,
        emergency: bool = False,
    ) -> ProviderResult:
        purpose = task if task in ("trading", "macro", "briefing") else "briefing"
        return self._run_with_routing(
            prompt,
            system_prompt=system_prompt,
            purpose=purpose,
            json_mode=False,
            schema=None,
            timeout=timeout,
            emergency=emergency,
        )
