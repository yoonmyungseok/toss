from __future__ import annotations

import json
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

from app.ai.base import strip_thinking_and_fences, truncate_prompt
from app.ai.gemini_provider import GeminiProvider
from app.ai.gemini_telemetry import GeminiTelemetry
from app.ai.router import AIRouter


def _make_resp(status_code: int, payload: Any = None, text: str = "", headers: Dict[str, str] | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    if payload is not None:
        resp.json.return_value = payload
        resp.text = text or json.dumps(payload)
    else:
        resp.json.side_effect = ValueError("no json")
        resp.text = text
    return resp


def test_gemini_header_auth_thinking_400_retry_and_quota_guard(tmp_path):
    calls: List[Dict[str, Any]] = []
    session = MagicMock()

    def _get(url: str, **kwargs):
        return _make_resp(
            200,
            {
                "models": [
                    {"name": "models/gemini-3.5-flash-lite", "supportedGenerationMethods": ["generateContent"]},
                    {"name": "models/gemini-4-hydrogen", "supportedGenerationMethods": ["generateContent"]},
                ]
            },
        )

    def _post(url: str, headers=None, json=None, timeout=None):
        calls.append({"url": url, "headers": headers, "json": json})
        # First call with gemini-3.5-flash-lite: return 200
        if "gemini-4-hydrogen" in url and "thinkingConfig" in (json or {}).get("generationConfig", {}):
            return _make_resp(400, {"error": {"status": "INVALID_ARGUMENT"}})
        return _make_resp(
            200,
            {
                "candidates": [{"content": {"parts": [{"text": '{"decision":"BUY","confidence":0.82,"reason":"모멘텀 양호"}'}]}}],
                "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 40},
            },
        )

    session.get.side_effect = _get
    session.post.side_effect = _post

    telemetry = GeminiTelemetry(tmp_path / "gemini.json")
    provider = GeminiProvider("real_secret_key", telemetry=telemetry, session=session)

    # Normal trading call uses x-goog-api-key header (never ?key=)
    res = provider.generate_json(
        "analyze 005930",
        schema={"type": "object", "required": ["decision", "confidence", "reason"]},
        task="trading",
    )
    assert res.ok
    assert res.model == "gemini-3.5-flash-lite"
    assert res.value["decision"] == "BUY"
    assert "key=" not in calls[0]["url"]
    assert calls[0]["headers"]["x-goog-api-key"] == "real_secret_key"

    # Simulate flash-lite hitting 95% of 500 RPD (= 475) -> blocked for safety, allowed for emergency
    for _ in range(474):
        telemetry.record_call("gemini-3.5-flash-lite", success=True)
    assert telemetry.can_call_model_safety("gemini-3.5-flash-lite") is False
    assert telemetry.can_call_model_emergency("gemini-3.5-flash-lite") is True

    # Next trading call skips flash-lite (95% guard) and falls through to gemini-4-hydrogen,
    # which triggers 400 on thinkingConfig and retries once without thinkingConfig
    res2 = provider.generate_json(
        "analyze 000660",
        schema={"type": "object", "required": ["decision", "confidence", "reason"]},
        task="trading",
    )
    assert res2.ok
    assert res2.model == "gemini-4-hydrogen"
    assert "thinkingConfig" in calls[1]["json"]["generationConfig"]
    assert "thinkingConfig" not in calls[2]["json"]["generationConfig"]


@pytest.mark.asyncio
async def test_ai_router_fail_closed_decide_trade_and_fail_open_report(tmp_path):
    router = AIRouter(
        gemini=GeminiProvider("", telemetry=GeminiTelemetry(tmp_path / "g.json")),
    )

    decision, provider_tag = await router.decide_trade(
        db=None,
        symbol="005930",
        name="삼성전자",
        indicators={"rsi14": 45},
        news_items=[],
        market_regime={"regime": "NEUTRAL"},
        available_cash=100_000,
    )
    assert decision["decision"] == "HOLD"
    assert decision["confidence"] == 0.0
    assert provider_tag.startswith("fail_closed(")

    content, model_used, err = await router.generate_report(db=None, prompt="리포트 작성", operation="daily_quant_report")
    assert content is None
    assert "gemini=" in err


def test_strip_thinking_and_truncate_helpers():
    assert strip_thinking_and_fences("<think>unclosed thinking") == ""
    assert strip_thinking_and_fences("<think>a</think>```json\n{\"k\":1}\n```") == '{"k":1}'
    truncated = truncate_prompt("X" * 1000, 200)
    assert len(truncated) <= 200
    assert "...[truncated]..." in truncated


@pytest.mark.asyncio
async def test_explain_candidate_failure_marks_unconfirmed_without_blocking(tmp_path):
    """explain_candidate 실패 시 상태를 '미확인'으로 기록하고 정량 매매 파이프라인을 차단하지 않음을 검증합니다."""
    router = AIRouter(
        gemini=GeminiProvider("", telemetry=GeminiTelemetry(tmp_path / "g.json")),
    )
    expl = await router.explain_candidate(
        db=None,
        candidate={"symbol": "005930", "name": "삼성전자", "market": "KR", "total_score": 82.0},
        news_items=[],
        disclosures=[],
        min_interval_sec=0.0,
    )
    assert expl["status"] == "미확인"
    assert expl["error"]
    assert "정량 점수" in expl["selection_reason"]
