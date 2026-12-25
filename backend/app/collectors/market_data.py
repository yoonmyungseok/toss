from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx


HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}

# Representative liquid domestic stocks as fallback if external scan API is unreachable
FALLBACK_UNIVERSE = [
    {"symbol": "005930", "name": "삼성전자", "price": 55000.0, "change_pct": 1.2, "trading_value": 500_000_000_000, "scan_source": "VOLUME"},
    {"symbol": "000660", "name": "SK하이닉스", "price": 185000.0, "change_pct": 2.1, "trading_value": 420_000_000_000, "scan_source": "VOLUME"},
    {"symbol": "035720", "name": "카카오", "price": 41500.0, "change_pct": 3.4, "trading_value": 150_000_000_000, "scan_source": "SURGE"},
    {"symbol": "035420", "name": "NAVER", "price": 192000.0, "change_pct": 0.8, "trading_value": 120_000_000_000, "scan_source": "VOLUME"},
    {"symbol": "068270", "name": "셀트리온", "price": 182000.0, "change_pct": 1.5, "trading_value": 110_000_000_000, "scan_source": "VOLUME"},
    {"symbol": "069500", "name": "KODEX 200", "price": 34500.0, "change_pct": 0.9, "trading_value": 200_000_000_000, "scan_source": "VOLUME"},
    {"symbol": "323410", "name": "카카오뱅크", "price": 23500.0, "change_pct": 2.6, "trading_value": 85_000_000_000, "scan_source": "SURGE"},
    {"symbol": "005380", "name": "현대차", "price": 215000.0, "change_pct": 1.1, "trading_value": 160_000_000_000, "scan_source": "VOLUME", "market": "KR", "currency": "KRW", "security_type": "STOCK"},
]


async def scan_top_stocks(top_volume: int = 15, top_surge: int = 10) -> List[Dict[str, Any]]:
    """Scan KOSPI/KOSDAQ top trading-value and top surge stocks."""
    results: Dict[str, Dict[str, Any]] = {}

    endpoints = [
        ("VOLUME", f"https://m.stock.naver.com/api/stocks/quantTop/KOSPI?page=1&pageSize={top_volume}"),
        ("SURGE", f"https://m.stock.naver.com/api/stocks/up/KOSPI?page=1&pageSize={top_surge}"),
        ("SURGE", f"https://m.stock.naver.com/api/stocks/up/KOSDAQ?page=1&pageSize={max(5, top_surge // 2)}"),
    ]

    try:
        async with httpx.AsyncClient(timeout=8.0, headers=HEADERS) as client:
            for source, url in endpoints:
                resp = await client.get(url)
                if resp.status_code != 200:
                    continue
                payload = resp.json()
                stocks = payload.get("stocks", [])
                for s in stocks:
                    code = s.get("itemCode") or s.get("reutersCode", "")
                    if not code or len(code) != 6 or not code.isdigit():
                        continue
                    price = float(str(s.get("closePrice", "0")).replace(",", "") or 0)
                    chg = float(str(s.get("fluctuationsRatio", "0")).replace(",", "") or 0)
                    tval = float(str(s.get("accumulatedTradingValue", "0")).replace(",", "") or 0) * 1_000_000
                    if price <= 0:
                        continue
                    if code not in results:
                        results[code] = {
                            "symbol": code,
                            "name": s.get("stockName", code),
                            "price": price,
                            "change_pct": chg,
                            "trading_value": tval,
                            "scan_source": source,
                        }
    except Exception:
        pass

    if not results:
        return FALLBACK_UNIVERSE
    return list(results.values())


async def fetch_market_regime() -> Dict[str, Any]:
    """Fetch KOSPI & KOSDAQ indices and compute domestic market regime."""
    kospi_val, kospi_chg = 2500.0, 0.0
    kosdaq_val, kosdaq_chg = 720.0, 0.0
    source = "fallback"

    try:
        async with httpx.AsyncClient(timeout=6.0, headers=HEADERS) as client:
            r1 = await client.get("https://m.stock.naver.com/api/index/KOSPI/basic")
            r2 = await client.get("https://m.stock.naver.com/api/index/KOSDAQ/basic")
            if r1.status_code == 200:
                d1 = r1.json()
                kospi_val = float(str(d1.get("closePrice", "2500")).replace(",", ""))
                kospi_chg = float(str(d1.get("fluctuationsRatio", "0")).replace(",", ""))
                source = "naver_finance"
            if r2.status_code == 200:
                d2 = r2.json()
                kosdaq_val = float(str(d2.get("closePrice", "720")).replace(",", ""))
                kosdaq_chg = float(str(d2.get("fluctuationsRatio", "0")).replace(",", ""))
                source = "naver_finance"
    except Exception:
        pass

    avg_chg = (kospi_chg + kosdaq_chg) / 2.0
    if avg_chg >= 1.0:
        regime = "BULL_MOMENTUM"
        risk_level = "LOW"
        rec_cash_pct = 10
    elif avg_chg <= -1.5:
        regime = "RISK_OFF"
        risk_level = "HIGH"
        rec_cash_pct = 50
    elif avg_chg < -0.5:
        regime = "CAUTIOUS"
        risk_level = "MEDIUM_HIGH"
        rec_cash_pct = 30
    else:
        regime = "NEUTRAL_SWING"
        risk_level = "MEDIUM"
        rec_cash_pct = 20

    return {
        "kospi": {"price": kospi_val, "change_pct": kospi_chg},
        "kosdaq": {"price": kosdaq_val, "change_pct": kosdaq_chg},
        "regime": regime,
        "risk_level": risk_level,
        "recommended_cash_pct": rec_cash_pct,
        "source": source,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }


