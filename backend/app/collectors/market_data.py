from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import httpx

ET_TZ = ZoneInfo("America/New_York")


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

# 미국 시장 토스 Open API 미연동 시 대표 유동성 보통주/ETF 폴백 목록(전체 시장 아님 명시)
FALLBACK_US_UNIVERSE = [
    {"symbol": "AAPL", "name": "Apple", "price": 230.0, "change_pct": 0.6, "trading_value": 8_500_000_000, "scan_source": "US_CORE", "market": "US", "currency": "USD", "security_type": "FOREIGN_STOCK"},
    {"symbol": "MSFT", "name": "Microsoft", "price": 425.0, "change_pct": 0.8, "trading_value": 7_800_000_000, "scan_source": "US_CORE", "market": "US", "currency": "USD", "security_type": "FOREIGN_STOCK"},
    {"symbol": "NVDA", "name": "NVIDIA", "price": 135.0, "change_pct": 1.9, "trading_value": 19_000_000_000, "scan_source": "US_CORE", "market": "US", "currency": "USD", "security_type": "FOREIGN_STOCK"},
    {"symbol": "AMZN", "name": "Amazon", "price": 210.0, "change_pct": 1.1, "trading_value": 6_200_000_000, "scan_source": "US_CORE", "market": "US", "currency": "USD", "security_type": "FOREIGN_STOCK"},
    {"symbol": "GOOGL", "name": "Alphabet", "price": 180.0, "change_pct": 0.7, "trading_value": 4_100_000_000, "scan_source": "US_CORE", "market": "US", "currency": "USD", "security_type": "FOREIGN_STOCK"},
    {"symbol": "SPY", "name": "SPDR S&P 500 ETF", "price": 595.0, "change_pct": 0.4, "trading_value": 25_000_000_000, "scan_source": "US_ETF", "market": "US", "currency": "USD", "security_type": "FOREIGN_ETF"},
    {"symbol": "QQQ", "name": "Invesco QQQ Trust", "price": 515.0, "change_pct": 0.6, "trading_value": 15_000_000_000, "scan_source": "US_ETF", "market": "US", "currency": "USD", "security_type": "FOREIGN_ETF"},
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


async def scan_market_universe(
    market: str = "KR",
    *,
    include_etf: bool = False,
    top_volume: int = 15,
    top_surge: int = 10,
    toss_broker: Any = None,
    db: Any = None,
) -> Dict[str, Any]:
    """국내(KR) 또는 미국(US) 후보 탐색 대상 유니버스와 탐색 범위 한계를 반환합니다."""
    m = "US" if market.upper() == "US" else "KR"
    now_iso = datetime.now(timezone.utc).isoformat()

    # 1. 토스 Open API가 설정된 경우 공식 마켓별 전체 종목 조회(/api/v1/stocks/all) 우선 사용
    if toss_broker is not None and db is not None and getattr(toss_broker, "_is_configured", lambda: False)():
        target_markets = ["KOSPI", "KOSDAQ"] if m == "KR" else ["NASDAQ", "NYSE", "AMEX"]
        collected: List[Dict[str, Any]] = []
        for mk in target_markets:
            rows = await toss_broker.list_stocks(db, market=mk, status="ACTIVE")
            for r in rows:
                sec_type = str(r.get("securityType") or ("STOCK" if m == "KR" else "FOREIGN_STOCK"))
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
                        "currency": "KRW" if m == "KR" else "USD",
                        "security_type": sec_type,
                        "common_share": r.get("commonShare"),
                        "trading_suspended": bool(r.get("krxTradingSuspended") or r.get("nxtTradingSuspended")),
                        "data_source": "toss_open_api",
                        "data_timestamp": now_iso,
                    }
                )
        if collected:
            return {
                "market": m,
                "items": collected[: max(top_volume + top_surge, 40)],
                "total_discovered": len(collected),
                "scope_limited": True,
                "limitation_reason": (
                    f"토스증권 거래 가능 종목 전체({len(collected)}건) 중 호출 한도 보호를 위해 상위 탐색 대상을 선별합니다. "
                    "상장폐지·과거 시점 종목은 포함되지 않습니다."
                ),
                "data_source": "toss_open_api",
                "fetched_at": now_iso,
            }

    # 2. 토스 API 미설정 시 합법적 공개 폴백
    if m == "KR":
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

    us_items = [dict(it, data_source="us_core_fallback", data_timestamp=now_iso) for it in FALLBACK_US_UNIVERSE]
    if not include_etf:
        us_items = [it for it in us_items if "ETF" not in it.get("security_type", "")]
    return {
        "market": "US",
        "items": us_items,
        "total_discovered": len(us_items),
        "scope_limited": True,
        "limitation_reason": "토스 Open API 키 미설정으로 미국 대표 유동성 종목 일부만 탐색했습니다(전체 미국 시장 종목 아님).",
        "data_source": "us_core_fallback",
        "fetched_at": now_iso,
    }


async def fetch_us_daily_candles_fallback(symbol: str, days: int = 120) -> List[Dict[str, Any]]:
    """토스 Open API 미설정 시 Yahoo Finance 공개 차트 엔드포인트로 미국 일봉을 조회합니다."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=1y&interval=1d"
    try:
        async with httpx.AsyncClient(timeout=8.0, headers=HEADERS) as client:
            resp = await client.get(url)
        if resp.status_code != 200:
            return []
        payload = resp.json()
        result = (payload.get("chart") or {}).get("result") or []
        if not result:
            return []
        node = result[0]
        timestamps = node.get("timestamp") or []
        quote = ((node.get("indicators") or {}).get("quote") or [{}])[0]
        opens = quote.get("open") or []
        highs = quote.get("high") or []
        lows = quote.get("low") or []
        closes = quote.get("close") or []
        volumes = quote.get("volume") or []

        candles: List[Dict[str, Any]] = []
        for idx, ts in enumerate(timestamps):
            if idx >= len(closes) or closes[idx] is None:
                continue
            # Yahoo Finance 일봉 타임스탬프는 미국 동부시간(ET) 거래일 기준 바 시작 시각으로 가정해 변환합니다.
            dt_et = datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(ET_TZ)
            candles.append(
                {
                    "date": dt_et.strftime("%Y-%m-%d"),
                    "timestamp": dt_et.isoformat(),
                    "open": float(opens[idx] or closes[idx]),
                    "high": float(highs[idx] or closes[idx]),
                    "low": float(lows[idx] or closes[idx]),
                    "close": float(closes[idx]),
                    "volume": int(volumes[idx] or 0),
                }
            )
        return candles[-days:]
    except Exception:
        return []


async def fetch_stock_news_with_meta(symbol: str, market: str = "KR") -> List[Dict[str, str]]:
    """종목별 최근 뉴스(제목, 출처, 발행 시각)를 조회합니다. 미지원 시장은 빈 목록을 반환합니다."""
    if market.upper() == "US":
        return []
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
