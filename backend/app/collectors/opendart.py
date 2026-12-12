from __future__ import annotations

import asyncio
import io
import json
import logging
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import httpx

from app.config import settings

logger = logging.getLogger("toss_trader.opendart")

KST = timezone(timedelta(hours=9))
OPENDART_BASE_URL = "https://opendart.fss.or.kr/api"
CORP_CODE_CACHE_TTL_SEC = 7 * 24 * 3600
CORPORATE_ACTION_KEYWORDS = (
    "액면분할",
    "액면병합",
    "상장폐지",
    "거래정지",
    "무상증자",
    "분할",
    "합병",
    "감자",
)

_corp_code_map: Dict[str, str] = {}
_corp_code_loaded_at: float = 0.0
_corp_code_lock = asyncio.Lock()

_last_error: Optional[str] = None
_last_error_at: Optional[datetime] = None
_last_ok_at: Optional[datetime] = None


def _record_opendart_error(summary: str) -> None:
    global _last_error, _last_error_at
    _last_error = str(summary)[:240]
    _last_error_at = datetime.now(timezone.utc)
    logger.warning("OpenDART error: %s", _last_error)


def _record_opendart_ok() -> None:
    global _last_error, _last_ok_at
    _last_error = None
    _last_ok_at = datetime.now(timezone.utc)


def get_opendart_health() -> Dict[str, Any]:
    """최근 OpenDART 연동 상태, 오류 요약 및 확인 한계를 반환합니다."""
    configured = _is_dart_configured()
    if not configured:
        status = "UNCONFIGURED"
        follow_up = "DART_API_KEY가 미설정 상태입니다. 국내 공시 기반 기업행위 점검을 사용하려면 키를 설정하고, 미설정 상태에서는 토스증권·전자공시(DART)에서 권리락·분할·합병 여부를 직접 확인하세요."
    elif _last_error is not None:
        status = "ERROR"
        follow_up = "최근 OpenDART 공시 조회에 실패했습니다. 토스증권·전자공시(DART)에서 최신 공시를 직접 확인하세요."
    else:
        status = "OK"
        follow_up = "공시 제목 키워드 기반 제한적 점검만 수행합니다. 정형 권리락·배당락·분할 비율은 직접 확인하세요."
    return {
        "configured": configured,
        "ok": configured and _last_error is None,
        "status": status,
        "keyword_only_check": True,
        "verification_note": "공시 제목 키워드 기반 제한적 점검(정형 권리락·분할비율 데이터 미제공)",
        "follow_up_action": follow_up,
        "last_error": _last_error,
        "last_error_at": _last_error_at.isoformat() if _last_error_at else None,
        "last_ok_at": _last_ok_at.isoformat() if _last_ok_at else None,
    }


def _is_dart_configured() -> bool:
    key = (settings.DART_API_KEY or "").strip()
    return bool(key and not key.startswith("your_"))


def _cache_file_path() -> Path:
    base_dir = Path(settings.AI_TELEMETRY_DIR or "data")
    return base_dir / "dart_corp_codes.json"


def _parse_corp_code_zip(content: bytes) -> Dict[str, str]:
    """Parse OpenDART corpCode.xml ZIP bytes into {stock_code: corp_code}."""
    mapping: Dict[str, str] = {}
    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        xml_names = [n for n in zf.namelist() if n.lower().endswith(".xml")]
        if not xml_names:
            return mapping
        with zf.open(xml_names[0]) as fp:
            tree = ET.parse(fp)
            root = tree.getroot()
            for item in root.findall("list"):
                stock_code = (item.findtext("stock_code") or "").strip()
                corp_code = (item.findtext("corp_code") or "").strip()
                if len(stock_code) == 6 and stock_code.isdigit() and corp_code:
                    mapping[stock_code] = corp_code
    return mapping


