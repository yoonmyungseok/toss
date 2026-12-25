from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set

from app.strategy.indicators import compute_indicators, validate_and_normalize_daily_candles


# 초기 실험용 기본 임계값 (검증된 수익 전략이 아니며, 모든 값은 설정으로 변경 가능합니다)
DEFAULT_SCREENER_THRESHOLDS: Dict[str, Any] = {
    "min_history_days": 60,
    "min_trading_value_krw": 5_000_000_000.0,   # 국내 일평균 거래대금 50억원
    "max_zero_volume_days_10d": 1,
    "max_single_day_jump_pct": 35.0,            # 비정상 데이터/극단적 급등락 필터
    "max_atr_pct": 8.0,                         # 과도한 일중 변동성 상한
    "overheat_rsi": 72.0,                       # 단기 과열 RSI 기준
    "overheat_disparity_pct": 12.0,             # 20일선 이격도 과열 기준(%)
    "include_etf": False,                       # 초기에는 보통주 중심, 설정으로 ETF 포함 가능
    "excluded_symbols": [],                     # 사용자 제외 종목 목록
}


def evaluate_candidate(
    item: Dict[str, Any],
    candles: List[Dict[str, Any]],
    *,
    warnings: Optional[List[Dict[str, Any]]] = None,
    config: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
    toss_calendar: Optional[Dict[str, Any]] = None,
    enforce_recency: bool = False,
) -> Dict[str, Any]:
    """
    확정 일봉과 종목 메타데이터를 기반으로 후보 종목의 적격성, 제외 사유, 정량 점수를 계산합니다.
    주의: 이 점수는 초기 실험용 정량 기준이며 검증된 수익 전략을 의미하지 않습니다.
    """
    cfg = {**DEFAULT_SCREENER_THRESHOLDS, **(config or {})}
    market = "KR"
    currency = "KRW"
    symbol = str(item.get("symbol", "")).strip()
    name = str(item.get("name") or symbol)
    sec_type = str(item.get("security_type") or "STOCK")
    now_iso = datetime.now(timezone.utc).isoformat()
    data_source = str(item.get("data_source") or "unknown")
    data_ts = str(item.get("data_timestamp") or now_iso)

    excluded_set: Set[str] = {str(s).strip().upper() for s in cfg.get("excluded_symbols", []) if str(s).strip()}
    exclude_reasons: List[str] = []

    # 1. 사용자 제외 종목 점검
    if symbol.upper() in excluded_set:
        exclude_reasons.append("사용자 제외 종목 목록에 포함됨")

    # 2. 상품 유형 점검 (초기 보통주 중심, ETF/ETN은 설정으로 포함 여부 선택)
    is_etf = ("ETF" in sec_type.upper()) or ("ETN" in sec_type.upper())
    if is_etf and not bool(cfg.get("include_etf", False)):
        exclude_reasons.append(f"상품 유형 제외({sec_type}: 보통주 중심 설정)")

    # 3. 거래 가능 여부 및 유의사항 점검
    if bool(item.get("trading_suspended", False)):
        exclude_reasons.append("거래정지 상태")
    if warnings:
        warn_names = [str(w.get("warningType") or w.get("title") or "매수유의") for w in warnings]
        exclude_reasons.append(f"매수 유의사항/경고 존재({', '.join(warn_names[:2])})")

    # 4. 일봉 이력 및 데이터 품질 점검 (날짜 정렬·중복 제거·장중 미확정 제외·최신성 검증)
    candle_check = validate_and_normalize_daily_candles(
        candles,
        market=market,
        now=now,
        toss_calendar=toss_calendar,
        confirmed_only=True,
        enforce_recency=enforce_recency,
    )
    confirmed_candles = candle_check["candles"]
    if candle_check.get("is_stale") and candle_check.get("reason"):
        exclude_reasons.append(candle_check["reason"])

    min_days = int(cfg.get("min_history_days", 60))
    if not confirmed_candles or len(confirmed_candles) < min_days:
        exclude_reasons.append(
            f"확정 일봉 이력 부족({len(confirmed_candles)}일 < {min_days}일, "
            f"장중 미확정 제외 {candle_check.get('excluded_unconfirmed_count', 0)}건)"
        )
        return _build_result(
            item=item,
            market=market,
            currency=currency,
            sec_type=sec_type,
            selected=False,
            exclude_reasons=exclude_reasons,
            score_breakdown={"trend": 0.0, "liquidity": 0.0, "volatility": 0.0, "overheat_penalty": 0.0, "total": 0.0},
            indicators={},
            data_source=data_source,
            data_ts=data_ts,
        )

    ind = compute_indicators(confirmed_candles)
    if not ind.get("enough_data"):
        exclude_reasons.append("지표 계산용 유효 일봉 부족")
        return _build_result(
            item=item,
            market=market,
            currency=currency,
            sec_type=sec_type,
            selected=False,
            exclude_reasons=exclude_reasons,
            score_breakdown={"trend": 0.0, "liquidity": 0.0, "volatility": 0.0, "overheat_penalty": 0.0, "total": 0.0},
            indicators=ind,
            data_source=data_source,
            data_ts=data_ts,
        )

    last_close = float(ind["last_close"])
    if last_close <= 0:
        exclude_reasons.append("비정상 가격 데이터(종가 0 이하)")
    if int(ind.get("zero_volume_days_10d", 0)) > int(cfg.get("max_zero_volume_days_10d", 1)):
        exclude_reasons.append(f"최근 10일 거래량 0 빈발({ind['zero_volume_days_10d']}일)")
    if float(ind.get("max_daily_jump_10d_pct", 0.0)) > float(cfg.get("max_single_day_jump_pct", 35.0)):
        exclude_reasons.append(f"비정상 일간 급등락 감지({ind['max_daily_jump_10d_pct']}%)")

    # 5. 유동성 점검 (국내 KRW)
    min_tval = float(cfg["min_trading_value_krw"])
    avg_tval = float(ind.get("avg_trading_value_20d", 0.0))
    if avg_tval < min_tval:
        exclude_reasons.append(f"유동성 부족(20일 평균 거래대금 {avg_tval:,.0f}원 < {min_tval:,.0f}원)")

    # 6. 변동성 과다 점검
    atr_pct = float(ind.get("atr14_pct", 0.0))
    max_atr = float(cfg.get("max_atr_pct", 8.0))
    if atr_pct > max_atr:
        exclude_reasons.append(f"변동성 과다(ATR {atr_pct:.2f}% > {max_atr:.1f}%)")

    # 7. 점수 구성 (추세 + 유동성 + 변동성 - 단기 과열 감점)
    trend_score = 0.0
    if ind.get("above_ma20"):
        trend_score += 20.0
    if ind.get("above_ma60"):
        trend_score += 15.0
    if ind.get("ma20_above_ma60"):
        trend_score += 10.0
    if float(ind.get("macd", 0.0)) > float(ind.get("macd_signal", 0.0)):
        trend_score += 5.0

    # 유동성 점수 (최대 25점)
    liq_ratio = min(3.0, avg_tval / max(min_tval, 1.0))
    liquidity_score = round((liq_ratio / 3.0) * 25.0, 2)

    # 변동성 점수 (ATR 1.5%~4.5% 구간 선호, 최대 25점)
    if 1.0 <= atr_pct <= 4.5:
        volatility_score = 25.0
    elif atr_pct < 1.0:
        volatility_score = 15.0
    else:
        volatility_score = max(0.0, round(25.0 - (atr_pct - 4.5) * 5.0, 2))

    # 단기 과열 여부 및 감점
    rsi14 = float(ind.get("rsi14", 50.0))
    disp20 = float(ind.get("ma20_disparity_pct", 0.0))
    overheat_penalty = 0.0
    overheated = False
    if rsi14 > float(cfg.get("overheat_rsi", 72.0)):
        overheat_penalty += 15.0
        overheated = True
    if disp20 > float(cfg.get("overheat_disparity_pct", 12.0)):
        overheat_penalty += 15.0
        overheated = True

    if overheated and (bool(cfg.get("block_overheated", True)) or trend_score < 35.0):
        exclude_reasons.append(f"단기 과열(RSI {rsi14:.1f}, 20일선 이격 {disp20:.1f}%)")

    # 추세 조건 미달 시 제외 (최소 20일선 위)
    if not ind.get("above_ma20"):
        exclude_reasons.append("추세 미달(종가가 20일 이동평균선 아래)")

    total_score = round(max(0.0, trend_score + liquidity_score + volatility_score - overheat_penalty), 2)
    min_alpha_score = float(cfg.get("min_alpha_score", 50.0))
    if min_alpha_score > 0 and total_score < min_alpha_score:
        exclude_reasons.append(f"정량 점수 미달({total_score:.2f}점 < {min_alpha_score:.1f}점)")

    selected = len(exclude_reasons) == 0

    return _build_result(
        item=item,
        market=market,
        currency=currency,
        sec_type=sec_type,
        selected=selected,
        exclude_reasons=exclude_reasons,
        score_breakdown={
            "trend": round(trend_score, 2),
            "liquidity": liquidity_score,
            "volatility": volatility_score,
            "overheat_penalty": round(overheat_penalty, 2),
            "overheated": overheated,
            "total": total_score,
        },
        indicators=ind,
        data_source=data_source,
        data_ts=data_ts,
    )


