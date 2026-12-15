from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.ai.base import ProviderResult
from app.ai.router import AIRouter
from app.services.report_format import render_daily_report, render_stock_report


def test_일일_보고서_성공과_실패의_목차와_실제_수치가_같다():
    """AI 응답 유무와 상관없이 고정 목차와 원본 숫자를 유지합니다."""
    balance = {"total_equity_krw": 100000, "daily_pnl_pct": 0}
    success = render_daily_report("2026-12-15", "paper", balance, 0,
                                  {"market_regime": "미확인\n## 임의 제목", "trade_review": "거래 없음", "improvements": "확인"})
    failed = render_daily_report("2026-12-15", "paper", balance, 0, None, "timeout")
    assert [x for x in success.splitlines() if x.startswith("## ")] == [x for x in failed.splitlines() if x.startswith("## ")]
    assert "100,000원" in success and "100,000원" in failed
    assert "금일 손익률: 0%" in success
    assert "미확인 (AI 응답 실패)" in failed
    assert "\n## 임의 제목" not in success


def test_종목_보고서_미확인_값과_목차():
    """시세가 없을 때 0원으로 만들지 않고 같은 목차를 유지합니다."""
    success = render_stock_report("종목", "000001", None, {"above_ma20": False},
                                  {"technical_analysis": "분석", "news_disclosures": "미확인", "risks": "위험"})
    failed = render_stock_report("종목", "000001", None, {}, None)
    assert [x for x in success.splitlines() if x.startswith("## ")] == [x for x in failed.splitlines() if x.startswith("## ")]
    assert "현재가: 미확인" in success and "20일선 상회: False" in success


@pytest.mark.asyncio
async def test_구조화된_보고서_빈_항목은_실패로_처리():
    """필수 항목이 비어 있으면 생성 성공으로 표시하지 않습니다."""
    provider = MagicMock()
    provider.generate_json.return_value = ProviderResult(provider="gemini", model="test", value={"review": " "})
    content, model, error = await AIRouter(gemini=provider).generate_structured_report(
        None, "보고서", operation="daily_quant_report", fields=["review"]
    )
    assert content is None and not model and error == "gemini=schema_error:EMPTY_FIELD"
