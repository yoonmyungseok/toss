import React, { Suspense, lazy, useCallback, useEffect, useState } from "react";
import { AlertTriangle, BarChart3, FileText, Pause, Play, RefreshCw, Settings2, ShieldAlert, Terminal } from "lucide-react";
import tossSecuritiesIcon from "./assets/toss-securities-icon.png";
import { api } from "./api/client";
import { EmergencySellModal } from "./components/EmergencySellModal";
import type { DashboardOverview, IntegrationStatus } from "./types/api";

const LiveMonitorTab = lazy(() =>
  import("./components/LiveMonitorTab").then((m) => ({ default: m.LiveMonitorTab }))
);
const ControlAndSettingsTab = lazy(() =>
  import("./components/ControlAndSettingsTab").then((m) => ({ default: m.ControlAndSettingsTab }))
);
const AnalyticsAndBacktestTab = lazy(() =>
  import("./components/AnalyticsAndBacktestTab").then((m) => ({ default: m.AnalyticsAndBacktestTab }))
);
const ReportsTab = lazy(() =>
  import("./components/ReportsTab").then((m) => ({ default: m.ReportsTab }))
);

function getErrorMessage(err: unknown, fallback: string): string {
  return err instanceof Error && err.message ? err.message : fallback;
}

type TabKey = "live" | "control" | "analytics" | "reports";
const POLL_INTERVAL_SEC = 8;