def _build_result(
    *,
    item: Dict[str, Any],
    market: str,
    currency: str,
    sec_type: str,
    selected: bool,
    exclude_reasons: List[str],
    score_breakdown: Dict[str, Any],
    indicators: Dict[str, Any],
    data_source: str,
    data_ts: str,
) -> Dict[str, Any]:
    return {
        "symbol": str(item.get("symbol", "")),
        "name": str(item.get("name") or item.get("symbol", "")),
        "market": market,
        "currency": currency,
        "security_type": sec_type,
        "scan_source": str(item.get("scan_source") or ""),
        "price": float(indicators.get("last_close") or item.get("price") or 0.0),
        "change_pct": float(
            indicators["change_pct"]
            if "change_pct" in indicators and indicators.get("change_pct") is not None
            else (item.get("change_pct") or 0.0)
        ),
        "selected": selected,
        "selection_status": "SELECTED" if selected else "EXCLUDED",
        "selection_reason": (
            f"추세·유동성·변동성 기준 충족 (총점 {score_breakdown['total']}점, 확정 일봉 {indicators.get('last_date', '')} 기준)"
            if selected
            else "; ".join(exclude_reasons)
        ),
        "exclude_reasons": exclude_reasons,
        "score_breakdown": score_breakdown,
        "total_score": float(score_breakdown.get("total", 0.0)),
        "indicators": indicators,
        "data_source": data_source,
        "data_timestamp": str(indicators.get("last_date") or data_ts),
    }