async def fetch_macro_briefing() -> Dict[str, Any]:
    """Fetch USD/KRW exchange rate and macro summary."""
    usd_krw = 1430.0
    usd_chg = 0.0
    source = "fallback"

    try:
        async with httpx.AsyncClient(timeout=6.0, headers=HEADERS) as client:
            resp = await client.get("https://m.stock.naver.com/front-api/marketIndex/productDetail?category=exchange&reutersCode=FX_USDKRW")
            if resp.status_code == 200:
                res = resp.json().get("result", {})
                if res.get("closePrice"):
                    usd_krw = float(str(res["closePrice"]).replace(",", ""))
                    usd_chg = float(str(res.get("fluctuationsRatio", "0")).replace(",", ""))
                    source = "naver_finance"
    except Exception:
        pass

    return {
        "usd_krw": usd_krw,
        "usd_krw_change_pct": usd_chg,
        "us_market_note": "S&P500 / NASDAQ 전일 마감 및 외국인 수급 연동 체크",
        "next_macro_event": "한국은행 금통위 / 미국 FOMC 및 CPI 발표 일정 주시",
        "source": source,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }


def _select_universe_slot_items(
    ordered: List[Dict[str, Any]],
    seed_rows: List[Dict[str, Any]],
    *,
    slot: int,
    limit: int = 12,
) -> tuple[List[Dict[str, Any]], int]:
    """토스 교차 정렬 목록에 공개 유동성 씨드(토스 활성 종목 매칭분)를 결합해 슬롯별 최대 limit건을 선택합니다."""
    if not ordered:
        return [], 0
    by_symbol = {item["symbol"]: item for item in ordered}
    matched_seeds: List[Dict[str, Any]] = []
    seen_seed: set[str] = set()
    for row in seed_rows:
        sym = str(row.get("symbol") or "").strip()
        if sym in by_symbol and sym not in seen_seed:
            seen_seed.add(sym)
            merged = dict(by_symbol[sym])
            if not float(merged.get("price") or 0.0) and float(row.get("price") or 0.0) > 0:
                merged["price"] = float(row["price"])
            if not float(merged.get("change_pct") or 0.0) and row.get("change_pct") is not None:
                merged["change_pct"] = float(row.get("change_pct") or 0.0)
            if not float(merged.get("trading_value") or 0.0) and float(row.get("trading_value") or 0.0) > 0:
                merged["trading_value"] = float(row["trading_value"])
            matched_seeds.append(merged)

    seed_quota = min(len(matched_seeds), limit // 2) if matched_seeds else 0
    picked_seeds: List[Dict[str, Any]] = []
    if seed_quota > 0:
        seed_offset = (slot * seed_quota) % len(matched_seeds)
        rotated_seeds = matched_seeds[seed_offset:] + matched_seeds[:seed_offset]
        picked_seeds = rotated_seeds[:seed_quota]

    picked_seed_syms = {item["symbol"] for item in picked_seeds}
    rest_pool = [item for item in ordered if item["symbol"] not in picked_seed_syms]
    rest_quota = min(len(rest_pool), limit - len(picked_seeds))
    picked_rest: List[Dict[str, Any]] = []
    if rest_quota > 0:
        rest_offset = (slot * rest_quota) % len(rest_pool)
        rotated_rest = rest_pool[rest_offset:] + rest_pool[:rest_offset]
        picked_rest = rotated_rest[:rest_quota]

    return picked_seeds + picked_rest, len(picked_seeds)


async def scan_market_universe(
    market: str = "KR",
    *,
    include_etf: bool = False,
    top_volume: int = 15,
    top_surge: int = 10,
    toss_broker: Any = None,
    db: Any = None,
) -> Dict[str, Any]:
    """국내(KR) 후보 탐색 대상 유니버스와 탐색 범위 한계를 반환합니다."""
    m = "KR"
    now_iso = datetime.now(timezone.utc).isoformat()

    # 1. 토스 Open API가 설정된 경우 공식 마켓별 전체 종목 조회(/api/v1/stocks/all) 우선 사용
    if toss_broker is not None and db is not None and getattr(toss_broker, "_is_configured", lambda: False)():
        target_markets = ["KOSPI", "KOSDAQ"]
        collected: List[Dict[str, Any]] = []
        for mk in target_markets:
            rows = await toss_broker.list_stocks(db, market=mk, status="ACTIVE")
            for r in rows:
                sec_type = str(r.get("securityType") or "STOCK")
                is_etf = "ETF" in sec_type or "ETN" in sec_type
                if not include_etf and is_etf:
                    continue
                if not include_etf and r.get("commonShare") is False:
                    continue
                sym = str(r.get("symbol") or "").strip()
                if not sym:
                    continue
                collected.append(
                    {
                        "symbol": sym,
                        "name": str(r.get("name") or r.get("koreanName") or sym),
                        "price": 0.0,
                        "change_pct": 0.0,
                        "trading_value": 0.0,
                        "scan_source": f"TOSS_{mk}",
                        "market": m,
                        "currency": "KRW",
                        "security_type": sec_type,
                        "common_share": r.get("commonShare"),
                        "trading_suspended": bool(r.get("krxTradingSuspended") or r.get("nxtTradingSuspended")),
                        "data_source": "toss_open_api",
                        "data_timestamp": now_iso,
                    }
                )
        if collected:
            # 거래대금 순위가 없는 목록을 순위로 오인하지 않도록 시장별로 교차하고,
            # 30분 구간마다 시작점을 이동해 매번 같은 종목만 평가하지 않습니다.
            groups = {
                mk: sorted((x for x in collected if x["scan_source"] == f"TOSS_{mk}"), key=lambda x: x["symbol"])
                for mk in target_markets
            }
            ordered: List[Dict[str, Any]] = []
            for idx in range(max(len(group) for group in groups.values())):
                for mk in target_markets:
                    if idx < len(groups[mk]):
                        ordered.append(groups[mk][idx])
            kst = datetime.now(timezone(timedelta(hours=9)))
            slot = kst.date().toordinal() * 48 + kst.hour * 2 + kst.minute // 30
            seed_rows = await scan_top_stocks(top_volume=top_volume, top_surge=top_surge)
            selected_items, seed_count = _select_universe_slot_items(ordered, seed_rows, slot=slot, limit=12)
            return {
                "market": m,
                "items": selected_items,
                "total_discovered": len(collected),
                "scope_limited": True,
                "limitation_reason": (
                    f"토스증권 조회 종목 {len(collected)}건 중 공개 유동성 씨드 {seed_count}건과 "
                    f"시장별 교차 순환 {len(selected_items) - seed_count}건을 결합해 30분마다 최대 12건을 평가합니다. "
                    "토스 제공 거래대금 순위가 아니며 전체 시장을 한 번에 평가하지 않습니다."
                ),
                "data_source": "toss_open_api",
                "fetched_at": now_iso,
            }

    # 2. 토스 API 미설정 시 합법적 공개 폴백
    scanned = await scan_top_stocks(top_volume=top_volume, top_surge=top_surge)
    for item in scanned:
        item.setdefault("market", "KR")
        item.setdefault("currency", "KRW")
        item.setdefault("security_type", "ETF" if "KODEX" in item.get("name", "") or "TIGER" in item.get("name", "") else "STOCK")
        item.setdefault("data_source", "naver_finance_fallback")
        item.setdefault("data_timestamp", now_iso)
    if not include_etf:
        scanned = [it for it in scanned if it.get("security_type") != "ETF"]
    return {
        "market": "KR",
        "items": scanned,
        "total_discovered": len(scanned),
        "scope_limited": True,
        "limitation_reason": "토스 Open API 키 미설정으로 네이버 금융 거래대금·급등 상위 또는 대표 종목 폴백만 탐색했습니다(전체 시장 종목 아님).",
        "data_source": "naver_finance_fallback",
        "fetched_at": now_iso,
    }


async def fetch_stock_news_with_meta(symbol: str, market: str = "KR") -> List[Dict[str, str]]:
    """종목별 최근 뉴스(제목, 출처, 발행 시각)를 조회합니다."""
    url = f"https://m.stock.naver.com/api/news/stock/{symbol}?pageSize=5&page=1"
    try:
        async with httpx.AsyncClient(timeout=6.0, headers=HEADERS) as client:
            resp = await client.get(url)
        if resp.status_code != 200:
            return []
        data = resp.json()
        items_out: List[Dict[str, str]] = []
        if isinstance(data, list):
            for cluster in data:
                for item in cluster.get("items", []):
                    title = item.get("titleFull") or item.get("title")
                    if title:
                        items_out.append(
                            {
                                "title": str(title),
                                "source": str(item.get("officeName") or "네이버 금융 뉴스"),
                                "published_at": str(item.get("datetime") or ""),
                            }
                        )
        return items_out[:5]
    except Exception:
        return []


async def fetch_stock_news(symbol: str) -> List[str]:
    """기존 호환용 국내 뉴스 제목 목록 조회."""
    items = await fetch_stock_news_with_meta(symbol, market="KR")
    return [it["title"] for it in items]