async def get_corp_code_map() -> Dict[str, str]:
    """Return cached {6-digit stock_code: 8-digit corp_code} map from OpenDART."""
    global _corp_code_map, _corp_code_loaded_at

    if not _is_dart_configured():
        return {}

    now = time.time()
    if _corp_code_map and (now - _corp_code_loaded_at) < CORP_CODE_CACHE_TTL_SEC:
        return _corp_code_map

    async with _corp_code_lock:
        now = time.time()
        if _corp_code_map and (now - _corp_code_loaded_at) < CORP_CODE_CACHE_TTL_SEC:
            return _corp_code_map

        cache_path = _cache_file_path()
        if cache_path.exists():
            try:
                stat = cache_path.stat()
                if (now - stat.st_mtime) < CORP_CODE_CACHE_TTL_SEC:
                    loaded = json.loads(cache_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and loaded:
                        _corp_code_map = {str(k): str(v) for k, v in loaded.items()}
                        _corp_code_loaded_at = stat.st_mtime
                        return _corp_code_map
            except Exception:
                pass

        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.get(
                    f"{OPENDART_BASE_URL}/corpCode.xml",
                    params={"crtfc_key": settings.DART_API_KEY.strip()},
                )
            if resp.status_code == 200 and resp.content[:2] == b"PK":
                mapping = _parse_corp_code_zip(resp.content)
                if mapping:
                    _corp_code_map = mapping
                    _corp_code_loaded_at = time.time()
                    _record_opendart_ok()
                    try:
                        cache_path.parent.mkdir(parents=True, exist_ok=True)
                        cache_path.write_text(
                            json.dumps(mapping, ensure_ascii=False),
                            encoding="utf-8",
                        )
                    except Exception:
                        pass
                    return _corp_code_map
                _record_opendart_error("corpCode.xml 응답에서 종목 매핑을 파싱하지 못했습니다.")
            else:
                _record_opendart_error(f"corpCode.xml 비정상 응답 (HTTP {resp.status_code})")
        except Exception as exc:
            _record_opendart_error(f"corpCode.xml 요청 실패: {type(exc).__name__}: {exc}")

    return _corp_code_map


async def inspect_recent_disclosures(
    symbol: str,
    days: int = 14,
    limit: int = 20,
    *,
    market: str = "KR",
) -> Dict[str, Any]:
    """
    종목의 최근 OpenDART 공시 및 기업행위 확인 상태를 상세히 점검합니다.
    주의: 공시 제목의 키워드 검색만 수행하므로, 키워드 미감지가 곧 기업행위 부재를 보장하지는 않습니다.
    """
    sym = (symbol or "").strip()
    mkt = (market or "KR").upper()
    base_result: Dict[str, Any] = {
        "symbol": sym,
        "market": mkt,
        "verification_status": "UNCONFIRMED",
        "confirmed_complete": False,
        "keyword_only_check": True,
        "disclosures": [],
        "events": [],
        "total_count": None,
        "total_page": None,
        "truncated": False,
        "reason": "",
        "follow_up_action": "",
    }

    if mkt != "KR":
        return {
            **base_result,
            "verification_status": "UNSUPPORTED_MARKET",
            "reason": f"{mkt} 시장은 OpenDART 공시 점검 대상이 아닙니다.",
            "follow_up_action": "해외 종목은 토스증권·현지 공시에서 액면분할·병합·배당락 여부를 직접 확인하세요.",
        }

    if not sym or not (len(sym) == 6 and sym.isdigit()):
        return {
            **base_result,
            "verification_status": "UNMAPPED",
            "reason": f"유효한 국내 6자리 종목코드가 아닙니다({sym}).",
            "follow_up_action": "종목코드를 확인하고 전자공시(DART)에서 직접 조회하세요.",
        }

    if not _is_dart_configured():
        return {
            **base_result,
            "verification_status": "UNCONFIGURED",
            "reason": "DART_API_KEY가 설정되지 않아 공시 기반 기업행위 확인이 미확인 상태입니다.",
            "follow_up_action": "backend/.env에 DART_API_KEY를 설정하거나 토스증권·전자공시(DART)에서 기업행위를 직접 확인하세요.",
        }

    corp_map = await get_corp_code_map()
    if not corp_map and _last_error:
        return {
            **base_result,
            "verification_status": "FETCH_ERROR",
            "reason": f"OpenDART 고유번호(corpCode.xml) 조회 실패로 공시를 확인할 수 없습니다({_last_error}).",
            "follow_up_action": "네트워크·DART API 상태를 확인하고 전자공시(DART)에서 직접 확인하세요.",
        }

    corp_code = corp_map.get(sym)
    if not corp_code:
        return {
            **base_result,
            "verification_status": "UNMAPPED",
            "reason": f"OpenDART 고유번호 매핑에서 종목({sym})을 찾지 못했습니다.",
            "follow_up_action": "ETF·신규상장·매핑 누락 종목 여부를 확인하고 전자공시(DART)에서 직접 조회하세요.",
        }

    end_dt = datetime.now(KST).date()
    bgn_dt = end_dt - timedelta(days=max(1, int(days)))
    page_count = max(1, min(int(limit), 100))
    params = {
        "crtfc_key": settings.DART_API_KEY.strip(),
        "corp_code": corp_code,
        "bgn_de": bgn_dt.strftime("%Y%m%d"),
        "end_de": end_dt.strftime("%Y%m%d"),
        "page_no": "1",
        "page_count": str(page_count),
    }

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(f"{OPENDART_BASE_URL}/list.json", params=params)
        if resp.status_code != 200:
            err_msg = f"list.json HTTP {resp.status_code} ({sym})"
            _record_opendart_error(err_msg)
            return {
                **base_result,
                "verification_status": "FETCH_ERROR",
                "reason": f"OpenDART 공시 조회 실패({err_msg}).",
                "follow_up_action": "잠시 후 재시도하거나 전자공시(DART)에서 직접 확인하세요.",
            }
        payload = resp.json()
        status = str(payload.get("status") or "").strip()
        if status == "013":
            _record_opendart_ok()
            return {
                **base_result,
                "verification_status": "VERIFIED_NONE",
                "confirmed_complete": True,
                "total_count": 0,
                "total_page": 0,
                "reason": f"최근 {days}일간 OpenDART 공시가 없습니다(status=013).",
                "follow_up_action": "조회 기간 이전의 과거 권리락·분할 일정은 토스증권·DART에서 별도 확인하세요.",
            }
        if status != "000":
            msg = str(payload.get("message") or "unknown").strip()
            err_msg = f"list.json 비정상 status={status} ({msg})"
            _record_opendart_error(err_msg)
            return {
                **base_result,
                "verification_status": "FETCH_ERROR",
                "reason": f"OpenDART 공시 응답 오류({err_msg}).",
                "follow_up_action": "DART API 키·쿼터를 확인하고 전자공시(DART)에서 직접 확인하세요.",
            }

        items = payload.get("list") or []
        total_count = int(payload.get("total_count") or len(items))
        total_page = int(payload.get("total_page") or 1)
        truncated = total_count > len(items) or total_page > 1

        results: List[str] = []
        for item in items[:page_count]:
            rcept_dt = str(item.get("rcept_dt", "")).strip()
            if len(rcept_dt) == 8:
                dt_fmt = f"{rcept_dt[:4]}-{rcept_dt[4:6]}-{rcept_dt[6:]}"
            else:
                dt_fmt = rcept_dt
            report_nm = str(item.get("report_nm", "")).strip()
            flr_nm = str(item.get("flr_nm", "")).strip()
            if report_nm:
                suffix = f" ({flr_nm})" if flr_nm else ""
                results.append(f"[공시 {dt_fmt}] {report_nm}{suffix}")

        _record_opendart_ok()
        events = detect_corporate_action_events(results)
        if events:
            return {
                **base_result,
                "verification_status": "DETECTED",
                "confirmed_complete": not truncated,
                "disclosures": results,
                "events": events,
                "total_count": total_count,
                "total_page": total_page,
                "truncated": truncated,
                "reason": f"공시 제목에서 기업행위 키워드 감지({events[0]['keyword']}).",
                "follow_up_action": "원장 수량·평단가 정합성 및 거래정지/권리락 일정을 직접 확인한 뒤 수동 대응하세요.",
            }

        if truncated:
            return {
                **base_result,
                "verification_status": "TRUNCATED",
                "confirmed_complete": False,
                "disclosures": results,
                "total_count": total_count,
                "total_page": total_page,
                "truncated": True,
                "reason": f"수집 범위 초과로 일부 공시만 확인됨({len(items)}/{total_count}건, {total_page}페이지).",
                "follow_up_action": "미확인 공시가 남아 있으므로 전자공시(DART)에서 전체 공시를 확인하세요.",
            }

        return {
            **base_result,
            "verification_status": "VERIFIED_NO_KEYWORD",
            "confirmed_complete": True,
            "disclosures": results,
            "total_count": total_count,
            "total_page": total_page,
            "truncated": False,
            "reason": f"최근 {days}일간 공시 {len(results)}건 제목 키워드 미감지(제목 기반 제한적 점검).",
            "follow_up_action": "제목 키워드만으로 모든 기업행위가 확인되지 않으므로 정형 권리락·분할 여부는 별도 확인하세요.",
        }
    except Exception as exc:
        err_msg = f"list.json 요청 실패 ({sym}): {type(exc).__name__}: {exc}"
        _record_opendart_error(err_msg)
        return {
            **base_result,
            "verification_status": "FETCH_ERROR",
            "reason": f"OpenDART 공시 요청 예외({err_msg}).",
            "follow_up_action": "네트워크 연결을 확인하고 전자공시(DART)에서 직접 확인하세요.",
        }


async def fetch_recent_disclosures(
    symbol: str,
    days: int = 14,
    limit: int = 5,
) -> List[str]:
    """기존 호환용: 최근 OpenDART 공시 요약 문자열 목록을 반환합니다."""
    res = await inspect_recent_disclosures(symbol, days=days, limit=limit, market="KR")
    return list(res.get("disclosures") or [])


def detect_corporate_action_events(disclosures: Optional[Sequence[Any]]) -> List[Dict[str, Any]]:
    """Detect corporate action keywords in recent disclosure titles."""
    if not disclosures:
        return []

    events: List[Dict[str, Any]] = []
    for item in disclosures:
        if isinstance(item, dict):
            title = str(item.get("report_nm") or item.get("title") or "").strip()
        else:
            title = str(item or "").strip()
        if not title:
            continue
        matched = [kw for kw in CORPORATE_ACTION_KEYWORDS if kw in title]
        if matched:
            events.append(
                {
                    "keyword": matched[0],
                    "keywords": matched,
                    "title": title,
                }
            )
    return events
