from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from app.strategy.market_hours import KST, get_market_session_status, is_market_holiday


def _parse_candle_date(raw_date: Any) -> Optional[date]:
    """일봉 날짜 문자열(YYYY-MM-DD, YYYYMMDD, ISO 타임스탬프)을 date로 정규화합니다."""
    text = str(raw_date or "").strip()
    if not text:
        return None
    if len(text) == 8 and text.isdigit():
        try:
            return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
        except ValueError:
            return None
    head = text[:10]
    try:
        return date.fromisoformat(head)
    except ValueError:
        return None


def _latest_expected_trading_date(
    market: str,
    local_dt: datetime,
    session: Dict[str, Any],
    toss_calendar: Optional[Dict[str, Any]] = None,
) -> date:
    """현재 시장 세션 상태를 기준으로 기대되는 가장 최근 확정 일봉 날짜를 계산합니다."""
    m = "KR"
    if session.get("daily_candle_confirmed") and not session.get("is_holiday"):
        return local_dt.date()
    cur = local_dt.date() - timedelta(days=1)
    for _ in range(15):
        holiday, _ = is_market_holiday(m, cur, toss_calendar=toss_calendar if cur == local_dt.date() else None)
        if not holiday:
            return cur
        cur -= timedelta(days=1)
    return cur


def _count_trading_days_between(market: str, start_exclusive: date, end_inclusive: date) -> int:
    """두 날짜 사이의 평일/비휴장 거래일 수를 계산합니다(추정 휴장일 테이블 기준)."""
    if end_inclusive <= start_exclusive:
        return 0
    m = "KR"
    count = 0
    cur = start_exclusive + timedelta(days=1)
    # 과도한 루프 방지를 위해 최대 30일 이내로 제한
    for _ in range(30):
        if cur > end_inclusive:
            break
        holiday, _ = is_market_holiday(m, cur)
        if not holiday:
            count += 1
        cur += timedelta(days=1)
    if cur <= end_inclusive:
        count += max(1, (end_inclusive - cur).days)
    return count


def validate_and_normalize_daily_candles(
    candles: Optional[List[Dict[str, Any]]],
    *,
    market: str = "KR",
    now: Optional[datetime] = None,
    toss_calendar: Optional[Dict[str, Any]] = None,
    confirmed_only: bool = True,
    enforce_recency: bool = False,
    max_stale_trading_days: int = 3,
) -> Dict[str, Any]:
    """
    일봉 목록의 날짜 형식, 오름차순 정렬, 중복, 장중 미확정 여부 및 최신성을 검증합니다.
    가정: 국내 일봉(토스 Open API / 네이버 fchart)은 KST 거래일 기준 날짜로 해석합니다.
    """
    m = "KR"
    tz = KST
    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    local_dt = now_dt.astimezone(tz)
    session = get_market_session_status(m, now_dt, toss_calendar=toss_calendar)

    raw_list = list(candles or [])
    if not raw_list:
        return {
            "valid": False,
            "candles": [],
            "raw_count": 0,
            "confirmed_count": 0,
            "duplicate_count": 0,
            "unsorted_input": False,
            "invalid_count": 0,
            "excluded_unconfirmed_count": 0,
            "last_confirmed_date": "",
            "expected_latest_date": _latest_expected_trading_date(m, local_dt, session, toss_calendar).isoformat(),
            "is_stale": True,
            "reason": "일봉 데이터가 비어 있습니다.",
        }

    dedup: Dict[str, Dict[str, Any]] = {}
    parsed_dates: List[date] = []
    invalid_count = 0
    duplicate_count = 0

    for item in raw_list:
        if not isinstance(item, dict):
            invalid_count += 1
            continue
        parsed_dt = _parse_candle_date(item.get("date") or item.get("timestamp"))
        if parsed_dt is None:
            invalid_count += 1
            continue
        try:
            open_p = float(item.get("open"))
            high_p = float(item.get("high"))
            low_p = float(item.get("low"))
            close_p = float(item.get("close"))
            vol = int(float(item.get("volume", 0) or 0))
        except (TypeError, ValueError):
            invalid_count += 1
            continue
        if close_p <= 0 or open_p <= 0 or high_p <= 0 or low_p <= 0 or vol < 0:
            invalid_count += 1
            continue

        iso_date = parsed_dt.isoformat()
        if iso_date in dedup:
            duplicate_count += 1
        parsed_dates.append(parsed_dt)
        dedup[iso_date] = {
            **item,
            "date": iso_date,
            "open": open_p,
            "high": high_p,
            "low": low_p,
            "close": close_p,
            "volume": vol,
        }

    unsorted_input = any(parsed_dates[i] < parsed_dates[i - 1] for i in range(1, len(parsed_dates)))
    ordered = sorted(dedup.values(), key=lambda x: x["date"])

    # 장중 미확정 일봉(당일 장 마감 전 봉) 및 미래 날짜 봉 제외
    excluded_unconfirmed_count = 0
    confirmed: List[Dict[str, Any]] = []
    local_today = local_dt.date()
    daily_confirmed_today = bool(session.get("daily_candle_confirmed"))

    for row in ordered:
        row_date = date.fromisoformat(row["date"])
        if confirmed_only:
            if row_date > local_today:
                excluded_unconfirmed_count += 1
                continue
            if row_date == local_today and not daily_confirmed_today:
                excluded_unconfirmed_count += 1
                continue
        confirmed.append(row)

    expected_latest = _latest_expected_trading_date(m, local_dt, session, toss_calendar)
    last_confirmed_str = confirmed[-1]["date"] if confirmed else ""
    is_stale = False
    reason = ""

    if not confirmed:
        is_stale = True
        if excluded_unconfirmed_count > 0:
            reason = f"장중 미확정 일봉({excluded_unconfirmed_count}건) 제외 후 사용 가능한 확정 일봉이 없습니다."
        else:
            reason = "유효한 확정 일봉 데이터가 없습니다."
    elif enforce_recency:
        last_dt = date.fromisoformat(last_confirmed_str)
        trading_days_behind = _count_trading_days_between(m, last_dt, expected_latest)
        if trading_days_behind > max_stale_trading_days:
            is_stale = True
            reason = (
                f"확정 일봉 최신성 부족(마지막 확정일 {last_confirmed_str}, "
                f"기대 최근 거래일 {expected_latest.isoformat()}, {trading_days_behind}거래일 지연)"
            )

    return {
        "valid": bool(len(confirmed) > 0 and not is_stale),
        "candles": confirmed,
        "raw_count": len(raw_list),
        "confirmed_count": len(confirmed),
        "duplicate_count": duplicate_count,
        "unsorted_input": unsorted_input,
        "invalid_count": invalid_count,
        "excluded_unconfirmed_count": excluded_unconfirmed_count,
        "last_confirmed_date": last_confirmed_str,
        "expected_latest_date": expected_latest.isoformat(),
        "is_stale": is_stale,
        "reason": reason,
    }


