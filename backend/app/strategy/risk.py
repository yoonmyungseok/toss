from __future__ import annotations

import logging
import math
from datetime import datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.strategy.market_hours import KST, get_market_session_status

logger = logging.getLogger("toss_trader.risk")


def get_kst_now() -> datetime:
    return datetime.now(KST)


def is_regular_market_open(
    now: Optional[datetime] = None,
    toss_calendar: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """Check if Korean domestic regular market (09:00 ~ 15:30 KST, Mon-Fri, non-holiday) is open."""
    dt = now or get_kst_now()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    session = get_market_session_status("KR", dt, toss_calendar=toss_calendar)
    return bool(session["is_regular_open"]), str(session["status_text"])


def is_new_buy_time_allowed(
    now: Optional[datetime] = None,
    toss_calendar: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    dt = now or get_kst_now()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    kst_dt = dt.astimezone(KST)
    session = get_market_session_status("KR", kst_dt, toss_calendar=toss_calendar)
    if not session["is_regular_open"]:
        return False, str(session["status_text"])
    close_t = time.fromisoformat(str(session.get("close_time") or "15:30:00"))
    auction_cutoff = (datetime.combine(kst_dt.date(), close_t, tzinfo=KST) - timedelta(minutes=10)).time()
    if kst_dt.time() >= auction_cutoff:
        return False, f"장 마감 동시호가 구간({auction_cutoff.strftime('%H:%M')} 이후) 신규 매수 제한"
    return True, "신규 매수 가능 시간"


def evaluate_safety_status(
    config: Dict[str, Any],
    balance: Dict[str, Any],
    open_positions_count: int,
    broker_connected: bool,
    now: Optional[datetime] = None,
    *,
    quote_stale: bool = False,
    order_state_uncertain: bool = False,
    held_pnl_uncertain_reason: str = "",
    ignore_market_hours: bool = False,
    toss_calendar: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluate whether new buys are allowed and return block reasons."""
    reasons: List[str] = []
    risk_cfg = config.get("risk", {})

    if not config.get("new_buy_enabled", True):
        reasons.append(config.get("pause_reason") or "사용자 원격 제어로 신규 매수 일시중지")

    if not broker_connected:
        reasons.append("브로커/시세 연결 불안정")

    if quote_stale:
        reasons.append("시세 데이터가 오래되어 신규 매수를 보류합니다(Stale Quote)")

    if held_pnl_uncertain_reason:
        reasons.append(held_pnl_uncertain_reason)

    if order_state_uncertain:
        reasons.append("미확인/미체결 주문 상태로 잔고가 불확실하여 신규 매수를 보류합니다")

    daily_limit = float(risk_cfg.get("daily_loss_limit_pct", -5.0))
    daily_pnl_pct = float(balance.get("daily_pnl_pct", 0.0))
    cb_triggered = bool(balance.get("circuit_breaker_triggered", False))
    if cb_triggered or daily_pnl_pct <= daily_limit:
        if cb_triggered and daily_pnl_pct > daily_limit:
            reasons.append(f"당일 서킷브레이커 발동 상태 유지 중 (현재 일일 손익률 {daily_pnl_pct}%, 당일 마감까지 신규 매수 차단)")
        else:
            reasons.append(f"일일 누적 손실 한도({daily_limit}%) 도달 (현재 {daily_pnl_pct}%)")

    max_pos = int(risk_cfg.get("max_positions", 3))
    if open_positions_count >= max_pos:
        reasons.append(f"최대 보유 슬롯 도달 ({open_positions_count}/{max_pos})")

    if not ignore_market_hours:
        time_ok, time_reason = is_new_buy_time_allowed(now, toss_calendar=toss_calendar)
        if not time_ok:
            reasons.append(time_reason)

    if reasons:
        logger.info("신규 매수 차단 사유 (%d건): %s", len(reasons), "; ".join(reasons))

    return {
        "new_buy_allowed": len(reasons) == 0,
        "block_reasons": reasons,
        "open_positions": open_positions_count,
        "max_positions": max_pos,
        "daily_pnl_pct": daily_pnl_pct,
        "daily_loss_limit_pct": daily_limit,
    }


def check_position_exit(
    avg_price: float,
    current_price: float,
    peak_price: float,
    trailing_active: bool,
    stop_loss_pct: float = -5.0,
    trailing_trigger_pct: float = 7.0,
    trailing_drop_pct: float = 2.5,
    *,
    breakeven_trigger_pct: float = 4.5,
    breakeven_floor_pct: float = 0.6,
    below_ma20: bool = False,
    exit_on_below_ma20: bool = False,
    holding_days: int = 0,
    max_holding_days: int = 0,
) -> Tuple[bool, str, bool, float]:
    """
    보유 종목의 매도 조건(손절, 트레일링 익절, 본절 보호, 추세 이탈, 최대 보유 기간)을 평가합니다.
    주의: 휴장·거래정지·가격 급변(갭 하락) 시 손절·본절 기준 가격에 체결을 보장하지 않으며,
    실제 모의 체결은 다음 거래일 가용 가격으로 처리됩니다.
    """
    if avg_price <= 0 or current_price <= 0:
        return False, "", trailing_active, peak_price

    new_peak = max(peak_price, current_price)
    pnl_pct = (current_price / avg_price - 1.0) * 100.0
    peak_pnl_pct = (new_peak / avg_price - 1.0) * 100.0
    eps = 1e-9

    # 1. 손절 기준 도달
    if pnl_pct <= stop_loss_pct + eps:
        return True, f"손절 기준 도달 ({pnl_pct:.2f}% <= {stop_loss_pct:.1f}%, 갭 하락 시 다음 가용 가격 체결)", trailing_active, new_peak

    # 2. 트레일링 익절 발동 (폴링 간격 내 고점 돌파 누락 방지를 위해 고점 수익률 기준 사용)
    new_trailing = trailing_active or (peak_pnl_pct >= trailing_trigger_pct - eps)
    if new_trailing and new_peak > 0:
        drawdown_from_peak = (current_price / new_peak - 1.0) * 100.0
        if drawdown_from_peak <= -abs(trailing_drop_pct) + eps:
            return (
                True,
                f"트레일링 익절 발동 (고점 {new_peak:,.2f} 대비 {drawdown_from_peak:.2f}% 하락, 수익률 {pnl_pct:.2f}%)",
                new_trailing,
                new_peak,
            )

    # 2-1. 본절 보호 (트레일링 미발동 구간에서 +수익 반납 손실 차단)
    if (
        not new_trailing
        and breakeven_trigger_pct > 0
        and peak_pnl_pct >= breakeven_trigger_pct - eps
        and pnl_pct <= breakeven_floor_pct + eps
    ):
        return (
            True,
            f"본절 보호 청산 (고점 +{peak_pnl_pct:.2f}% 도달 후 수익률 {pnl_pct:.2f}% <= +{breakeven_floor_pct:.2f}%)",
            new_trailing,
            new_peak,
        )

    # 3. 추세 이탈 (확정 일봉 종가가 20일 이동평균선 하회)
    if exit_on_below_ma20 and below_ma20:
        return True, f"추세 이탈 (종가 20일 이동평균선 하회, 수익률 {pnl_pct:.2f}%)", new_trailing, new_peak

    # 4. 최대 보유 기간 초과
    if max_holding_days > 0 and holding_days >= max_holding_days:
        return True, f"최대 보유 기간 도달 ({holding_days}일 >= {max_holding_days}일, 수익률 {pnl_pct:.2f}%)", new_trailing, new_peak

    return False, "", new_trailing, new_peak


def calculate_order_quantity(
    available_cash: float,
    total_equity: float,
    stock_price: float,
    open_positions_count: int,
    max_positions: int,
    min_cash_reserve_pct: float = 10.0,
    max_position_pct: float = 100.0,
) -> int:
    """가용 현금, 최소 현금 유보율, 종목당 최대 비중을 고려해 정수 매수 수량을 계산합니다."""
    if stock_price <= 0 or available_cash <= 0:
        return 0
    reserve = total_equity * (min_cash_reserve_pct / 100.0)
    usable_cash = max(0.0, available_cash - reserve)
    remaining_slots = max(1, max_positions - open_positions_count)
    slot_budget = usable_cash / remaining_slots
    if total_equity > 0 and 0 < max_position_pct < 100.0:
        slot_budget = min(slot_budget, total_equity * (max_position_pct / 100.0))

    if slot_budget >= stock_price * 1.001:
        return int(slot_budget // (stock_price * 1.001))
    if available_cash >= stock_price * 1.001 and open_positions_count == 0:
        return 1
    return 0


def validate_quote_freshness(
    quote: Optional[Any],
    now: Optional[datetime] = None,
    stale_seconds: int = 900,
    *,
    allow_unconfirmed_timestamp: bool = False,
    allow_daily_fallback: bool = False,
) -> Tuple[bool, str]:
    """
    시세의 유효성, 실시간성(일봉 종가 폴백 분리), 조회 시각(fetched_at), 원본 시장 시각(quote_timestamp)을 검증합니다.
    반환값: (유효 여부, 보류/차단 사유)
    """
    if quote is None:
        return False, "유효한 실시간 시세 조회 실패"

    try:
        price = float(getattr(quote, "price", 0.0) or 0.0)
    except (TypeError, ValueError):
        return False, "시세 가격 파싱 실패"

    if price <= 0 or not math.isfinite(price):
        return False, "유효하지 않은 시세 가격(0 이하/NaN)"

    price_basis = str(getattr(quote, "price_basis", "realtime") or "realtime")
    is_realtime = bool(getattr(quote, "is_realtime", True))
    if not allow_daily_fallback and (not is_realtime or price_basis == "daily_close_fallback"):
        src = str(getattr(quote, "source", "") or "fallback")
        return False, f"비실시간 일봉 종가 폴백({src}/{price_basis})으로 실시간 시세 판정 불가"

    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)

    fetched_at = getattr(quote, "fetched_at", None)
    if not isinstance(fetched_at, datetime):
        return False, "시세 조회 시각(fetched_at) 미확인"
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=timezone.utc)

    fetched_age = (now_dt - fetched_at).total_seconds()
    # 조회 직후의 미세한 시계 차이만 허용하고 미래 시각은 거부합니다.
    if fetched_age < -5:
        return False, "시세 조회 시각이 미래입니다"
    if fetched_age > stale_seconds:
        return False, f"시세 조회 시각 노후화({int(fetched_age)}초 > {stale_seconds}초)"

    quote_ts = getattr(quote, "quote_timestamp", None)
    if str(getattr(quote, "timestamp_source", "")).startswith("unverified:"):
        return False, "원본 시각 필드의 의미가 검증되지 않았습니다"
    if not isinstance(quote_ts, datetime):
        if allow_unconfirmed_timestamp:
            return True, ""
        ts_src = str(getattr(quote, "timestamp_source", "") or "unconfirmed")
        return False, f"원본 시장 가격 발생 시각(quote_timestamp) 미확인({ts_src})"

    if quote_ts.tzinfo is None:
        quote_ts = quote_ts.replace(tzinfo=timezone.utc)
    origin_age = (now_dt - quote_ts).total_seconds()
    if origin_age < -5:
        return False, "원본 시장 시각이 미래입니다"
    if origin_age > stale_seconds:
        return False, f"원본 시장 시세 노후화({int(origin_age)}초 > {stale_seconds}초, 출처 {getattr(quote, 'source', '')})"

    return True, ""
