from __future__ import annotations

import logging
import math
import uuid
from datetime import datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
import xml.etree.ElementTree as XmlET

import httpx
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.base import BrokerInterface, OrderResult, QuoteData
from app.brokers.toss import TossBroker
from app.collectors.market_data import fetch_macro_briefing, fetch_us_daily_candles_fallback
from app.collectors.opendart import inspect_recent_disclosures
from app.config import settings
from app.models.trading import AccountSnapshot, OrderJournal, Position
from app.services.runtime_config import get_runtime_config
from app.strategy.market_hours import ET, KST, get_cached_market_calendar, get_market_session_status
from app.strategy.risk import validate_quote_freshness

logger = logging.getLogger("toss_trader.paper")


# 대기 주문(PENDING/PARTIAL)의 유지·취소 정책 정의 (API·UI 설명과 동기화)
PENDING_ORDER_POLICY: Dict[str, Any] = {
    "summary": "대기 주문은 체결 직전 매수 중지·손실 제한·시장 시간·시세 유효성·거래정지·기업행위 상태를 재검증합니다.",
    "buy_cancel_conditions": [
        "신규 매수 중지(new_buy_enabled=False)로 설정이 변경된 경우",
        "일일 손실 한도 도달 또는 서킷브레이커가 발동된 경우",
        "거래정지 또는 기업행위 공시(분할·합병·감자·상장폐지 등)가 감지된 경우",
        "최대 보유 슬롯(max_positions) 초과 또는 가용 예수금이 부족한 경우",
    ],
    "buy_hold_conditions": [
        "정규장 개장 전·마감 후·휴장일 또는 체결 가능 시각(eligible_after) 미도래",
        "실시간 시세 조회 실패·원본 시각(quote_timestamp) 미확인·일봉 종가 폴백 또는 시세 노후화(Stale)",
        "보유 종목 시세 미확인/노후화로 일일 손실 한도 평가를 확정할 수 없는 경우",
    ],
    "sell_hold_conditions": [
        "정규장 개장 전·마감 후·휴장일 또는 체결 가능 시각(eligible_after) 미도래",
        "실시간 시세 조회 실패·원본 시각(quote_timestamp) 미확인·일봉 종가 폴백 또는 시세 노후화(Stale)",
        "거래정지 또는 기업행위 감지 시 자동 청산 보류(CORPORATE_ACTION_HOLD)",
    ],
    "sell_cancel_conditions": [
        "이미 전량 청산되었거나 보유 수량이 잔여 매도 수량보다 부족한 경우",
    ],
    "partial_fill_note": "부분 체결(PARTIAL) 취소 시 이미 체결·반영된 수량의 원장 내역은 보존되며 미체결 잔량만 취소됩니다.",
}


# 기본 비용 가정(추정치이며 실제 체결 비용과 다를 수 있음)
FEE_RATE = 0.00015       # 국내 수수료 0.015% (기존 호환 상수)
SELL_TAX_RATE = 0.0018   # 국내 매도 증권거래세 0.18% (기존 호환 상수)
US_FEE_RATE = 0.001      # 미국 수수료 0.10% 추정
US_SELL_FEE_RATE = 0.00003
DEFAULT_SLIPPAGE_BPS = 10.0


def infer_market(symbol: str) -> str:
    """종목 코드 형식으로 국내(KR)와 미국(US) 시장을 판별합니다."""
    s = (symbol or "").strip()
    if len(s) == 6 and s.isdigit():
        return "KR"
    return "US"