export default function App() {
  const [tab, setTab] = useState<TabKey>("live");
  const [viewMode, setViewMode] = useState<"paper" | "live">("paper");
  const [overview, setOverview] = useState<DashboardOverview | null>(null);
  const [error, setError] = useState<string>("");
  const [notice, setNotice] = useState<string>("");
  const [secondsLeft, setSecondsLeft] = useState<number>(POLL_INTERVAL_SEC);
  const [lastSyncedAt, setLastSyncedAt] = useState<number | null>(null);
  const [secondsSinceSync, setSecondsSinceSync] = useState<number>(0);
  const [showEmergencyModal, setShowEmergencyModal] = useState(false);

  const fetchOverview = useCallback(
    async (targetMode?: "paper" | "live") => {
      try {
        const m = targetMode || viewMode;
        const res = await api.getOverview(m);
        setOverview(res);
        setError("");
        setLastSyncedAt(Date.now());
        setSecondsSinceSync(0);
        setSecondsLeft(POLL_INTERVAL_SEC);
      } catch (e: unknown) {
        setError(getErrorMessage(e, "백엔드 연결 오류"));
      }
    },
    [viewMode]
  );

  useEffect(() => {
    fetchOverview();
  }, [fetchOverview]);

  useEffect(() => {
    const ticker = setInterval(() => {
      setSecondsLeft((prev) => {
        if (prev <= 1) {
          fetchOverview();
          return POLL_INTERVAL_SEC;
        }
        return prev - 1;
      });
      if (lastSyncedAt) {
        setSecondsSinceSync(Math.max(0, Math.floor((Date.now() - lastSyncedAt) / 1000)));
      }
    }, 1000);
    return () => clearInterval(ticker);
  }, [fetchOverview, lastSyncedAt]);

  const liveBlocked = overview?.live_trading_blocked ?? true;

  const handleModeSwitch = async (nextMode: "paper" | "live") => {
    if (nextMode === "live" && liveBlocked) {
      setError("초기 모의 운용 범위에서는 실거래(Live) 전환 및 실주문 API 호출이 구조적으로 차단되어 있습니다.");
      return;
    }
    try {
      setViewMode(nextMode);
      await api.switchMode(nextMode);
      await fetchOverview(nextMode);
    } catch (e: unknown) {
      setError(getErrorMessage(e, "모드 전환 차단"));
      setViewMode("paper");
    }
  };

  const newBuyEnabled = overview?.safety?.new_buy_allowed ?? true;

  const handleToggleBuying = async () => {
    try {
      if (newBuyEnabled) {
        await api.pauseBuying("대시보드 헤더 수동 중지");
        setNotice("신규 매수가 일시중지되었습니다.");
      } else {
        await api.resumeBuying();
        setNotice("신규 매수가 재개되었습니다.");
      }
      await fetchOverview();
    } catch (e: unknown) {
      setError(getErrorMessage(e, "매수 상태 변경 실패"));
    }
  };

  const integrationIssues = (
    [
      { key: "opendart", label: "OpenDART", status: overview?.integration_health?.opendart },
      { key: "telegram", label: "Telegram", status: overview?.integration_health?.telegram },
      { key: "ollama", label: "Ollama", status: overview?.integration_health?.ollama },
    ] as Array<{ key: string; label: string; status: IntegrationStatus | undefined }>
  ).filter(
    (item): item is { key: string; label: string; status: IntegrationStatus } =>
      Boolean(item.status && item.status.configured && !item.status.ok)
  );

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100">
      {/* Top Header */}
      <header className="sticky top-0 z-30 border-b border-slate-800 bg-slate-950/90 backdrop-blur">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-3 px-4 py-3">
          <div className="flex items-center gap-3">
            <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-white/5 p-1.5 ring-1 ring-white/10">
              <img
                src={tossSecuritiesIcon}
                alt="토스증권"
                className="h-full w-full object-contain"
              />
            </div>
            <div>
              <h1 className="text-sm font-bold text-white">토스증권 국내 주식 모의 스윙 관제센터</h1>
              <p className="text-[11px] text-slate-400">
                국내 정규장 정량 스윙 · Gemini 설명 전용 · 실주문 구조적 차단(모의 운용)
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {/* Paper / Live Mode Switch */}
            <div className="flex rounded-lg border border-slate-800 bg-slate-900 p-0.5 text-xs">
              <button
                onClick={() => handleModeSwitch("paper")}
                className={`rounded-md px-3 py-1 font-semibold transition ${
                  viewMode === "paper" ? "bg-sky-600 text-white" : "text-slate-400 hover:text-slate-200"
                }`}
              >
                모의투자 (Paper)
              </button>
              <button
                onClick={() => handleModeSwitch("live")}
                disabled={liveBlocked}
                title={liveBlocked ? "초기 모의 운용 범위에서는 실주문이 구조적으로 차단됩니다." : "실전투자 전환"}
                className={`rounded-md px-3 py-1 font-semibold transition ${
                  liveBlocked
                    ? "cursor-not-allowed text-slate-600"
                    : viewMode === "live"
                    ? "bg-rose-600 text-white"
                    : "text-slate-400 hover:text-slate-200"
                }`}
              >
                {liveBlocked ? "실전 차단됨" : "실전투자 (Live)"}
              </button>
            </div>

            {/* Always-accessible Remote Controls */}
            <button
              onClick={handleToggleBuying}
              className={`flex items-center gap-1 rounded-lg px-2.5 py-1.5 text-xs font-semibold transition ${
                newBuyEnabled
                  ? "bg-amber-500/20 text-amber-300 hover:bg-amber-500/30"
                  : "bg-emerald-500/20 text-emerald-300 hover:bg-emerald-500/30"
              }`}
              title={newBuyEnabled ? "신규 매수 일시중지" : "신규 매수 재개"}
            >
              {newBuyEnabled ? (
                <>
                  <Pause className="h-3.5 w-3.5" /> 매수 중지
                </>
              ) : (
                <>
                  <Play className="h-3.5 w-3.5" /> 매수 재개
                </>
              )}
            </button>

            <button
              onClick={() => setShowEmergencyModal(true)}
              className="flex items-center gap-1 rounded-lg bg-rose-600/90 px-2.5 py-1.5 text-xs font-semibold text-white hover:bg-rose-500"
              title={`${viewMode.toUpperCase()} 보유 종목 긴급 전량 매도`}
            >
              <ShieldAlert className="h-3.5 w-3.5" /> 긴급 전량 매도
            </button>

            <span className="hidden sm:inline-flex items-center rounded-lg border border-slate-800 bg-slate-900/80 px-2.5 py-1.5 text-[11px] text-slate-400">
              {secondsLeft}s · {lastSyncedAt ? `${secondsSinceSync}초 전 갱신` : "동기화 대기"}
            </span>

            <button
              onClick={() => fetchOverview()}
              className="flex items-center gap-1 rounded-lg border border-slate-800 bg-slate-900 px-3 py-1.5 text-xs text-slate-300 hover:bg-slate-800"
            >
              <RefreshCw className="h-3.5 w-3.5" /> 새로고침
            </button>
          </div>
        </div>

        {/* Navigation Tabs */}
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-2 px-4 pb-2 text-xs">
          <div className="flex gap-1">
            {[
              { key: "live", label: "실시간 관제", icon: Terminal },
              { key: "control", label: "원격 제어 · 설정", icon: Settings2 },
              { key: "analytics", label: "전략 분석 · 백테스트", icon: BarChart3 },
              { key: "reports", label: "AI 보고서 (Ollama)", icon: FileText },
            ].map(({ key, label, icon: Icon }) => (
              <button
                key={key}
                onClick={() => setTab(key as TabKey)}
                className={`flex items-center gap-1.5 rounded-lg px-3 py-1.5 font-medium transition ${
                  tab === key
                    ? "bg-slate-800 text-white"
                    : "text-slate-400 hover:bg-slate-900 hover:text-slate-200"
                }`}
              >
                <Icon className="h-3.5 w-3.5" /> {label}
              </button>
            ))}
          </div>

          {integrationIssues.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5">
              {integrationIssues.map(({ key, label, status }) => (
                <span
                  key={key}
                  title={status.last_error || `${label} 연동 오류`}
                  className="inline-flex items-center gap-1 rounded-full border border-rose-500/40 bg-rose-500/15 px-2.5 py-0.5 text-[11px] font-medium text-rose-300"
                >
                  <AlertTriangle className="h-3 w-3 text-rose-400" />
                  {label} 오류{status.last_error ? `: ${status.last_error}` : ""}
                </span>
              ))}
            </div>
          )}
        </div>
      </header>

      <main className="mx-auto max-w-7xl px-4 py-5">
        {notice && (
          <div className="mb-4 flex items-center justify-between rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-4 py-2 text-xs text-emerald-300">
            <span>{notice}</span>
            <button onClick={() => setNotice("")} className="text-emerald-200 hover:text-white">
              닫기
            </button>
          </div>
        )}
        {error && (
          <div className="mb-4 rounded-lg border border-rose-500/40 bg-rose-500/10 px-4 py-2 text-xs text-rose-300">
            {error}
          </div>
        )}

        <Suspense
          fallback={
            <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-8 text-center text-xs text-slate-400">
              탭 화면을 불러오는 중입니다...
            </div>
          }
        >
          {tab === "live" && <LiveMonitorTab data={overview} onRefresh={() => fetchOverview()} />}
          {tab === "control" && (
            <ControlAndSettingsTab
              activeMode={viewMode}
              newBuyEnabled={newBuyEnabled}
              onRefresh={() => fetchOverview()}
            />
          )}
          {tab === "analytics" && <AnalyticsAndBacktestTab activeMode={viewMode} />}
          {tab === "reports" && <ReportsTab />}
        </Suspense>
      </main>

      <EmergencySellModal
        open={showEmergencyModal}
        activeMode={viewMode}
        onClose={() => setShowEmergencyModal(false)}
        onSuccess={(msg) => {
          setNotice(msg);
          fetchOverview();
        }}
      />
    </div>
  );
}
