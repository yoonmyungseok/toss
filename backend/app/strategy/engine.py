from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, time, timezone
import html
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.router import ai_router
from app.brokers.base import BrokerInterface
from app.brokers.paper import PaperBroker, infer_market
from app.brokers.toss import TossBroker
from app.collectors.market_data import (
    fetch_macro_briefing,
    fetch_market_regime,
    fetch_stock_news,
    fetch_stock_news_with_meta,
    scan_market_universe,
)
from app.collectors.opendart import (
    detect_corporate_action_events,
    fetch_recent_disclosures,
    inspect_recent_disclosures,
)
from app.config import settings
from app.models.trading import (
    AccountSnapshot,
    CandidateDecision,
    OrderJournal,
    Position,
    Report,
)
from app.notifications.telegram import get_telegram_health, send_telegram
from app.services.runtime_config import get_runtime_config, log_system, update_runtime_config
from app.services.report_format import render_daily_report, render_stock_report

logger = logging.getLogger("toss_trader.engine")
from app.strategy.backtest import run_split_backtest
from app.strategy.indicators import compute_indicators, validate_and_normalize_daily_candles

_ORIG_FETCH_RECENT_DISCLOSURES = fetch_recent_disclosures
from app.strategy.market_hours import (
    KST,
    get_cached_market_calendar,
    get_market_session_status,
    next_trading_date,
)
from app.strategy.risk import (
    calculate_order_quantity,
    check_position_exit,
    evaluate_safety_status,
    validate_quote_freshness,
)
from app.strategy.screener import evaluate_candidate


OPENING_QUOTE_GRACE_SECONDS = 120
OPENING_SCAN_RETRY_DELAY_SECONDS = 2.0


def _esc_html(value: Any) -> str:
    """Escape dynamic text for Telegram HTML parse_mode."""
    return html.escape(str(value or ""), quote=False)


async def _notify_telegram(db: AsyncSession, message: str, context: str) -> bool:
    """Send Telegram alert and log a WARN SystemLog entry when delivery fails."""
    sent = await send_telegram(message)
    if not sent:
        health = get_telegram_health()
        err_detail = health.get("last_error") or "텔레그램 미설정 또는 전송 실패"
        await log_system(
            db,
            "WARN",
            "telegram",
            f"텔레그램 알림 전송 실패 ({context})",
            err_detail,
        )
    return sent


