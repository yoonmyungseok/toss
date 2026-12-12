from __future__ import annotations

import json
import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, Optional, Set, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.trading import RuntimeSetting

logger = logging.getLogger("toss_trader")

KST = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")

# 토스 Open API 캘린더 미연동 시 사용하는 기본 고정 휴장일(추정 폴백, 매년 변동 휴장일은 토스 캘린더 우선)
DEFAULT_KR_HOLIDAYS: Set[str] = {
    # 2026
    "2026-01-01", "2026-02-16", "2026-02-17", "2026-02-18", "2026-03-01",
    "2026-03-02", "2026-05-01", "2026-05-05", "2026-05-24", "2026-05-25",
    "2026-06-03", "2026-06-06", "2026-08-15", "2026-08-17", "2026-09-24",
    "2026-09-25", "2026-09-26", "2026-10-03", "2026-10-05", "2026-10-09",
    "2026-12-25", "2026-12-31",
    # 2027
    "2027-01-01", "2027-02-06", "2027-02-07", "2027-02-08", "2027-02-09",
    "2027-03-01", "2027-05-01", "2027-05-05", "2027-05-13", "2027-06-06",
    "2027-08-15", "2027-08-16", "2027-09-14", "2027-09-15", "2027-09-16",
    "2027-10-03", "2027-10-04", "2027-10-09", "2027-10-11", "2027-12-25",
    "2027-12-27", "2027-12-31",
    # 2028
    "2028-01-01", "2028-01-26", "2028-01-27", "2028-01-28", "2028-03-01",
    "2028-05-01", "2028-05-02", "2028-05-05", "2028-06-06", "2028-08-15",
    "2028-10-02", "2028-10-03", "2028-10-04", "2028-10-05", "2028-10-09",
    "2028-12-25", "2028-12-31",
}

DEFAULT_US_HOLIDAYS: Set[str] = {
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
    "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
}

_MARKET_CALENDAR_CACHE: Dict[Tuple[str, str], Dict[str, Any]] = {}


def clear_market_calendar_cache() -> None:
    """메모리 내 일일 장 운영 캘린더 캐시를 비웁니다."""
    _MARKET_CALENDAR_CACHE.clear()


async def get_cached_market_calendar(
    db: Optional[AsyncSession],
    toss_broker: Any,
    market: str = "KR",
    target_date: Optional[date] = None,
) -> Optional[Dict[str, Any]]:
    """
    TossBroker.get_market_calendar 결과를 (시장, 일자) 기준으로 일일 1회 메모리 및 DB에 캐시합니다.
    토스 브로커가 미설정되었거나 조회에 실패하면 None을 반환해 기본 휴장일 폴백을 사용합니다.
    """
    m = "US" if market.upper() == "US" else "KR"
    d = target_date or get_market_now(m).date()
    date_str = d.isoformat()
    cache_key = (m, date_str)

    if cache_key in _MARKET_CALENDAR_CACHE:
        return _MARKET_CALENDAR_CACHE[cache_key]

    db_key = f"market_calendar:{m}:{date_str}"
    if db is not None:
        try:
            row = await db.get(RuntimeSetting, db_key)
            if row is not None and row.value_json:
                parsed = json.loads(row.value_json)
                if isinstance(parsed, dict):
                    _MARKET_CALENDAR_CACHE[cache_key] = parsed
                    return parsed
        except Exception as exc:
            logger.debug("시장 캘린더 DB 캐시 조회 실패(%s): %s", db_key, exc)

    if toss_broker is None or not getattr(toss_broker, "_is_configured", lambda: False)():
        return None

    try:
        cal = await toss_broker.get_market_calendar(db, m, date_str=date_str)
    except Exception as exc:
        logger.debug("토스 장 운영 캘린더 조회 실패(%s, %s): %s", m, date_str, exc)
        return None

    if not isinstance(cal, dict):
        return None

    _MARKET_CALENDAR_CACHE[cache_key] = cal
    if db is not None:
        try:
            existing = await db.get(RuntimeSetting, db_key)
            payload = json.dumps(cal, ensure_ascii=False)
            if existing is None:
                db.add(RuntimeSetting(key=db_key, value_json=payload))
            else:
                existing.value_json = payload
            await db.commit()
        except Exception as exc:
            logger.debug("시장 캘린더 DB 캐시 저장 실패(%s): %s", db_key, exc)

    return cal


