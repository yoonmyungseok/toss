from __future__ import annotations

from typing import Any, Dict, List, Optional

from app.strategy.indicators import compute_indicators
from app.strategy.risk import check_position_exit
from app.strategy.screener import DEFAULT_SCREENER_THRESHOLDS, evaluate_candidate


def _simulate_window(
    *,
    symbol: str,
    market: str,
    candles: List[Dict[str, Any]],
    start_idx: int,
    end_idx: int,
    initial_cash: float,
    risk_cfg: Dict[str, Any],
    cost_cfg: Dict[str, Any],
    screener_cfg: Dict[str, Any],
) -> Dict[str, Any]:
    """
    미래 데이터 누수 없이(t일 확정 일봉 -> t+1일 시가+슬리피지 체결) 단일 구간을 백테스트합니다.
    """
    m = "US" if market.upper() == "US" else "KR"
    fee_rate = float(cost_cfg.get("us_fee_rate" if m == "US" else "kr_fee_rate", 0.00015))
    sell_tax_rate = float(cost_cfg.get("us_sell_fee_rate" if m == "US" else "kr_sell_tax_rate", 0.0018 if m == "KR" else 0.00003))
    slippage_bps = float(cost_cfg.get("us_slippage_bps" if m == "US" else "kr_slippage_bps", 10.0))

    stop_loss_pct = float(risk_cfg.get("stop_loss_pct", -5.0))
    trailing_trigger_pct = float(risk_cfg.get("trailing_trigger_pct", 7.0))
    trailing_drop_pct = float(risk_cfg.get("trailing_drop_pct", 2.5))
    max_holding_days = int(risk_cfg.get("max_holding_days", 15))
    exit_on_below_ma20 = bool(risk_cfg.get("exit_on_below_ma20", True))

    cash = float(initial_cash)
    qty = 0
    avg_price = 0.0
    peak_price = 0.0
    trailing_active = False
    entry_idx = -1
    pending_action: Optional[str] = None  # "BUY" | "SELL"

    total_cost_paid = 0.0
    wins = 0
    losses = 0
    trades = 0
    peak_equity = initial_cash
    max_drawdown_pct = 0.0
    equity_curve: List[float] = []

    min_hist = int(screener_cfg.get("min_history_days", 60))

    for t in range(start_idx, end_idx):
        bar = candles[t]
        open_p = float(bar.get("open") or bar.get("close") or 0.0)
        close_p = float(bar.get("close") or 0.0)
        if close_p <= 0 or open_p <= 0:
            continue

        # 1. 전일(t-1) 확정 일봉 신호를 금일(t) 시가 + 슬리피지로 체결 (당일 종가 체결 금지)
        if pending_action == "BUY" and qty == 0:
            exec_p = open_p * (1.0 + slippage_bps / 10000.0)
            slip_cost = abs(exec_p - open_p)
            buy_qty = int((cash * 0.95) // (exec_p * (1.0 + fee_rate)))
            if buy_qty > 0:
                gross = exec_p * buy_qty
                fee = gross * fee_rate
                cash -= (gross + fee)
                total_cost_paid += fee + (slip_cost * buy_qty)
                qty = buy_qty
                avg_price = exec_p
                peak_price = exec_p
                trailing_active = False
                entry_idx = t
        elif pending_action == "SELL" and qty > 0:
            # 갭 하락 시 손절가에 체결되지 않고 실제 시가(exec_p)에 체결됨을 그대로 반영
            exec_p = open_p * (1.0 - slippage_bps / 10000.0)
            slip_cost = abs(open_p - exec_p)
            gross = exec_p * qty
            fee = gross * fee_rate
            tax = gross * sell_tax_rate
            net = gross - fee - tax
            pnl = (exec_p - avg_price) * qty - fee - tax
            cash += net
            total_cost_paid += fee + tax + (slip_cost * qty)
            trades += 1
            if pnl >= 0:
                wins += 1
            else:
                losses += 1
            qty = 0
            avg_price = 0.0
            peak_price = 0.0
            trailing_active = False
            entry_idx = -1

        pending_action = None

        # 2. 금일(t) 장 마감 확정 일봉까지만 사용해 다음 거래일(t+1) 신호 계산 (미래 데이터 누수 방지)
        hist_slice = candles[: t + 1]
        if len(hist_slice) >= min_hist:
            ind = compute_indicators(hist_slice)
            if qty > 0:
                holding_days = max(0, t - entry_idx)
                should_sell, _, new_trailing, new_peak = check_position_exit(
                    avg_price=avg_price,
                    current_price=close_p,
                    peak_price=peak_price,
                    trailing_active=trailing_active,
                    stop_loss_pct=stop_loss_pct,
                    trailing_trigger_pct=trailing_trigger_pct,
                    trailing_drop_pct=trailing_drop_pct,
                    below_ma20=not bool(ind.get("above_ma20", True)),
                    exit_on_below_ma20=exit_on_below_ma20,
                    holding_days=holding_days,
                    max_holding_days=max_holding_days,
                )
                trailing_active = new_trailing
                peak_price = new_peak
                if should_sell:
                    pending_action = "SELL"
            else:
                cand = evaluate_candidate(
                    {"symbol": symbol, "name": symbol, "market": m, "security_type": "STOCK"},
                    hist_slice,
                    config={**DEFAULT_SCREENER_THRESHOLDS, **screener_cfg, "min_trading_value_krw": 0.0, "min_trading_value_usd": 0.0},
                )
                if cand.get("selected") and float(cand.get("total_score", 0.0)) >= 55.0:
                    pending_action = "BUY"

        equity = cash + (qty * close_p)
        equity_curve.append(equity)
        if equity > peak_equity:
            peak_equity = equity
        if peak_equity > 0:
            dd = ((equity / peak_equity) - 1.0) * 100.0
            if dd < max_drawdown_pct:
                max_drawdown_pct = dd

    final_equity = cash + (qty * float(candles[end_idx - 1]["close"])) if end_idx > start_idx else initial_cash
    ret_pct = ((final_equity / initial_cash) - 1.0) * 100.0 if initial_cash > 0 else 0.0
    win_rate = (wins / trades * 100.0) if trades > 0 else 0.0

    return {
        "start_date": candles[start_idx]["date"] if start_idx < len(candles) else "",
        "end_date": candles[end_idx - 1]["date"] if end_idx - 1 < len(candles) else "",
        "bars": max(0, end_idx - start_idx),
        "return_pct": round(ret_pct, 2),
        "max_drawdown_pct": round(max_drawdown_pct, 2),
        "trades": trades,
        "win_rate_pct": round(win_rate, 1),
        "total_cost_paid": round(total_cost_paid, 2),
        "final_equity": round(final_equity, 2),
    }


def run_split_backtest(
    *,
    symbol: str,
    market: str,
    candles: List[Dict[str, Any]],
    initial_cash: float,
    risk_cfg: Dict[str, Any],
    cost_cfg: Dict[str, Any],
    screener_cfg: Dict[str, Any],
    train_ratio: float = 0.6,
) -> Dict[str, Any]:
    """
    학습·조건 조정 기간(Train)과 별도 검증 기간(Test)을 분리해 백테스트를 실행합니다.
    데이터가 부족하면 결과를 만들어내지 않고 검증 불가 사유를 반환합니다.
    """
    min_hist = int(screener_cfg.get("min_history_days", 60))
    required_bars = min_hist + 40  # 최소 지표 워밍업 + 학습/검증 최소 구간
    if not candles or len(candles) < required_bars:
        return {
            "verifiable": False,
            "symbol": symbol,
            "market": market,
            "insufficient_data_reason": f"백테스트에 필요한 일봉 이력이 부족합니다({len(candles) if candles else 0}일 < 최소 {required_bars}일).",
            "limitations": _backtest_limitations(market),
        }

    usable = len(candles) - min_hist
    split_idx = min_hist + max(20, int(usable * train_ratio))
    if split_idx >= len(candles) - 10:
        return {
            "verifiable": False,
            "symbol": symbol,
            "market": market,
            "insufficient_data_reason": "별도 검증(Out-of-sample) 기간을 분리하기에 일봉 수가 부족합니다.",
            "limitations": _backtest_limitations(market),
        }

    train_res = _simulate_window(
        symbol=symbol,
        market=market,
        candles=candles,
        start_idx=min_hist,
        end_idx=split_idx,
        initial_cash=initial_cash,
        risk_cfg=risk_cfg,
        cost_cfg=cost_cfg,
        screener_cfg=screener_cfg,
    )
    test_res = _simulate_window(
        symbol=symbol,
        market=market,
        candles=candles,
        start_idx=split_idx,
        end_idx=len(candles),
        initial_cash=initial_cash,
        risk_cfg=risk_cfg,
        cost_cfg=cost_cfg,
        screener_cfg=screener_cfg,
    )

    return {
        "verifiable": True,
        "symbol": symbol,
        "market": market,
        "currency": "USD" if market.upper() == "US" else "KRW",
        "execution_rule": "t일 장 마감 확정 일봉 신호 -> t+1일 시가(+슬리피지) 체결 (당일 종가 체결 배제)",
        "train_period": train_res,
        "validation_period": test_res,
        "limitations": _backtest_limitations(market),
    }


def _backtest_limitations(market: str) -> List[str]:
    notes = [
        "생존자 편향(Survivorship Bias): 토스 Open API가 과거 시점 상장 종목 목록과 상장폐지 종목 시세를 제공하지 않아 현재 상장 종목 기준으로만 검증됩니다.",
        "수정주가와 실제 체결가 차이: 일봉 수정주가(adjusted=true)를 사용하므로 분할·배당락 이후 과거 가격과 당시 실제 주문 가격은 다를 수 있습니다.",
        "모의 체결 한계: 호가 잔량·부분 체결·장중 거래정지는 단순화된 슬리피지/시가 가정으로 근사되며 실제 체결을 보장하지 않습니다.",
    ]
    if market.upper() == "US":
        notes.append("미국 수정주가 한계: 토스 Open API 기준 미국 종목은 5% 초과 기업행위만 수정주가가 적용되어 5% 이하 현금배당은 미반영될 수 있습니다.")
    return notes
