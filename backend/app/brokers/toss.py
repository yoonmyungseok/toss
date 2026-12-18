from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.base import BrokerInterface, OrderResult, QuoteData
from app.config import settings
from app.models.trading import AccountSnapshot, AITelemetry, OrderJournal, Position
from app.services.security import sanitize_text_for_logs

_KST = timezone(timedelta(hours=9))


def normalize_kr_tick_price(price: float) -> int:
    """국내 주식 KRX 호가 단위에 맞게 가격을 정규화합니다."""
    p = max(1, int(round(price)))
    if p < 2000:
        tick = 1
    elif p < 5000:
        tick = 5
    elif p < 20000:
        tick = 10
    elif p < 50000:
        tick = 50
    elif p < 200000:
        tick = 100
    elif p < 500000:
        tick = 500
    else:
        tick = 1000
    return max(tick, (p // tick) * tick)

logger = logging.getLogger("toss_trader.toss")


def _extract_decimal(value: Any, default: float = 0.0) -> float:
    """Safely parse decimal/numeric/Price-object values from Toss Open API responses."""
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.replace(",", "").strip())
        except ValueError:
            return default
    if isinstance(value, dict):
        for key in ("value", "amount", "krw", "KRW"):
            if key in value:
                return _extract_decimal(value[key], default=default)
    return default


def _parse_quote_timestamp(raw: Dict[str, Any]) -> Tuple[Optional[datetime], str]:
    """토스 시세 응답에서 원본 시각 필드를 파싱합니다. 미확인 시 None을 반환합니다."""
    for key in ("timestamp", "tradedAt", "updatedAt", "quoteTime"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            try:
                parsed = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    continue
                # 후보 필드가 실제 체결 시각이라는 외부 계약은 아직 확인되지 않았습니다.
                return parsed, f"unverified:toss:{key}"
            except ValueError:
                continue
        if isinstance(val, (int, float)) and val > 0:
            # 밀리초 단위 epoch 추정 방지를 위해 1e12 이상은 ms로 변환
            sec = float(val) / 1000.0 if float(val) > 1e12 else float(val)
            try:
                return datetime.fromtimestamp(sec, tz=timezone.utc), f"unverified:toss:{key}"
            except (OverflowError, OSError, ValueError):
                continue
    return None, "unconfirmed"


class TossBroker(BrokerInterface):
    """Toss Securities Open API v1 (OAuth2 Client Credentials) broker implementation."""

    mode = "live"

    def __init__(self) -> None:
        self.base_url = settings.TOSS_API_BASE_URL.rstrip("/")
        self.api_key = settings.TOSS_API_KEY
        self.api_secret = settings.TOSS_API_SECRET
        self.last_success_at: Optional[datetime] = None
        self.last_error: str = ""
        self._last_http_status: Optional[int] = None
        self._last_request_ambiguous: bool = False
        self.api_calls_today: int = 0
        self.api_errors_today: int = 0

        self._access_token: Optional[str] = None
        self._token_expires_at: float = 0.0
        self._account_seq: Optional[int] = None
        self._auth_lock = asyncio.Lock()
        # 종목 목록은 짧게 재사용하되 실패한 응답은 캐시하지 않습니다.
        self._stock_list_cache: Dict[Tuple[Any, ...], Tuple[float, List[Dict[str, Any]]]] = {}
        self._stock_info_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}

    def _is_configured(self) -> bool:
        return bool(
            self.api_key
            and self.api_secret
            and not self.api_key.startswith("your_")
            and not self.api_secret.startswith("your_")
        )

    async def _record_telemetry(
        self,
        db: AsyncSession,
        operation: str,
        latency_ms: float,
        success: bool,
        error_message: str = "",
    ) -> None:
        db.add(
            AITelemetry(
                provider="toss",
                operation=operation,
                model="open-api",
                latency_ms=round(latency_ms, 2),
                success=success,
                error_message=error_message[:300],
            )
        )
        await db.commit()

    async def _ensure_access_token(
        self,
        db: AsyncSession,
        force_refresh: bool = False,
    ) -> Optional[str]:
        """Issue or reuse cached OAuth2 Bearer access token (single active token per client)."""
        if not self._is_configured():
            self.last_error = "토스증권 API 키가 설정되지 않았습니다."
            return None

        async with self._auth_lock:
            now = time.monotonic()
            if (
                not force_refresh
                and self._access_token
                and now < (self._token_expires_at - 60.0)
            ):
                return self._access_token

            url = f"{self.base_url}/oauth2/token"
            start = time.perf_counter()
            self.api_calls_today += 1
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.post(
                        url,
                        data={
                            "grant_type": "client_credentials",
                            "client_id": self.api_key,
                            "client_secret": self.api_secret,
                        },
                    )
                latency_ms = (time.perf_counter() - start) * 1000.0
                if 200 <= resp.status_code < 300:
                    payload = resp.json()
                    token = payload.get("access_token")
                    expires_in = float(payload.get("expires_in", 86400) or 86400)
                    if not token:
                        err = "OAuth2 응답에 access_token이 없습니다."
                        self.api_errors_today += 1
                        self.last_error = err
                        await self._record_telemetry(db, "oauth2_token", latency_ms, False, err)
                        return None

                    self._access_token = token
                    self._token_expires_at = time.monotonic() + expires_in
                    self.last_success_at = datetime.now(timezone.utc)
                    self.last_error = ""
                    await self._record_telemetry(db, "oauth2_token", latency_ms, True)
                    return self._access_token

                err_msg = f"HTTP {resp.status_code}: {resp.text[:200]}"
                self.api_errors_today += 1
                self.last_error = err_msg
                logger.warning("토스 OAuth2 토큰 발급 실패: %s", sanitize_text_for_logs(err_msg))
                await self._record_telemetry(db, "oauth2_token", latency_ms, False, err_msg)
                return None
            except Exception as exc:
                latency_ms = (time.perf_counter() - start) * 1000.0
                self.api_errors_today += 1
                self.last_error = str(exc)
                logger.warning("토스 OAuth2 토큰 발급 예외: %s", sanitize_text_for_logs(str(exc)))
                await self._record_telemetry(db, "oauth2_token", latency_ms, False, str(exc))
                return None

    async def _ensure_account_seq(self, db: AsyncSession) -> Optional[int]:
        """Resolve and cache brokerage accountSeq for account/order endpoints."""
        if self._account_seq is not None:
            return self._account_seq

        data = await self._request(db, "GET", "/api/v1/accounts", operation="get_accounts")
        if not data:
            return None
        accounts = data.get("result", [])
        if isinstance(accounts, list) and accounts:
            brokerage = next(
                (a for a in accounts if a.get("accountType") == "BROKERAGE"),
                accounts[0],
            )
            seq = brokerage.get("accountSeq")
            if seq is not None:
                self._account_seq = int(seq)
                return self._account_seq
        self.last_error = "토스증권 계좌(accountSeq)를 찾을 수 없습니다."
        return None

    async def _request(
        self,
        db: AsyncSession,
        method: str,
        path: str,
        operation: str,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        require_account: bool = False,
    ) -> Optional[Dict[str, Any]]:
        if not self._is_configured():
            self.last_error = "토스증권 API 키가 설정되지 않았습니다."
            self._last_http_status = None
            self._last_request_ambiguous = False
            return None

        self._last_http_status = None
        self._last_request_ambiguous = False
        account_seq: Optional[int] = None
        if require_account:
            account_seq = await self._ensure_account_seq(db)
            if account_seq is None:
                return None

        url = f"{self.base_url}{path}"
        body_str = json.dumps(json_body, separators=(",", ":")) if json_body else None

        need_refresh = False
        for attempt in range(2):
            token = await self._ensure_access_token(db, force_refresh=need_refresh)
            if not token:
                return None

            headers: Dict[str, str] = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }
            if account_seq is not None:
                headers["X-Tossinvest-Account"] = str(account_seq)

            start = time.perf_counter()
            self.api_calls_today += 1
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.request(
                        method,
                        url,
                        headers=headers,
                        params=params,
                        content=body_str,
                    )
                latency_ms = (time.perf_counter() - start) * 1000.0
                if resp.status_code == 401 and attempt == 0:
                    self._access_token = None
                    self._token_expires_at = 0.0
                    need_refresh = True
                    await self._record_telemetry(
                        db, operation, latency_ms, False, "HTTP 401: 토큰 만료, 재발급 후 재시도"
                    )
                    continue

                # 429 Rate Limit 수신 시 Retry-After(최대 3초) 대기 후 기존 토큰으로 1회 재시도
                if resp.status_code == 429 and attempt == 0:
                    need_refresh = False
                    retry_after = min(3.0, max(0.5, float(resp.headers.get("Retry-After", "1.0") or 1.0)))
                    logger.warning("토스 API 429 Rate Limit (%s): %.1fs 대기 후 재시도", operation, retry_after)
                    await self._record_telemetry(
                        db, operation, latency_ms, False, f"HTTP 429: 호출 제한, {retry_after:.1f}s 대기 후 재시도"
                    )
                    await asyncio.sleep(retry_after)
                    continue

                ok = 200 <= resp.status_code < 300
                self._last_http_status = resp.status_code
                self._last_request_ambiguous = (resp.status_code >= 500)
                err_msg = "" if ok else sanitize_text_for_logs(f"HTTP {resp.status_code}: {resp.text[:200]}")
                await self._record_telemetry(db, operation, latency_ms, ok, err_msg)

                if ok:
                    self.last_success_at = datetime.now(timezone.utc)
                    self.last_error = ""
                    return resp.json()

                self.api_errors_today += 1
                self.last_error = err_msg
                return None
            except Exception as exc:
                latency_ms = (time.perf_counter() - start) * 1000.0
                self.api_errors_today += 1
                self.last_error = str(exc)
                self._last_http_status = None
                self._last_request_ambiguous = True
                await self._record_telemetry(db, operation, latency_ms, False, str(exc))
                return None
        return None

    async def get_quote(self, db: AsyncSession, symbol: str) -> Optional[QuoteData]:
        data = await self._request(
            db,
            "GET",
            "/api/v1/prices",
            operation="get_quote",
            params={"symbols": symbol},
        )
        if not data:
            return None

        items = data.get("result", [])
        if not isinstance(items, list) or not items:
            return None
        q = items[0]
        price = _extract_decimal(q.get("lastPrice"), 0.0)
        if price <= 0:
            return None

        quote_ts, ts_source = _parse_quote_timestamp(q)
        return QuoteData(
            symbol=q.get("symbol", symbol),
            name=symbol,
            price=price,
            change_pct=0.0,
            volume=0,
            trading_value=0.0,
            high=price,
            low=price,
            open_price=price,
            source="toss_open_api",
            fetched_at=datetime.now(timezone.utc),
            quote_timestamp=quote_ts,
            is_realtime=True,
            price_basis="realtime",
            timestamp_source=ts_source,
        )

    async def get_daily_candles(
        self,
        db: AsyncSession,
        symbol: str,
        days: int = 60,
        adjusted: bool = True,
    ) -> List[Dict[str, Any]]:
        """일봉 캔들을 조회합니다. 200건 초과 시 before 커서 역순 페이지네이션을 사용합니다."""
        target_days = max(1, min(int(days), 1000))
        all_candles: List[Dict[str, Any]] = []
        before_cursor: Optional[str] = None

        while len(all_candles) < target_days:
            batch_count = min(200, target_days - len(all_candles))
            params: Dict[str, Any] = {
                "symbol": symbol,
                "interval": "1d",
                "count": batch_count,
                "adjusted": "true" if adjusted else "false",
            }
            if before_cursor:
                params["before"] = before_cursor

            data = await self._request(
                db,
                "GET",
                "/api/v1/candles",
                operation="get_daily_candles",
                params=params,
            )
            if not data:
                break
            result = data.get("result", {})
            raw_candles = result.get("candles", []) if isinstance(result, dict) else []
            if not raw_candles:
                break

            for c in raw_candles:
                ts = str(c.get("timestamp", ""))
                all_candles.append(
                    {
                        "date": ts[:10],
                        "timestamp": ts,
                        "open": _extract_decimal(c.get("openPrice"), 0.0),
                        "high": _extract_decimal(c.get("highPrice"), 0.0),
                        "low": _extract_decimal(c.get("lowPrice"), 0.0),
                        "close": _extract_decimal(c.get("closePrice"), 0.0),
                        "volume": int(_extract_decimal(c.get("volume"), 0.0)),
                    }
                )

            next_before = result.get("nextBefore") if isinstance(result, dict) else None
            if not next_before or next_before == before_cursor:
                break
            before_cursor = str(next_before)

        # 중복 날짜 제거 및 시간 오름차순 정렬
        dedup: Dict[str, Dict[str, Any]] = {}
        for item in all_candles:
            dedup[item["date"]] = item
        ordered = sorted(dedup.values(), key=lambda item: item["timestamp"])
        return ordered[-target_days:]

    async def list_stocks(
        self,
        db: AsyncSession,
        market: str,
        status: str = "ACTIVE",
        security_type: Optional[str] = None,
        common_share: Optional[bool] = None,
    ) -> List[Dict[str, Any]]:
        """마켓(KOSPI/KOSDAQ/NYSE/NASDAQ/AMEX)별 거래 가능 종목 목록을 조회합니다."""
        cache_key = (market, status, security_type, common_share)
        cached = self._stock_list_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < 3600:
            return [dict(row) for row in cached[1]]
        params: Dict[str, Any] = {"market": market, "status": status}
        if security_type:
            params["securityType"] = security_type
        if common_share is not None:
            params["commonShare"] = "true" if common_share else "false"
        data = await self._request(
            db,
            "GET",
            "/api/v1/stocks/all",
            operation="list_stocks",
            params=params,
        )
        if not data or not isinstance(data.get("result"), list):
            return []
        rows = data["result"]
        if rows and all(isinstance(row, dict) for row in rows):
            self._stock_list_cache[cache_key] = (time.monotonic(), [dict(row) for row in rows])
        return rows

    async def get_stock_info(self, db: AsyncSession, symbols: List[str]) -> List[Dict[str, Any]]:
        """종목 기본 정보(최대 200건, 거래정지 여부 포함)를 조회합니다."""
        if not symbols:
            return []
        now_mono = time.monotonic()
        ttl_sec = 120.0
        cached_map: Dict[str, Dict[str, Any]] = {}
        missing: List[str] = []
        for sym in symbols[:200]:
            cached = self._stock_info_cache.get(sym)
            if cached and (now_mono - cached[0]) <= ttl_sec:
                cached_map[sym] = dict(cached[1])
            else:
                missing.append(sym)

        if missing:
            data = await self._request(
                db,
                "GET",
                "/api/v1/stocks",
                operation="get_stock_info",
                params={"symbols": ",".join(missing)},
            )
            if data and isinstance(data.get("result"), list):
                fetched_at = time.monotonic()
                for row in data["result"]:
                    if not isinstance(row, dict):
                        continue
                    sym_key = str(row.get("symbol") or row.get("stockCode") or row.get("code") or "").strip()
                    if sym_key:
                        self._stock_info_cache[sym_key] = (fetched_at, dict(row))
                        cached_map[sym_key] = dict(row)

        return [cached_map[s] for s in symbols[:200] if s in cached_map]

    async def get_stock_warnings(self, db: AsyncSession, symbol: str) -> List[Dict[str, Any]]:
        """종목 매수 유의사항(정리매매, 과열, 투자경고/위험, VI)을 조회합니다."""
        data = await self._request(
            db,
            "GET",
            f"/api/v1/stocks/{symbol}/warnings",
            operation="get_stock_warnings",
        )
        if not data or not isinstance(data.get("result"), list):
            return []
        return data["result"]

    async def get_exchange_rate(self, db: AsyncSession) -> Optional[Dict[str, Any]]:
        """KRW-USD 환율을 조회합니다."""
        data = await self._request(
            db,
            "GET",
            "/api/v1/exchange-rate",
            operation="get_exchange_rate",
            params={"baseCurrency": "USD", "quoteCurrency": "KRW"},
        )
        if not data or not isinstance(data.get("result"), dict):
            return None
        res = data["result"]
        rate = _extract_decimal(res.get("exchangeRate") or res.get("rate"), 0.0)
        if rate <= 0:
            return None
        return {
            "rate": rate,
            "base": "USD",
            "quote": "KRW",
            "timestamp": str(res.get("timestamp") or datetime.now(timezone.utc).isoformat()),
            "source": "toss_open_api",
        }

    async def get_market_calendar(
        self,
        db: AsyncSession,
        market: str = "KR",
        date_str: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """국내(KR) 장 운영 캘린더를 조회합니다."""
        m = "KR"
        params = {"date": date_str} if date_str else None
        data = await self._request(
            db,
            "GET",
            f"/api/v1/market-calendar/{m}",
            operation=f"get_market_calendar_{m.lower()}",
            params=params,
        )
        if not data or not isinstance(data.get("result"), dict):
            return None
        return data["result"]

    async def get_balance(self, db: AsyncSession) -> Dict[str, Any]:
        bp_data = await self._request(
            db,
            "GET",
            "/api/v1/buying-power",
            operation="get_buying_power",
            params={"currency": "KRW"},
            require_account=True,
        )
        if not bp_data:
            return {
                "mode": "live",
                "cash_krw": 0.0,
                "stock_eval_krw": 0.0,
                "total_equity_krw": 0.0,
                "connected": False,
                "error": self.last_error,
            }

        bp_result = bp_data.get("result", {})
        cash = _extract_decimal(bp_result.get("cashBuyingPower"), 0.0)

        holdings_data = await self._request(
            db,
            "GET",
            "/api/v1/holdings",
            operation="get_holdings",
            require_account=True,
        )
        eval_amt = 0.0
        if holdings_data and isinstance(holdings_data.get("result"), dict):
            res = holdings_data["result"]
            eval_amt = _extract_decimal(res.get("marketValue"), 0.0)
            if eval_amt <= 0 and isinstance(res.get("items"), list):
                eval_amt = sum(_extract_decimal(it.get("marketValue"), 0.0) for it in res["items"])

        total_equity = cash + eval_amt
        today_kst = datetime.now(_KST).strftime("%Y-%m-%d")
        snap = (
            await db.execute(
                select(AccountSnapshot)
                .where(AccountSnapshot.mode == "live")
                .order_by(AccountSnapshot.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if snap is None or snap.date_str != today_kst:
            start_eq = total_equity if total_equity > 0 else 0.0
            snap = AccountSnapshot(
                mode="live",
                date_str=today_kst,
                cash_krw=cash,
                stock_eval_krw=eval_amt,
                total_equity_krw=total_equity,
                daily_start_equity_krw=start_eq,
                daily_pnl_krw=0.0,
                daily_pnl_pct=0.0,
                circuit_breaker_triggered=False,
            )
            db.add(snap)
        else:
            snap.cash_krw = cash
            snap.stock_eval_krw = eval_amt
            snap.total_equity_krw = total_equity
            if snap.daily_start_equity_krw <= 0 and total_equity > 0:
                snap.daily_start_equity_krw = total_equity
            snap.daily_pnl_krw = total_equity - snap.daily_start_equity_krw
            snap.daily_pnl_pct = (
                round((snap.daily_pnl_krw / snap.daily_start_equity_krw) * 100.0, 2)
                if snap.daily_start_equity_krw > 0
                else 0.0
            )
        await db.commit()

        return {
            "mode": "live",
            "cash_krw": cash,
            "stock_eval_krw": eval_amt,
            "total_equity_krw": total_equity,
            "daily_pnl_krw": round(snap.daily_pnl_krw, 0),
            "daily_pnl_pct": snap.daily_pnl_pct,
            "circuit_breaker_triggered": bool(snap.circuit_breaker_triggered),
            "connected": True,
            "error": "",
        }

    async def reconcile_live_orders(self, db: AsyncSession) -> int:
        """실거래(live) 미체결/부분체결/전송불명 주문을 토스 API로 조회해 OrderJournal 및 Position에 동기화합니다."""
        if not settings.ALLOW_LIVE_TRADING or not self._is_configured():
            return 0
        pending = (
            await db.execute(
                select(OrderJournal).where(
                    OrderJournal.mode == "live",
                    OrderJournal.status.in_(["PENDING", "PARTIAL", "SUBMITTING", "UNKNOWN"]),
                )
            )
        ).scalars().all()
        if not pending:
            return 0

        data = await self._request(
            db, "GET", "/api/v1/orders", operation="list_orders", require_account=True
        )
        items = (data or {}).get("result")
        if not isinstance(items, list):
            return 0
        by_order_id = {str(it.get("orderId") or ""): it for it in items if it.get("orderId")}
        # 주의: GET /api/v1/orders 응답의 clientOrderId 포함 여부 및 주문 멱등성 계약은 실계좌/문서 검증 전까지 미확인 상태입니다.
        by_client_id = {str(it.get("clientOrderId") or ""): it for it in items if it.get("clientOrderId")}

        updated = 0
        for row in pending:
            remote = by_order_id.get(row.order_id) or by_client_id.get(row.order_id)
            if not remote:
                continue
            if remote.get("orderId") and str(remote["orderId"]) != row.order_id:
                row.order_id = str(remote["orderId"])
            remote_status = str(remote.get("status") or row.status).upper()
            filled_qty = int(_extract_decimal(remote.get("filledQuantity"), row.filled_quantity))
            filled_price = _extract_decimal(remote.get("filledPrice"), row.filled_price or row.price)
            delta_qty = max(0, filled_qty - int(row.filled_quantity or 0))

            if delta_qty > 0 and filled_price > 0:
                pos = (
                    await db.execute(
                        select(Position).where(Position.mode == "live", Position.symbol == row.symbol)
                    )
                ).scalar_one_or_none()
                if (row.side or "").upper() == "BUY":
                    if pos and pos.quantity > 0:
                        new_q = pos.quantity + delta_qty
                        pos.avg_price = ((pos.avg_price * pos.quantity) + (filled_price * delta_qty)) / new_q
                        pos.quantity = new_q
                        pos.current_price = filled_price
                        pos.peak_price = max(pos.peak_price, filled_price)
                    elif pos is None:
                        db.add(
                            Position(
                                mode="live",
                                market="KR",
                                currency="KRW",
                                symbol=row.symbol,
                                name=row.name,
                                quantity=delta_qty,
                                avg_price=filled_price,
                                current_price=filled_price,
                                peak_price=filled_price,
                                entry_reason=row.reason,
                            )
                        )
                    else:
                        pos.quantity = delta_qty
                        pos.avg_price = filled_price
                        pos.current_price = filled_price
                        pos.peak_price = filled_price
                        pos.trailing_active = False
                elif pos and pos.quantity > 0:
                    pos.quantity = max(0, pos.quantity - delta_qty)
                    pos.current_price = filled_price
                    if pos.quantity == 0:
                        pos.trailing_active = False

            row.filled_quantity = filled_qty
            if filled_price > 0:
                row.filled_price = filled_price
            if remote_status in ("FILLED", "CANCELLED", "REJECTED", "PARTIAL"):
                row.status = remote_status
            if filled_qty > 0:
                row.applied_to_ledger = True
            updated += 1

        if updated > 0:
            await db.commit()
        return updated

    async def place_order(
        self,
        db: AsyncSession,
        symbol: str,
        name: str,
        side: str,
        quantity: int,
        price: Optional[float] = None,
        reason: str = "",
        ai_provider: str = "",
        *,
        idempotency_key: Optional[str] = None,
    ) -> OrderResult:
        # [안전 가드] 초기 범위 및 모의 운용 모드에서는 실주문 API 호출을 구조적으로 차단합니다.
        if not settings.ALLOW_LIVE_TRADING:
            blocked_msg = "실주문 전송 기능이 구조적으로 차단되어 있습니다(ALLOW_LIVE_TRADING=False)."
            self.last_error = blocked_msg
            return OrderResult(
                order_id=f"blocked-{uuid.uuid4().hex[:12]}",
                symbol=symbol,
                name=name,
                side=side.upper(),
                quantity=quantity,
                filled_price=0.0,
                fee_krw=0.0,
                tax_krw=0.0,
                realized_pnl_krw=0.0,
                status="BLOCKED",
                message=blocked_msg,
            )

        idem_key = (idempotency_key or "").strip()
        if idem_key:
            existing = (
                await db.execute(
                    select(OrderJournal).where(OrderJournal.mode == "live", OrderJournal.idempotency_key == idem_key)
                )
            ).scalar_one_or_none()
            if existing is not None:
                return OrderResult(
                    order_id=existing.order_id,
                    symbol=existing.symbol,
                    name=existing.name,
                    side=existing.side,
                    quantity=existing.quantity,
                    filled_price=existing.filled_price,
                    fee_krw=existing.fee_krw,
                    tax_krw=existing.tax_krw,
                    realized_pnl_krw=existing.realized_pnl_krw,
                    status=existing.status,
                    message="중복 실주문 감지 — 기존 저널 결과 반환",
                )

        order_type = "LIMIT" if price and price > 0 else "MARKET"
        norm_price = normalize_kr_tick_price(price) if (order_type == "LIMIT" and price is not None) else 0
        client_order_id = f"toss-{uuid.uuid4().hex[:16]}"
        fill_price = float(norm_price if order_type == "LIMIT" else (price or 0.0))

        # [전송 전 저널 영속화] 프로세스 중단·응답 유실 시에도 미확인 주문 추적이 가능하도록 전송 전에 기록합니다.
        journal = OrderJournal(
            mode="live",
            order_id=client_order_id,
            idempotency_key=idem_key,
            symbol=symbol,
            name=name,
            side=side.upper(),
            order_type=order_type,
            quantity=quantity,
            price=fill_price,
            filled_quantity=0,
            filled_price=0.0,
            status="SUBMITTING",
            execution_assumption="실주문 전송 전 사전 저널 기록 (응답 대기 중)",
            reason=reason,
            ai_provider=ai_provider,
        )
        db.add(journal)
        await db.commit()

        payload: Dict[str, Any] = {
            "clientOrderId": client_order_id,
            "symbol": symbol,
            "side": side.upper(),
            "orderType": order_type,
            "quantity": str(int(quantity)),
        }
        if order_type == "LIMIT" and norm_price > 0:
            payload["price"] = str(norm_price)

        resp: Optional[Dict[str, Any]] = None
        request_exc = False
        try:
            resp = await self._request(
                db,
                "POST",
                "/api/v1/orders",
                operation="place_order",
                json_body=payload,
                require_account=True,
            )
        except Exception as exc:
            request_exc = True
            self.last_error = str(exc)

        result = (resp or {}).get("result") or {}
        broker_order_id = result.get("orderId")
        if resp and broker_order_id:
            journal.order_id = str(broker_order_id)
            journal.status = "PENDING"
            journal.execution_assumption = "토스증권 주문 접수 완료 (체결 동기화 대기)"
            msg = "토스증권 주문 접수"
        elif (
            not request_exc
            and not self._last_request_ambiguous
            and self._last_http_status is not None
            and 400 <= self._last_http_status < 500
        ):
            journal.status = "REJECTED"
            journal.execution_assumption = f"브로커 HTTP {self._last_http_status} 거절 확정"
            msg = self.last_error or journal.execution_assumption
        else:
            journal.status = "UNKNOWN"
            journal.execution_assumption = "실주문 전송 후 응답 불명(UNKNOWN) — 재조회 확인 전 신규 매수 차단"
            msg = self.last_error or journal.execution_assumption

        await db.commit()

        return OrderResult(
            order_id=journal.order_id,
            symbol=symbol,
            name=name,
            side=side.upper(),
            quantity=quantity,
            filled_price=fill_price,
            fee_krw=0.0,
            tax_krw=0.0,
            realized_pnl_krw=0.0,
            status=journal.status,
            message=msg,
        )

    async def get_health(self) -> Dict[str, Any]:
        return {
            "mode": "live",
            "configured": self._is_configured(),
            "connected": self.last_success_at is not None and not self.last_error,
            "last_success_at": self.last_success_at.isoformat() if self.last_success_at else None,
            "last_error": self.last_error,
            "api_calls_today": self.api_calls_today,
            "api_errors_today": self.api_errors_today,
        }