class PaperBroker(BrokerInterface):
    """
    원화(KRW)·달러(USD) 분리 원장 기반 모의투자 브로커.
    - 토스증권 실주문 API(POST /api/v1/orders)를 절대 호출하지 않습니다.
    - 미체결(PENDING), 부분 체결(PARTIAL), 거래정지, 휴장, 시세 누락 및 재시작 멱등성을 지원합니다.
    """

    mode = "paper"

    def __init__(self, toss_broker: Optional[TossBroker] = None) -> None:
        self.toss = toss_broker or TossBroker()
        self.last_success_at: Optional[datetime] = None
        self.last_source: str = "naver_finance"
        self.last_error: str = ""

    async def _begin_immediate(self, db: AsyncSession) -> None:
        if db.in_transaction():
            await db.commit()
        await db.execute(text("BEGIN IMMEDIATE"))

    async def _ensure_ledger(
        self,
        db: AsyncSession,
        now: Optional[datetime] = None,
        *,
        commit: bool = True,
    ) -> AccountSnapshot:
        now_dt = now or datetime.now(timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        today_kst = now_dt.astimezone(KST).strftime("%Y-%m-%d")

        snap = (
            await db.execute(
                select(AccountSnapshot)
                .where(AccountSnapshot.mode == "paper")
                .order_by(AccountSnapshot.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if snap is None:
            snap = AccountSnapshot(
                mode="paper",
                date_str=today_kst,
                cash_krw=settings.INITIAL_CAPITAL_KRW,
                stock_eval_krw=0.0,
                total_equity_krw=settings.INITIAL_CAPITAL_KRW,
                cash_usd=settings.INITIAL_CAPITAL_USD,
                stock_eval_usd=0.0,
                total_equity_usd=settings.INITIAL_CAPITAL_USD,
                fx_rate_krw_per_usd=1350.0,
                fx_updated_at=now_dt,
                daily_start_equity_krw=settings.INITIAL_CAPITAL_KRW,
                daily_pnl_krw=0.0,
                daily_pnl_pct=0.0,
                realized_pnl_krw=0.0,
                circuit_breaker_triggered=False,
            )
            db.add(snap)
            if commit:
                await db.commit()
                await db.refresh(snap)
            else:
                await db.flush()
        elif snap.date_str != today_kst:
            positions = (
                await db.execute(
                    select(Position).where(Position.mode == "paper", Position.quantity > 0)
                )
            ).scalars().all()
            stock_eval_krw = sum(p.current_price * p.quantity for p in positions if (p.currency or "KRW") == "KRW")
            stock_eval_usd = sum(p.current_price * p.quantity for p in positions if p.currency == "USD")
            prev_total_equity_krw = snap.cash_krw + stock_eval_krw
            prev_total_equity_usd = snap.cash_usd + stock_eval_usd

            snap = AccountSnapshot(
                mode="paper",
                date_str=today_kst,
                cash_krw=snap.cash_krw,
                stock_eval_krw=stock_eval_krw,
                total_equity_krw=prev_total_equity_krw,
                cash_usd=snap.cash_usd,
                stock_eval_usd=stock_eval_usd,
                total_equity_usd=prev_total_equity_usd,
                fx_rate_krw_per_usd=snap.fx_rate_krw_per_usd,
                fx_updated_at=snap.fx_updated_at,
                daily_start_equity_krw=prev_total_equity_krw,
                daily_pnl_krw=0.0,
                daily_pnl_pct=0.0,
                realized_pnl_krw=snap.realized_pnl_krw,
                win_count=snap.win_count,
                loss_count=snap.loss_count,
                circuit_breaker_triggered=False,
            )
            db.add(snap)
            if commit:
                await db.commit()
                await db.refresh(snap)
            else:
                await db.flush()
        return snap

    async def refresh_fx_rate(self, db: AsyncSession) -> Dict[str, Any]:
        """원/달러 환율과 적용 시각을 갱신합니다."""
        snap = await self._ensure_ledger(db)
        fx_info = None
        if self.toss._is_configured():
            fx_info = await self.toss.get_exchange_rate(db)
        if fx_info and fx_info.get("rate", 0) > 0:
            snap.fx_rate_krw_per_usd = float(fx_info["rate"])
            snap.fx_updated_at = datetime.now(timezone.utc)
            await self._refresh_snapshot_totals(db, snap)
            await db.commit()
            return {"rate": snap.fx_rate_krw_per_usd, "source": "toss_open_api", "updated_at": snap.fx_updated_at.isoformat()}

        macro = await fetch_macro_briefing()
        rate = float(macro.get("usd_krw") or snap.fx_rate_krw_per_usd or 1350.0)
        snap.fx_rate_krw_per_usd = rate
        snap.fx_updated_at = datetime.now(timezone.utc)
        await self._refresh_snapshot_totals(db, snap)
        await db.commit()
        return {"rate": rate, "source": str(macro.get("source") or "fallback"), "updated_at": snap.fx_updated_at.isoformat()}

    async def get_quote(self, db: AsyncSession, symbol: str) -> Optional[QuoteData]:
        # 토스 Open API가 설정된 경우 시세 조회만 읽기 전용으로 우선 사용
        if self.toss._is_configured():
            q = await self.toss.get_quote(db, symbol)
            if q and q.price > 0:
                self.last_success_at = datetime.now(timezone.utc)
                self.last_source = "toss_open_api"
                self.last_error = ""
                return q

        market = infer_market(symbol)
        if market == "US":
            candles = await fetch_us_daily_candles_fallback(symbol, days=5)
            if candles:
                last = candles[-1]
                prev_close = candles[-2]["close"] if len(candles) >= 2 else last["close"]
                chg_pct = ((last["close"] / prev_close) - 1.0) * 100.0 if prev_close > 0 else 0.0
                # 미국 일봉 폴백은 실시간 시세가 아닌 일봉 종가이므로 원본 바 시각과 비실시간 성격을 분리 기록합니다.
                bar_ts: Optional[datetime] = None
                raw_ts = last.get("timestamp")
                if isinstance(raw_ts, str) and raw_ts.strip():
                    try:
                        bar_ts = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
                        if bar_ts.tzinfo is None:
                            bar_ts = bar_ts.replace(tzinfo=timezone.utc)
                    except ValueError:
                        bar_ts = None
                self.last_success_at = datetime.now(timezone.utc)
                self.last_source = "yahoo_finance_fallback"
                self.last_error = ""
                return QuoteData(
                    symbol=symbol,
                    name=symbol,
                    price=float(last["close"]),
                    change_pct=round(chg_pct, 2),
                    volume=int(last["volume"]),
                    trading_value=float(last["close"]) * int(last["volume"]),
                    high=float(last["high"]),
                    low=float(last["low"]),
                    open_price=float(last["open"]),
                    source="yahoo_finance_fallback",
                    fetched_at=datetime.now(timezone.utc),
                    quote_timestamp=bar_ts,
                    is_realtime=False,
                    price_basis="daily_close_fallback",
                    timestamp_source="yahoo_daily_candle_bar" if bar_ts else "unconfirmed",
                )
            self.last_error = f"미국 종목({symbol}) 시세 조회 실패"
            return None

        # 국내 폴백: 네이버 금융 공개 API
        url = f"https://m.stock.naver.com/api/stock/{symbol}/basic"
        try:
            async with httpx.AsyncClient(timeout=8.0, headers={"User-Agent": "Mozilla/5.0"}) as client:
                resp = await client.get(url)
            if resp.status_code != 200:
                self.last_error = f"Naver quote HTTP {resp.status_code}"
                return None
            data = resp.json()
            price_str = str(data.get("closePrice", "0")).replace(",", "")
            price = float(price_str) if price_str else 0.0
            change_pct = float(str(data.get("fluctuationsRatio", "0")).replace(",", ""))
            name = data.get("stockName", symbol)
            # 네이버 응답의 localTradedAt이 명시적 시간대와 함께 ISO 8601로 파싱되면 원본 시세 시각으로 사용합니다.
            origin_ts: Optional[datetime] = None
            ts_src = "unconfirmed"
            raw_local_dt = data.get("localTradedAt")
            if isinstance(raw_local_dt, str) and raw_local_dt.strip():
                try:
                    parsed_local_dt = datetime.fromisoformat(raw_local_dt.strip().replace("Z", "+00:00"))
                    if parsed_local_dt.tzinfo is not None:
                        origin_ts = parsed_local_dt
                        ts_src = "naver:localTradedAt"
                    else:
                        origin_ts = parsed_local_dt.replace(tzinfo=KST)
                        ts_src = "unverified:naver:localTradedAt"
                except ValueError:
                    origin_ts = None
            trade_stop = data.get("tradeStopType")
            is_naver_suspended = (
                isinstance(trade_stop, dict)
                and str(trade_stop.get("name") or "").strip().upper() not in ("", "TRADING")
            )
            self.last_success_at = datetime.now(timezone.utc)
            self.last_source = "naver_finance"
            self.last_error = ""
            return QuoteData(
                symbol=symbol,
                name=name,
                price=price,
                change_pct=change_pct,
                volume=int(str(data.get("accumulatedTradingVolume", "0")).replace(",", "") or 0),
                trading_value=float(str(data.get("accumulatedTradingValue", "0")).replace(",", "") or 0) * 1_000_000,
                high=price,
                low=price,
                open_price=price,
                source="naver_finance",
                fetched_at=datetime.now(timezone.utc),
                quote_timestamp=origin_ts,
                is_realtime=True,
                price_basis="realtime",
                timestamp_source=ts_src,
                trading_suspended=is_naver_suspended,
            )
        except Exception as exc:
            self.last_error = str(exc)
            return None

    async def get_daily_candles(self, db: AsyncSession, symbol: str, days: int = 60) -> List[Dict[str, Any]]:
        if self.toss._is_configured():
            candles = await self.toss.get_daily_candles(db, symbol, days)
            if candles:
                return candles

        if infer_market(symbol) == "US":
            return await fetch_us_daily_candles_fallback(symbol, days=days)

        url = f"https://fchart.stock.naver.com/sise.nhn?symbol={symbol}&timeframe=day&count={days}&requestType=0"
        try:
            async with httpx.AsyncClient(timeout=8.0, headers={"User-Agent": "Mozilla/5.0"}) as client:
                resp = await client.get(url)
            if resp.status_code != 200:
                return []
            # XmlET를 사용해 market_hours.ET(미국 동부시간대)와의 이름 충돌을 방지합니다.
            root = XmlET.fromstring(resp.text)
            dedup: Dict[str, Dict[str, Any]] = {}
            for item in root.findall(".//item"):
                raw = item.attrib.get("data", "")
                parts = raw.split("|")
                if len(parts) < 6:
                    continue
                raw_date = parts[0].strip()
                if len(raw_date) == 8 and raw_date.isdigit():
                    norm_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}"
                else:
                    norm_date = raw_date[:10]
                try:
                    open_p = float(parts[1])
                    high_p = float(parts[2])
                    low_p = float(parts[3])
                    close_p = float(parts[4])
                    vol = int(float(parts[5]))
                except (TypeError, ValueError):
                    continue
                if close_p <= 0 or open_p <= 0 or high_p <= 0 or low_p <= 0 or vol < 0:
                    continue
                dedup[norm_date] = {
                    "date": norm_date,
                    "open": open_p,
                    "high": high_p,
                    "low": low_p,
                    "close": close_p,
                    "volume": vol,
                }
            return sorted(dedup.values(), key=lambda x: x["date"])[-days:]
        except Exception as exc:
            self.last_error = f"네이버 일봉 폴백 파싱 실패({symbol}): {type(exc).__name__}: {exc}"
            return []

    async def evaluate_held_positions_realtime_pnl(
        self,
        db: AsyncSession,
        *,
        now: Optional[datetime] = None,
        stale_quote_seconds: int = 900,
    ) -> Dict[str, Any]:
        """
        일반 신규 매수 전 보유 종목의 최신·실시간 시세를 재검증해 일일 손익 평가를 최신화합니다.
        보유 종목 중 하나라도 시세가 누락·노후화·비실시간 폴백이면 uncertain_reason을 반환해 신규 매수를 보류합니다.
        """
        now_dt = now or datetime.now(timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        snap = await self._ensure_ledger(db, now=now_dt)
        held_positions = (
            await db.execute(select(Position).where(Position.mode == "paper", Position.quantity > 0))
        ).scalars().all()

        if not held_positions:
            return {
                "uncertain_reason": "",
                "evaluated_quotes": {},
                "daily_pnl_pct": float(
                    round(
                        ((snap.total_equity_krw - snap.daily_start_equity_krw) / snap.daily_start_equity_krw * 100.0)
                        if snap.daily_start_equity_krw > 0
                        else 0.0,
                        2,
                    )
                ),
            }

        uncertain_reason = ""
        evaluated_quotes: Dict[str, float] = {}
        for pos in held_positions:
            if (pos.currency or "KRW") != "KRW":
                continue
            q_pos = await self.get_quote(db, pos.symbol)
            q_ok, q_err = validate_quote_freshness(
                q_pos,
                now=now_dt if now is not None else datetime.now(timezone.utc),
                stale_seconds=stale_quote_seconds,
            )
            if not q_ok or q_pos is None:
                uncertain_reason = f"보유 종목({pos.symbol}) 시세 미확인/노후화로 일일 손실 한도 평가 불가({q_err})"
                break
            evaluated_quotes[pos.symbol] = float(q_pos.price)
            pos.current_price = float(q_pos.price)

        if evaluated_quotes:
            await self._refresh_snapshot_totals(db, snap)
            await db.commit()

        if not uncertain_reason and float(snap.daily_start_equity_krw or 0.0) <= 0:
            uncertain_reason = "당일 시작 자산이 유효하지 않아 일일 손실 한도 평가 불가"

        return {
            "uncertain_reason": uncertain_reason,
            "evaluated_quotes": evaluated_quotes,
            "daily_pnl_pct": float(snap.daily_pnl_pct or 0.0),
        }

    async def get_balance(self, db: AsyncSession) -> Dict[str, Any]:
        snap = await self._ensure_ledger(db)
        positions = (
            await db.execute(select(Position).where(Position.mode == "paper", Position.quantity > 0))
        ).scalars().all()

        stock_eval_krw = sum(p.current_price * p.quantity for p in positions if (p.currency or "KRW") == "KRW")
        stock_eval_usd = sum(p.current_price * p.quantity for p in positions if p.currency == "USD")
        total_equity_krw = snap.cash_krw + stock_eval_krw
        total_equity_usd = snap.cash_usd + stock_eval_usd
        fx_rate = snap.fx_rate_krw_per_usd or 1350.0
        combined_krw = total_equity_krw + total_equity_usd * fx_rate

        return {
            "mode": "paper",
            "cash_krw": round(snap.cash_krw, 0),
            "stock_eval_krw": round(stock_eval_krw, 0),
            "total_equity_krw": round(total_equity_krw, 0),
            "cash_usd": round(snap.cash_usd, 2),
            "stock_eval_usd": round(stock_eval_usd, 2),
            "total_equity_usd": round(total_equity_usd, 2),
            "fx_rate_krw_per_usd": round(fx_rate, 2),
            "fx_updated_at": snap.fx_updated_at.isoformat() if snap.fx_updated_at else None,
            "combined_equity_krw_estimate": round(combined_krw, 0),
            "realized_pnl_krw": round(snap.realized_pnl_krw, 0),
            "daily_pnl_krw": round(total_equity_krw - snap.daily_start_equity_krw, 0),
            "daily_pnl_pct": round(
                ((total_equity_krw - snap.daily_start_equity_krw) / snap.daily_start_equity_krw * 100.0)
                if snap.daily_start_equity_krw > 0
                else 0.0,
                2,
            ),
            "win_count": snap.win_count,
            "loss_count": snap.loss_count,
            "circuit_breaker_triggered": bool(snap.circuit_breaker_triggered),
            "connected": True,
            "error": "",
        }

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
        market: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        slippage_bps: float = 0.0,
        fill_ratio: float = 1.0,
        trading_suspended: bool = False,
        market_closed: bool = False,
        eligible_after: Optional[datetime] = None,
        execution_assumption: str = "모의 체결(다음 거래일 가용 가격 및 설정 슬리피지·수수료 추정치 적용, 실제 체결과 다를 수 있음)",
    ) -> OrderResult:
        """모의 주문을 실행합니다. 실주문 API는 절대 호출되지 않습니다."""
        side_up = side.upper()
        mkt = (market or infer_market(symbol)).upper()
        currency = "USD" if mkt == "US" else "KRW"
        idem_key = idempotency_key or ""

        # [멱등성 사전 조회] 동일 idempotency_key가 이미 원장에 반영되었으면 외부 시세 조회 없이 반환
        if idem_key:
            existing = (
                await db.execute(
                    select(OrderJournal).where(OrderJournal.mode == "paper", OrderJournal.idempotency_key == idem_key)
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
                    message="중복 주문 이벤트 감지 — 기존 저널 결과 반환(원장 중복 반영 방지)",
                )

        order_id = f"PAPER-{uuid.uuid4().hex[:10]}"

        # 외부 시세 조회는 트랜잭션 밖에서 수행
        base_price = float(price or 0.0)
        quote_hold_reason = ""
        if not (trading_suspended or market_closed) and base_price <= 0:
            q = await self.get_quote(db, symbol)
            cfg_now = await get_runtime_config(db)
            stale_sec = int(cfg_now.get("risk", {}).get("stale_quote_seconds", 900))
            quote_ok, quote_err = validate_quote_freshness(
                q,
                now=datetime.now(timezone.utc),
                stale_seconds=stale_sec,
            )
            if not quote_ok:
                if side_up == "SELL":
                    # 매도 주문(긴급 매도 등)은 시세 미확인/노후화 시 가짜 가격으로 체결하지 않고 PENDING으로 안전 보류합니다.
                    quote_hold_reason = f"시세 미확인/노후화({quote_err})"
                else:
                    return OrderResult(
                        order_id=order_id,
                        symbol=symbol,
                        name=name,
                        side=side_up,
                        quantity=quantity,
                        filled_price=0.0,
                        fee_krw=0.0,
                        tax_krw=0.0,
                        realized_pnl_krw=0.0,
                        status="REJECTED",
                        message=f"유효한 실시간 시세 미확인으로 가상 매수 거절 ({quote_err})",
                    )
            else:
                base_price = q.price
                if not name:
                    name = q.name

        await self._begin_immediate(db)
        try:
            snap = await self._ensure_ledger(db, commit=False)

            # [멱등성 재검증] 쓰기 락 경계 내에서 중복 여부 재확인
            if idem_key:
                existing = (
                    await db.execute(
                        select(OrderJournal).where(OrderJournal.mode == "paper", OrderJournal.idempotency_key == idem_key)
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    await db.rollback()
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
                        message="중복 주문 이벤트 감지 — 기존 저널 결과 반환(원장 중복 반영 방지)",
                    )

            # 거래정지, 휴장 또는 매도 시세 미확인/노후화 시 즉시 체결하지 않고 PENDING 상태로 대기
            if trading_suspended or market_closed or quote_hold_reason:
                wait_reason = (
                    "거래정지 상태"
                    if trading_suspended
                    else (quote_hold_reason if quote_hold_reason else "휴장일/장 운영 외 시간")
                )
                db.add(
                    OrderJournal(
                        mode="paper",
                        market=mkt,
                        currency=currency,
                        order_id=order_id,
                        idempotency_key=idem_key,
                        symbol=symbol,
                        name=name or symbol,
                        side=side_up,
                        order_type="NEXT_OPEN_SIM",
                        quantity=quantity,
                        price=float(price or 0.0),
                        filled_quantity=0,
                        filled_price=0.0,
                        status="PENDING",
                        applied_to_ledger=False,
                        slippage_bps=slippage_bps,
                        eligible_after=eligible_after,
                        execution_assumption=f"{wait_reason}으로 체결 대기(PENDING)",
                        reason=reason,
                        ai_provider=ai_provider,
                    )
                )
                await db.commit()
                return OrderResult(
                    order_id=order_id,
                    symbol=symbol,
                    name=name or symbol,
                    side=side_up,
                    quantity=quantity,
                    filled_price=0.0,
                    fee_krw=0.0,
                    tax_krw=0.0,
                    realized_pnl_krw=0.0,
                    status="PENDING",
                    message=f"{wait_reason}으로 모의 주문 대기(PENDING)",
                )

            # 슬리피지 반영 (매수는 불리하게 +, 매도는 불리하게 -)
            slip_factor = (slippage_bps / 10000.0) if slippage_bps > 0 else 0.0
            exec_price = base_price * (1.0 + slip_factor) if side_up == "BUY" else base_price * (1.0 - slip_factor)
            if currency == "KRW":
                exec_price = round(exec_price, 0)
            else:
                exec_price = round(exec_price, 4)

            # 부분 체결 비율 반영
            clamped_ratio = max(0.0, min(1.0, float(fill_ratio)))
            filled_qty = int(quantity * clamped_ratio)
            if clamped_ratio > 0 and filled_qty == 0 and quantity > 0:
                filled_qty = 1
            order_status = "FILLED" if filled_qty >= quantity else ("PARTIAL" if filled_qty > 0 else "PENDING")

            gross_amt = exec_price * filled_qty
            fee_rate = US_FEE_RATE if currency == "USD" else FEE_RATE
            fee = round(gross_amt * fee_rate, 4 if currency == "USD" else 0)

            if side_up == "BUY":
                total_cost = gross_amt + fee
                avail_cash = snap.cash_usd if currency == "USD" else snap.cash_krw
                if quantity <= 0 or total_cost > avail_cash:
                    db.add(
                        OrderJournal(
                            mode="paper",
                            market=mkt,
                            currency=currency,
                            order_id=order_id,
                            idempotency_key=idem_key,
                            symbol=symbol,
                            name=name,
                            side="BUY",
                            order_type="NEXT_OPEN_SIM",
                            quantity=quantity,
                            price=exec_price,
                            status="REJECTED",
                            applied_to_ledger=False,
                            slippage_bps=slippage_bps,
                            eligible_after=eligible_after,
                            execution_assumption=execution_assumption,
                            reason=f"가상 {currency} 예수금 부족 (필요 {total_cost:,.2f} / 가용 {avail_cash:,.2f})",
                            ai_provider=ai_provider,
                        )
                    )
                    await db.commit()
                    return OrderResult(
                        order_id=order_id,
                        symbol=symbol,
                        name=name,
                        side="BUY",
                        quantity=quantity,
                        filled_price=0.0,
                        fee_krw=0.0,
                        tax_krw=0.0,
                        realized_pnl_krw=0.0,
                        status="REJECTED",
                        message=f"가상 {currency} 예수금 부족",
                    )

                if filled_qty > 0:
                    if currency == "USD":
                        snap.cash_usd -= total_cost
                    else:
                        snap.cash_krw -= total_cost
                    await self._upsert_buy_position(db, mkt, currency, symbol, name, filled_qty, exec_price, reason)

                db.add(
                    OrderJournal(
                        mode="paper",
                        market=mkt,
                        currency=currency,
                        order_id=order_id,
                        idempotency_key=idem_key,
                        symbol=symbol,
                        name=name,
                        side="BUY",
                        order_type="NEXT_OPEN_SIM",
                        quantity=quantity,
                        price=exec_price,
                        filled_quantity=filled_qty,
                        filled_price=exec_price,
                        fee_krw=fee,
                        tax_krw=0.0,
                        status=order_status,
                        applied_to_ledger=(filled_qty > 0),
                        slippage_bps=slippage_bps,
                        eligible_after=eligible_after,
                        execution_assumption=execution_assumption,
                        reason=reason,
                        ai_provider=ai_provider,
                    )
                )
                await self._refresh_snapshot_totals(db, snap)
                await db.commit()
                return OrderResult(
                    order_id=order_id,
                    symbol=symbol,
                    name=name,
                    side="BUY",
                    quantity=filled_qty,
                    filled_price=exec_price,
                    fee_krw=fee,
                    tax_krw=0.0,
                    realized_pnl_krw=0.0,
                    status=order_status,
                    message="모의 매수 부분 체결" if order_status == "PARTIAL" else "모의 매수 체결",
                )

            # SELL
            pos = (
                await db.execute(
                    select(Position).where(Position.mode == "paper", Position.symbol == symbol, Position.quantity > 0)
                )
            ).scalar_one_or_none()
            if pos is None or pos.quantity < quantity:
                await db.rollback()
                return OrderResult(
                    order_id=order_id,
                    symbol=symbol,
                    name=name,
                    side="SELL",
                    quantity=quantity,
                    filled_price=0.0,
                    fee_krw=0.0,
                    tax_krw=0.0,
                    realized_pnl_krw=0.0,
                    status="REJECTED",
                    message="보유 수량 부족",
                )

            tax_rate = US_SELL_FEE_RATE if currency == "USD" else SELL_TAX_RATE
            tax = round(gross_amt * tax_rate, 4 if currency == "USD" else 0)
            net_proceeds = gross_amt - fee - tax
            realized_pnl = (exec_price - pos.avg_price) * filled_qty - fee - tax
            fx_rate = snap.fx_rate_krw_per_usd or 1350.0
            realized_pnl_krw = realized_pnl * fx_rate if currency == "USD" else realized_pnl

            if filled_qty > 0:
                if currency == "USD":
                    snap.cash_usd += net_proceeds
                else:
                    snap.cash_krw += net_proceeds
                snap.realized_pnl_krw += realized_pnl_krw
                if realized_pnl >= 0:
                    snap.win_count += 1
                else:
                    snap.loss_count += 1

                pos.quantity -= filled_qty
                pos.current_price = exec_price
                if pos.quantity == 0:
                    pos.trailing_active = False

            db.add(
                OrderJournal(
                    mode="paper",
                    market=mkt,
                    currency=currency,
                    order_id=order_id,
                    idempotency_key=idem_key,
                    symbol=symbol,
                    name=name,
                    side="SELL",
                    order_type="NEXT_OPEN_SIM",
                    quantity=quantity,
                    price=exec_price,
                    filled_quantity=filled_qty,
                    filled_price=exec_price,
                    fee_krw=fee,
                    tax_krw=tax,
                    realized_pnl_krw=round(realized_pnl_krw, 0),
                    status=order_status,
                    applied_to_ledger=(filled_qty > 0),
                    slippage_bps=slippage_bps,
                    eligible_after=eligible_after,
                    execution_assumption=execution_assumption,
                    reason=reason,
                    ai_provider=ai_provider,
                )
            )
            await self._refresh_snapshot_totals(db, snap)
            await db.commit()
            return OrderResult(
                order_id=order_id,
                symbol=symbol,
                name=name,
                side="SELL",
                quantity=filled_qty,
                filled_price=exec_price,
                fee_krw=fee,
                tax_krw=tax,
                realized_pnl_krw=round(realized_pnl_krw, 0),
                status=order_status,
                message="모의 매도 부분 체결" if order_status == "PARTIAL" else "모의 매도 체결",
            )
        except Exception:
            await db.rollback()
            raise

    async def reconcile_pending_orders(
        self,
        db: AsyncSession,
        *,
        now: Optional[datetime] = None,
        stale_quote_seconds: int = 900,
    ) -> int:
        """재시작 후 미체결(PENDING)·부분 체결(PARTIAL) 주문을 안전하게 정리·재조정합니다."""
        now_dt = now or datetime.now(timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        today_kst = now_dt.astimezone(KST).strftime("%Y-%m-%d")

        pending = (
            await db.execute(
                select(OrderJournal)
                .where(
                    OrderJournal.mode == "paper",
                    OrderJournal.status.in_(["PENDING", "PARTIAL"]),
                )
                .order_by(OrderJournal.created_at.asc(), OrderJournal.id.asc())
            )
        ).scalars().all()
        if not pending:
            return 0

        # 1단계: 트랜잭션 밖에서 최신 설정·실시간 보유평가 기반 서킷브레이커·개장·시세 신선도·거래정지·기업행위 재검증
        cfg = await get_runtime_config(db)
        new_buy_enabled = bool(cfg.get("new_buy_enabled", True))
        pause_reason = str(cfg.get("pause_reason") or "원격 제어로 신규 매수 중지")
        risk_cfg = cfg.get("risk", {})
        daily_limit = float(risk_cfg.get("daily_loss_limit_pct", -5.0))
        max_positions = int(risk_cfg.get("max_positions", 3))
        effective_stale_sec = int(risk_cfg.get("stale_quote_seconds", stale_quote_seconds))

        snap_ro = (
            await db.execute(
                select(AccountSnapshot)
                .where(AccountSnapshot.mode == "paper")
                .order_by(AccountSnapshot.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        held_positions = (
            await db.execute(select(Position).where(Position.mode == "paper", Position.quantity > 0))
        ).scalars().all()

        quote_cache: Dict[str, Optional[QuoteData]] = {}
        quote_check_cache: Dict[str, Tuple[bool, str]] = {}

        async def _get_checked_quote(sym: str) -> Tuple[Optional[QuoteData], bool, str]:
            if sym not in quote_cache:
                quote_cache[sym] = await self.get_quote(db, sym)
            q_obj = quote_cache[sym]
            if sym not in quote_check_cache:
                quote_check_cache[sym] = validate_quote_freshness(
                    q_obj,
                    now=now_dt if now is not None else datetime.now(timezone.utc),
                    stale_seconds=effective_stale_sec,
                )
            return q_obj, quote_check_cache[sym][0], quote_check_cache[sym][1]

        # 대기 매수 주문이 있는 경우, 저장된 오래된 스냅샷 대신 보유 종목의 실시간 시세로 일일 손익을 재평가합니다.
        has_buy_orders = any((row.side or "").upper() == "BUY" for row in pending)
        cb_persisted = bool(snap_ro and snap_ro.date_str == today_kst and snap_ro.circuit_breaker_triggered)
        realtime_cb_hit = False
        pnl_uncertain_reason = ""
        evaluated_quotes: Dict[str, float] = {}

        if has_buy_orders and not cb_persisted:
            if snap_ro is None or snap_ro.date_str != today_kst:
                # 당일 기준 자산이 아직 없으면 생성 후 다음 실행에서 전체 보유 시세를 검증합니다.
                pnl_uncertain_reason = "당일 시작 자산 미확인으로 일일 손실 한도 평가 불가"
            if snap_ro is not None and snap_ro.date_str == today_kst and float(snap_ro.daily_start_equity_krw or 0.0) > 0:
                krw_eval = 0.0
                for pos in held_positions:
                    if (pos.currency or "KRW") != "KRW":
                        continue
                    q_pos, q_ok, q_err = await _get_checked_quote(pos.symbol)
                    if not q_ok or q_pos is None:
                        pnl_uncertain_reason = (
                            f"보유 종목({pos.symbol}) 시세 미확인/노후화로 일일 손실 한도 평가 불가({q_err})"
                        )
                        break
                    evaluated_quotes[pos.symbol] = float(q_pos.price)
                    krw_eval += float(q_pos.price) * pos.quantity
                if not pnl_uncertain_reason:
                    realtime_equity_krw = float(snap_ro.cash_krw or 0.0) + krw_eval
                    start_eq = float(snap_ro.daily_start_equity_krw)
                    realtime_pnl_pct = round(((realtime_equity_krw - start_eq) / start_eq) * 100.0, 2)
                    if realtime_pnl_pct <= daily_limit:
                        realtime_cb_hit = True
            elif snap_ro is not None and snap_ro.date_str == today_kst:
                pnl_uncertain_reason = "당일 시작 자산이 유효하지 않아 일일 손실 한도 평가 불가"

        cb_active = cb_persisted or realtime_cb_hit

        ready_items: List[Tuple[int, str, Optional[QuoteData], str]] = []
        cancel_actions: Dict[int, str] = {}
        hold_reasons: Dict[int, str] = {}
        corp_cache: Dict[str, Dict[str, Any]] = {}

        for row in pending:
            remaining = max(0, row.quantity - row.filled_quantity)
            side_up = (row.side or "").upper()
            if remaining <= 0:
                ready_items.append((row.id, side_up, None, "잔여 수량 없음"))
                continue

            mkt = (row.market or infer_market(row.symbol)).upper()

            # 매수 주문은 체결 직전 매수 중지·일일 손실 제한·손익 평가 가능 여부를 우선 재검증
            if side_up == "BUY":
                if not new_buy_enabled:
                    cancel_actions[row.id] = f"신규 매수 중지 설정({pause_reason})으로 대기 매수 주문 취소"
                    continue
                if cb_active:
                    cancel_actions[row.id] = (
                        f"일일 손실 한도({daily_limit}%) 또는 서킷브레이커 발동으로 대기 매수 주문 취소"
                    )
                    continue
                if pnl_uncertain_reason:
                    hold_reasons[row.id] = f"{pnl_uncertain_reason} — 대기 매수 안전 보류"
                    continue

            if row.eligible_after is not None:
                ea = row.eligible_after
                if ea.tzinfo is None:
                    ea = ea.replace(tzinfo=timezone.utc)
                if now_dt < ea:
                    hold_reasons[row.id] = f"체결 가능 시각({ea.isoformat()}) 미도래로 대기 유지"
                    continue

            cal = await get_cached_market_calendar(
                db,
                self.toss,
                mkt,
                now_dt.astimezone(ET if mkt == "US" else KST).date(),
            )
            session = get_market_session_status(mkt, now_dt, toss_calendar=cal)
            if session.get("is_holiday") or not session.get("is_regular_open", False):
                hold_reasons[row.id] = f"장 운영 외 시간/휴장({session.get('status_text', '휴장')})으로 대기 유지"
                continue

            # 국내 신규 매수는 정규장 마감 동시호가(마감 10분 전 이후) 진입 제한
            if side_up == "BUY" and mkt == "KR":
                close_t = time.fromisoformat(str(session.get("close_time") or "15:30:00"))
                auction_cutoff = (datetime.combine(now_dt.astimezone(KST).date(), close_t, tzinfo=KST) - timedelta(minutes=10)).time()
                if now_dt.astimezone(KST).time() >= auction_cutoff:
                    hold_reasons[row.id] = f"장 마감 동시호가 구간({auction_cutoff.strftime('%H:%M')} KST 이후) 신규 매수 대기로 유지"
                    continue

            q, q_ok, q_err = await _get_checked_quote(row.symbol)
            if not q_ok or q is None:
                hold_reasons[row.id] = f"{q_err}으로 대기 유지"
                continue
            evaluated_quotes[row.symbol] = float(q.price)

            # 거래정지 및 기업행위 공시 재검증
            is_suspended = getattr(q, "trading_suspended", False) is True
            if not is_suspended and self.toss._is_configured():
                info_list = await self.toss.get_stock_info(db, [row.symbol])
                is_suspended = any(
                    bool(
                        item.get("krxTradingSuspended")
                        or item.get("nxtTradingSuspended")
                        or item.get("tradingSuspended")
                    )
                    for item in info_list
                )

            if row.symbol not in corp_cache:
                corp_cache[row.symbol] = await inspect_recent_disclosures(
                    row.symbol, days=14, limit=10, market=mkt
                )
            corp_res = corp_cache[row.symbol]
            v_status = str(corp_res.get("verification_status") or "UNCONFIRMED")
            corp_detected = v_status == "DETECTED"

            if is_suspended or corp_detected:
                detail = "거래정지 감지" if is_suspended else corp_res.get("reason", "기업행위 공시 감지")
                if side_up == "BUY":
                    cancel_actions[row.id] = f"[CORPORATE_ACTION_HOLD] {detail}로 대기 매수 주문 취소"
                else:
                    hold_reasons[row.id] = f"[CORPORATE_ACTION_HOLD] {detail}로 매도 체결 보류"
                continue

            if v_status in ("VERIFIED_NONE", "VERIFIED_NO_KEYWORD"):
                corp_note = " / 기업행위:제목키워드기반(원장정합성미검증)"
            else:
                follow_up = str(corp_res.get("follow_up_action") or "").strip()
                corp_note = f" / 기업행위:{v_status}({follow_up})" if follow_up else f" / 기업행위:{v_status}"

            ready_items.append((row.id, side_up, q, corp_note))

        if not ready_items and not cancel_actions and not hold_reasons:
            return 0

        # 2단계: BEGIN IMMEDIATE 쓰기 락 경계 내에서 보유평가·서킷브레이커·슬롯·현금 일괄 검증 및 원장 커밋
        await self._begin_immediate(db)
        reconciled = 0
        try:
            snap = await self._ensure_ledger(db, now=now_dt, commit=False)
            pos_rows = (
                await db.execute(select(Position).where(Position.mode == "paper", Position.quantity > 0))
            ).scalars().all()
            held_symbols = {p.symbol for p in pos_rows}
            for p in pos_rows:
                if p.symbol in evaluated_quotes:
                    p.current_price = evaluated_quotes[p.symbol]
            if evaluated_quotes:
                await self._refresh_snapshot_totals(db, snap)

            cb_locked_now = bool(snap.circuit_breaker_triggered) or (float(snap.daily_pnl_pct or 0.0) <= daily_limit)
            if cb_locked_now and not snap.circuit_breaker_triggered:
                snap.circuit_breaker_triggered = True

            for row_id, hold_msg in hold_reasons.items():
                row = (
                    await db.execute(
                        select(OrderJournal).where(
                            OrderJournal.id == row_id,
                            OrderJournal.status.in_(["PENDING", "PARTIAL"]),
                        )
                    )
                ).scalar_one_or_none()
                if row is not None:
                    row.execution_assumption = f"{hold_msg} (원장 미반영)"

            for row_id, cancel_msg in cancel_actions.items():
                row = (
                    await db.execute(
                        select(OrderJournal).where(
                            OrderJournal.id == row_id,
                            OrderJournal.status.in_(["PENDING", "PARTIAL"]),
                        )
                    )
                ).scalar_one_or_none()
                if row is not None:
                    row.status = "CANCELLED"
                    row.reason = f"{row.reason} | {cancel_msg}" if row.reason else cancel_msg
                    if int(row.filled_quantity or 0) > 0:
                        row.execution_assumption = f"{cancel_msg} (기체결 {row.filled_quantity}주 원장 보존)"
                    else:
                        row.execution_assumption = f"{cancel_msg} (원장 미반영)"

            # 매도 주문을 먼저 반영해 전량 청산 시 확보되는 슬롯·현금이 후속 매수에 일관되게 반영되도록 정렬
            ordered_ready = sorted(ready_items, key=lambda item: 0 if item[1] == "SELL" else 1)

            for row_id, _side_up, q, corp_note in ordered_ready:
                row = (
                    await db.execute(
                        select(OrderJournal).where(
                            OrderJournal.id == row_id,
                            OrderJournal.status.in_(["PENDING", "PARTIAL"]),
                        )
                    )
                ).scalar_one_or_none()
                if row is None:
                    continue

                remaining = max(0, row.quantity - row.filled_quantity)
                if remaining <= 0:
                    row.status = "FILLED"
                    row.applied_to_ledger = True
                    reconciled += 1
                    continue

                if q is None or q.price <= 0:
                    continue

                row_side = (row.side or "").upper()
                if row_side == "BUY":
                    if cb_locked_now:
                        cancel_msg = f"일일 손실 한도({daily_limit}%) 또는 서킷브레이커 발동으로 대기 매수 주문 취소"
                        row.status = "CANCELLED"
                        row.reason = f"{row.reason} | {cancel_msg}" if row.reason else cancel_msg
                        row.execution_assumption = (
                            f"{cancel_msg} (기체결 {row.filled_quantity}주 원장 보존)"
                            if int(row.filled_quantity or 0) > 0
                            else cancel_msg
                        )
                        continue
                    is_new_slot = int(row.filled_quantity or 0) == 0 and row.symbol not in held_symbols
                    if is_new_slot and len(held_symbols) >= max_positions:
                        cancel_msg = f"최대 보유 슬롯 도달({len(held_symbols)}/{max_positions})로 대기 매수 주문 취소"
                        row.status = "CANCELLED"
                        row.reason = f"{row.reason} | {cancel_msg}" if row.reason else cancel_msg
                        row.execution_assumption = f"{cancel_msg} (원장 미반영)"
                        continue

                slip_bps = float(getattr(row, "slippage_bps", 0.0) or 0.0)
                slip_factor = (slip_bps / 10000.0) if slip_bps > 0 else 0.0
                exec_price = q.price * (1.0 + slip_factor) if row_side == "BUY" else q.price * (1.0 - slip_factor)
                if row.currency == "KRW":
                    exec_price = round(exec_price, 0)
                else:
                    exec_price = round(exec_price, 4)

                gross = exec_price * remaining
                fee_rate = US_FEE_RATE if row.currency == "USD" else FEE_RATE
                fee = round(gross * fee_rate, 4 if row.currency == "USD" else 0)

                if row_side == "BUY":
                    avail = snap.cash_usd if row.currency == "USD" else snap.cash_krw
                    if gross + fee > avail:
                        cancel_msg = f"가상 {row.currency} 예수금 부족(필요 {gross + fee:,.2f} / 가용 {avail:,.2f})으로 대기 매수 주문 취소"
                        row.status = "CANCELLED"
                        row.reason = f"{row.reason} | {cancel_msg}" if row.reason else cancel_msg
                        row.execution_assumption = (
                            f"{cancel_msg} (기체결 {row.filled_quantity}주 원장 보존)"
                            if int(row.filled_quantity or 0) > 0
                            else cancel_msg
                        )
                        continue
                    if row.currency == "USD":
                        snap.cash_usd -= (gross + fee)
                    else:
                        snap.cash_krw -= (gross + fee)
                    await self._upsert_buy_position(
                        db, row.market, row.currency, row.symbol, row.name, remaining, exec_price, row.reason
                    )
                    held_symbols.add(row.symbol)
                else:
                    pos = (
                        await db.execute(
                            select(Position).where(
                                Position.mode == "paper",
                                Position.symbol == row.symbol,
                                Position.quantity >= remaining,
                            )
                        )
                    ).scalar_one_or_none()
                    if pos is None:
                        cancel_msg = f"보유 수량 부족(기청산 등)으로 잔여 매도({remaining}주) 취소"
                        row.status = "CANCELLED"
                        row.reason = f"{row.reason} | {cancel_msg}" if row.reason else cancel_msg
                        row.execution_assumption = cancel_msg
                        continue
                    tax_rate = US_SELL_FEE_RATE if row.currency == "USD" else SELL_TAX_RATE
                    tax = round(gross * tax_rate, 4 if row.currency == "USD" else 0)
                    net_proceeds = gross - fee - tax
                    realized_pnl = (exec_price - pos.avg_price) * remaining - fee - tax
                    fx_rate = snap.fx_rate_krw_per_usd or 1350.0
                    realized_pnl_krw = realized_pnl * fx_rate if row.currency == "USD" else realized_pnl

                    if row.currency == "USD":
                        snap.cash_usd += net_proceeds
                    else:
                        snap.cash_krw += net_proceeds

                    snap.realized_pnl_krw += realized_pnl_krw
                    if realized_pnl >= 0:
                        snap.win_count += 1
                    else:
                        snap.loss_count += 1

                    pos.quantity -= remaining
                    pos.current_price = exec_price
                    if pos.quantity == 0:
                        pos.trailing_active = False
                        held_symbols.discard(row.symbol)

                    row.tax_krw = (row.tax_krw or 0.0) + tax
                    row.realized_pnl_krw = round((row.realized_pnl_krw or 0.0) + realized_pnl_krw, 0)

                prev_qty = int(row.filled_quantity or 0)
                prev_price = float(row.filled_price or 0.0)
                new_total_qty = prev_qty + remaining
                if prev_qty > 0 and prev_price > 0:
                    weighted_price = ((prev_price * prev_qty) + (exec_price * remaining)) / new_total_qty
                else:
                    weighted_price = exec_price

                row.filled_quantity = new_total_qty
                row.filled_price = round(weighted_price, 4)
                row.fee_krw = (row.fee_krw or 0.0) + fee
                row.status = "FILLED"
                row.applied_to_ledger = True
                row.execution_assumption = (
                    f"모의 재조정 체결({now_dt.astimezone(KST).strftime('%Y-%m-%d %H:%M KST')} 가용 시세 {q.price:,.2f} + 슬리피지 {slip_bps}bps 가정{corp_note})"
                )
                reconciled += 1

            if reconciled > 0 or evaluated_quotes:
                await self._refresh_snapshot_totals(db, snap)
            await db.commit()
            return reconciled
        except Exception:
            await db.rollback()
            raise

    async def _upsert_buy_position(
        self,
        db: AsyncSession,
        market: str,
        currency: str,
        symbol: str,
        name: str,
        quantity: int,
        exec_price: float,
        reason: str,
    ) -> None:
        pos = (
            await db.execute(select(Position).where(Position.mode == "paper", Position.symbol == symbol))
        ).scalar_one_or_none()
        if pos and pos.quantity > 0:
            new_qty = pos.quantity + quantity
            pos.avg_price = ((pos.avg_price * pos.quantity) + (exec_price * quantity)) / new_qty
            pos.quantity = new_qty
            pos.current_price = exec_price
            pos.peak_price = max(pos.peak_price, exec_price)
        else:
            if pos is None:
                pos = Position(
                    mode="paper",
                    market=market,
                    currency=currency,
                    symbol=symbol,
                    name=name,
                    quantity=quantity,
                    avg_price=exec_price,
                    current_price=exec_price,
                    peak_price=exec_price,
                    entry_reason=reason,
                )
                db.add(pos)
            else:
                pos.market = market
                pos.currency = currency
                pos.quantity = quantity
                pos.avg_price = exec_price
                pos.current_price = exec_price
                pos.peak_price = exec_price
                pos.trailing_active = False
                pos.entry_reason = reason

    async def _refresh_snapshot_totals(self, db: AsyncSession, snap: AccountSnapshot) -> None:
        positions = (
            await db.execute(select(Position).where(Position.mode == "paper", Position.quantity > 0))
        ).scalars().all()
        stock_eval_krw = sum(p.current_price * p.quantity for p in positions if (p.currency or "KRW") == "KRW")
        stock_eval_usd = sum(p.current_price * p.quantity for p in positions if p.currency == "USD")
        snap.stock_eval_krw = stock_eval_krw
        snap.total_equity_krw = snap.cash_krw + stock_eval_krw
        snap.stock_eval_usd = stock_eval_usd
        snap.total_equity_usd = snap.cash_usd + stock_eval_usd
        snap.daily_pnl_krw = snap.total_equity_krw - snap.daily_start_equity_krw
        if snap.daily_start_equity_krw > 0:
            snap.daily_pnl_pct = round((snap.daily_pnl_krw / snap.daily_start_equity_krw) * 100.0, 2)

    async def get_health(self) -> Dict[str, Any]:
        return {
            "mode": "paper",
            "configured": True,
            "connected": True,
            "live_trading_blocked": not settings.ALLOW_LIVE_TRADING,
            "source": self.last_source,
            "last_success_at": self.last_success_at.isoformat() if self.last_success_at else None,
            "last_error": self.last_error,
        }
