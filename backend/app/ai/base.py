from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Protocol, runtime_checkable


@dataclass(frozen=True)
class ProviderResult:
    """Immutable result returned by all AI providers without raw error bodies or API keys."""

    value: Any = None
    model: str = ""
    error_kind: str = ""
    status_code: Optional[int] = None
    error_code: str = ""
    latency_sec: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    provider: str = ""
    # 전체 제한 시간 초과 시 직전에 실패한 실제 모델 호출의 원인을 보존합니다.
    last_error_kind: str = ""
    last_error_code: str = ""

    @property
    def ok(self) -> bool:
        return self.value is not None and not self.error_kind


@runtime_checkable
class AIProvider(Protocol):
    """Gemini 공급자의 공통 응답 계약입니다."""

    def generate_json(
        self,
        prompt: str,
        *,
        system_prompt: str = "",
        schema: Optional[Dict[str, Any]] = None,
        task: str = "inference",
        timeout: Optional[float] = None,
    ) -> ProviderResult:
        ...

    def generate_text(
        self,
        prompt: str,
        *,
        system_prompt: str = "",
        task: str = "inference",
        timeout: Optional[float] = None,
    ) -> ProviderResult:
        ...


_STATUS_CODE_RE = re.compile(r'"(?:status|code)"\s*:\s*"?([A-Za-z0-9_.-]+)"?')
_THINK_CLOSED_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)
_THINK_UNCLOSED_RE = re.compile(r"<think>[\s\S]*$", re.IGNORECASE)
_FENCE_RE = re.compile(r"```(?:json|markdown|md)?\s*([\s\S]*?)```", re.IGNORECASE)


def sanitize_error_code(raw_text: str, status_code: Optional[int] = None) -> str:
    """Extract only sanitized status/code identifiers from external error responses."""
    if raw_text:
        matches = _STATUS_CODE_RE.findall(raw_text)
        if matches:
            return ":".join(matches[:2])[:64]
    if status_code is not None:
        return f"HTTP_{status_code}"
    return "UNKNOWN_ERROR"


def truncate_prompt(prompt: str, max_chars: int) -> str:
    """Preserve head 60% and tail 40% when prompt exceeds max_chars."""
    if max_chars <= 0 or len(prompt) <= max_chars:
        return prompt
    marker = "\n...[truncated]...\n"
    budget = max(100, max_chars - len(marker))
    head_len = int(budget * 0.6)
    tail_len = budget - head_len
    return f"{prompt[:head_len]}{marker}{prompt[-tail_len:]}"


def strip_thinking_and_fences(text: str) -> str:
    """Remove <think> blocks (closed or unclosed) and unwrap markdown code fences."""
    cleaned = _THINK_CLOSED_RE.sub("", text or "")
    cleaned = _THINK_UNCLOSED_RE.sub("", cleaned).strip()
    fence_match = _FENCE_RE.search(cleaned)
    if fence_match:
        return fence_match.group(1).strip()
    return cleaned


def parse_json_from_text(text: str) -> Any:
    """Parse JSON object or array after stripping thinking tags and code fences."""
    cleaned = strip_thinking_and_fences(text)
    if not cleaned:
        return None
    try:
        return json.loads(cleaned)
    except Exception:
        pass
    m = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", cleaned)
    if m:
        try:
            return json.loads(m.group(1))
        except Exception:
            return None
    return None


def _matches_json_type(val: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(val, str)
    if expected == "boolean":
        return isinstance(val, bool)
    if expected == "integer":
        return isinstance(val, int) and not isinstance(val, bool)
    if expected == "number":
        return isinstance(val, (int, float)) and not isinstance(val, bool)
    if expected == "array":
        return isinstance(val, list)
    if expected == "object":
        return isinstance(val, dict)
    return True


def validate_required_schema(data: Any, schema: Optional[Dict[str, Any]]) -> Optional[str]:
    """Validate parsed JSON against lightweight schema (type, required, property types, enum)."""
    if not schema:
        return None

    top_type = schema.get("type")
    if top_type == "array":
        if not isinstance(data, list):
            return "expected_array"
        return None
    if top_type == "object" or "required" in schema or "properties" in schema:
        if not isinstance(data, dict):
            return "expected_object"

    if isinstance(data, dict):
        required: List[str] = list(schema.get("required") or [])
        for key in required:
            if key not in data or data[key] is None:
                return f"missing_required:{key}"

        properties: Dict[str, Dict[str, Any]] = schema.get("properties") or {}
        for key, prop_spec in properties.items():
            if key not in data or data[key] is None:
                continue
            val = data[key]
            expected_type = prop_spec.get("type")
            if expected_type and not _matches_json_type(val, expected_type):
                return f"invalid_type:{key}:{expected_type}"
            allowed_enum = prop_spec.get("enum")
            if allowed_enum is not None:
                check_val = val.upper() if isinstance(val, str) and all(isinstance(e, str) and e.isupper() for e in allowed_enum) else val
                if check_val not in allowed_enum:
                    return f"invalid_enum:{key}"
    return None
