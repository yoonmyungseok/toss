import React, { useEffect, useState } from "react";
import { BookOpen, ChevronDown, ChevronUp, Cpu, Pause, Play, Radar, Save, ShieldAlert, Sliders } from "lucide-react";
import { ApiError, api } from "../api/client";
import { EmergencySellModal } from "./EmergencySellModal";
import type { RuntimeConfig, SettingHistoryItem, SettingPreset } from "../types/api";

function getErrorMessage(err: unknown, fallback: string): string {
  return err instanceof Error && err.message ? err.message : fallback;
}

interface Props {
  activeMode: "paper" | "live";
  newBuyEnabled: boolean;
  onRefresh: () => void;
}

type SettingsTabKey = "risk" | "universe" | "ai";

export const ControlAndSettingsTab: React.FC<Props> = ({ activeMode, newBuyEnabled, onRefresh }) => {
  const [config, setConfig] = useState<RuntimeConfig | null>(null);
  const [settingsTab, setSettingsTab] = useState<SettingsTabKey>("risk");
  const [showPolicy, setShowPolicy] = useState<boolean>(false);
  const [presets, setPresets] = useState<SettingPreset[]>([]);
  const [history, setHistory] = useState<SettingHistoryItem[]>([]);
  const [showEmergencyModal, setShowEmergencyModal] = useState(false);
  const [presetName, setPresetName] = useState("");
  const [statusMsg, setStatusMsg] = useState("");
  const [errorMsg, setErrorMsg] = useState("");

  const loadAll = async () => {
    try {
      const [cfg, ps, hist] = await Promise.all([
        api.getSettings(),
        api.getPresets(),
        api.getSettingHistory(),
      ]);
      setConfig(cfg);
      setPresets(ps);
      setHistory(hist);
    } catch (e: unknown) {
      setErrorMsg(getErrorMessage(e, "설정을 불러오는 중 오류가 발생했습니다."));
    }
  };

  useEffect(() => {
    loadAll();
  }, []);

  const handleSave = async () => {
    if (!config) return;
    setErrorMsg("");
    setStatusMsg("");
    try {
      await api.updateSettings(config);
      setStatusMsg("설정이 저장되었습니다.");
      await loadAll();
      onRefresh();
    } catch (e: unknown) {
      const prefix = e instanceof ApiError && e.status === 422 ? "설정 검증 오류 (422): " : "설정 저장 실패: ";
      setErrorMsg(`${prefix}${getErrorMessage(e, "입력값을 확인해주세요.")}`);
    }
  };

  if (!config) {
    return errorMsg ? (
      <div className="rounded-lg border border-rose-500/40 bg-rose-500/10 px-4 py-3 text-xs text-rose-300">
        {errorMsg}
      </div>
    ) : (
      <div className="p-6 text-slate-400">설정을 불러오는 중...</div>
    );
  }

  return (
    <div className="space-y-6">
      {statusMsg && (
        <div className="rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-4 py-2 text-xs text-emerald-300">
          {statusMsg}
        </div>
      )}
      {errorMsg && (
        <div className="flex items-center justify-between gap-3 rounded-lg border border-rose-500/40 bg-rose-500/10 px-4 py-2.5 text-xs text-rose-300">
          <span>{errorMsg}</span>
          <button
            onClick={() => setErrorMsg("")}
            className="shrink-0 text-rose-200 hover:text-white"
          >
            닫기
          </button>
        </div>
      )}

      {/* Remote Control */}
      <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
        <h3 className="mb-4 text-sm font-semibold text-slate-100">
          원격 제어 (대상: {activeMode === "live" ? "실전투자 LIVE" : "모의투자 PAPER"})
        </h3>
        <div className="flex flex-wrap gap-3">
          {newBuyEnabled ? (
            <button
              onClick={async () => {
                setErrorMsg("");
                try {
                  await api.pauseBuying("대시보드 수동 중지");
                  onRefresh();
                } catch (e: any) {
                  setErrorMsg(e?.message || "매수 일시중지 실패");
                }
              }}
              className="flex items-center gap-2 rounded-lg bg-amber-500/20 px-4 py-2 text-xs font-semibold text-amber-300 hover:bg-amber-500/30"
            >
              <Pause className="h-4 w-4" /> 신규 매수 일시중지
            </button>
          ) : (
            <button
              onClick={async () => {
                setErrorMsg("");
                try {
                  await api.resumeBuying();
                  onRefresh();
                } catch (e: any) {
                  setErrorMsg(e?.message || "매수 재개 실패");
                }
              }}
              className="flex items-center gap-2 rounded-lg bg-emerald-500/20 px-4 py-2 text-xs font-semibold text-emerald-300 hover:bg-emerald-500/30"
            >
              <Play className="h-4 w-4" /> 신규 매수 재개
            </button>
          )}

          <button
            onClick={async () => {
              setErrorMsg("");
              setStatusMsg("AI 시장 스캔 및 매매 심사를 실행 중입니다...");
              try {
                await api.runScanNow();
                setStatusMsg("수동 스캔/심사가 완료되었습니다.");
                onRefresh();
              } catch (e: any) {
                setStatusMsg("");
                setErrorMsg(e?.message || "수동 스캔/심사 실행 실패");
              }
            }}
            className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-500"
          >
            지금 스캔 · AI 심사 실행
          </button>

          <button
            onClick={() => setShowEmergencyModal(true)}
            className="flex items-center gap-2 rounded-lg bg-rose-600/90 px-4 py-2 text-xs font-semibold text-white hover:bg-rose-500"
          >
            <ShieldAlert className="h-4 w-4" /> 긴급 전량 매도
          </button>
        </div>
      </div>

      {/* Common Settings & Presets */}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-3">
        <div className="xl:col-span-2 rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
            <h3 className="flex items-center gap-2 text-sm font-semibold text-slate-100">
              <Sliders className="h-4 w-4 text-sky-400" /> 공통 리스크 · 스캔 · AI 설정
            </h3>
            <button
              onClick={handleSave}
              className="flex items-center gap-1.5 rounded-lg bg-sky-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-sky-500"
            >
              <Save className="h-3.5 w-3.5" /> 설정 저장
            </button>
          </div>

          {/* Settings Category Tabs */}
          <div className="mb-4 flex flex-wrap gap-1.5 border-b border-slate-800 pb-3 text-xs">
            {[
              { key: "risk", label: "리스크 · 손익", icon: Sliders },
              { key: "universe", label: "종목 스캔 · 유니버스", icon: Radar },
              { key: "ai", label: "AI · 폴백", icon: Cpu },
            ].map(({ key, label, icon: Icon }) => (
              <button
                key={key}
                onClick={() => setSettingsTab(key as SettingsTabKey)}
                className={`flex items-center gap-1.5 rounded-lg px-3 py-1.5 font-medium transition ${
                  settingsTab === key
                    ? "bg-sky-600 text-white"
                    : "bg-slate-800/80 text-slate-300 hover:bg-slate-800"
                }`}
              >
                <Icon className="h-3.5 w-3.5" /> {label}
              </button>
            ))}
          </div>

          {settingsTab === "risk" && (
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 text-xs">
              <label className="space-y-1">
                <span className="text-slate-400">일일 누적 손실 한도 (%)</span>
                <input
                  type="number"
                  step="0.5"
                  value={config.risk?.daily_loss_limit_pct ?? -5}
                  onChange={(e) =>
                    setConfig({ ...config, risk: { ...config.risk, daily_loss_limit_pct: Number(e.target.value) } })
                  }
                  className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
                />
              </label>
              <label className="space-y-1">
                <span className="text-slate-400">종목당 손절선 (%)</span>
                <input
                  type="number"
                  step="0.5"
                  value={config.risk?.stop_loss_pct ?? -5}
                  onChange={(e) =>
                    setConfig({ ...config, risk: { ...config.risk, stop_loss_pct: Number(e.target.value) } })
                  }
                  className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
                />
              </label>
              <label className="space-y-1">
                <span className="text-slate-400">본절 보호 발동 (%) (0=해제)</span>
                <input
                  type="number"
                  step="0.5"
                  min="0"
                  max="30"
                  value={config.risk?.breakeven_trigger_pct ?? 4.5}
                  onChange={(e) =>
                    setConfig({ ...config, risk: { ...config.risk, breakeven_trigger_pct: Number(e.target.value) } })
                  }
                  className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
                />
              </label>
              <label className="space-y-1">
                <span className="text-slate-400">본절 보호 하단 (%)</span>
                <input
                  type="number"
                  step="0.1"
                  min="0"
                  max="15"
                  value={config.risk?.breakeven_floor_pct ?? 0.6}
                  onChange={(e) =>
                    setConfig({ ...config, risk: { ...config.risk, breakeven_floor_pct: Number(e.target.value) } })
                  }
                  className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
                />
              </label>
              <label className="space-y-1">
                <span className="text-slate-400">트레일링 익절 활성화 (%)</span>
                <input
                  type="number"
                  step="0.5"
                  value={config.risk?.trailing_trigger_pct ?? 7}
                  onChange={(e) =>
                    setConfig({ ...config, risk: { ...config.risk, trailing_trigger_pct: Number(e.target.value) } })
                  }
                  className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
                />
              </label>
              <label className="space-y-1">
                <span className="text-slate-400">트레일링 고점 대비 하락폭 (%)</span>
                <input
                  type="number"
                  step="0.5"
                  value={config.risk?.trailing_drop_pct ?? 2.5}
                  onChange={(e) =>
                    setConfig({ ...config, risk: { ...config.risk, trailing_drop_pct: Number(e.target.value) } })
                  }
                  className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
                />
              </label>
              <label className="space-y-1">
                <span className="text-slate-400">최대 동시 보유 종목 수</span>
                <input
                  type="number"
                  value={config.risk?.max_positions ?? 3}
                  onChange={(e) =>
                    setConfig({ ...config, risk: { ...config.risk, max_positions: Number(e.target.value) } })
                  }
                  className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
                />
              </label>
              <label className="space-y-1">
                <span className="text-slate-400">최대 보유 기간 (일)</span>
                <input
                  type="number"
                  value={config.risk?.max_holding_days ?? 15}
                  onChange={(e) =>
                    setConfig({ ...config, risk: { ...config.risk, max_holding_days: Number(e.target.value) } })
                  }
                  className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
                />
              </label>
              <label className="space-y-1">
                <span className="text-slate-400">최소 현금 유보 비중 (%)</span>
                <input
                  type="number"
                  step="5"
                  value={config.risk?.min_cash_reserve_pct ?? 10}
                  onChange={(e) =>
                    setConfig({ ...config, risk: { ...config.risk, min_cash_reserve_pct: Number(e.target.value) } })
                  }
                  className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
                />
              </label>
            </div>
          )}

          {settingsTab === "universe" && (
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 text-xs">
              <label className="space-y-1">
                <span className="text-slate-400">거래대금 상위 스캔 종목 수</span>
                <input
                  type="number"
                  value={config.universe?.scan_top_volume_count ?? 15}
                  onChange={(e) =>
                    setConfig({
                      ...config,
                      universe: { ...config.universe, scan_top_volume_count: Number(e.target.value) },
                    })
                  }
                  className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
                />
              </label>
              <label className="space-y-1">
                <span className="text-slate-400">등락률 상위 스캔 종목 수</span>
                <input
                  type="number"
                  value={config.universe?.scan_top_surge_count ?? 10}
                  onChange={(e) =>
                    setConfig({
                      ...config,
                      universe: { ...config.universe, scan_top_surge_count: Number(e.target.value) },
                    })
                  }
                  className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
                />
              </label>
              <label className="space-y-1 sm:col-span-2">
                <span className="text-slate-400">최소 일 거래대금 (원)</span>
                <input
                  type="number"
                  step="1000000000"
                  value={config.universe?.min_trading_value_krw ?? 5000000000}
                  onChange={(e) =>
                    setConfig({
                      ...config,
                      universe: { ...config.universe, min_trading_value_krw: Number(e.target.value) },
                    })
                  }
                  className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
                />
              </label>
              <label className="space-y-1">
                <span className="text-slate-400">최소 정량 점수 (0~100)</span>
                <input
                  type="number"
                  step="1"
                  min="0"
                  max="100"
                  value={config.universe?.min_alpha_score ?? 50}
                  onChange={(e) =>
                    setConfig({
                      ...config,
                      universe: { ...config.universe, min_alpha_score: Number(e.target.value) },
                    })
                  }
                  className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
                />
              </label>
              <label className="space-y-1">
                <span className="text-slate-400">장중 추격 급등 상한 (%, 0=비활성)</span>
                <input
                  type="number"
                  step="0.5"
                  min="0"
                  max="50"
                  value={config.universe?.max_intraday_gap_pct ?? 4}
                  onChange={(e) =>
                    setConfig({
                      ...config,
                      universe: { ...config.universe, max_intraday_gap_pct: Number(e.target.value) },
                    })
                  }
                  className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
                />
              </label>
              <label className="flex items-center gap-2 rounded-lg border border-slate-800 bg-slate-950/60 px-3 py-2.5 text-slate-200">
                <input
                  type="checkbox"
                  checked={config.universe?.block_overheated ?? true}
                  onChange={(e) =>
                    setConfig({
                      ...config,
                      universe: { ...config.universe, block_overheated: e.target.checked },
                    })
                  }
                />
                <span>단기 과열(RSI·이격도 초과) 종목 차단</span>
              </label>
              <label className="flex items-center gap-2 rounded-lg border border-slate-800 bg-slate-950/60 px-3 py-2.5 text-slate-200">
                <input
                  type="checkbox"
                  checked={config.universe?.include_etf ?? true}
                  onChange={(e) =>
                    setConfig({
                      ...config,
                      universe: { ...config.universe, include_etf: e.target.checked },
                    })
                  }
                />
                <span>ETF 종목 스캔 포함</span>
              </label>
              <label className="flex items-center gap-2 rounded-lg border border-slate-800 bg-slate-950/60 px-3 py-2.5 text-slate-200">
                <input
                  type="checkbox"
                  checked={config.universe?.exclude_managed ?? true}
                  onChange={(e) =>
                    setConfig({
                      ...config,
                      universe: { ...config.universe, exclude_managed: e.target.checked },
                    })
                  }
                />
                <span>관리종목 · 투자주의 제외</span>
              </label>
            </div>
          )}

          {settingsTab === "ai" && (
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 text-xs">
              <label className="space-y-1">
                <span className="text-slate-400">AI 최소 매수 신뢰도 (0~1)</span>
                <input
                  type="number"
                  step="0.05"
                  min="0"
                  max="1"
                  value={config.ai?.min_buy_confidence ?? 0.65}
                  onChange={(e) =>
                    setConfig({ ...config, ai: { ...config.ai, min_buy_confidence: Number(e.target.value) } })
                  }
                  className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
                />
              </label>
              <label className="space-y-1">
                <span className="text-slate-400">1차 스크리닝 AI</span>
                <select
                  value={config.ai?.primary_screener ?? "gemini"}
                  onChange={(e) =>
                    setConfig({ ...config, ai: { ...config.ai, primary_screener: e.target.value } })
                  }
                  className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
                >
                  <option value="gemini">Gemini (후보 스크리닝)</option>
                </select>
              </label>
              <label className="space-y-1">
                <span className="text-slate-400">최종 의사결정 AI</span>
                <select
                  value={config.ai?.primary_decision ?? "gemini"}
                  onChange={(e) =>
                    setConfig({ ...config, ai: { ...config.ai, primary_decision: e.target.value } })
                  }
                  className="w-full rounded border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
                >
                  <option value="gemini">Gemini (일봉·공시·뉴스)</option>
                </select>
              </label>
              <div className="space-y-2">
                <label className="flex items-center gap-2 rounded-lg border border-slate-800 bg-slate-950/60 px-3 py-2 text-slate-200">
                  <input
                    type="checkbox"
                    checked={config.ai?.enable_fallback ?? true}
                    onChange={(e) =>
                      setConfig({ ...config, ai: { ...config.ai, enable_fallback: e.target.checked } })
                    }
                  />
                  <span>AI 장애 시 자동 폴백 허용</span>
                </label>
              </div>
            </div>
          )}
        </div>

        {/* Presets & History */}
        <div className="space-y-4 rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          <h3 className="text-sm font-semibold text-slate-100">프리셋 적용 및 저장</h3>
          <div className="space-y-2">
            {presets.map((p) => (
              <div key={p.id} className="flex items-center justify-between rounded-lg border border-slate-800 bg-slate-950/60 p-2.5 text-xs">
                <div>
                  <div className="font-semibold text-slate-200">{p.name}</div>
                  <div className="text-[11px] text-slate-400">{p.description}</div>
                </div>
                <button
                  onClick={async () => {
                    setErrorMsg("");
                    setStatusMsg("");
                    try {
                      await api.applyPreset(p.name);
                      setStatusMsg(`프리셋 '${p.name}' 적용 완료`);
                      await loadAll();
                      onRefresh();
                    } catch (e: any) {
                      setErrorMsg(e?.message || "프리셋 적용 실패");
                    }
                  }}
                  className="rounded bg-slate-800 px-2.5 py-1 text-[11px] text-sky-300 hover:bg-slate-700"
                >
                  적용
                </button>
              </div>
            ))}
          </div>

          <div className="flex gap-2 pt-2">
            <input
              value={presetName}
              onChange={(e) => setPresetName(e.target.value)}
              placeholder="새 프리셋 이름..."
              className="flex-1 rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-slate-100"
            />
            <button
              onClick={async () => {
                if (!presetName.trim()) return;
                setErrorMsg("");
                setStatusMsg("");
                try {
                  await api.savePreset(presetName.trim(), "사용자 저장 프리셋", config);
                  setStatusMsg(`프리셋 '${presetName.trim()}' 저장 완료`);
                  setPresetName("");
                  await loadAll();
                } catch (e: any) {
                  const prefix =
                    e instanceof ApiError && e.status === 422 ? "프리셋 검증 오류 (422): " : "프리셋 저장 실패: ";
                  setErrorMsg(`${prefix}${e?.message || "입력값을 확인해주세요."}`);
                }
              }}
              className="rounded bg-indigo-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-indigo-500"
            >
              저장
            </button>
          </div>

          <div className="pt-2">
            <h4 className="mb-2 text-xs font-semibold text-slate-400">최근 설정 변경 이력</h4>
            <div className="max-h-36 overflow-y-auto space-y-1 text-[11px] text-slate-400">
              {history.map((h) => (
                <div key={h.id} className="rounded bg-slate-950/50 px-2 py-1">
                  {new Date(h.changed_at).toLocaleString("ko-KR")} {h.preset_name ? `(${h.preset_name})` : ""}
                </div>
              ))}
            </div>
          </div>
        </div>
      </div>

      {/* Strategy Policy SSOT Accordion */}
      <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
        <button
          onClick={() => setShowPolicy((v) => !v)}
          className="flex w-full items-center justify-between text-left text-sm font-semibold text-slate-100"
        >
          <span className="flex items-center gap-2">
            <BookOpen className="h-4 w-4 text-indigo-400" /> 핵심 전략 정책 요약 (Strategy Policy SSOT)
          </span>
          <span className="flex items-center gap-1 text-xs text-slate-400">
            {showPolicy ? (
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

        {showPolicy && (
          <div className="mt-4 grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-4 text-xs">
            <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-3">
              <div className="font-semibold text-rose-300">서킷브레이커 & 손절</div>
              <p className="mt-1.5 leading-relaxed text-slate-400">
                일일 누적 손실 {config.risk?.daily_loss_limit_pct}% 도달 시 신규 매수 자동 차단. 종목당{" "}
                {config.risk?.stop_loss_pct}% 이하 하락 시 즉시 손절.
              </p>
            </div>
            <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-3">
              <div className="font-semibold text-emerald-300">본절 보호 & 트레일링 익절</div>
              <p className="mt-1.5 leading-relaxed text-slate-400">
                고점 +{config.risk?.breakeven_trigger_pct ?? 4.5}% 도달 시 본절 하단 +
                {config.risk?.breakeven_floor_pct ?? 0.6}% 보호 활성화, 고점 +{config.risk?.trailing_trigger_pct}% 도달 시
                트레일링 활성화 후 고점 대비 -{config.risk?.trailing_drop_pct}% 하락 시 자동 익절 청산.
              </p>
            </div>
            <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-3">
              <div className="font-semibold text-sky-300">유니버스 스캔 기준</div>
              <p className="mt-1.5 leading-relaxed text-slate-400">
                거래대금 상위 {config.universe?.scan_top_volume_count ?? 15}개 · 급등 상위{" "}
                {config.universe?.scan_top_surge_count ?? 10}개 스캔, 최소 거래대금{" "}
                {Math.round((config.universe?.min_trading_value_krw ?? 5000000000) / 100000000).toLocaleString()}억원.
              </p>
            </div>
            <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-3">
              <div className="font-semibold text-indigo-300">AI 3중 파이프라인</div>
              <p className="mt-1.5 leading-relaxed text-slate-400">
                {config.ai?.primary_screener?.toUpperCase()} 1차 스크리닝 → {config.ai?.primary_decision?.toUpperCase()}{" "}
                최종 심사 (최소 신뢰도 {config.ai?.min_buy_confidence}), 장 마감 후 AI 보고서 작성.
              </p>
            </div>
          </div>
        )}
      </div>

      <EmergencySellModal
        open={showEmergencyModal}
        activeMode={activeMode}
        onClose={() => setShowEmergencyModal(false)}
        onSuccess={(msg) => {
          setStatusMsg(msg);
          onRefresh();
        }}
      />
    </div>
  );
};