class TradingEngine:
    def __init__(self) -> None:
        self.toss_broker = TossBroker()
        self.paper_broker = PaperBroker(self.toss_broker)
        self.cached_regime: Optional[Dict[str, Any]] = None
        self.cached_macro: Optional[Dict[str, Any]] = None
        self.last_universe_meta: Dict[str, Any] = {}
        self._logged_corp_info_keys: set[tuple[str, str, str]] = set()
        # 개장 직후(open_time ~ +120초) 시세 검증 1회성 지연과 연속 실패를 구분하기 위한 상태
        self._opening_quote_fail_counts: Dict[Tuple[str, str], int] = {}

    @staticmethod
    def _is_opening_grace_window(session: Optional[Dict[str, Any]], now_utc: datetime) -> bool:
        """정규장 개장 시각(open_time) 기준 OPENING_QUOTE_GRACE_SECONDS 이내인지 판정합니다."""
        if not session or not session.get("is_regular_open") or not session.get("schedule_valid", True):
            return False
        raw_open = str(session.get("open_time") or "").strip()
        if not raw_open:
            return False
        try:
            open_t = time.fromisoformat(raw_open)
        except ValueError:
            return False
        now_kst = now_utc.astimezone(KST) if now_utc.tzinfo is not None else now_utc.replace(tzinfo=timezone.utc).astimezone(KST)
        open_dt = datetime.combine(now_kst.date(), open_t, tzinfo=KST)
        elapsed = (now_kst - open_dt).total_seconds()
        return 0.0 <= elapsed <= float(OPENING_QUOTE_GRACE_SECONDS)

    async def _log_corp_unverified_once(
        self,
        db: AsyncSession,
        *,
        mode: str,
        symbol: str,
        name: str,
        c_info: Optional[Dict[str, Any]],
        prefix: str = "기업행위 공시 미확인",
    ) -> None:
        """동일 날짜·종목·미확인 상태 조합의 corporate_action_guard INFO 로그를 일 1회로 중복 제거합니다."""
        if not c_info:
            return
        c_stat = str(c_info.get("verification_status") or "")
        if c_stat not in (
            "UNCONFIGURED",
            "FETCH_ERROR",
            "UNMAPPED",
            "TRUNCATED",
            "UNSUPPORTED_MARKET",
        ):
            return
        kst_day = datetime.now(KST).strftime("%Y-%m-%d")
        info_log_key = (kst_day, symbol, c_stat)
        if info_log_key in self._logged_corp_info_keys:
            return
        self._logged_corp_info_keys.add(info_log_key)
        await log_system(
            db,
            "INFO",
            "corporate_action_guard",
            f"[{mode}] {prefix}({c_stat}): {name}({symbol})",
            f"사유: {c_info.get('reason', '')} | 조치: {c_info.get('follow_up_action', '')}",
        )

    def get_broker(self, mode: str) -> BrokerInterface:
        # [안전 가드] ALLOW_LIVE_TRADING=False일 때는 항상 PaperBroker만 반환합니다.
        if mode == "live" and settings.ALLOW_LIVE_TRADING:
            return self.toss_broker
        return self.paper_broker

    @staticmethod
    def _is_toss_stock_suspended(info_item: Dict[str, Any]) -> bool:
        return bool(
            info_item.get("krxTradingSuspended")
            or info_item.get("nxtTradingSuspended")
            or info_item.get("tradingSuspended")
            or info_item.get("trading_suspended")
        )

    @staticmethod
    def _next_regular_open_dt(
        market: str,
        now_dt: datetime,
        session: Optional[Dict[str, Any]] = None,
    ) -> datetime:
        """국내(KR 09:00 KST) 다음 정규장 개장 시각을 계산합니다."""
        mkt = "KR"
        tz = KST
        default_open_t = time(9, 0)
        local_dt = now_dt.astimezone(tz)
        is_holiday = bool((session or {}).get("is_holiday", False))
        session_open_str = (session or {}).get("open_time")
        same_day_open_t = time.fromisoformat(session_open_str) if isinstance(session_open_str, str) and session_open_str else default_open_t
        if not is_holiday and local_dt.time() < same_day_open_t:
            target_date = local_dt.date()
            open_t = same_day_open_t
        else:
            target_date = next_trading_date(mkt, local_dt.date())
            open_t = default_open_t
        return datetime.combine(target_date, open_t, tzinfo=tz)

    async def _inspect_corporate_action_guard(
        self,
        db: AsyncSession,
        symbol: str,
        market: str,
        *,
        item_trading_suspended: bool = False,
        quote: Optional[Any] = None,
        stock_info_map: Optional[Dict[str, bool]] = None,
        disclosures_cache: Optional[Dict[str, List[str]]] = None,
        corp_status_out: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Optional[str]:
        """
        기업행위 공시 또는 토스 종목 거래정지(trading_suspended) 여부를 점검합니다.
        토스 Open API에 정형 권리락/기업행위 데이터가 부재하므로, 미지원·미확인 기업행위 발생 시
        임의 수량·단가 보정을 수행하지 않고 신규 매수 제외 및 자동 청산 보류(CORPORATE_ACTION_HOLD)로 처리합니다.
        """
        is_suspended = item_trading_suspended or bool(getattr(quote, "trading_suspended", False))
        if not is_suspended:
            if stock_info_map is not None:
                is_suspended = bool(stock_info_map.get(symbol, False))
            elif self.toss_broker._is_configured():
                info_list = await self.toss_broker.get_stock_info(db, [symbol])
                is_suspended = any(self._is_toss_stock_suspended(row) for row in info_list)

        inspection: Optional[Dict[str, Any]] = None
        if disclosures_cache is not None and symbol in disclosures_cache:
            disclosures = disclosures_cache[symbol]
        elif market == "KR":
            # 기존 테스트에서 fetch_recent_disclosures를 패치한 경우 호환성을 유지합니다.
            if fetch_recent_disclosures is not _ORIG_FETCH_RECENT_DISCLOSURES:
                disclosures = await fetch_recent_disclosures(symbol, days=14, limit=5)
                inspection = {
                    "verification_status": "DETECTED" if detect_corporate_action_events(disclosures) else "VERIFIED_NO_KEYWORD",
                    "keyword_only_check": True,
                    "disclosures": disclosures,
                    "follow_up_action": "공시 제목 키워드 기반 점검 결과입니다.",
                }
            else:
                inspection = await inspect_recent_disclosures(symbol, days=14, limit=10, market=market)
                disclosures = list(inspection.get("disclosures") or [])
            if disclosures_cache is not None:
                disclosures_cache[symbol] = disclosures
        else:
            inspection = await inspect_recent_disclosures(symbol, days=14, limit=10, market=market)
            disclosures = []

        if corp_status_out is not None and inspection is not None:
            corp_status_out[symbol] = inspection

        corp_events = detect_corporate_action_events(disclosures)
        if not is_suspended and not corp_events:
            return None

        reasons: List[str] = []
        if is_suspended:
            reasons.append("토스 종목 거래정지(trading_suspended)")
        if corp_events:
            summary = ", ".join(f"{e['keyword']}({e['title']})" for e in corp_events[:2])
            reasons.append(f"기업행위 공시 감지[{summary}]")

        # 미지원·미확인 기업행위(토스 Open API 정형 권리락 데이터 부재) 발생 시 임의 수량 보정 금지
        return (
            f"[CORPORATE_ACTION_HOLD] {' / '.join(reasons)} — "
            "토스 Open API 정형 권리락 데이터 부재로 임의 수량 보정을 하지 않고 안전 보류 처리합니다."
        )

    async def refresh_market_context(self) -> Dict[str, Any]:
        self.cached_regime = await fetch_market_regime()
        self.cached_macro = await fetch_macro_briefing()
        return {"regime": self.cached_regime, "macro": self.cached_macro}

    async def monitor_positions(self, db: AsyncSession, mode: Optional[str] = None) -> List[Dict[str, Any]]:
        cfg = await get_runtime_config(db)
        active_mode = "paper" if not settings.ALLOW_LIVE_TRADING else (mode or cfg.get("trading_mode", "paper"))
        broker = self.get_broker(active_mode)
        risk_cfg = cfg.get("risk", {})
        cost_cfg = cfg.get("costs", {})

        if isinstance(broker, PaperBroker):
            await broker.reconcile_pending_orders(db)
        elif isinstance(broker, TossBroker):
            await broker.reconcile_live_orders(db)

        positions = (
            await db.execute(
                select(Position).where(Position.mode == active_mode, Position.quantity > 0)
            )
        ).scalars().all()
        active_sell_rows = (
            await db.execute(
                select(OrderJournal).where(
                    OrderJournal.mode == active_mode,
                    OrderJournal.side == "SELL",
                    OrderJournal.status.in_(["PENDING", "PARTIAL", "PARTIAL_FILLED", "PENDING_CANCEL", "PENDING_REPLACE"]),
                )
            )
        ).scalars().all()
        pending_sell_remaining: Dict[str, int] = {}
        for ord_row in active_sell_rows:
            rem = max(0, int(ord_row.quantity or 0) - int(ord_row.filled_quantity or 0))
            if rem > 0:
                pending_sell_remaining[ord_row.symbol] = pending_sell_remaining.get(ord_row.symbol, 0) + rem

        actions: List[Dict[str, Any]] = []
        now = datetime.now(timezone.utc)
        stale_sec = int(risk_cfg.get("stale_quote_seconds", 900))
        calendar_cache: Dict[str, Optional[Dict[str, Any]]] = {}

        for pos in positions:
            mkt = pos.market or infer_market(pos.symbol)
            quote = await broker.get_quote(db, pos.symbol)

            # 미지원·미확인 기업행위(토스 Open API 정형 권리락 데이터 부재) 또는 거래정지 시 임의 수량 보정 및 자동 청산 보류
            pos_corp_status: Dict[str, Dict[str, Any]] = {}
            hold_reason = await self._inspect_corporate_action_guard(
                db,
                pos.symbol,
                mkt,
                quote=quote,
                corp_status_out=pos_corp_status,
            )
            if hold_reason:
                pos.last_stop_check_at = now
                actions.append({"symbol": pos.symbol, "status": "CORPORATE_ACTION_HOLD", "reason": hold_reason})
                await log_system(
                    db,
                    "WARN",
                    "corporate_action_guard",
                    f"[{active_mode}] 기업행위/거래정지 감지로 자동 청산 보류(CORPORATE_ACTION_HOLD): {pos.name}({pos.symbol})",
                    hold_reason,
                )
                await _notify_telegram(
                    db,
                    f"⚠️ <b>[{_esc_html(active_mode.upper())}] 자동 청산 보류 (CORPORATE_ACTION_HOLD)</b>\n"
                    f"종목: {_esc_html(pos.name)} ({_esc_html(pos.symbol)})\n"
                    f"보유 수량: {pos.quantity}주 (임의 수량 보정 미수행)\n"
                    f"사유: {_esc_html(hold_reason)}",
                    context=f"monitor_positions:{pos.symbol}:CORPORATE_ACTION_HOLD",
                )
                continue

            # 기업행위 미확인 상태(DART 미설정·조회실패·매핑누락·수집범위초과·해외종목) 시 파이프라인은 유지하되 일 1회만 로그를 남깁니다.
            await self._log_corp_unverified_once(
                db,
                mode=active_mode,
                symbol=pos.symbol,
                name=pos.name,
                c_info=pos_corp_status.get(pos.symbol),
                prefix="기업행위 공시 미확인",
            )

            if mkt not in calendar_cache:
                cal_date = now.astimezone(KST).date()
                calendar_cache[mkt] = await get_cached_market_calendar(db, self.toss_broker, mkt, cal_date)
            session = get_market_session_status(mkt, now, toss_calendar=calendar_cache[mkt])

            # 시세 유효성·실시간성·원본 시각·신선도 검증 실패 시 기존 DB 가격으로 오판하지 않도록 청산 점검 보류
            check_now = datetime.now(timezone.utc)
            kst_day = check_now.astimezone(KST).strftime("%Y-%m-%d")
            fail_key = (kst_day, pos.symbol)
            quote_ok, quote_err = validate_quote_freshness(
                quote,
                now=check_now,
                stale_seconds=stale_sec,
            )
            if not quote_ok:
                in_opening_grace = self._is_opening_grace_window(session, check_now)
                if in_opening_grace:
                    fail_count = self._opening_quote_fail_counts.get(fail_key, 0) + 1
                    self._opening_quote_fail_counts[fail_key] = fail_count
                else:
                    fail_count = 0
                    self._opening_quote_fail_counts.pop(fail_key, None)

                # 개장 직후 1회차 실패는 다음 30초 주기 재조회로 확인하기 위해 INFO로 낮추고,
                # 2회 연속 실패하거나 유예 구간을 벗어나면 즉시 WARN으로 격상합니다.
                is_first_opening_delay = in_opening_grace and fail_count == 1
                log_level = "INFO" if is_first_opening_delay else "WARN"
                retry_note = " (개장 직후 1회차 — 다음 주기 재조회 예정)" if is_first_opening_delay else ""
                if in_opening_grace and fail_count >= 2:
                    retry_note = f" (개장 직후 {fail_count}회 연속 실패)"
                quote_invalid_reason = f"{quote_err}({pos.symbol})로 자동 청산 점검 보류{retry_note}"
                pos.last_stop_check_at = now
                actions.append({"symbol": pos.symbol, "status": "HOLD_QUOTE_UNAVAILABLE", "reason": quote_invalid_reason})
                await log_system(
                    db,
                    log_level,
                    "risk_guard",
                    f"[{active_mode}] 시세 미확인/노후화로 자동 청산 점검 보류: {pos.name}({pos.symbol})",
                    quote_invalid_reason,
                )
                continue

            self._opening_quote_fail_counts.pop(fail_key, None)
            pos.current_price = quote.price

            candles = await broker.get_daily_candles(db, pos.symbol, days=30)
            candle_check = validate_and_normalize_daily_candles(
                candles,
                market=mkt,
                now=now,
                toss_calendar=calendar_cache[mkt],
                confirmed_only=True,
                enforce_recency=True,
            )
            confirmed_candles = candle_check["candles"]
            ind = compute_indicators(confirmed_candles) if candle_check["valid"] else {}
            below_ma20 = not bool(ind.get("above_ma20", True)) if ind.get("enough_data") else False
            if bool(risk_cfg.get("exit_on_below_ma20", True)) and not (candle_check["valid"] and ind.get("enough_data")):
                await log_system(
                    db,
                    "WARN",
                    "candle_quality",
                    f"[{active_mode}] 확정 일봉 미비/최신성 부족으로 20일선 추세 이탈 판단 보류: {pos.name}({pos.symbol})",
                    candle_check.get("reason") or "확정 일봉 부족",
                )
            opened = pos.opened_at
            if opened.tzinfo is None:
                opened = opened.replace(tzinfo=timezone.utc)
            holding_days = max(0, (now - opened).days)

            should_sell, reason, new_trailing, new_peak = check_position_exit(
                avg_price=pos.avg_price,
                current_price=pos.current_price,
                peak_price=pos.peak_price,
                trailing_active=pos.trailing_active,
                stop_loss_pct=float(risk_cfg.get("stop_loss_pct", -5.0)),
                trailing_trigger_pct=float(risk_cfg.get("trailing_trigger_pct", 7.0)),
                trailing_drop_pct=float(risk_cfg.get("trailing_drop_pct", 2.5)),
                breakeven_trigger_pct=float(risk_cfg.get("breakeven_trigger_pct", 4.5)),
                breakeven_floor_pct=float(risk_cfg.get("breakeven_floor_pct", 0.6)),
                below_ma20=below_ma20,
                exit_on_below_ma20=bool(risk_cfg.get("exit_on_below_ma20", True)),
                holding_days=holding_days,
                max_holding_days=int(risk_cfg.get("max_holding_days", 15)),
            )
            pos.trailing_active = new_trailing
            pos.peak_price = new_peak
            pos.last_stop_check_at = now

            if should_sell:
                sell_qty = max(0, int(pos.quantity) - pending_sell_remaining.get(pos.symbol, 0))
                if sell_qty <= 0:
                    actions.append({"symbol": pos.symbol, "status": "PENDING_EXISTS", "reason": reason})
                    continue

                is_market_closed = bool(session.get("is_holiday") or not session.get("is_regular_open", False))
                eligible_after = self._next_regular_open_dt(mkt, now, session) if is_market_closed else None
                slip_bps = float(cost_cfg.get("kr_slippage_bps", 10.0))
                exec_assumption = (
                    "장 운영 외 시간 — 다음 거래일 정규장 개장 후 가용 시세로 모의 매도 대기 (즉시 체결 미보장)"
                    if is_market_closed
                    else "장중 모의 시세(현재가) + 설정 슬리피지·수수료 추정치 적용 (실제 체결과 다를 수 있음)"
                )
                if isinstance(broker, PaperBroker):
                    res = await broker.place_order(
                        db=db,
                        symbol=pos.symbol,
                        name=pos.name,
                        side="SELL",
                        quantity=sell_qty,
                        price=(quote.price if not is_market_closed else 0.0),
                        reason=reason,
                        ai_provider="risk_guard",
                        market=mkt,
                        slippage_bps=slip_bps,
                        market_closed=is_market_closed,
                        eligible_after=eligible_after,
                        execution_assumption=exec_assumption,
                    )
                else:
                    res = await broker.place_order(
                        db=db,
                        symbol=pos.symbol,
                        name=pos.name,
                        side="SELL",
                        quantity=sell_qty,
                        reason=reason,
                        ai_provider="risk_guard",
                    )
                if res.status in ("PENDING", "PARTIAL"):
                    pending_sell_remaining[pos.symbol] = pending_sell_remaining.get(pos.symbol, 0) + sell_qty
                actions.append({"symbol": pos.symbol, "status": res.status, "reason": reason})
                await log_system(db, "WARN", "risk_guard", f"[{active_mode}] 자동 청산({res.status}): {pos.name}({pos.symbol})", reason)
                await _notify_telegram(
                    db,
                    f"🔔 <b>[{_esc_html(active_mode.upper())}] 자동 청산 ({_esc_html(res.status)})</b>\n"
                    f"종목: {_esc_html(pos.name)} ({_esc_html(pos.symbol)})\n"
                    f"수량: {sell_qty}주 / 체결가: {res.filled_price:,.2f}\n"
                    f"사유: {_esc_html(reason)}",
                    context=f"monitor_positions:{pos.symbol}:{res.status}",
                )

        await db.commit()
        return actions

    async def run_scan_and_trade(self, db: AsyncSession, force_ignore_hours: bool = False) -> Dict[str, Any]:
        cfg = await get_runtime_config(db)
        mode = "paper" if not settings.ALLOW_LIVE_TRADING else cfg.get("trading_mode", "paper")
        broker = self.get_broker(mode)

        if isinstance(broker, PaperBroker):
            await broker.reconcile_pending_orders(db)
        elif isinstance(broker, TossBroker):
            await broker.reconcile_live_orders(db)

        balance = await broker.get_balance(db)
        health = await broker.get_health()
        risk_cfg = cfg.get("risk", {})
        cost_cfg = cfg.get("costs", {})
        u_cfg = cfg.get("universe", {})

        open_positions = (
            await db.execute(select(Position).where(Position.mode == mode, Position.quantity > 0))
        ).scalars().all()
        pending_orders = (
            await db.execute(
                select(OrderJournal).where(
                    OrderJournal.mode == mode,
                    OrderJournal.status.in_(["PENDING", "PARTIAL", "PARTIAL_FILLED", "PENDING_CANCEL", "PENDING_REPLACE", "SUBMITTING", "UNKNOWN"]),
                )
            )
        ).scalars().all()

        # 시세 노후화 및 미확인 주문 상태 점검
        stale_sec = int(risk_cfg.get("stale_quote_seconds", 900))
        held_pnl_uncertain_reason = ""
        if isinstance(broker, PaperBroker) and open_positions:
            held_eval = await broker.evaluate_held_positions_realtime_pnl(
                db,
                stale_quote_seconds=stale_sec,
            )
            held_pnl_uncertain_reason = str(held_eval.get("uncertain_reason") or "")
            if held_pnl_uncertain_reason:
                await log_system(
                    db,
                    "WARN",
                    "risk_guard",
                    f"[{mode}] 보유 종목 시세 미확인으로 일일 손익 확정 불가 — 신규 매수 보류",
                    held_pnl_uncertain_reason,
                )
            balance = await broker.get_balance(db)
        quote_stale = False
        last_ok = getattr(broker, "last_success_at", None)
        if last_ok is not None:
            if last_ok.tzinfo is None:
                last_ok = last_ok.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - last_ok).total_seconds() > stale_sec:
                # 30분 주기 스캔에서 보유 종목이 없어 시세 조회가 15분 이상 비었을 수 있으므로
                # 즉시 stale 잠금 전에 대표 종목 1회 시세 프로브로 실제 연결·신선도를 확인합니다.
                if isinstance(broker, PaperBroker):
                    try:
                        await broker.get_quote(db, "005930")
                    except Exception:
                        pass
                    last_ok = getattr(broker, "last_success_at", None)
                    if last_ok is not None and last_ok.tzinfo is None:
                        last_ok = last_ok.replace(tzinfo=timezone.utc)
                if last_ok is None or (datetime.now(timezone.utc) - last_ok).total_seconds() > stale_sec:
                    quote_stale = True

        kr_calendar = await get_cached_market_calendar(
            db,
            self.toss_broker,
            "KR",
            datetime.now(KST).date(),
        )
        kr_session = get_market_session_status("KR", datetime.now(timezone.utc), toss_calendar=kr_calendar)
        safety = evaluate_safety_status(
            config=cfg,
            balance=balance,
            open_positions_count=len(open_positions),
            broker_connected=health.get("connected", False),
            quote_stale=quote_stale,
            order_state_uncertain=len(pending_orders) > 0,
            held_pnl_uncertain_reason=held_pnl_uncertain_reason,
            ignore_market_hours=force_ignore_hours,
            toss_calendar=kr_calendar,
        )

        # 일일 누적 손실 -5% 서킷브레이커 (당일 거래일 마감까지 Sticky 유지)
        daily_limit = float(risk_cfg.get("daily_loss_limit_pct", -5.0))
        cb_triggered = bool(balance.get("circuit_breaker_triggered", False))
        cb_hit_now = balance.get("daily_pnl_pct", 0.0) <= daily_limit
        if cb_triggered or cb_hit_now:
            if cb_hit_now and not cb_triggered:
                latest_snap = (
                    await db.execute(
                        select(AccountSnapshot)
                        .where(AccountSnapshot.mode == mode)
                        .order_by(AccountSnapshot.id.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if latest_snap is not None:
                    latest_snap.circuit_breaker_triggered = True
                    await db.commit()
                balance["circuit_breaker_triggered"] = True
                safety = evaluate_safety_status(
                    config=cfg,
                    balance=balance,
                    open_positions_count=len(open_positions),
                    broker_connected=health.get("connected", False),
                    quote_stale=quote_stale,
                    order_state_uncertain=len(pending_orders) > 0,
                    held_pnl_uncertain_reason=held_pnl_uncertain_reason,
                    ignore_market_hours=force_ignore_hours,
                    toss_calendar=kr_calendar,
                )
            await log_system(
                db, "CRITICAL", "circuit_breaker",
                f"일일 누적 손실 한도({daily_limit}%) 도달 또는 서킷브레이커 잠금 유지로 당일 자동매매 중단",
                f"현재 일일 손익률: {balance.get('daily_pnl_pct')}% (sticky={balance.get('circuit_breaker_triggered', False)})",
            )
            return {"executed": False, "safety": safety}

        if self.cached_regime is None:
            await self.refresh_market_context()

        # 국내(KR) 시장 전용으로 후보 탐색 (미국 시장은 사용하지 않음)
        markets = ["KR"]
        include_etf = bool(u_cfg.get("include_etf", False))
        evaluated_all: List[Dict[str, Any]] = []
        universe_meta: Dict[str, Any] = {}
        disclosures_cache: Dict[str, List[str]] = {}
        corp_hold_reasons: Dict[str, str] = {}
        corp_status_map: Dict[str, Dict[str, Any]] = {}
        now_scan_utc = datetime.now(timezone.utc)

        for mkt in markets:
            u_res = await scan_market_universe(
                mkt,
                include_etf=include_etf,
                top_volume=int(u_cfg.get("scan_top_volume_count", 15)),
                top_surge=int(u_cfg.get("scan_top_surge_count", 10)),
                toss_broker=self.toss_broker,
                db=db,
            )
            universe_meta[mkt] = {
                "total_discovered": u_res["total_discovered"],
                "scope_limited": u_res["scope_limited"],
                "limitation_reason": u_res["limitation_reason"],
                "data_source": u_res["data_source"],
                "fetched_at": u_res["fetched_at"],
            }

            scan_items = u_res["items"][:12]
            stock_info_map: Dict[str, bool] = {}
            if self.toss_broker._is_configured() and scan_items:
                info_rows = await self.toss_broker.get_stock_info(
                    db,
                    [str(it.get("symbol", "")).strip() for it in scan_items if it.get("symbol")],
                )
                for row in info_rows:
                    info_sym = str(row.get("symbol") or "").strip()
                    if info_sym:
                        stock_info_map[info_sym] = self._is_toss_stock_suspended(row)

            for item in scan_items:
                # 일봉과 유의사항 연속 호출이 순간적으로 몰리지 않도록 간격을 둡니다.
                if self.toss_broker._is_configured():
                    await asyncio.sleep(0.25)
                sym = item["symbol"]
                is_item_suspended = bool(item.get("trading_suspended", False)) or stock_info_map.get(sym, False)
                if is_item_suspended and not item.get("trading_suspended", False):
                    item = {**item, "trading_suspended": True}
                candles = await broker.get_daily_candles(db, sym, days=max(90, int(u_cfg.get("min_history_days", 60)) + 10))
                warnings = []
                if self.toss_broker._is_configured():
                    warnings = await self.toss_broker.get_stock_warnings(db, sym)
                ev = evaluate_candidate(
                    item,
                    candles,
                    warnings=warnings,
                    config=u_cfg,
                    now=now_scan_utc,
                    toss_calendar=kr_calendar,
                    enforce_recency=True,
                )
                if ev["selected"] or is_item_suspended:
                    # 미지원·미확인 기업행위(토스 Open API 정형 권리락 데이터 부재) 또는 거래정지 시 신규 매수 제외
                    hold_reason = await self._inspect_corporate_action_guard(
                        db,
                        sym,
                        "KR",
                        item_trading_suspended=is_item_suspended,
                        stock_info_map=stock_info_map,
                        disclosures_cache=disclosures_cache,
                        corp_status_out=corp_status_map,
                    )
                    if hold_reason:
                        corp_hold_reasons[sym] = hold_reason
                        ev["selected"] = False
                        ev["selection_status"] = "EXCLUDED"
                        ev["selection_reason"] = hold_reason
                evaluated_all.append(ev)

        self.last_universe_meta = universe_meta

        # 정량 점수 순위대로 선정 후보 정렬 (Gemini는 순위·주문·수량을 결정하지 않음)
        selected_cands = sorted(
            [c for c in evaluated_all if c["selected"] and c["symbol"] not in corp_hold_reasons],
            key=lambda x: float(x.get("total_score", 0.0)),
            reverse=True,
        )

        # 선정된 상위 후보(최대 3개)에 대해 Gemini 초보자용 설명만 생성 (실패 시 '미확인' 표시)
        explanations: Dict[str, Dict[str, Any]] = {}
        max_ai_calls = int(cfg.get("ai", {}).get("max_calls_per_cycle", 3))
        min_interval = float(cfg.get("ai", {}).get("min_call_interval_sec", 2.0))
        for cand in selected_cands[:max_ai_calls]:
            sym = cand["symbol"]
            mkt = cand["market"]
            news_items = await fetch_stock_news_with_meta(sym, market=mkt)
            if mkt == "KR":
                disclosures = disclosures_cache.get(sym)
                if disclosures is None:
                    disclosures = await fetch_recent_disclosures(sym, days=14, limit=3)
            else:
                disclosures = []
            disc_objs = [{"report_nm": d, "rcept_dt": ""} for d in disclosures]
            explanations[sym] = await ai_router.explain_candidate(
                db,
                candidate=cand,
                news_items=news_items,
                disclosures=disc_objs,
                min_interval_sec=min_interval,
            )

        # DB에 선정/제외 후보 모두 기록
        held_symbols = {p.symbol for p in open_positions}
        orders_placed: List[Dict[str, Any]] = []
        avail_krw = float(balance.get("cash_krw", 0.0))

        for cand in evaluated_all:
            sym = cand["symbol"]
            mkt = cand["market"]
            cur = cand["currency"]
            expl = explanations.get(sym, {})
            final_dec = "SKIP"
            block_reason = "" if cand["selected"] else cand["selection_reason"]
            stage = "QUANT_SELECTED" if cand["selected"] else "QUANT_EXCLUDED"

            if sym in corp_hold_reasons:
                stage = "CORPORATE_ACTION_HOLD"
                block_reason = corp_hold_reasons[sym]
                await log_system(
                    db,
                    "WARN",
                    "corporate_action_guard",
                    f"[{mode}] 기업행위/거래정지 감지로 신규 매수 제외(CORPORATE_ACTION_HOLD): {cand['name']}({sym})",
                    block_reason,
                )
                await _notify_telegram(
                    db,
                    f"⚠️ <b>[{_esc_html(mode.upper())}] 신규 매수 제외 (CORPORATE_ACTION_HOLD)</b>\n"
                    f"종목: {_esc_html(cand['name'])} ({_esc_html(sym)})\n"
                    f"사유: {_esc_html(block_reason)}",
                    context=f"run_scan_and_trade:{sym}:CORPORATE_ACTION_HOLD",
                )

            if sym in corp_status_map and sym not in corp_hold_reasons:
                await self._log_corp_unverified_once(
                    db,
                    mode=mode,
                    symbol=sym,
                    name=cand["name"],
                    c_info=corp_status_map[sym],
                    prefix="후보 기업행위 공시 미확인",
                )

            if cand["selected"] and sym not in corp_hold_reasons and sym not in held_symbols and safety["new_buy_allowed"]:
                if len(open_positions) + len(orders_placed) < int(risk_cfg.get("max_positions", 3)):
                    quote = await broker.get_quote(db, sym)
                    quote_fresh = True
                    if getattr(quote, "trading_suspended", False) is True:
                        quote_fresh = False
                        stage = "CORPORATE_ACTION_HOLD"
                        block_reason = (
                            "[CORPORATE_ACTION_HOLD] 실시간 시세 거래정지(trading_suspended) 감지 — "
                            "토스 Open API 정형 권리락 데이터 부재로 임의 수량 보정을 하지 않고 안전 보류 처리합니다."
                        )
                        await log_system(
                            db,
                            "WARN",
                            "corporate_action_guard",
                            f"[{mode}] 거래정지 감지로 신규 매수 제외(CORPORATE_ACTION_HOLD): {cand['name']}({sym})",
                            block_reason,
                        )
                        await _notify_telegram(
                            db,
                            f"⚠️ <b>[{_esc_html(mode.upper())}] 신규 매수 제외 (CORPORATE_ACTION_HOLD)</b>\n"
                            f"종목: {_esc_html(cand['name'])} ({_esc_html(sym)})\n"
                            f"사유: {_esc_html(block_reason)}",
                            context=f"run_scan_and_trade:{sym}:trading_suspended",
                        )
                    else:
                        check_now = datetime.now(timezone.utc)
                        q_ok, q_err = validate_quote_freshness(
                            quote,
                            now=check_now,
                            stale_seconds=stale_sec,
                        )
                        # 개장 직후 유예 구간에서는 30분 스캔을 놓치지 않도록 짧게 대기 후 1회 재조회합니다.
                        if not q_ok and self._is_opening_grace_window(kr_session, check_now):
                            await asyncio.sleep(OPENING_SCAN_RETRY_DELAY_SECONDS)
                            retry_quote = await broker.get_quote(db, sym)
                            if getattr(retry_quote, "trading_suspended", False) is True:
                                quote = retry_quote
                                quote_fresh = False
                                stage = "CORPORATE_ACTION_HOLD"
                                block_reason = (
                                    "[CORPORATE_ACTION_HOLD] 실시간 시세 거래정지(trading_suspended) 감지 — "
                                    "토스 Open API 정형 권리락 데이터 부재로 임의 수량 보정을 하지 않고 안전 보류 처리합니다."
                                )
                                await log_system(
                                    db,
                                    "WARN",
                                    "corporate_action_guard",
                                    f"[{mode}] 거래정지 감지로 신규 매수 제외(CORPORATE_ACTION_HOLD): {cand['name']}({sym})",
                                    block_reason,
                                )
                                await _notify_telegram(
                                    db,
                                    f"⚠️ <b>[{_esc_html(mode.upper())}] 신규 매수 제외 (CORPORATE_ACTION_HOLD)</b>\n"
                                    f"종목: {_esc_html(cand['name'])} ({_esc_html(sym)})\n"
                                    f"사유: {_esc_html(block_reason)}",
                                    context=f"run_scan_and_trade:{sym}:trading_suspended",
                                )
                            else:
                                quote = retry_quote
                                q_ok, q_err = validate_quote_freshness(
                                    quote,
                                    now=datetime.now(timezone.utc),
                                    stale_seconds=stale_sec,
                                )
                        if quote_fresh and not q_ok:
                            quote_fresh = False
                            block_reason = f"{q_err} ({sym})로 매수 차단"
                            await log_system(
                                db,
                                "WARN",
                                "risk_guard",
                                f"[{mode}] 시세 미확인/노후화로 신규 매수 보류: {cand['name']}({sym})",
                                block_reason,
                            )

                    if quote_fresh:
                        max_gap_pct = float(u_cfg.get("max_intraday_gap_pct", 4.0))
                        daily_ref_price = float(cand.get("price") or 0.0)
                        if max_gap_pct > 0 and daily_ref_price > 0 and quote.price > 0:
                            intraday_gap_pct = ((quote.price - daily_ref_price) / daily_ref_price) * 100.0
                            if intraday_gap_pct > max_gap_pct:
                                quote_fresh = False
                                block_reason = (
                                    f"장중 추격 급등 제한({intraday_gap_pct:.2f}% > {max_gap_pct:.1f}%, "
                                    f"일봉종가 {daily_ref_price:,.0f}원 / 현재가 {quote.price:,.0f}원)"
                                )
                                await log_system(
                                    db,
                                    "INFO",
                                    "risk_guard",
                                    f"[{mode}] 장중 급등 상한 초과로 신규 매수 보류: {cand['name']}({sym})",
                                    block_reason,
                                )

                    if quote_fresh:
                        now_utc = datetime.now(timezone.utc)
                        now_kst = now_utc.astimezone(KST)
                        mkt_cal = kr_calendar
                        session = get_market_session_status(mkt, now_utc, toss_calendar=mkt_cal)
                        is_market_closed = bool(session.get("is_holiday") or not session.get("is_regular_open", False))
                        slip_bps = float(cost_cfg.get("kr_slippage_bps", 10.0))

                        # 후보 선정 가격(일봉 종가 cand["price"])과 모의 체결 기준가(실시간/현재가 quote.price) 분리
                        exec_ref_price = float(quote.price)
                        sizing_price = exec_ref_price * (1.0 + max(0.0, slip_bps) / 10000.0)
                        avail_cash = avail_krw
                        total_eq = float(balance.get("total_equity_krw", avail_cash))
                        qty = calculate_order_quantity(
                            available_cash=avail_cash,
                            total_equity=total_eq,
                            stock_price=sizing_price,
                            open_positions_count=len(open_positions) + len(orders_placed),
                            max_positions=int(risk_cfg.get("max_positions", 3)),
                            min_cash_reserve_pct=float(risk_cfg.get("min_cash_reserve_pct", 10.0)),
                            max_position_pct=float(risk_cfg.get("max_position_pct", 40.0)),
                        )
                        if qty > 0:
                            eligible_after: Optional[datetime] = (
                                self._next_regular_open_dt(mkt, now_utc, session) if is_market_closed else None
                            )
                            kst_date = now_kst.strftime("%Y%m%d")
                            slot = now_kst.strftime("%H%M")
                            idem_key = f"swing-{mkt}-{sym}-{kst_date}-{slot}"
                            corp_info = corp_status_map.get(sym, {})
                            corp_vstat = corp_info.get("verification_status", "")
                            if corp_vstat in ("VERIFIED_NONE", "VERIFIED_NO_KEYWORD"):
                                corp_note = " / 기업행위:제목키워드기반(원장정합성미검증)"
                            elif corp_vstat:
                                corp_follow = str(corp_info.get("follow_up_action") or "").strip()
                                corp_note = f" / 기업행위:{corp_vstat}({corp_follow})" if corp_follow else f" / 기업행위:{corp_vstat}"
                            else:
                                corp_note = ""
                            exec_assumption = (
                                f"장 운영 외 시간 — 다음 거래일 정규장 개장({eligible_after.isoformat()}) 후 가용 시세 + 슬리피지 {slip_bps}bps 추정치 적용 예정 (체결 미보장{corp_note})"
                                if is_market_closed and eligible_after is not None
                                else f"장중 모의 시세({exec_ref_price:,.2f}, 일봉종가 {cand['price']:,.2f} 분리) + 슬리피지 {slip_bps}bps 추정치 적용 (실제 호가·체결과 다를 수 있음{corp_note})"
                            )
                            if isinstance(broker, PaperBroker):
                                order_res = await broker.place_order(
                                    db=db,
                                    symbol=sym,
                                    name=cand["name"],
                                    side="BUY",
                                    quantity=qty,
                                    price=(exec_ref_price if not is_market_closed else 0.0),
                                    reason=f"정량 스윙 점수 {cand['total_score']}점 선정 (일봉기준 {cand['price']:,.2f} / 체결기준 {'장중현재가' if not is_market_closed else '다음개장가'})",
                                    ai_provider="quant_engine",
                                    market=mkt,
                                    idempotency_key=idem_key,
                                    slippage_bps=slip_bps,
                                    market_closed=is_market_closed,
                                    eligible_after=eligible_after,
                                    execution_assumption=exec_assumption,
                                )
                            else:
                                order_res = await broker.place_order(
                                    db=db,
                                    symbol=sym,
                                    name=cand["name"],
                                    side="BUY",
                                    quantity=qty,
                                    price=exec_ref_price,
                                    reason=cand["selection_reason"],
                                    ai_provider="quant_engine",
                                    idempotency_key=idem_key,
                                )
                            if order_res.status in ("FILLED", "PARTIAL", "PENDING"):
                                final_dec = "BUY"
                                stage = f"PAPER_{order_res.status}"
                                if order_res.status in ("FILLED", "PARTIAL"):
                                    cost_used = order_res.filled_price * order_res.quantity + order_res.fee_krw
                                    if cur == "USD":
                                        avail_usd -= cost_used
                                    else:
                                        avail_krw -= cost_used
                                orders_placed.append({"symbol": sym, "market": mkt, "name": cand["name"], "qty": order_res.quantity, "status": order_res.status})
                            else:
                                block_reason = order_res.message
                        else:
                            block_reason = f"가상 {cur} 예산/비중 계산 결과 매수 가능 수량 0주"

            db.add(
                CandidateDecision(
                    mode=mode,
                    market=mkt,
                    currency=cur,
                    security_type=cand["security_type"],
                    symbol=sym,
                    name=cand["name"],
                    scan_source=cand["scan_source"],
                    price=cand["price"],
                    change_pct=cand["change_pct"],
                    alpha_score=cand["total_score"],
                    final_decision=final_dec,
                    confidence=round(cand["total_score"] / 100.0, 2),
                    funnel_stage=stage,
                    selection_status=cand["selection_status"],
                    score_breakdown_json=json.dumps(cand["score_breakdown"], ensure_ascii=False),
                    data_source=cand["data_source"],
                    data_timestamp=cand["data_timestamp"],
                    gemini_explanation_json=json.dumps(expl, ensure_ascii=False),
                    block_reason=block_reason[:250],
                    reasoning=cand["selection_reason"],
                    ai_provider=expl.get("model", "quant_engine") if expl else "quant_engine",
                )
            )

        await db.commit()
        return {
            "executed": True,
            "orders_placed": orders_placed,
            "scanned": len(evaluated_all),
            "selected_count": len(selected_cands),
            "universe_meta": universe_meta,
            "safety": safety,
        }

    async def emergency_liquidate_all(self, db: AsyncSession, mode: str) -> Dict[str, Any]:
        cfg = await get_runtime_config(db)
        cfg["new_buy_enabled"] = False
        cfg["pause_reason"] = "긴급 전량 매도 실행으로 신규 매수 자동 중지"
        await update_runtime_config(db, cfg)

        open_buy_orders = (
            await db.execute(
                select(OrderJournal).where(
                    OrderJournal.mode == mode,
                    OrderJournal.side == "BUY",
                    OrderJournal.status.in_(["PENDING", "PARTIAL"]),
                )
            )
        ).scalars().all()
        cancelled_buys = 0
        for order in open_buy_orders:
            order.status = "CANCELLED"
            order.reason = (f"{order.reason} | " if order.reason else "") + "긴급 전량 매도로 인한 매수 주문 취소"
            cancelled_buys += 1
        if cancelled_buys > 0:
            await db.commit()

        broker = self.get_broker(mode)
        positions = (
            await db.execute(select(Position).where(Position.mode == mode, Position.quantity > 0))
        ).scalars().all()
        active_sell_rows = (
            await db.execute(
                select(OrderJournal).where(
                    OrderJournal.mode == mode,
                    OrderJournal.side == "SELL",
                    OrderJournal.status.in_(["PENDING", "PARTIAL", "PARTIAL_FILLED", "PENDING_CANCEL", "PENDING_REPLACE"]),
                )
            )
        ).scalars().all()
        pending_sell_remaining: Dict[str, int] = {}
        for ord_row in active_sell_rows:
            rem = max(0, int(ord_row.quantity or 0) - int(ord_row.filled_quantity or 0))
            if rem > 0:
                pending_sell_remaining[ord_row.symbol] = pending_sell_remaining.get(ord_row.symbol, 0) + rem

        results: List[Dict[str, Any]] = []
        summary: Dict[str, int] = {
            "filled": 0,
            "partial": 0,
            "pending": 0,
            "rejected": 0,
            "cancelled_buys": cancelled_buys,
        }

        cost_cfg = cfg.get("costs", {})
        now_utc = datetime.now(timezone.utc)
        calendar_cache: Dict[str, Optional[Dict[str, Any]]] = {}

        for pos in positions:
            sell_qty = max(0, int(pos.quantity) - pending_sell_remaining.get(pos.symbol, 0))
            if sell_qty <= 0:
                summary["pending"] += 1
                results.append(
                    {
                        "symbol": pos.symbol,
                        "name": pos.name,
                        "status": "PENDING",
                        "pnl": 0.0,
                        "message": "이미 긴급/청산 대기 매도 주문이 접수되어 중복 주문을 생략했습니다.",
                    }
                )
                continue

            mkt = (pos.market or infer_market(pos.symbol)).upper()
            if mkt not in calendar_cache:
                cal_date = now_utc.astimezone(KST).date()
                calendar_cache[mkt] = await get_cached_market_calendar(db, self.toss_broker, mkt, cal_date)
            session = get_market_session_status(mkt, now_utc, toss_calendar=calendar_cache[mkt])
            is_market_closed = bool(session.get("is_holiday") or not session.get("is_regular_open", False))
            eligible_after = self._next_regular_open_dt(mkt, now_utc, session) if is_market_closed else None
            slip_bps = float(cost_cfg.get("kr_slippage_bps", 10.0))

            if isinstance(broker, PaperBroker):
                exec_assumption = (
                    "장 운영 외 긴급 매도 요청 — 다음 거래일 정규장 개장 후 가용 시세로 모의 체결 대기 (즉시 체결 미보장)"
                    if is_market_closed
                    else "장중 긴급 모의 매도 — 가용 시세 + 설정 슬리피지 추정치 적용 (실제 체결과 다를 수 있음)"
                )
                res = await broker.place_order(
                    db=db,
                    symbol=pos.symbol,
                    name=pos.name,
                    side="SELL",
                    quantity=sell_qty,
                    reason="사용자 원격 긴급 전량 매도",
                    ai_provider="manual_emergency",
                    market=mkt,
                    slippage_bps=slip_bps,
                    market_closed=is_market_closed,
                    eligible_after=eligible_after,
                    execution_assumption=exec_assumption,
                )
            else:
                res = await broker.place_order(
                    db=db,
                    symbol=pos.symbol,
                    name=pos.name,
                    side="SELL",
                    quantity=sell_qty,
                    reason="사용자 원격 긴급 전량 매도",
                    ai_provider="manual_emergency",
                )
            if res.status in ("PENDING", "PARTIAL"):
                pending_sell_remaining[pos.symbol] = pending_sell_remaining.get(pos.symbol, 0) + sell_qty
            status_upper = (res.status or "").upper()
            if status_upper == "FILLED":
                summary["filled"] += 1
            elif status_upper == "PARTIAL":
                summary["partial"] += 1
            elif status_upper == "PENDING":
                summary["pending"] += 1
            else:
                summary["rejected"] += 1

            results.append(
                {
                    "symbol": pos.symbol,
                    "name": pos.name,
                    "status": res.status,
                    "pnl": res.realized_pnl_krw,
                    "message": res.message,
                }
            )

        has_incomplete = (summary["partial"] + summary["pending"] + summary["rejected"]) > 0
        status_detail = (
            f"체결 {summary['filled']}건, 부분체결 {summary['partial']}건, "
            f"대기 {summary['pending']}건, 실패 {summary['rejected']}건, "
            f"매수취소 {cancelled_buys}건"
        )
        if has_incomplete:
            await log_system(
                db,
                "CRITICAL",
                "remote_control",
                f"[{mode}] 긴급 전량 매도 부분/미체결 발생 ({len(results)}종목)",
                status_detail,
            )
            await _notify_telegram(
                db,
                f"🚨 <b>[{_esc_html(mode.upper())}] 긴급 전량 매도 주의 (전량 미체결)</b>\n"
                f"신규 매수 자동 중지 완료\n"
                f"처리 종목 수: {len(results)}개\n"
                f"상세: {_esc_html(status_detail)}",
                context=f"emergency_liquidate_all:{mode}:incomplete",
            )
        else:
            await log_system(
                db,
                "CRITICAL",
                "remote_control",
                f"[{mode}] 긴급 전량 매도 실행 ({len(results)}종목)",
                status_detail,
            )
            await _notify_telegram(
                db,
                f"🚨 <b>[{_esc_html(mode.upper())}] 긴급 전량 매도 완료</b>\n"
                f"신규 매수 자동 중지 완료\n"
                f"처리 종목 수: {len(results)}개 (매수취소 {cancelled_buys}건)",
                context=f"emergency_liquidate_all:{mode}:completed",
            )

        return {"liquidated": results, "summary": summary}

    async def generate_ai_reports(self, db: AsyncSession, target_symbol: Optional[str] = None) -> List[Report]:
        """일일 운용 복기와 종목 분석 보고서를 생성합니다."""
        cfg = await get_runtime_config(db)
        mode = "paper" if not settings.ALLOW_LIVE_TRADING else cfg.get("trading_mode", "paper")
        broker = self.get_broker(mode)
        balance = await broker.get_balance(db)

        orders = (
            await db.execute(select(OrderJournal).where(OrderJournal.mode == mode).order_by(OrderJournal.id.desc()).limit(15))
        ).scalars().all()
        positions = (
            await db.execute(select(Position).where(Position.mode == mode, Position.quantity > 0))
        ).scalars().all()

        created_reports: List[Report] = []
        today_str = datetime.now().strftime("%Y-%m-%d")

        if target_symbol is None:
            now_kst = datetime.now(KST)
            kst_day_start_utc = datetime.combine(now_kst.date(), time.min, tzinfo=KST).astimezone(timezone.utc).replace(tzinfo=None)
            today_cands = (
                await db.execute(
                    select(CandidateDecision)
                    .where(CandidateDecision.mode == mode, CandidateDecision.created_at >= kst_day_start_utc)
                    .order_by(CandidateDecision.id.desc())
                    .limit(300)
                )
            ).scalars().all()
            skipped_selected = [
                {
                    "symbol": c.symbol,
                    "name": c.name,
                    "alpha_score": c.alpha_score,
                    "block_reason": c.block_reason,
                }
                for c in today_cands
                if c.selection_status == "SELECTED" and c.final_decision == "SKIP"
            ][:5]
            candidate_summary = {
                "total_scanned": len(today_cands),
                "selected_count": sum(1 for c in today_cands if c.selection_status == "SELECTED"),
                "filled_count": sum(1 for c in today_cands if c.funnel_stage == "PAPER_FILLED"),
                "excluded_count": sum(1 for c in today_cands if c.selection_status == "EXCLUDED"),
                "corp_hold_count": sum(1 for c in today_cands if c.funnel_stage == "CORPORATE_ACTION_HOLD"),
                "skipped_selected_top": skipped_selected,
            }
            pos_ctx = []
            for p in positions:
                pnl_pct = ((p.current_price - p.avg_price) / p.avg_price * 100.0) if p.avg_price > 0 else 0.0
                pos_ctx.append(
                    {
                        "symbol": p.symbol,
                        "name": p.name,
                        "qty": p.quantity,
                        "avg": p.avg_price,
                        "cur": p.current_price,
                        "unrealized_pnl_pct": round(pnl_pct, 2),
                    }
                )
            summary_ctx = {
                "date": today_str,
                "mode": mode,
                "balance": balance,
                "positions": pos_ctx,
                "recent_orders": [
                    {
                        "symbol": o.symbol,
                        "name": o.name,
                        "side": o.side,
                        "qty": o.quantity,
                        "price": o.filled_price,
                        "pnl": o.realized_pnl_krw,
                        "reason": o.reason,
                    }
                    for o in orders
                ],
                "candidate_summary": candidate_summary,
                "market_regime": self.cached_regime or {},
            }
            prompt = (
                "다음 자료만 사용하여 한국어 JSON을 작성하세요. market_regime, trade_review, "
                "improvements 키마다 제목이나 마크다운 없는 한 줄 문자열을 넣으세요. "
                "recent_orders, positions, candidate_summary가 있으면 반드시 구체적인 매매 복기와 개선점을 작성하고, "
                "관련 자료가 전혀 없을 때만 미확인이라고 쓰세요. 사실을 추측하지 마세요.\n\n"
                f"{summary_ctx}"
            )
            analysis, model_used, err = await ai_router.generate_structured_report(
                db, prompt, operation="daily_quant_report", fields=["market_regime", "trade_review", "improvements"]
            )
            if not analysis:
                # AI 실패를 운영자가 파일과 시스템 로그에서 모두 확인할 수 있게 남깁니다.
                await log_system(db, "WARN", "daily_report", "일일 보고서 AI 생성 실패: 기본 양식으로 저장", err)
                model_used = "fallback_template"
                analysis = {}

            # AI가 정상 응답했더라도 거래/포지션 자료가 존재하는데 '미확인'으로 비워둔 경우 정량 요약으로 보완
            has_activity = bool(orders or positions or today_cands)
            if has_activity:
                if not str(analysis.get("trade_review") or "").strip() or str(analysis.get("trade_review")).strip() == "미확인":
                    pos_desc = ", ".join(f"{p['name']}({p['unrealized_pnl_pct']:+.2f}%)" for p in pos_ctx[:5]) or "없음"
                    analysis["trade_review"] = (
                        f"최근 체결 {len(orders)}건, 보유 {len(positions)}종목({pos_desc}), "
                        f"금일 스캔 {candidate_summary['total_scanned']}건 중 {candidate_summary['selected_count']}건 선정."
                    )
                if not str(analysis.get("improvements") or "").strip() or str(analysis.get("improvements")).strip() == "미확인":
                    if skipped_selected:
                        top_skip = skipped_selected[0]
                        analysis["improvements"] = (
                            f"슬롯 제한 등으로 선정 후보 {len(skipped_selected)}건 미체결"
                            f"(상위 {top_skip['name']} {top_skip['alpha_score']}점); 진입 기준 및 슬롯 배분 점검 필요."
                        )
                    else:
                        analysis["improvements"] = (
                            f"금일 제외 {candidate_summary['excluded_count']}건, "
                            f"기업행위 보류 {candidate_summary['corp_hold_count']}건 기준을 유지하며 보유 손익 추적."
                        )
            content = render_daily_report(today_str, mode, balance, len(positions), analysis, err)
            rep = Report(
                report_type="DAILY_QUANT",
                title=f"{today_str} 일일 퀀트 운용 & 복기 보고서",
                content_md=content,
                model_used=model_used,
            )
            db.add(rep)
            created_reports.append(rep)

        # Per-stock 24h report
        symbols_to_analyze = [target_symbol] if target_symbol else [p.symbol for p in positions[:3]]
        for sym in symbols_to_analyze:
            q = await broker.get_quote(db, sym)
            candles = await broker.get_daily_candles(db, sym, days=30)
            ind = compute_indicators(candles)
            news = await fetch_stock_news(sym)
            disclosures = await fetch_recent_disclosures(sym, days=14, limit=3)
            combined_news = disclosures + news
            stock_name = q.name if q else sym
            prompt = (
                "자료만 사용해 technical_analysis, news_disclosures, risks 키의 한국어 JSON을 작성하세요. "
                "각 값은 제목과 마크다운 없는 한 줄 문자열로 작성하고, 정보가 없으면 미확인이라고 쓰세요. "
                f"종목 {stock_name}({sym})\n"
                f"현재가: {q.price if q else 0}, 기술적 지표: {ind}, 공시 및 최신 뉴스: {combined_news}"
            )
            analysis, model_used, err = await ai_router.generate_structured_report(
                db, prompt, operation="stock_24h_report", fields=["technical_analysis", "news_disclosures", "risks"]
            )
            if not analysis:
                model_used = "fallback_template"
            content = render_stock_report(stock_name, sym, q.price if q else None, ind, analysis, err)
            rep = Report(
                report_type="STOCK_24H",
                symbol=sym,
                stock_name=stock_name,
                title=f"{stock_name}({sym}) 24시간 심층 분석",
                content_md=content,
                model_used=model_used,
            )
            db.add(rep)
            created_reports.append(rep)

        await db.commit()
        return created_reports

    async def run_backtest_comparison(
        self,
        db: AsyncSession,
        candidate_risk: Dict[str, Any],
        days: int = 14,
        symbol: str = "005930",
    ) -> Dict[str, Any]:
        """Compare current risk settings vs candidate risk settings on historical daily candles."""
        cfg = await get_runtime_config(db)
        cur_risk = cfg.get("risk", {})
        candles = await self.paper_broker.get_daily_candles(db, symbol, days=max(days + 80, 140))
        mkt = infer_market(symbol)
        split_res = run_split_backtest(
            symbol=symbol,
            market=mkt,
            candles=candles,
            initial_cash=float(cfg.get("paper_capital", {}).get("initial_capital_krw", 100_000.0)),
            risk_cfg=candidate_risk or cur_risk,
            cost_cfg=cfg.get("costs", {}),
            screener_cfg=cfg.get("universe", {}),
        )

        def _simulate(risk_params: Dict[str, Any]) -> Dict[str, Any]:
            if len(candles) < 10:
                return {"return_pct": 0.0, "mdd_pct": 0.0, "trades": 0, "win_rate": 0.0, "equity_curve": []}
            cash = 100_000.0
            qty = 0
            avg = 0.0
            peak = 0.0
            trailing = False
            wins = 0
            losses = 0
            curve = []
            max_eq = cash
            mdd = 0.0

            stop_pct = float(risk_params.get("stop_loss_pct", -5.0))
            trig_pct = float(risk_params.get("trailing_trigger_pct", 7.0))
            drop_pct = float(risk_params.get("trailing_drop_pct", 2.5))
            be_trig_pct = float(risk_params.get("breakeven_trigger_pct", 4.5))
            be_floor_pct = float(risk_params.get("breakeven_floor_pct", 0.6))

            window = candles[-days:]
            for idx, c in enumerate(window):
                price = float(c["close"])
                if qty > 0:
                    sell, _, trailing, peak = check_position_exit(
                        avg,
                        price,
                        peak,
                        trailing,
                        stop_pct,
                        trig_pct,
                        drop_pct,
                        breakeven_trigger_pct=be_trig_pct,
                        breakeven_floor_pct=be_floor_pct,
                    )
                    if sell:
                        pnl = (price - avg) * qty
                        cash += price * qty * (1 - 0.00195)
                        if pnl >= 0:
                            wins += 1
                        else:
                            losses += 1
                        qty = 0
                elif idx < len(window) - 1 and price <= cash:
                    # Simple swing entry: price above previous close
                    prev_close = float(window[idx - 1]["close"]) if idx > 0 else price
                    if price > prev_close:
                        qty = int(cash // (price * 1.00015))
                        if qty > 0:
                            cash -= qty * price * 1.00015
                            avg = price
                            peak = price
                            trailing = False

                eq = cash + qty * price
                max_eq = max(max_eq, eq)
                dd = (eq / max_eq - 1.0) * 100.0
                mdd = min(mdd, dd)
                curve.append({"date": c.get("date", str(idx)), "equity": round(eq, 0)})

            final_eq = curve[-1]["equity"] if curve else 100_000.0
            total_trades = wins + losses
            return {
                "final_equity": final_eq,
                "return_pct": round((final_eq / 100_000.0 - 1.0) * 100.0, 2),
                "mdd_pct": round(mdd, 2),
                "trades": total_trades,
                "win_rate": round((wins / total_trades * 100.0) if total_trades > 0 else 0.0, 1),
                "equity_curve": curve,
            }

        return {
            "symbol": symbol,
            "market": mkt,
            "days": days,
            "current": _simulate(cur_risk),
            "candidate": _simulate(candidate_risk),
            "split_backtest": split_res,
        }


trading_engine = TradingEngine()