def get_market_now(market: str) -> datetime:
    """시장별 현지 시각(KR: KST, US: ET/서머타임 자동 반영)을 반환합니다."""
    tz = ET if market.upper() == "US" else KST
    return datetime.now(tz)


def is_us_dst(now_et: Optional[datetime] = None) -> bool:
    """미국 동부시간이 현재 서머타임(EDT)인지 반환합니다."""
    dt = (now_et or get_market_now("US")).astimezone(ET)
    dst = dt.dst()
    return dst is not None and dst.total_seconds() > 0


def is_market_holiday(
    market: str,
    target_date: Optional[date] = None,
    toss_calendar: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """
    주말, 토스 Open API 장 운영 캘린더, 기본 휴장일을 종합해 휴장 여부를 판정합니다.
    토스 Open API 문서 기준: integrated(또는 regularMarket)가 null이면 휴장일입니다.
    """
    m = "US" if market.upper() == "US" else "KR"
    d = target_date or get_market_now(m).date()

    if d.weekday() >= 5:
        return True, "주말 휴장"

    if toss_calendar is not None:
        cal_day = toss_calendar["today"] if isinstance(toss_calendar.get("today"), dict) else toss_calendar
        if m == "KR":
            if cal_day.get("integrated") is None and cal_day.get("regularMarket") is None:
                return True, "토스 캘린더 기준 국내 휴장일"
        else:
            if cal_day.get("regularMarket") is None:
                return True, "토스 캘린더 기준 미국 휴장일"

    d_str = d.isoformat()
    holidays = DEFAULT_US_HOLIDAYS if m == "US" else DEFAULT_KR_HOLIDAYS
    if d_str in holidays:
        return True, f"{m} 공휴일 휴장 ({d_str})"

    return False, "정상 거래일"


def _parse_calendar_time(raw_val: Any, tz: ZoneInfo) -> Optional[time]:
    """캘린더 필드의 HH:MM[:SS] 또는 ISO 8601 시각 문자열을 시장 현지 time으로 파싱합니다."""
    if not isinstance(raw_val, str):
        return None
    val = raw_val.strip()
    if not val:
        return None
    if "T" in val or val.endswith("Z"):
        try:
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                return None
            return dt.astimezone(tz).time().replace(microsecond=0)
        except ValueError:
            return None
    parts = val.split(":")
    if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
        return None
    try:
        hh, mm = int(parts[0]), int(parts[1])
        ss = int(parts[2]) if len(parts) == 3 else 0
        return time(hh, mm, ss)
    except ValueError:
        return None


def _resolve_calendar_session_window(
    tz: ZoneInfo,
    toss_calendar: Optional[Dict[str, Any]],
    default_open: time,
    default_close: time,
) -> Tuple[time, time, str, bool, str]:
    """토스 캘린더의 개장·마감 시각을 검증해 반환합니다. 형식/의미가 손상된 경우 Fail-Closed 처리합니다."""
    if toss_calendar is None:
        return default_open, default_close, "default_fallback", True, ""
    if not isinstance(toss_calendar, dict):
        return default_open, default_close, "invalid_calendar", False, "장 운영 캘린더 응답 형식이 올바르지 않아 매매를 보류합니다"

    cal_day = toss_calendar["today"] if isinstance(toss_calendar.get("today"), dict) else toss_calendar
    reg = cal_day.get("regularMarket")
    if reg is None:
        return default_open, default_close, "toss_calendar_holiday", True, ""
    if not isinstance(reg, dict):
        return default_open, default_close, "invalid_calendar", False, "장 운영 캘린더 regularMarket 형식이 올바르지 않아 매매를 보류합니다"

    open_keys = ("openTime", "startTime", "openAt", "startAt", "open", "start")
    close_keys = ("closeTime", "endTime", "closeAt", "endAt", "close", "end")
    raw_open = next((reg[k] for k in open_keys if k in reg and reg[k] is not None), None)
    raw_close = next((reg[k] for k in close_keys if k in reg and reg[k] is not None), None)

    if raw_open is None and raw_close is None:
        return default_open, default_close, "toss_calendar_default_hours", True, ""
    if raw_open is None or raw_close is None:
        return default_open, default_close, "invalid_calendar", False, "장 운영 캘린더 개장/마감 시각 쌍이 불완전해 매매를 보류합니다"

    parsed_open = _parse_calendar_time(raw_open, tz)
    parsed_close = _parse_calendar_time(raw_close, tz)
    if parsed_open is None or parsed_close is None or parsed_open >= parsed_close:
        return default_open, default_close, "invalid_calendar", False, "장 운영 캘린더 개장/마감 시각 검증 실패로 매매를 보류합니다"

    return parsed_open, parsed_close, "toss_calendar_custom", True, ""


def get_market_session_status(
    market: str,
    now: Optional[datetime] = None,
    toss_calendar: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """시장별 정규장 개장 여부, 확정 일봉 가용 여부, 서머타임 정보를 반환합니다."""
    m = "US" if market.upper() == "US" else "KR"
    tz = ET if m == "US" else KST
    local_dt = (now or datetime.now(timezone.utc)).astimezone(tz)
    kst_dt = local_dt.astimezone(KST)

    holiday, holiday_reason = is_market_holiday(m, local_dt.date(), toss_calendar)

    if m == "KR":
        default_open, default_close = time(9, 0), time(15, 30)
        dst = False
    else:
        default_open, default_close = time(9, 30), time(16, 0)
        dst = is_us_dst(local_dt)

    open_t, close_t, calendar_source, schedule_valid, invalid_reason = _resolve_calendar_session_window(
        tz, toss_calendar, default_open, default_close
    )
    if m == "KR":
        session_kst_desc = f"{open_t.strftime('%H:%M')} ~ {close_t.strftime('%H:%M')} KST"
    else:
        session_kst_desc = "22:30 ~ 05:00 KST (서머타임 EDT)" if dst else "23:30 ~ 06:00 KST (동절기 EST)"

    if holiday:
        is_open = False
        status_text = holiday_reason
    elif not schedule_valid:
        is_open = False
        status_text = invalid_reason
    elif local_dt.time() < open_t:
        is_open = False
        status_text = f"정규장 개장 전 ({local_dt.strftime('%H:%M')} 현지시각)"
    elif local_dt.time() >= close_t:
        is_open = False
        status_text = f"정규장 마감 ({local_dt.strftime('%H:%M')} 현지시각)"
    else:
        is_open = True
        status_text = "정규장 운영 중"

    # 장 마감 후 확정 일봉 사용 가능 여부: 주말/휴장이거나 마감 시각 이상이면 당일 확정, 개장 중/일정 오류 시 미확정
    daily_confirmed = schedule_valid and (not is_open) and (holiday or local_dt.time() >= close_t)

    return {
        "market": m,
        "timezone": str(tz),
        "local_time": local_dt.isoformat(),
        "kst_time": kst_dt.isoformat(),
        "is_dst": dst,
        "session_kst_desc": session_kst_desc,
        "open_time": open_t.strftime("%H:%M:%S"),
        "close_time": close_t.strftime("%H:%M:%S"),
        "calendar_source": calendar_source,
        "schedule_valid": schedule_valid,
        "is_holiday": holiday,
        "is_regular_open": is_open,
        "status_text": status_text,
        "daily_candle_confirmed": daily_confirmed,
    }


def next_trading_date(market: str, from_date: date) -> date:
    """주말과 기본 휴장일을 건너뛴 다음 거래일을 반환합니다."""
    m = "US" if market.upper() == "US" else "KR"
    cur = from_date + timedelta(days=1)
    for _ in range(15):
        holiday, _ = is_market_holiday(m, cur)
        if not holiday:
            return cur
        cur += timedelta(days=1)
    return cur
