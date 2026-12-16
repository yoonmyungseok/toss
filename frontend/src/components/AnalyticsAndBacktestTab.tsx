import React, { useEffect, useState } from "react";
import { Bar, BarChart, CartesianGrid, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api } from "../api/client";
import type { BacktestCompareResponse, FunnelResponse } from "../types/api";

interface Props {
  activeMode: "paper" | "live";
}

const DARK_TOOLTIP_CONTENT_STYLE: React.CSSProperties = {
  backgroundColor: "#0f172a",
  borderColor: "#334155",
  borderRadius: "0.5rem",
  fontSize: 12,
  color: "#e2e8f0",
};

const DARK_TOOLTIP_LABEL_STYLE: React.CSSProperties = {
  color: "#cbd5e1",
  marginBottom: 4,
};

const DARK_TOOLTIP_ITEM_STYLE: React.CSSProperties = {
  color: "#f8fafc",
};

export const AnalyticsAndBacktestTab: React.FC<Props> = ({ activeMode }) => {
  const [analysisDays, setAnalysisDays] = useState<number>(14);
  const [funnelData, setFunnelData] = useState<FunnelResponse | null>(null);
  const [symbol, setSymbol] = useState("005930");
  const [days, setDays] = useState(14);
  const [candStop, setCandStop] = useState(-4.0);
  const [candTrig, setCandTrig] = useState(6.0);
  const [candDrop, setCandDrop] = useState(2.0);
  const [btResult, setBtResult] = useState<BacktestCompareResponse | null>(null);
  const [loading, setLoading] = useState(false);

  const loadFunnel = () => {
    api.getFunnel(activeMode, analysisDays).then(setFunnelData).catch(() => {});
  };

  useEffect(() => {
    loadFunnel();
  }, [activeMode, analysisDays]);

  const runCompare = async () => {
    setLoading(true);
    try {
      const res = await api.compareBacktest(symbol, days, {
        stop_loss_pct: candStop,
        trailing_trigger_pct: candTrig,
        trailing_drop_pct: candDrop,
      });
      setBtResult(res);
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="space-y-6">
      {/* Period Toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-800 bg-slate-900/70 px-4 py-3 text-xs">
        <div className="text-slate-300">
          전략 분석 대상: <span className="font-semibold text-white">{activeMode.toUpperCase()}</span> ·{" "}
          <span className="text-slate-400">{analysisDays === 0 ? "전체 기간" : `최근 ${analysisDays}일`}</span>
        </div>
        <div className="flex items-center gap-2">
          <select
            value={analysisDays}
            onChange={(e) => setAnalysisDays(Number(e.target.value))}
            className="rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
          >
            <option value={7}>최근 7일</option>
            <option value={14}>최근 14일</option>
            <option value={30}>최근 30일</option>
            <option value={90}>최근 90일</option>
            <option value={0}>전체 기간</option>
          </select>
          <button
            onClick={loadFunnel}
            className="rounded border border-slate-700 bg-slate-800 px-3 py-1.5 text-slate-200 hover:bg-slate-700"
          >
            새로고침
          </button>
        </div>
      </div>

      {/* Strategy Funnel & KPI */}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-3">
        <div className="xl:col-span-2 rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          <h3 className="mb-3 text-sm font-semibold text-slate-100">전략 진입 필터 퍼널</h3>
          <div className="h-56">
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={funnelData?.funnel || []}>
                <CartesianGrid strokeDasharray="3 3" stroke="#1e293b" />
                <XAxis dataKey="label" tick={{ fill: "#94a3b8", fontSize: 12 }} />
                <YAxis tick={{ fill: "#94a3b8", fontSize: 12 }} />
                <Tooltip
                  cursor={{ fill: "rgba(148, 163, 184, 0.12)" }}
                  contentStyle={DARK_TOOLTIP_CONTENT_STYLE}
                  labelStyle={DARK_TOOLTIP_LABEL_STYLE}
                  itemStyle={DARK_TOOLTIP_ITEM_STYLE}
                  formatter={(value) => [`${Number(value ?? 0).toLocaleString("ko-KR")}건`, "건수"]}
                />
                <Bar dataKey="count" name="건수" fill="#38bdf8" radius={[6, 6, 0, 0]} />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </div>

        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          <h3 className="mb-4 text-sm font-semibold text-slate-100">확정 체결 기준 장기 성과 KPI</h3>
          <div className="space-y-2.5 text-xs">
            <div className="flex justify-between border-b border-slate-800 pb-2">
              <span className="text-slate-400">총 청산 거래 수</span>
              <span className="font-semibold text-slate-100">{funnelData?.kpi?.total_closed_trades ?? 0}회</span>
            </div>
            <div className="flex justify-between border-b border-slate-800 pb-2">
              <span className="text-slate-400">승률 (승 / 패)</span>
              <span className="font-semibold text-emerald-400">
                {funnelData?.kpi?.win_rate_pct ?? 0}% ({funnelData?.kpi?.wins ?? 0}승 {funnelData?.kpi?.losses ?? 0}패)
              </span>
            </div>
            <div className="flex justify-between border-b border-slate-800 pb-2">
              <span className="text-slate-400">수익 팩터 (Profit Factor)</span>
              <span className="font-semibold text-sky-300">{funnelData?.kpi?.profit_factor ?? 0}</span>
            </div>
            <div className="flex justify-between border-b border-slate-800 pb-2">
              <span className="text-slate-400">누적 수수료 · 거래세</span>
              <span className="text-slate-300">
                {(funnelData?.kpi?.total_fee_krw ?? 0).toLocaleString("ko-KR")}원 /{" "}
                {(funnelData?.kpi?.total_tax_krw ?? 0).toLocaleString("ko-KR")}원
              </span>
            </div>
            <div className="flex justify-between">
              <span className="text-slate-400">순손익 합계 (비용 차감)</span>
              <span
                className={`font-semibold ${
                  (funnelData?.kpi?.net_pnl_krw ?? 0) >= 0 ? "text-emerald-400" : "text-rose-400"
                }`}
              >
                {(funnelData?.kpi?.net_pnl_krw ?? 0).toLocaleString("ko-KR")}원
              </span>
            </div>
          </div>
        </div>
      </div>

      {/* Blockers TOP 10 & Exit Reason KPI Matrix */}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          <h3 className="mb-3 text-sm font-semibold text-slate-100">세부 차단 사유 TOP 10</h3>
          {!funnelData?.blockers?.length ? (
            <div className="py-6 text-center text-xs text-slate-500">집계된 진입 차단 사유가 없습니다.</div>
          ) : (
            <div className="space-y-2 text-xs">
              {funnelData.blockers.map((b, idx) => (
                <div key={b.reason} className="rounded-lg border border-slate-800 bg-slate-950/60 p-2.5">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-medium text-slate-200">
                      #{idx + 1} {b.reason}
                    </span>
                    <span className="shrink-0 font-semibold text-amber-300">
                      {b.count}건 ({b.pct}%)
                    </span>
                  </div>
                  <div className="mt-1 text-[10px] text-slate-400">연관 설정: {b.config_hint}</div>
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5 space-y-4">
          <div>
            <h3 className="mb-3 text-sm font-semibold text-slate-100">청산 사유별 KPI 매트릭스</h3>
            {!funnelData?.exit_reasons?.length ? (
              <div className="py-4 text-center text-xs text-slate-500">청산 체결 내역이 없습니다.</div>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-left text-xs">
                  <thead className="border-b border-slate-800 text-slate-400">
                    <tr>
                      <th className="py-1.5 pr-2">청산 사유</th>
                      <th className="py-1.5 pr-2 text-right">거래</th>
                      <th className="py-1.5 pr-2 text-right">승률</th>
                      <th className="py-1.5 pr-2 text-right">평균 손익</th>
                      <th className="py-1.5 text-right">누적 손익</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800/70">
                    {funnelData.exit_reasons.map((e) => (
                      <tr key={e.reason}>
                        <td className="py-2 pr-2 text-slate-200">{e.reason}</td>
                        <td className="py-2 pr-2 text-right text-slate-300">{e.count}건</td>
                        <td className="py-2 pr-2 text-right text-emerald-400">{e.win_rate_pct}%</td>
                        <td className="py-2 pr-2 text-right text-slate-300">
                          {Number(e.avg_pnl_krw || 0).toLocaleString("ko-KR")}원
                        </td>
                        <td
                          className={`py-2 text-right font-semibold ${
                            (e.total_pnl_krw || 0) >= 0 ? "text-emerald-400" : "text-rose-400"
                          }`}
                        >
                          {Number(e.total_pnl_krw || 0).toLocaleString("ko-KR")}원
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          <div>
            <h4 className="mb-2 text-xs font-semibold text-slate-300">국내 정규장 시간대별 성과</h4>
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-5 text-[11px]">
              {(funnelData?.time_buckets || []).map((tb) => (
                <div key={tb.bucket} className="rounded-lg border border-slate-800 bg-slate-950/60 p-2 text-center">
                  <div className="text-slate-400">{tb.bucket}</div>
                  <div className="mt-1 font-semibold text-slate-200">{tb.count}건 ({tb.win_rate_pct}%)</div>
                  <div className={(tb.total_pnl_krw || 0) >= 0 ? "text-emerald-400" : "text-rose-400"}>
                    {Number(tb.total_pnl_krw || 0).toLocaleString("ko-KR")}원
                  </div>
                </div>
              ))}
            </div>
          </div>
        </div>
      </div>

      {/* Backtest Comparison */}
      <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
        <div className="mb-4 flex flex-wrap items-end gap-3 text-xs">
          <label className="space-y-1">
            <span className="block text-slate-400">종목코드</span>
            <input
              value={symbol}
              onChange={(e) => setSymbol(e.target.value)}
              className="w-28 rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
            />
          </label>
          <label className="space-y-1">
            <span className="block text-slate-400">기간(일)</span>
            <select
              value={days}
              onChange={(e) => setDays(Number(e.target.value))}
              className="rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
            >
              <option value={7}>최근 7일</option>
              <option value={14}>최근 14일</option>
              <option value={30}>최근 30일</option>
            </select>
          </label>
          <label className="space-y-1">
            <span className="block text-slate-400">변경안 손절(%)</span>
            <input
              type="number"
              step="0.5"
              value={candStop}
              onChange={(e) => setCandStop(Number(e.target.value))}
              className="w-24 rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
            />
          </label>
          <label className="space-y-1">
            <span className="block text-slate-400">변경안 익절발동(%)</span>
            <input
              type="number"
              step="0.5"
              value={candTrig}
              onChange={(e) => setCandTrig(Number(e.target.value))}
              className="w-24 rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
            />
          </label>
          <label className="space-y-1">
            <span className="block text-slate-400">변경안 트레일링하락(%)</span>
            <input
              type="number"
              step="0.5"
              value={candDrop}
              onChange={(e) => setCandDrop(Number(e.target.value))}
              className="w-24 rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
            />
          </label>
          <button
            onClick={runCompare}
            disabled={loading}
            className="rounded-lg bg-indigo-600 px-4 py-2 font-semibold text-white hover:bg-indigo-500 disabled:opacity-50"
          >
            {loading ? "시뮬레이션 중..." : "현재 설정 vs 변경안 비교"}
          </button>
        </div>

        {btResult && (
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
            <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-4 text-xs">
              <div className="mb-2 font-semibold text-sky-300">현재 설정 결과</div>
              <div>수익률: {btResult.current.return_pct}% | MDD: {btResult.current.mdd_pct}% | 승률: {btResult.current.win_rate}%</div>
              <div className="mt-3 h-40">
                <ResponsiveContainer width="100%" height="100%">
                  <LineChart data={btResult.current.equity_curve}>
                    <XAxis dataKey="date" hide />
                    <YAxis domain={["auto", "auto"]} tick={{ fill: "#94a3b8", fontSize: 10 }} />
                    <Tooltip
                      cursor={{ stroke: "#475569", strokeWidth: 1, strokeDasharray: "3 3" }}
                      contentStyle={DARK_TOOLTIP_CONTENT_STYLE}
                      labelStyle={DARK_TOOLTIP_LABEL_STYLE}
                      itemStyle={DARK_TOOLTIP_ITEM_STYLE}
                      formatter={(value) => [`${Number(value ?? 0).toLocaleString("ko-KR")}원`, "평가 자산"]}
                    />
                    <Line type="monotone" dataKey="equity" name="평가 자산" stroke="#38bdf8" strokeWidth={2} dot={false} />
                  </LineChart>
                </ResponsiveContainer>
              </div>
            </div>
            <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-4 text-xs">
              <div className="mb-2 font-semibold text-emerald-300">변경안 결과</div>
              <div>수익률: {btResult.candidate.return_pct}% | MDD: {btResult.candidate.mdd_pct}% | 승률: {btResult.candidate.win_rate}%</div>
              <div className="mt-3 h-40">
                <ResponsiveContainer width="100%" height="100%">
                  <LineChart data={btResult.candidate.equity_curve}>
                    <XAxis dataKey="date" hide />
                    <YAxis domain={["auto", "auto"]} tick={{ fill: "#94a3b8", fontSize: 10 }} />
                    <Tooltip
                      cursor={{ stroke: "#475569", strokeWidth: 1, strokeDasharray: "3 3" }}
                      contentStyle={DARK_TOOLTIP_CONTENT_STYLE}
                      labelStyle={DARK_TOOLTIP_LABEL_STYLE}
                      itemStyle={DARK_TOOLTIP_ITEM_STYLE}
                      formatter={(value) => [`${Number(value ?? 0).toLocaleString("ko-KR")}원`, "평가 자산"]}
                    />
                    <Line type="monotone" dataKey="equity" name="평가 자산" stroke="#34d399" strokeWidth={2} dot={false} />
                  </LineChart>
                </ResponsiveContainer>
              </div>
            </div>

            {btResult.split_backtest && (
              <div className="md:col-span-2 rounded-lg border border-amber-500/30 bg-slate-950/70 p-4 text-xs space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-semibold text-amber-300">
                    학습·검증 분리 백테스트 ({btResult.split_backtest.market || "KR"} · {btResult.split_backtest.symbol})
                  </span>
                  <span className="text-[11px] text-slate-400">{btResult.split_backtest.execution_rule}</span>
                </div>
                {!btResult.split_backtest.verifiable ? (
                  <div className="rounded bg-rose-950/40 p-2 text-rose-300">
                    검증 불가 사유: {btResult.split_backtest.insufficient_data_reason}
                  </div>
                ) : (
                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                    <div className="rounded border border-slate-800 bg-slate-900/60 p-3">
                      <div className="font-semibold text-sky-300">
                        학습·조정 기간 ({btResult.split_backtest.train_period.start_date} ~ {btResult.split_backtest.train_period.end_date})
                      </div>
                      <div className="mt-1 text-slate-300">
                        수익률 {btResult.split_backtest.train_period.return_pct}% · MDD {btResult.split_backtest.train_period.max_drawdown_pct}% · 거래 {btResult.split_backtest.train_period.trades}회 · 승률 {btResult.split_backtest.train_period.win_rate_pct}% · 비용 {btResult.split_backtest.train_period.total_cost_paid}
                      </div>
                    </div>
                    <div className="rounded border border-slate-800 bg-slate-900/60 p-3">
                      <div className="font-semibold text-emerald-300">
                        별도 검증 기간 ({btResult.split_backtest.validation_period.start_date} ~ {btResult.split_backtest.validation_period.end_date})
                      </div>
                      <div className="mt-1 text-slate-300">
                        수익률 {btResult.split_backtest.validation_period.return_pct}% · MDD {btResult.split_backtest.validation_period.max_drawdown_pct}% · 거래 {btResult.split_backtest.validation_period.trades}회 · 승률 {btResult.split_backtest.validation_period.win_rate_pct}% · 비용 {btResult.split_backtest.validation_period.total_cost_paid}
                      </div>
                    </div>
                  </div>
                )}
                {Array.isArray(btResult.split_backtest.limitations) && (
                  <ul className="list-disc pl-4 text-[11px] text-slate-400 space-y-0.5">
                    {btResult.split_backtest.limitations.map((lim: string, i: number) => (
                      <li key={i}>{lim}</li>
                    ))}
                  </ul>
                )}
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
};
