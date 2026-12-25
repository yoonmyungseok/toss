import React, { useCallback, useEffect, useState } from "react";
import {
  Activity,
  AlertTriangle,
  ChevronDown,
  ChevronUp,
  Globe,
  Link2,
  ShieldAlert,
  ShieldCheck,
  TrendingUp,
  Wallet,
} from "lucide-react";
import { api } from "../api/client";
import { LinkBrokerOrderModal } from "./LinkBrokerOrderModal";
import { TelemetryMonitoringPanel } from "./TelemetryMonitoringPanel";
import type { DashboardOverview, UnresolvedLiveOrder } from "../types/api";
import {
  Bar,
  CartesianGrid,
  Cell,
  ComposedChart,
  Line,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

interface Props {
  data: DashboardOverview | null;
  onRefresh: () => void;
}

const fmtKRW = (v: number) => `${Math.round(v || 0).toLocaleString("ko-KR")}원`;
const fmtPrice = (v: number, _currency?: string) => fmtKRW(v);

interface TooltipPayloadItem {
  dataKey?: string | number;
  name?: string;
  value?: number | string;
}

interface EquityChartTooltipProps {
  active?: boolean;
  label?: string;
  payload?: TooltipPayloadItem[];
}

// Recharts Bar가 Cell로만 색상을 지정하면 기본 툴팁 색이 검정으로 떨어지므로 커스텀 툴팁으로 포맷과 색상을 명시한다.
const EquityChartTooltip: React.FC<EquityChartTooltipProps> = ({ active, label, payload }) => {
  if (!active || !payload || payload.length === 0) return null;

  return (
    <div className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs shadow-lg">
      <div className="mb-1 text-slate-300">{label}</div>
      <div className="space-y-0.5">
        {payload.map((entry, idx) => {
          const num = Number(entry.value ?? 0);
          const isPnl = entry.dataKey === "daily_pnl_krw";
          const colorClass = isPnl
            ? num > 0
              ? "text-emerald-400"
              : num < 0
                ? "text-rose-400"
                : "text-slate-300"
            : entry.dataKey === "total_equity_krw"
              ? "text-indigo-300"
              : "text-slate-100";
          const formatted = isPnl && num > 0 ? `+${fmtKRW(num)}` : fmtKRW(num);
          return (
            <div key={`${entry.dataKey ?? idx}`} className="flex items-center justify-between gap-3">
              <span className="text-slate-400">{entry.name}</span>
              <span className={`font-medium tabular-nums ${colorClass}`}>{formatted}</span>
            </div>
          );
        })}
      </div>
    </div>
  );
};

const fmtLogTime = (iso?: string): { short: string; full: string } | null => {
  if (!iso) return null;
  const normalized = /(?:Z|[+-]\d{2}:?\d{2})$/.test(iso) ? iso : `${iso}Z`;
  const d = new Date(normalized);
  if (Number.isNaN(d.getTime())) return null;
  return {
    short: d.toLocaleString("ko-KR", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    }),
    full: d.toLocaleString("ko-KR"),
  };
};

