from __future__ import annotations

import re
from typing import Any, Dict, Optional


def _text(value: Any) -> str:
    """AI가 문단과 제목을 추가하지 못하도록 한 줄의 일반 텍스트로 표시합니다."""
    text = re.sub(r"\s+", " ", str(value if value is not None else "")).strip()
    return re.sub(r"([\\`*_\[\]<>#])", r"\\\1", text) or "미확인"


def render_daily_report(date: str, mode: str, balance: Dict[str, Any], positions: int,
                        analysis: Optional[Dict[str, Any]], error: str = "") -> str:
    """성공과 실패 모두 동일한 일일 보고서 목차를 사용합니다."""
    data = analysis or {}
    status = "생성 완료" if analysis else "미확인 (AI 응답 실패)"
    equity = balance.get("total_equity_krw")
    pnl = balance.get("daily_pnl_pct")
    lines = [
        f"# {date} 일일 퀀트 운용 보고서", "",
        "## 1. 자산 및 손익 요약",
        f"- 운용 모드: {_text(mode.upper())}",
        f"- 총 평가 자산: {f'{equity:,.0f}원' if equity is not None else '미확인'}",
        f"- 금일 손익률: {str(pnl) + '%' if pnl is not None else '미확인'}",
        f"- 보유 종목 수: {positions}개", "",
        "## 2. 시장 레짐 평가", _text(data.get("market_regime")), "",
        "## 3. 매매 복기", _text(data.get("trade_review")), "",
        "## 4. 개선점 및 확인 필요 사항", _text(data.get("improvements")), "",
        "## 5. AI 분석 상태", status,
    ]
    if error:
        lines.append(f"- 실패 사유: {_text(error)}")
    return "\n".join(lines)


def render_stock_report(name: str, symbol: str, price: Any, indicators: Dict[str, Any],
                        analysis: Optional[Dict[str, Any]], error: str = "") -> str:
    """종목 분석도 성공 여부에 관계없이 동일한 항목 순서를 유지합니다."""
    data = analysis or {}
    lines = [
        f"# {_text(name)} ({_text(symbol)}) 종목 분석 보고서", "",
        "## 1. 시세 및 지표",
        f"- 현재가: {f'{price:,.0f}원' if price is not None else '미확인'}",
        f"- RSI(14): {_text(indicators.get('rsi14'))}",
        f"- 20일선 상회: {_text(indicators.get('above_ma20'))}", "",
        "## 2. 기술적 분석", _text(data.get("technical_analysis")), "",
        "## 3. 공시 및 뉴스", _text(data.get("news_disclosures")), "",
        "## 4. 위험 및 확인 필요 사항", _text(data.get("risks")), "",
        "## 5. AI 분석 상태", "생성 완료" if analysis else "미확인 (AI 응답 실패)",
    ]
    if error:
        lines.append(f"- 실패 사유: {_text(error)}")
    return "\n".join(lines)
