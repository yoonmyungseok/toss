from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.base import ProviderResult
from app.ai.gemini_provider import GeminiProvider
from app.ai.gemini_telemetry import GeminiTelemetry
from app.ai.local_llm_provider import LocalLLMProvider
from app.ai.local_llm_telemetry import LocalLLMTelemetry
from app.config import settings
from app.models.trading import AITelemetry
from app.services.security import sanitize_ai_payload

_TRADE_DECISION_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "required": ["decision", "confidence", "reason"],
    "properties": {
        "decision": {"type": "string", "enum": ["BUY", "HOLD", "SKIP"]},
        "confidence": {"type": "number"},
        "reason": {"type": "string"},
        "stop_loss_pct": {"type": "number"},
        "trailing_trigger_pct": {"type": "number"},
    },
}

_SCREEN_SCHEMA: Dict[str, Any] = {
    "type": "array",
}

_EXPLAIN_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "required": ["selection_reason", "risk_factors", "news_disclosure_summary", "missing_info"],
    "properties": {
        "selection_reason": {"type": "string"},
        "risk_factors": {"type": "string"},
        "news_disclosure_summary": {"type": "string"},
        "missing_info": {"type": "string"},
    },
}


class AIRouter:
    """Routes AI tasks across Gemini (Fail-Closed core + macro/screening) and Ollama (read-only fallback/reports)."""

    def __init__(
        self,
        *,
        gemini: Optional[GeminiProvider] = None,
        ollama: Optional[LocalLLMProvider] = None,
    ) -> None:
        t_dir = Path(settings.AI_TELEMETRY_DIR)
        self.gemini = gemini or GeminiProvider(
            settings.GEMINI_API_KEY,
            preferred_model=settings.GEMINI_MODEL,
            telemetry=GeminiTelemetry(t_dir / "gemini_usage_daily.json"),
        )
        self.ollama = ollama or LocalLLMProvider(
            base_url=settings.OLLAMA_BASE_URL,
            model=settings.OLLAMA_MODEL,
            enabled=settings.LOCAL_LLM_ENABLED,
            num_ctx=settings.LOCAL_LLM_NUM_CTX,
            keep_alive=settings.LOCAL_LLM_KEEP_ALIVE,
            default_timeout=settings.LOCAL_LLM_TIMEOUT_SEC,
            telemetry=LocalLLMTelemetry(t_dir / "local_llm_usage_daily.json"),
        )
        self._last_explain_call_ts: float = 0.0

    async def _log_result(
        self,
        db: Optional[AsyncSession],
        res: ProviderResult,
        operation: str,
        *,
        fallback_used: bool = False,
    ) -> None:
        if db is None:
            return
        err_msg = "" if res.ok else f"{res.error_kind}:{res.error_code}".strip(":")
        db.add(
            AITelemetry(
                provider=res.provider or "unknown",
                operation=operation,
                model=res.model or "",
                latency_ms=round(res.latency_sec * 1000.0, 2),
                prompt_tokens=res.prompt_tokens,
                completion_tokens=res.completion_tokens,
                success=res.ok,
                fallback_used=fallback_used,
                error_message=err_msg[:400],
            )
        )
        await db.commit()

    async def call_gemini(
        self,
        db: Optional[AsyncSession],
        prompt: str,
        system_prompt: str = "",
        operation: str = "inference",
        fallback_used: bool = False,
        purpose: str = "briefing",
    ) -> Tuple[Optional[str], str]:
        res = await asyncio.to_thread(
            self.gemini.generate_text,
            prompt,
            system_prompt=system_prompt,
            task=purpose,
        )
        await self._log_result(db, res, operation, fallback_used=fallback_used)
        if res.ok:
            return str(res.value), ""
        return None, f"{res.error_kind}:{res.error_code}"

    async def call_ollama(
        self,
        db: Optional[AsyncSession],
        prompt: str,
        system_prompt: str = "",
        operation: str = "report",
        fallback_used: bool = False,
    ) -> Tuple[Optional[str], str]:
        res = await asyncio.to_thread(
            self.ollama.generate_text,
            prompt,
            system_prompt=system_prompt,
            task=operation,
        )
        await self._log_result(db, res, operation, fallback_used=fallback_used)
        if res.ok:
            return str(res.value), ""
        return None, f"{res.error_kind}:{res.error_code}"

    async def screen_candidates(
        self,
        db: Optional[AsyncSession],
        candidates: List[Dict[str, Any]],
        market_regime: Dict[str, Any],
        enable_fallback: bool = True,
    ) -> Tuple[List[Dict[str, Any]], str]:
        """Fail-Open screening: Gemini macro primary -> heuristic."""
        import json

        sys_prompt = (
            "당신은 한국 주식 스윙 트레이딩 스크리너입니다. "
            "거래대금, 등락률, 뉴스/공시 모멘텀을 평가해 상위 유망 종목을 점수화하세요. "
            "반드시 JSON 배열만 반환하세요: "
            '[{"symbol": "005930", "score": 82, "summary": "한줄 요약"}]'
        )
        user_prompt = json.dumps(
            {"market_regime": market_regime, "candidates": candidates[:20]},
            ensure_ascii=False,
        )

        g_res = await asyncio.to_thread(
            self.gemini.generate_json,
            user_prompt,
            system_prompt=sys_prompt,
            schema=_SCREEN_SCHEMA,
            task="macro",
        )
        await self._log_result(db, g_res, "screen_candidates", fallback_used=False)
        if g_res.ok and isinstance(g_res.value, list):
            return g_res.value, f"gemini({g_res.model})"

        err = f"{g_res.error_kind}:{g_res.error_code}"
        heuristic = [
            {
                "symbol": c["symbol"],
                "score": min(95.0, max(30.0, 50.0 + c.get("change_pct", 0) * 2.5)),
                "summary": "정량 모멘텀 기본 스코어(AI 미연결)",
            }
            for c in candidates[:5]
        ]
        return heuristic, f"heuristic({err or 'no_json'})"

    async def decide_trade(
        self,
        db: Optional[AsyncSession],
        symbol: str,
        name: str,
        indicators: Dict[str, Any],
        news_items: List[str],
        market_regime: Dict[str, Any],
        available_cash: float,
        enable_fallback: bool = False,
    ) -> Tuple[Dict[str, Any], str]:
        """Fail-Closed core decision: Gemini (trading bucket + strict schema). Blocks entry on failure."""
        import json

        sys_prompt = (
            "당신은 한국 국내주식(정규장) 스윙 전문 퀀트 애널리스트입니다. "
            "초기 자금 10만원 소액 계좌이므로 확실한 자리만 BUY를 선택하세요. "
            "반드시 아래 JSON 객체만 반환하세요:\n"
            '{"decision": "BUY|HOLD|SKIP", "confidence": 0.0~1.0, '
            '"reason": "핵심 근거 2~3문장", "stop_loss_pct": -5.0, "trailing_trigger_pct": 7.0}'
        )
        user_prompt = json.dumps(
            {
                "symbol": symbol,
                "name": name,
                "available_cash_krw": available_cash,
                "market_regime": market_regime,
                "indicators": indicators,
                "recent_news": news_items[:5],
            },
            ensure_ascii=False,
        )

        res = await asyncio.to_thread(
            self.gemini.generate_json,
            user_prompt,
            system_prompt=sys_prompt,
            schema=_TRADE_DECISION_SCHEMA,
            task="trading",
        )
        await self._log_result(db, res, "decide_trade", fallback_used=False)
        if res.ok and isinstance(res.value, dict):
            return res.value, f"gemini({res.model})"

        err = f"{res.error_kind}:{res.error_code}"
        return {
            "decision": "HOLD",
            "confidence": 0.0,
            "reason": f"핵심 AI 판단 Fail-Closed 안전 차단 ({err})",
            "stop_loss_pct": -5.0,
            "trailing_trigger_pct": 7.0,
        }, f"fail_closed({err})"

    async def summarize_macro(
        self,
        db: Optional[AsyncSession],
        prompt: str,
        system_prompt: str = "",
        default_text: str = "시장 요약 데이터를 불러올 수 없습니다.",
    ) -> Tuple[str, str]:
        """Fail-Open macro summary: Gemini(briefing) -> Ollama -> static default."""
        gem_res = await asyncio.to_thread(
            self.gemini.generate_text, prompt, system_prompt=system_prompt, task="briefing"
        )
        await self._log_result(db, gem_res, "macro_briefing", fallback_used=False)
        if gem_res.ok:
            return str(gem_res.value), f"gemini({gem_res.model})"

        ol_res = await asyncio.to_thread(
            self.ollama.generate_text, prompt, system_prompt=system_prompt, task="macro_briefing"
        )
        await self._log_result(db, ol_res, "macro_briefing", fallback_used=True)
        if ol_res.ok:
            return str(ol_res.value), f"ollama({ol_res.model})"

        return default_text, "static_default"

    async def generate_report(
        self,
        db: Optional[AsyncSession],
        prompt: str,
        *,
        operation: str = "daily_quant_report",
        system_prompt: str = "",
    ) -> Tuple[Optional[str], str, str]:
        """Generate reports with Fail-Open chain. Returns (content, model_used, err)."""
        if operation == "stock_24h_report" and settings.ANALYSIS_24H_PREFER_LOCAL_LLM:
            chain = ("ollama", "gemini")
        else:
            chain = ("gemini", "ollama")

        errors = []
        for idx, prov in enumerate(chain):
            is_fb = idx > 0
            if prov == "gemini":
                res = await asyncio.to_thread(
                    self.gemini.generate_text, prompt, system_prompt=system_prompt, task="briefing"
                )
            else:
                res = await asyncio.to_thread(
                    self.ollama.generate_text, prompt, system_prompt=system_prompt, task=operation,
                    # 일일 보고서는 백그라운드 작업이므로 로컬 모델의 초기 로딩 시간을 허용합니다.
                    timeout=90.0 if operation == "daily_quant_report" else None,
                )
            await self._log_result(db, res, operation, fallback_used=is_fb)
            if res.ok:
                return str(res.value), res.model or prov, ""
            # 모든 공급자의 실패 원인을 보존해 마지막 폴백 오류가 앞선 오류를 덮지 않게 합니다.
            errors.append(f"{prov}={res.error_kind}:{res.error_code}")

        return None, "", "; ".join(errors)

    async def explain_candidate(
        self,
        db: Optional[AsyncSession],
        *,
        candidate: Dict[str, Any],
        news_items: List[Dict[str, str]],
        disclosures: List[Dict[str, Any]],
        min_interval_sec: float = 2.0,
    ) -> Dict[str, Any]:
        """
        정량 전략이 이미 선정한 후보에 대해 주식 초보자를 위한 한국어 분석·설명만 생성합니다.
        Gemini 응답은 종목 순위, 주문 여부, 주문 수량을 절대 결정하지 않습니다.
        실패하거나 잘못된 응답이 오면 상태를 '미확인'으로 표시하고 모의 운용을 계속합니다.
        """
        import json

        now_mono = time.monotonic()
        elapsed = now_mono - self._last_explain_call_ts
        if elapsed < min_interval_sec:
            await asyncio.sleep(min_interval_sec - elapsed)
        self._last_explain_call_ts = time.monotonic()

        analyzed_at = datetime.now(timezone.utc).isoformat()
        sources: List[Dict[str, str]] = []
        for n in news_items[:5]:
            sources.append({"type": "뉴스", "title": str(n.get("title", "")), "source": str(n.get("source", "")), "published_at": str(n.get("published_at", ""))})
        for d in disclosures[:5]:
            sources.append({"type": "공시", "title": str(d.get("report_nm", "")), "source": "금융감독원 OpenDART", "published_at": str(d.get("rcept_dt", ""))})

        clean_payload = sanitize_ai_payload(
            {
                "symbol": candidate.get("symbol"),
                "name": candidate.get("name"),
                "market": candidate.get("market"),
                "total_score": candidate.get("total_score"),
                "score_breakdown": candidate.get("score_breakdown"),
                "indicators": candidate.get("indicators"),
                "confirmed_news": news_items[:5],
                "confirmed_disclosures": disclosures[:5],
            }
        )

        sys_prompt = (
            "당신은 주식 초보자를 돕는 한국어 금융 데이터 해설가입니다. "
            "종목 순위나 매수·매도 여부, 수량을 결정하지 마세요(이미 정량 규칙이 결정함). "
            "오직 전달된 정량 지표와 확인된 뉴스·공시만 사용해 설명하고, 없는 정보는 '확인된 자료 없음'으로 쓰세요. "
            "반드시 아래 JSON 객체만 반환하세요:\n"
            '{"selection_reason": "선정 이유(초보자용)", "risk_factors": "주요 위험 요인", '
            '"news_disclosure_summary": "확인된 뉴스·공시 요약", "missing_info": "부족하거나 미연동된 정보"}'
        )
        user_prompt = json.dumps(clean_payload, ensure_ascii=False)

        res = await asyncio.to_thread(
            self.gemini.generate_json,
            user_prompt,
            system_prompt=sys_prompt,
            schema=_EXPLAIN_SCHEMA,
            task="briefing",
        )
        await self._log_result(db, res, "explain_candidate", fallback_used=False)

        if res.ok and isinstance(res.value, dict) and res.value.get("selection_reason"):
            return {
                "status": "확인완료",
                "model": res.model or "gemini",
                "analyzed_at": analyzed_at,
                "latency_ms": round(res.latency_sec * 1000.0, 2),
                "selection_reason": str(res.value.get("selection_reason", "")),
                "risk_factors": str(res.value.get("risk_factors", "")),
                "news_disclosure_summary": str(res.value.get("news_disclosure_summary", "")),
                "missing_info": str(res.value.get("missing_info", "")),
                "sources": sources,
                "error": "",
            }

        err = f"{res.error_kind}:{res.error_code}".strip(":") or "응답 검증 실패"
        return {
            "status": "미확인",
            "model": res.model or "gemini",
            "analyzed_at": analyzed_at,
            "latency_ms": round(res.latency_sec * 1000.0, 2),
            "selection_reason": "Gemini 분석 미확인 — 정량 점수 기준으로만 후보를 표시합니다.",
            "risk_factors": "AI 위험 요인 설명을 불러오지 못했습니다.",
            "news_disclosure_summary": "확인된 뉴스/공시 요약 없음" if not sources else f"확인된 원문 {len(sources)}건(AI 요약 미확인)",
            "missing_info": "Gemini 호출 실패 또는 미설정으로 설명을 생성하지 못했습니다.",
            "sources": sources,
            "error": err,
        }


ai_router = AIRouter()