export const LiveMonitorTab: React.FC<Props> = ({ data, onRefresh }) => {
  const [viewFilter, setViewFilter] = useState<"all" | "positions" | "candidates">("all");
  const [candidateFilter, setCandidateFilter] = useState<"ALL" | "BUY" | "SKIP">("ALL");
  const [candidateQuery, setCandidateQuery] = useState<string>("");
  const [logLevel, setLogLevel] = useState<string>("ALL");
  const [logQuery, setLogQuery] = useState<string>("");
  const [selectedLogTag, setSelectedLogTag] = useState<string>("");
  const [showDailyHistory, setShowDailyHistory] = useState<boolean>(false);
  const [showLogs, setShowLogs] = useState<boolean>(true);
  const [unresolvedOrders, setUnresolvedOrders] = useState<UnresolvedLiveOrder[]>([]);
  const [allowLiveTrading, setAllowLiveTrading] = useState<boolean>(false);
  const [selectedUnresolvedOrder, setSelectedUnresolvedOrder] = useState<UnresolvedLiveOrder | null>(null);
  const [recoveryNotice, setRecoveryNotice] = useState<string>("");

  const fetchUnresolvedOrders = useCallback(async () => {
    try {
      const res = await api.getUnresolvedLiveOrders();
      setUnresolvedOrders(res.orders || []);
      setAllowLiveTrading(Boolean(res.allow_live_trading));
    } catch {
      // 인증 미설정 등 일시 오류 시 메인 실시간 관제 화면은 계속 유지합니다.
    }
  }, []);

  useEffect(() => {
    void fetchUnresolvedOrders();
  }, [fetchUnresolvedOrders, data?.active_mode, data?.timestamp]);

  if (!data) {
    return <div className="p-8 text-slate-400">실시간 데이터를 불러오는 중...</div>;
  }

  const {
    connection_health: conn,
    safety,
    balance,
    market_regime: regime,
    macro_briefing: macro,
    market_sessions: marketSessions,
    universe_meta: universeMeta,
    paper_disclaimer: paperDisclaimer,
    integration_health: integrationHealth,
    pending_order_policy: pendingOrderPolicy,
    positions = [],
    candidates = [],
    orders = [],
    telemetry = {},
    telemetry_meta,
    logs = [],
    equity_curve = [],
  } = data;

  const buyCount = candidates.filter((c) => c.final_decision === "BUY").length;
  const skipCount = candidates.length - buyCount;

  const filteredCandidates = candidates.filter((c) => {
    if (candidateFilter === "BUY" && c.final_decision !== "BUY") return false;
    if (candidateFilter === "SKIP" && c.final_decision === "BUY") return false;
    if (
      candidateQuery &&
      !`${c.name} ${c.symbol} ${c.reasoning || ""} ${c.block_reason || ""}`
        .toLowerCase()
        .includes(candidateQuery.toLowerCase())
    ) {
      return false;
    }
    return true;
  });

  const logTagMap = new Map<string, { tag: string; count: number; level: string }>();
  for (const lg of logs) {
    const shortMsg = String(lg.message || "").slice(0, 26);
    const tag = `${lg.module}: ${shortMsg}`;
    const prev = logTagMap.get(tag);
    if (prev) {
      prev.count += 1;
    } else {
      logTagMap.set(tag, { tag, count: 1, level: lg.level });
    }
  }
  const logTags = Array.from(logTagMap.values()).sort((a, b) => b.count - a.count).slice(0, 6);

  const filteredLogs = logs.filter((lg) => {
    if (logLevel !== "ALL" && lg.level !== logLevel) return false;
    if (selectedLogTag) {
      const tag = `${lg.module}: ${String(lg.message || "").slice(0, 26)}`;
      if (tag !== selectedLogTag) return false;
    }
    if (logQuery && !`${lg.module} ${lg.message} ${lg.details}`.toLowerCase().includes(logQuery.toLowerCase())) {
      return false;
    }
    return true;
  });

  return (
    <div className="space-y-5">
      {/* 모의 운용 · 실주문 차단 및 국내 정규장 상태 배너 */}
      <div className="rounded-xl border border-sky-500/30 bg-sky-950/20 p-3.5 text-xs">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 font-semibold text-sky-300">
            <ShieldCheck className="h-4 w-4" />
            <span>{paperDisclaimer || "모의 운용 전용(실주문 차단). 모의 체결은 실제 체결과 차이가 있습니다."}</span>
          </div>
          <div className="flex flex-wrap items-center gap-3 text-[11px] text-slate-300">
            <span>
              원화 현금: <strong className="text-white">{fmtKRW(balance?.cash_krw)}</strong>
            </span>
            <span>
              총 평가자산: <strong className="text-white">{fmtKRW(balance?.total_equity_krw)}</strong>
            </span>
          </div>
        </div>
        {marketSessions?.KR && (
          <div className="mt-2 flex flex-wrap gap-3 text-[11px] text-slate-400">
            <span>
              🇰🇷 국내 정규장: <strong className="text-slate-200">{marketSessions.KR?.status_text}</strong> ({marketSessions.KR?.session_kst_desc})
            </span>
          </div>
        )}
      </div>

      {recoveryNotice && (
        <div className="flex items-center justify-between gap-2 rounded-xl border border-emerald-500/40 bg-emerald-950/30 px-4 py-2.5 text-xs text-emerald-200">
          <span>{recoveryNotice}</span>
          <button
            onClick={() => setRecoveryNotice("")}
            className="text-[11px] text-emerald-300 hover:text-white"
          >
            닫기
          </button>
        </div>
      )}

      {/* 미해결 실주문(UNKNOWN/SUBMITTING/PENDING_CANCEL/PENDING_REPLACE) 경고 배너 */}
      {unresolvedOrders.length > 0 && (
        <div className="rounded-xl border border-amber-500/50 bg-amber-950/25 p-4 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2 font-semibold text-amber-300">
              <AlertTriangle className="h-4 w-4 shrink-0" />
              <span>미해결 실주문 {unresolvedOrders.length}건 감지 — 신규 매수 차단 유지 중</span>
            </div>
            {!allowLiveTrading && (
              <span className="rounded-full bg-sky-500/20 px-2.5 py-0.5 text-[11px] font-medium text-sky-300">
                모의 운용 모드 (수동 연결 차단)
              </span>
            )}
          </div>
          <div className="mt-3 space-y-2">
            {unresolvedOrders.map((ord) => {
              const linkable = ord.status === "UNKNOWN" || ord.status === "SUBMITTING";
              return (
                <div
                  key={ord.journal_id}
                  className="flex flex-wrap items-start justify-between gap-3 rounded-lg border border-amber-500/25 bg-slate-950/60 p-3"
                >
                  <div className="min-w-0 flex-1 space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-semibold text-white">
                        {ord.name} ({ord.symbol})
                      </span>
                      <span className="rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-amber-300">
                        {ord.status}
                      </span>
                      <span className="text-[11px] text-slate-300">
                        {ord.side} {ord.quantity}주 · {ord.order_type} {fmtKRW(ord.price)}
                      </span>
                    </div>
                    <div className="font-mono text-[10px] text-slate-400">
                      저널 #{ord.journal_id} · 주문 ID: {ord.order_id}
                    </div>
                    <div className="text-[11px] text-amber-200/90">{ord.diagnosis || ord.operator_action}</div>
                  </div>
                  {linkable && (
                    <button
                      onClick={() => setSelectedUnresolvedOrder(ord)}
                      className="flex shrink-0 items-center gap-1.5 rounded-lg bg-amber-600 px-3 py-1.5 text-[11px] font-semibold text-white hover:bg-amber-500"
                    >
                      <Link2 className="h-3.5 w-3.5" />
                      {allowLiveTrading ? "수동 연결" : "진단/상세 보기"}
                    </button>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      )}

      {/* Top Status Strip: Connection, Safety, Assets, Market Regime */}
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-4">
        {/* 1. Connection & Data Status */}
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span className="flex items-center gap-1.5 font-medium text-slate-200">
              <Activity className="h-4 w-4 text-sky-400" /> 연결 및 데이터 상태
            </span>
            <span
              className={`rounded-full px-2 py-0.5 text-[11px] font-semibold ${
                conn?.connected ? "bg-emerald-500/20 text-emerald-300" : "bg-rose-500/20 text-rose-300"
              }`}
            >
              {conn?.connected ? "정상 연결" : "연결 확인 필요"}
            </span>
          </div>
          <div className="mt-3 space-y-1 text-xs text-slate-300">
            <div className="flex justify-between">
              <span className="text-slate-400">데이터 출처</span>
              <span>{conn?.source || (data.active_mode === "live" ? "toss_open_api" : "naver_finance")}</span>
            </div>
            <div className="flex justify-between">
              <span className="text-slate-400">최근 갱신</span>
              <span>{data.timestamp ? new Date(data.timestamp).toLocaleTimeString("ko-KR") : "-"}</span>
            </div>
            {conn?.last_error && (
              <div className="mt-1 truncate text-[11px] text-rose-400" title={conn.last_error}>
                오류: {conn.last_error}
              </div>
            )}
          </div>
        </div>

        {/* 2. Safety Status */}
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span className="flex items-center gap-1.5 font-medium text-slate-200">
              {safety?.new_buy_allowed ? (
                <ShieldCheck className="h-4 w-4 text-emerald-400" />
              ) : (
                <ShieldAlert className="h-4 w-4 text-amber-400" />
              )}
              안전 상태 (Circuit Breaker)
            </span>
            <span
              className={`rounded-full px-2 py-0.5 text-[11px] font-semibold ${
                safety?.new_buy_allowed
                  ? "bg-emerald-500/20 text-emerald-300"
                  : "bg-amber-500/20 text-amber-300"
              }`}
            >
              {safety?.new_buy_allowed ? "신규 매수 허용" : "신규 매수 차단"}
            </span>
          </div>
          <div className="mt-3 space-y-1 text-xs">
            <div className="flex justify-between text-slate-300">
              <span className="text-slate-400">보유 슬롯 / 미체결</span>
              <span>
                {safety?.open_positions}/{safety?.max_positions} 슬롯 · 미체결 {safety?.pending_orders || 0}건
              </span>
            </div>
            <div className="flex justify-between text-slate-300">
              <span className="text-slate-400">일일 손실 한도</span>
              <span className={safety?.daily_pnl_pct <= -4 ? "text-rose-400 font-semibold" : ""}>
                {safety?.daily_pnl_pct}% / {safety?.daily_loss_limit_pct}%
              </span>
            </div>
            {safety?.block_reasons?.length > 0 && (
              <div className="mt-1 truncate text-[11px] text-amber-300" title={safety.block_reasons.join(", ")}>
                사유: {safety.block_reasons[0]}
              </div>
            )}
          </div>
        </div>

        {/* 3. Assets & Performance */}
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span className="flex items-center gap-1.5 font-medium text-slate-200">
              <Wallet className="h-4 w-4 text-indigo-400" /> 자산 · 성과
            </span>
            <span className="text-[11px] text-slate-400">초기 100,000원</span>
          </div>
          <div className="mt-2 text-xl font-bold text-white">{fmtKRW(balance?.total_equity_krw)}</div>
          <div className="mt-2 grid grid-cols-2 gap-1 text-xs">
            <div className="text-slate-400">
              예수금: <span className="text-slate-200">{fmtKRW(balance?.cash_krw)}</span>
            </div>
            <div className="text-right text-slate-400">
              금일:{" "}
              <span className={balance?.daily_pnl_pct >= 0 ? "text-emerald-400" : "text-rose-400"}>
                {balance?.daily_pnl_pct >= 0 ? "+" : ""}
                {balance?.daily_pnl_pct || 0}%
              </span>
            </div>
            <div className="text-slate-400">
              실현손익:{" "}
              <span className={balance?.realized_pnl_krw >= 0 ? "text-emerald-400" : "text-rose-400"}>
                {fmtKRW(balance?.realized_pnl_krw)}
              </span>
            </div>
            <div className="text-right text-slate-400">
              승/패: <span className="text-slate-200">{balance?.win_count || 0}승 {balance?.loss_count || 0}패</span>
            </div>
          </div>
        </div>

        {/* 4. Domestic Market Regime & Macro */}
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span className="flex items-center gap-1.5 font-medium text-slate-200">
              <Globe className="h-4 w-4 text-teal-400" /> 국내 증시 레짐 · 거시
            </span>
            <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[11px] text-teal-300">
              {regime?.regime || "NEUTRAL"}
            </span>
          </div>
          <div className="mt-2.5 space-y-1 text-xs">
            <div className="flex justify-between">
              <span className="text-slate-400">KOSPI / KOSDAQ</span>
              <span>
                {regime?.kospi?.price?.toLocaleString()} ({(regime?.kospi?.change_pct ?? 0) >= 0 ? "+" : ""}
                {regime?.kospi?.change_pct}%) / {regime?.kosdaq?.price?.toLocaleString()} (
                {(regime?.kosdaq?.change_pct ?? 0) >= 0 ? "+" : ""}
                {regime?.kosdaq?.change_pct}%)
              </span>
            </div>
            <div className="flex justify-between">
              <span className="text-slate-400">권장 현금 / 위험도</span>
              <span>
                {regime?.recommended_cash_pct ?? 20}% / {regime?.risk_level || "MEDIUM"}
              </span>
            </div>
            <div className="flex justify-between">
              <span className="text-slate-400">원/달러 환율</span>
              <span>
                {macro?.usd_krw?.toLocaleString()}원 ({(macro?.usd_krw_change_pct ?? 0) >= 0 ? "+" : ""}
                {macro?.usd_krw_change_pct}%)
              </span>
            </div>
          </div>
        </div>
      </div>

      {/* Sub-View Filter Bar */}
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-slate-800 bg-slate-900/50 px-3 py-2 text-xs">
        <div className="flex flex-wrap items-center gap-1.5">
          {[
            { key: "all", label: "전체 뷰" },
            { key: "positions", label: `보유 포지션 (${positions.length})` },
            { key: "candidates", label: `신규 스캔 후보 (${candidates.length})` },
          ].map((item) => (
            <button
              key={item.key}
              onClick={() => setViewFilter(item.key as "all" | "positions" | "candidates")}
              className={`rounded-lg px-3 py-1 font-medium transition ${
                viewFilter === item.key
                  ? "bg-sky-600 text-white"
                  : "bg-slate-800/80 text-slate-300 hover:bg-slate-800"
              }`}
            >
              {item.label}
            </button>
          ))}
        </div>
        <div className="text-[11px] text-slate-400">
          후보 요약: 전체 {candidates.length}건 · <span className="text-emerald-400">BUY {buyCount}건</span> ·{" "}
          <span className="text-slate-300">SKIP/차단 {skipCount}건</span>
        </div>
      </div>

      {/* Positions & Equity Curve */}
      {viewFilter !== "candidates" && (
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-3">
        <div className="xl:col-span-2 rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <h3 className="mb-3 text-sm font-semibold text-slate-100">보유 포지션 및 손절·트레일링 감시</h3>
          {positions.length === 0 ? (
            <div className="py-8 text-center text-xs text-slate-500">현재 보유 중인 종목이 없습니다.</div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead className="border-b border-slate-800 text-slate-400">
                  <tr>
                    <th className="py-2 pr-3">종목</th>
                    <th className="py-2 pr-3 text-right">수량 / 평가액</th>
                    <th className="py-2 pr-3 text-right">평단가 / 현재가</th>
                    <th className="py-2 pr-3 text-right">평가손익</th>
                    <th className="py-2 pr-3 text-right">손절 / 트레일링 목표</th>
                    <th className="py-2 pr-3 text-center">위험 상태</th>
                    <th className="py-2 text-right">최근 검사</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/70">
                  {positions.map((p) => {
                    const evalKrw = (p.current_price || 0) * (p.quantity || 0);
                    const stopPrice = (p.avg_price || 0) * (1 + (p.stop_loss_pct ?? -5) / 100);
                    const breakevenFloorPrice = (p.avg_price || 0) * (1 + (p.breakeven_floor_pct ?? 0.6) / 100);
                    const trailingTriggerPrice = (p.avg_price || 0) * (1 + (p.trailing_trigger_pct ?? 7) / 100);
                    const trailingExitPrice = (p.peak_price || p.current_price || 0) * (1 - (p.trailing_drop_pct ?? 2.5) / 100);
                    return (
                    <tr key={p.id}>
                      <td className="py-2.5 pr-3 font-medium text-slate-200">
                        <div>
                          {p.name} <span className="text-slate-500">({p.symbol})</span>
                        </div>
                        {p.entry_reason && (
                          <div className="mt-0.5 max-w-[190px] truncate text-[10px] text-slate-400" title={p.entry_reason}>
                            {p.entry_reason}
                          </div>
                        )}
                      </td>
                      <td className="py-2.5 pr-3 text-right">
                        <div>{p.quantity}주</div>
                        <div className="text-[11px] text-slate-400">{fmtKRW(evalKrw)}</div>
                      </td>
                      <td className="py-2.5 pr-3 text-right">
                        <div className="text-slate-400">{fmtKRW(p.avg_price)}</div>
                        <div className="font-medium text-slate-200">{fmtKRW(p.current_price)}</div>
                      </td>
                      <td
                        className={`py-2.5 pr-3 text-right font-semibold ${
                          p.pnl_pct >= 0 ? "text-emerald-400" : "text-rose-400"
                        }`}
                      >
                        <div>{fmtKRW(p.pnl_krw)}</div>
                        <div className="text-[11px]">
                          ({p.pnl_pct >= 0 ? "+" : ""}
                          {p.pnl_pct}%)
                        </div>
                      </td>
                      <td className="py-2.5 pr-3 text-right text-[11px]">
                        <div className={p.breakeven_active ? "text-amber-300" : "text-rose-300"}>
                          {p.trailing_active
                            ? `청산선 ${fmtKRW(trailingExitPrice)}`
                            : p.breakeven_active
                              ? `본절선 ${fmtKRW(breakevenFloorPrice)}`
                              : `손절 ${fmtKRW(stopPrice)}`}
                        </div>
                        <div className="text-emerald-300">목표 {fmtKRW(trailingTriggerPrice)}</div>
                      </td>
                      <td className="py-2.5 pr-3 text-center">
                        {p.trailing_active ? (
                          <span className="rounded bg-emerald-500/20 px-2 py-0.5 text-[11px] text-emerald-300">
                            트레일링 ON (고점대비 {p.peak_drawdown_pct}%)
                          </span>
                        ) : p.breakeven_active ? (
                          <span className="rounded bg-amber-500/20 px-2 py-0.5 text-[11px] text-amber-300">
                            본절 보호 ON (+{p.breakeven_floor_pct ?? 0.6}%)
                          </span>
                        ) : (
                          <span className="rounded bg-slate-800 px-2 py-0.5 text-[11px] text-slate-300">
                            손절 {p.stop_loss_pct}% 감시
                          </span>
                        )}
                      </td>
                      <td className="py-2.5 text-right text-slate-400">
                        {/* 접속 기기의 시간대와 관계없이 한국 시간으로 표시합니다. */}
                        {p.last_stop_check_at ? new Date(p.last_stop_check_at).toLocaleTimeString("ko-KR", { timeZone: "Asia/Seoul" }) : "-"}
                      </td>
                    </tr>
                  );})}
                </tbody>
              </table>
            </div>
          )}
        </div>

        {/* Equity & Daily PnL Combo Chart */}
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="mb-3 flex items-center justify-between">
            <h3 className="flex items-center gap-1.5 text-sm font-semibold text-slate-100">
              <TrendingUp className="h-4 w-4 text-indigo-400" /> 성과 추이 · 일일 손익
            </h3>
            <span className="text-[11px] text-slate-400">최근 {equity_curve.length}일</span>
          </div>
          <div className="h-48 w-full">
            <ResponsiveContainer width="100%" height="100%">
              <ComposedChart data={equity_curve}>
                <CartesianGrid strokeDasharray="3 3" stroke="#1e293b" />
                <XAxis dataKey="date" tick={{ fill: "#94a3b8", fontSize: 10 }} />
                <YAxis yAxisId="equity" domain={["auto", "auto"]} tick={{ fill: "#94a3b8", fontSize: 10 }} />
                <YAxis yAxisId="pnl" orientation="right" hide />
                <Tooltip
                  cursor={{ fill: "rgba(148, 163, 184, 0.1)" }}
                  content={<EquityChartTooltip />}
                />
                <Bar yAxisId="pnl" dataKey="daily_pnl_krw" name="일일 손익(원)" radius={[3, 3, 0, 0]}>
                  {equity_curve.map((entry, idx) => (
                    <Cell
                      key={`cell-${idx}`}
                      fill={(entry.daily_pnl_krw || 0) >= 0 ? "rgba(16, 185, 129, 0.45)" : "rgba(244, 63, 94, 0.45)"}
                    />
                  ))}
                </Bar>
                <Line
                  yAxisId="equity"
                  type="monotone"
                  dataKey="total_equity_krw"
                  name="평가 자산(원)"
                  stroke="#818cf8"
                  strokeWidth={2}
                  dot={{ r: 3 }}
                />
              </ComposedChart>
            </ResponsiveContainer>
          </div>
        </div>
      </div>
      )}

      {/* Daily Performance History Accordion */}
      {viewFilter !== "candidates" && (
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <button
            onClick={() => setShowDailyHistory((v) => !v)}
            className="flex w-full items-center justify-between text-left text-sm font-semibold text-slate-100"
          >
            <span>일일 자산 변동 및 성과 이력 ({equity_curve.length}일)</span>
            <span className="flex items-center gap-1 text-xs text-slate-400">
              {showDailyHistory ? (
                <>
                  접기 <ChevronUp className="h-4 w-4" />
                </>
              ) : (
                <>
                  펼치기 <ChevronDown className="h-4 w-4" />
                </>
              )}
            </span>
          </button>
          {showDailyHistory && (
            <div className="mt-3 overflow-x-auto">
              {equity_curve.length === 0 ? (
                <div className="py-4 text-center text-xs text-slate-500">기록된 일일 스냅샷이 없습니다.</div>
              ) : (
                <table className="w-full text-left text-xs">
                  <thead className="border-b border-slate-800 text-slate-400">
                    <tr>
                      <th className="py-2 pr-3">일자</th>
                      <th className="py-2 pr-3 text-right">시작 기준자산</th>
                      <th className="py-2 pr-3 text-right">마감 평가자산</th>
                      <th className="py-2 pr-3 text-right">당일 손익</th>
                      <th className="py-2 pr-3 text-right">당일 수익률</th>
                      <th className="py-2 pr-3 text-right">승 / 패</th>
                      <th className="py-2 text-center">설정 변경</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800/70">
                    {[...equity_curve].reverse().map((row) => (
                      <tr key={row.date}>
                        <td className="py-2 pr-3 text-slate-200">{row.date}</td>
                        <td className="py-2 pr-3 text-right text-slate-400">{fmtKRW(row.daily_start_equity_krw)}</td>
                        <td className="py-2 pr-3 text-right font-medium text-slate-200">{fmtKRW(row.total_equity_krw)}</td>
                        <td
                          className={`py-2 pr-3 text-right font-semibold ${
                            (row.daily_pnl_krw || 0) >= 0 ? "text-emerald-400" : "text-rose-400"
                          }`}
                        >
                          {fmtKRW(row.daily_pnl_krw)}
                        </td>
                        <td
                          className={`py-2 pr-3 text-right ${
                            (row.daily_pnl_pct || 0) >= 0 ? "text-emerald-400" : "text-rose-400"
                          }`}
                        >
                          {(row.daily_pnl_pct || 0) >= 0 ? "+" : ""}
                          {row.daily_pnl_pct || 0}%
                        </td>
                        <td className="py-2 pr-3 text-right text-slate-300">
                          {row.win_count || 0}승 {row.loss_count || 0}패
                        </td>
                        <td className="py-2 text-center">
                          {row.config_changed ? (
                            <span className="rounded bg-indigo-500/20 px-2 py-0.5 text-[10px] text-indigo-300">변경됨</span>
                          ) : (
                            <span className="text-slate-600">-</span>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>
          )}
        </div>
      )}

      {/* Candidates & Orders */}
      {viewFilter !== "positions" && (
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <div>
              <h3 className="text-sm font-semibold text-slate-100">국내 후보 탐색 및 선정/제외 이유</h3>
              {universeMeta?.KR?.limitation_reason && (
                <p className="mt-0.5 text-[11px] text-slate-400">
                  탐색 한계: {universeMeta.KR.limitation_reason}
                </p>
              )}
            </div>
            <div className="flex flex-wrap items-center gap-1.5 text-xs">
              {[
                { key: "ALL", label: "전체" },
                { key: "BUY", label: "BUY" },
                { key: "SKIP", label: "SKIP·차단" },
              ].map((f) => (
                <button
                  key={f.key}
                  onClick={() => setCandidateFilter(f.key as "ALL" | "BUY" | "SKIP")}
                  className={`rounded px-2 py-1 text-[11px] font-medium ${
                    candidateFilter === f.key ? "bg-indigo-600 text-white" : "bg-slate-800 text-slate-300"
                  }`}
                >
                  {f.label}
                </button>
              ))}
              <input
                value={candidateQuery}
                onChange={(e) => setCandidateQuery(e.target.value)}
                placeholder="종목명/티커 검색..."
                className="w-32 rounded border border-slate-700 bg-slate-950 px-2 py-1 text-[11px] text-slate-200"
              />
            </div>
          </div>
          <div className="max-h-72 overflow-y-auto space-y-2">
            {filteredCandidates.length === 0 ? (
              <div className="py-6 text-center text-xs text-slate-500">조건에 맞는 스캔 후보 기록이 없습니다.</div>
            ) : (
              filteredCandidates.map((c) => {
                const sb = c.score_breakdown || {};
                const expl = c.gemini_explanation || {};
                return (
                <div key={c.id} className="rounded-lg border border-slate-800 bg-slate-950/60 p-2.5 text-xs">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-semibold text-slate-200">
                      <span className="mr-1.5 rounded bg-slate-800 px-1.5 py-0.5 text-[10px] text-slate-300">
                        {c.market || "KR"}
                      </span>
                      {c.name} ({c.symbol}) · {fmtPrice(c.price, c.currency)} ({c.change_pct >= 0 ? "+" : ""}
                      {c.change_pct}%)
                    </span>
                    <div className="flex items-center gap-1.5">
                      {c.alpha_score !== null && c.alpha_score !== undefined && c.alpha_score > 0 && (
                        <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] text-sky-300">
                          정량 {Math.round(c.alpha_score)}점
                        </span>
                      )}
                      <span
                        className={`rounded px-1.5 py-0.5 text-[11px] font-semibold ${
                          c.selection_status === "SELECTED" || c.final_decision === "BUY"
                            ? "bg-emerald-500/20 text-emerald-300"
                            : "bg-slate-800 text-slate-400"
                        }`}
                      >
                        {c.selection_status === "SELECTED" ? "선정" : "제외"} ({c.final_decision})
                      </span>
                    </div>
                  </div>
                  <div className="mt-1 flex flex-wrap items-center justify-between text-[11px] text-slate-400">
                    <span>
                      출처: {c.data_source || c.scan_source} · 기준: {c.data_timestamp || "-"}
                    </span>
                    {sb.total !== undefined && (
                      <span>
                        추세 {sb.trend ?? 0} / 유동 {sb.liquidity ?? 0} / 변동 {sb.volatility ?? 0} / 과열감점 -{sb.overheat_penalty ?? 0}
                      </span>
                    )}
                  </div>
                  {(c.reasoning || c.block_reason) && (
                    <div className="mt-1 text-[11px] text-slate-300">{c.block_reason || c.reasoning}</div>
                  )}
                  {expl.status && (
                    <div className="mt-1.5 rounded border border-slate-800/80 bg-slate-900/60 p-2 text-[11px] text-slate-300 space-y-0.5">
                      <div className="text-sky-300 font-medium">Gemini 해설 ({expl.status})</div>
                      <div>선정 이유: {expl.selection_reason}</div>
                      <div>위험 요인: {expl.risk_factors}</div>
                      <div className="text-slate-400">정보 부족: {expl.missing_info}</div>
                    </div>
                  )}
                </div>
              );
              })
            )}
          </div>
        </div>

        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-sm font-semibold text-slate-100">모의 주문 · 체결 내역</h3>
            <span className="text-[11px] text-slate-400">실제 체결 미보장 · 모의 체결 가정</span>
          </div>
          {/* 기업행위(OpenDART) 확인 한계 및 대기 주문 유지·취소 정책 안내 */}
          {integrationHealth?.opendart && (
            <div className="mb-2.5 rounded-lg border border-slate-800 bg-slate-950/70 px-3 py-2 text-[11px] text-slate-300">
              <div className="flex flex-wrap items-center justify-between gap-1">
                <span className="font-medium text-amber-300">
                  기업행위 점검 상태:{" "}
                  {integrationHealth.opendart.status === "OK"
                    ? "제목 키워드 제한 점검"
                    : integrationHealth.opendart.status === "UNCONFIGURED"
                    ? "미확인 (DART API 미설정)"
                    : "미확인 (조회 오류)"}
                </span>
                <span className="text-slate-400">
                  {integrationHealth.opendart.verification_note || "제목 키워드 기반 제한적 점검"}
                </span>
              </div>
              {integrationHealth.opendart.follow_up_action && (
                <div className="mt-1 text-slate-400">
                  후속 조치: {integrationHealth.opendart.follow_up_action}
                </div>
              )}
            </div>
          )}
          {pendingOrderPolicy && (
            <details className="mb-3 rounded-lg border border-slate-800 bg-slate-950/50 px-3 py-2 text-[11px] text-slate-300">
              <summary className="cursor-pointer font-medium text-sky-300">
                대기 주문(PENDING · PARTIAL) 유지·취소 정책 보기
              </summary>
              <div className="mt-2 space-y-1.5 text-slate-400">
                <div>{pendingOrderPolicy.summary}</div>
                <div>
                  <span className="text-rose-300">매수 자동 취소:</span>{" "}
                  {pendingOrderPolicy.buy_cancel_conditions.join(" / ")}
                </div>
                <div>
                  <span className="text-amber-300">매수 대기 유지:</span>{" "}
                  {pendingOrderPolicy.buy_hold_conditions.join(" / ")}
                </div>
                <div>
                  <span className="text-sky-300">매도 대기 유지:</span>{" "}
                  {pendingOrderPolicy.sell_hold_conditions.join(" / ")}
                </div>
                <div>{pendingOrderPolicy.partial_fill_note}</div>
              </div>
            </details>
          )}
          <div className="max-h-72 overflow-y-auto">
            {orders.length === 0 ? (
              <div className="py-6 text-center text-xs text-slate-500">주문 내역이 없습니다.</div>
            ) : (
              <table className="w-full text-left text-xs">
                <thead className="border-b border-slate-800 text-slate-400">
                  <tr>
                    <th className="py-1.5">종목</th>
                    <th className="py-1.5">구분</th>
                    <th className="py-1.5 text-right">체결/주문수량 · 단가</th>
                    <th className="py-1.5 text-right">실현손익</th>
                    <th className="py-1.5 text-right">상태</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/70">
                  {orders.map((o) => (
                    <tr key={o.id} title={o.execution_assumption || ""}>
                      <td className="py-2 text-slate-200">
                        <div>
                          <span className="mr-1 rounded bg-slate-800 px-1 py-0.5 text-[10px] text-slate-300">
                            {o.market || "KR"}
                          </span>
                          {o.name}
                        </div>
                        {(o.execution_assumption || o.reason) && (
                          <div className="mt-0.5 max-w-[260px] truncate text-[10px] text-slate-400">
                            {o.status === "PENDING" || o.status === "PARTIAL" || o.status === "CANCELLED"
                              ? o.execution_assumption || o.reason
                              : o.reason}
                          </div>
                        )}
                      </td>
                      <td className={`py-2 font-semibold ${o.side === "BUY" ? "text-emerald-400" : "text-rose-400"}`}>
                        {o.side}
                      </td>
                      <td className="py-2 text-right">
                        {o.filled_quantity ?? o.quantity}/{o.quantity}주 · {fmtPrice(o.filled_price, o.currency)}
                      </td>
                      <td className="py-2 text-right">
                        {o.side === "SELL" ? fmtKRW(o.realized_pnl_krw) : "-"}
                      </td>
                      <td className="py-2 text-right text-slate-400">{o.status}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </div>
      </div>
      )}
      {/* AI/API Telemetry & Operational Logs */}
      <TelemetryMonitoringPanel telemetry={telemetry} referenceDate={telemetry_meta?.reference_date} />

      <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <button
              onClick={() => setShowLogs((v) => !v)}
              className="flex items-center gap-1.5 text-sm font-semibold text-slate-100"
            >
              <AlertTriangle className="h-4 w-4 text-amber-400" /> 운영 로그 ({filteredLogs.length}건)
              {showLogs ? <ChevronUp className="h-3.5 w-3.5 text-slate-400" /> : <ChevronDown className="h-3.5 w-3.5 text-slate-400" />}
            </button>
            <div className="flex gap-2">
              <select
                value={logLevel}
                onChange={(e) => setLogLevel(e.target.value)}
                className="rounded border border-slate-700 bg-slate-950 px-2 py-1 text-xs text-slate-200"
              >
                <option value="ALL">전체 수준</option>
                <option value="WARN">WARN</option>
                <option value="ERROR">ERROR</option>
                <option value="CRITICAL">CRITICAL</option>
              </select>
              <input
                value={logQuery}
                onChange={(e) => setLogQuery(e.target.value)}
                placeholder="키워드 검색..."
                className="rounded border border-slate-700 bg-slate-950 px-2 py-1 text-xs text-slate-200"
              />
            </div>
          </div>

          {showLogs && (
            <>
              {logTags.length > 0 && (
                <div className="mb-2.5 flex flex-wrap gap-1.5">
                  {logTags.map((item) => {
                    const active = selectedLogTag === item.tag;
                    return (
                      <button
                        key={item.tag}
                        onClick={() => setSelectedLogTag(active ? "" : item.tag)}
                        className={`rounded-full px-2 py-0.5 text-[10px] font-medium transition ${
                          active
                            ? "bg-amber-500 text-slate-950"
                            : "border border-slate-700 bg-slate-950/70 text-slate-300 hover:border-amber-500/50"
                        }`}
                      >
                        {item.tag} ({item.count})
                      </button>
                    );
                  })}
                </div>
              )}
              <div className="max-h-40 overflow-y-auto space-y-1.5 text-xs">
                {filteredLogs.length === 0 ? (
                  <div className="py-4 text-center text-slate-500">표시할 경고/오류 로그가 없습니다.</div>
                ) : (
                  filteredLogs.map((lg) => {
                    const ts = fmtLogTime(lg.created_at);
                    return (
                      <div key={lg.id} className="rounded border border-slate-800 bg-slate-950/60 px-2.5 py-1.5">
                        {ts && (
                          <span className="mr-2 font-mono text-[11px] text-slate-500" title={ts.full}>
                            {ts.short}
                          </span>
                        )}
                        <span className="mr-2 font-bold text-amber-400">[{lg.level}]</span>
                        <span className="mr-2 text-slate-400">[{lg.module}]</span>
                        <span className="text-slate-200">{lg.message}</span>
                      </div>
                    );
                  })
                )}
              </div>
            </>
          )}
        </div>
      <LinkBrokerOrderModal
        open={selectedUnresolvedOrder !== null}
        order={selectedUnresolvedOrder}
        allowLiveTrading={allowLiveTrading}
        onClose={() => setSelectedUnresolvedOrder(null)}
        onLinked={(msg) => {
          setRecoveryNotice(msg);
          void fetchUnresolvedOrders();
          onRefresh();
        }}
      />
    </div>
  );
};