def compute_indicators(candles: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute swing trading technical indicators from daily OHLCV candles."""
    if not candles or len(candles) < 5:
        return {"enough_data": False}

    df = pd.DataFrame(candles)
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["close"]).reset_index(drop=True)
    if len(df) < 5:
        return {"enough_data": False}

    close = df["close"]
    vol = df["volume"]

    ma5 = float(close.rolling(5).mean().iloc[-1]) if len(df) >= 5 else float(close.iloc[-1])
    ma20 = float(close.rolling(20).mean().iloc[-1]) if len(df) >= 20 else ma5
    ma60 = float(close.rolling(60).mean().iloc[-1]) if len(df) >= 60 else ma20

    # RSI(14)
    delta = close.diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    rs = gain / loss.replace(0, np.nan)
    rsi_series = 100 - (100 / (1 + rs))
    rsi14 = float(rsi_series.iloc[-1]) if not pd.isna(rsi_series.iloc[-1]) else 50.0

    # MACD(12, 26, 9)
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    macd = ema12 - ema26
    signal = macd.ewm(span=9, adjust=False).mean()

    # Volume ratio vs 20-day avg
    avg_vol20 = float(vol.rolling(20).mean().iloc[-1]) if len(df) >= 20 else float(vol.mean())
    vol_ratio = float(vol.iloc[-1] / avg_vol20) if avg_vol20 > 0 else 1.0

    # 5일 수익률
    ret_5d = float((close.iloc[-1] / close.iloc[-6] - 1) * 100) if len(df) >= 6 else 0.0

    # 14일 ATR% (변동성 측정)
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr14 = float(tr.rolling(14).mean().iloc[-1]) if len(df) >= 14 else float(tr.mean())
    last_close = float(close.iloc[-1])
    prev_day_close = float(close.iloc[-2]) if len(df) >= 2 else 0.0
    change_pct = ((last_close / prev_day_close) - 1.0) * 100.0 if prev_day_close > 0 else 0.0
    atr14_pct = (atr14 / last_close * 100.0) if last_close > 0 else 0.0

    # 최근 20일 평균 거래대금 및 최근 10일 데이터 품질 점검
    trading_values = close * vol
    avg_tval20 = float(trading_values.rolling(20).mean().iloc[-1]) if len(df) >= 20 else float(trading_values.mean())
    disparity20 = ((last_close / ma20) - 1.0) * 100.0 if ma20 > 0 else 0.0
    zero_vol_10d = int((vol.tail(10) <= 0).sum())
    max_jump_10d = float(close.pct_change().abs().tail(10).max() * 100.0) if len(df) >= 2 else 0.0
    if pd.isna(max_jump_10d):
        max_jump_10d = 0.0

    return {
        "enough_data": True,
        "candle_count": int(len(df)),
        "last_date": str(df["date"].iloc[-1]) if "date" in df.columns else "",
        "last_close": last_close,
        "change_pct": round(change_pct, 2),
        "ma5": round(ma5, 4),
        "ma20": round(ma20, 4),
        "ma60": round(ma60, 4),
        "rsi14": round(rsi14, 2),
        "macd": round(float(macd.iloc[-1]), 4),
        "macd_signal": round(float(signal.iloc[-1]), 4),
        "volume_ratio_20d": round(vol_ratio, 2),
        "return_5d_pct": round(ret_5d, 2),
        "atr14_pct": round(atr14_pct, 2),
        "avg_trading_value_20d": round(avg_tval20, 2),
        "ma20_disparity_pct": round(disparity20, 2),
        "zero_volume_days_10d": zero_vol_10d,
        "max_daily_jump_10d_pct": round(max_jump_10d, 2),
        "above_ma20": bool(last_close >= ma20),
        "above_ma60": bool(last_close >= ma60),
        "ma20_above_ma60": bool(ma20 >= ma60),
    }
