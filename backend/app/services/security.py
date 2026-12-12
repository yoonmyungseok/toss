from __future__ import annotations

import re
from typing import Any, Dict

# 로그, 대시보드, AI 입력에서 민감정보(API 키, 토큰, 계좌번호, 주문 ID)가 노출되지 않도록 마스킹합니다.
_SENSITIVE_PATTERNS = [
    (re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"(AIza[0-9A-Za-z\-_]{12,})"), "[REDACTED_GEMINI_KEY]"),
    (re.compile(r"(tsck_[a-zA-Z0-9_\-]{8,})"), "[REDACTED_TOSS_KEY]"),
    (re.compile(r"(\"?(?:api_key|api_secret|client_secret|access_token|token|account_no|accountSeq|order_id|orderId|clientOrderId)\"?\s*[:=]\s*\"?)([^\",\s\}]+)", re.IGNORECASE), r"\1[REDACTED]"),
]


def mask_identifier(value: str, keep_prefix: int = 0) -> str:
    """식별자 문자열을 화면/로그 노출 방지용으로 마스킹합니다."""
    if not value:
        return ""
    if keep_prefix > 0 and len(value) > keep_prefix + 2:
        return f"{value[:keep_prefix]}***"
    return "***"


def sanitize_text_for_logs(text: str) -> str:
    """로그나 UI 오류 메시지에 API 키·토큰·계좌·주문 식별자가 포함되지 않도록 정제합니다."""
    if not text:
        return ""
    cleaned = text
    for pattern, repl in _SENSITIVE_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


def sanitize_ai_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Gemini 등 외부 AI 입력에 계좌 식별자나 인증 정보가 포함되지 않도록 제거합니다."""
    blocked_keys = {
        "account_no",
        "account_seq",
        "accountSeq",
        "api_key",
        "api_secret",
        "client_id",
        "client_secret",
        "access_token",
        "token",
        "order_id",
        "orderId",
        "clientOrderId",
    }
    sanitized: Dict[str, Any] = {}
    for k, v in payload.items():
        if k in blocked_keys:
            continue
        if isinstance(v, dict):
            sanitized[k] = sanitize_ai_payload(v)
        elif isinstance(v, str):
            sanitized[k] = sanitize_text_for_logs(v)
        else:
            sanitized[k] = v
    return sanitized
