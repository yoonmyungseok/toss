from __future__ import annotations

import json
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

from app.ai.base import strip_thinking_and_fences, truncate_prompt, ProviderResult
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
async def test_deadline_preserves_last_model_failure_and_elapsed_time(tmp_path, monkeypatch, caplog):
    """전체 시간 초과에도 마지막 실제 호출의 원인과 경과 시간을 보존합니다."""
    from types import SimpleNamespace
    provider = GeminiProvider("secret-key", telemetry=GeminiTelemetry(tmp_path / "g.json"))
    monkeypatch.setattr(provider, "models_for", lambda purpose: ["model-a", "model-b"])
    times = iter([100.0, 100.0, 140.0, 140.0])
    monkeypatch.setattr("app.ai.gemini_provider.time", SimpleNamespace(monotonic=lambda: next(times)))
    monkeypatch.setattr(provider, "_is_in_cooldown", lambda model: False)
    monkeypatch.setattr(provider, "_call_single_model", lambda *args, **kwargs: ProviderResult(
        provider="gemini", model="model-a", error_kind="timeout", error_code="TIMEOUT", latency_sec=20.0
    ))
    router = AIRouter(gemini=provider)
    content, _, error = await router.generate_report(None, "비밀 요청 본문")
    assert content is None
    assert "deadline_exceeded:DEADLINE_EXCEEDED" in error
    assert "model-a" in error and "timeout:TIMEOUT" in error
    assert "latency_ms=20000.00" in caplog.text
    assert "secret-key" not in caplog.text and "비밀 요청 본문" not in caplog.text


def test_http_retry_logs_each_attempt_without_sensitive_data(tmp_path, caplog):
    """thinking 설정 재시도의 각 HTTP 호출 시간과 상태를 기록합니다."""
    import logging
    session = MagicMock()
    session.post.side_effect = [_make_resp(400, {"error": {"status": "INVALID_ARGUMENT"}}),
                                _make_resp(200, {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})]
    provider = GeminiProvider("secret-key", telemetry=GeminiTelemetry(tmp_path / "g.json"), session=session)
    with caplog.at_level(logging.INFO, logger="toss_trader"):
        result = provider._call_single_model("gemini-4-hydrogen", "비밀 본문", "", json_mode=False, timeout=1)
    assert result.ok
    assert "attempt=1" in caplog.text and "status=400" in caplog.text
    assert "attempt=2" in caplog.text and "status=200" in caplog.text
    assert "secret-key" not in caplog.text and "비밀 본문" not in caplog.text


def test_briefing_prefers_successful_model_and_keeps_fallback(tmp_path, monkeypatch):
    """보고서는 검증된 모델을 먼저 쓰고 실패 후 성공한 대체 모델을 기억합니다."""
    provider = GeminiProvider("key", telemetry=GeminiTelemetry(tmp_path / "g.json"))
    monkeypatch.setattr(provider, "_discover_available_models", lambda: None)
    calls = []

    def call(model, *args, **kwargs):
        calls.append(model)
        if model == "gemini-3.5-flash-lite":
            return ProviderResult(provider="gemini", model=model, error_kind="timeout", error_code="TIMEOUT")
        return ProviderResult(provider="gemini", model=model, value="보고서")

    monkeypatch.setattr(provider, "_call_single_model", call)
    assert provider.generate_text("보고서").ok
    assert calls[:2] == ["gemini-3.5-flash-lite", "gemini-4-hydrogen"]
    calls.clear()
    assert provider.generate_text("보고서").ok
    assert calls == ["gemini-4-hydrogen"]
    assert provider.models_for("trading")[0] == "gemini-3.5-flash-lite"


def test_briefing_fallback_reaches_third_model_after_two_timeouts(tmp_path, monkeypatch):
    """보고서(briefing)는 앞선 2개 모델이 12초 타임아웃돼도 3순위 gemini-3.1-flash-lite까지 폴백합니다."""
    from types import SimpleNamespace

    provider = GeminiProvider("key", telemetry=GeminiTelemetry(tmp_path / "g.json"))
    monkeypatch.setattr(provider, "_discover_available_models", lambda: None)
    assert provider.models_for("briefing")[:3] == [
        "gemini-3.5-flash-lite",
        "gemini-4-hydrogen",
        "gemini-3.1-flash-lite",
    ]

    clock = {"now": 100.0}
    monkeypatch.setattr("app.ai.gemini_provider.time", SimpleNamespace(monotonic=lambda: clock["now"]))
    calls = []

    def call(model, *args, **kwargs):
        calls.append((model, kwargs.get("timeout")))
        if model in ("gemini-3.5-flash-lite", "gemini-4-hydrogen"):
            clock["now"] += float(kwargs.get("timeout", 12.0))
            return ProviderResult(provider="gemini", model=model, error_kind="timeout", error_code="TIMEOUT")
        clock["now"] += 1.5
        return ProviderResult(provider="gemini", model=model, value="보고서")

    monkeypatch.setattr(provider, "_call_single_model", call)
    res = provider.generate_text("보고서")
    assert res.ok
    assert res.model == "gemini-3.1-flash-lite"
    assert [m for m, _ in calls] == ["gemini-3.5-flash-lite", "gemini-4-hydrogen", "gemini-3.1-flash-lite"]
    assert calls[0][1] == 12.0
    assert calls[1][1] == 12.0
    assert calls[2][1] == 12.0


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
