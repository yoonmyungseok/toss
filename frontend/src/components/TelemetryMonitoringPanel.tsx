import React from "react";
import { Brain, Clock, Cpu, Zap } from "lucide-react";

interface TelemetryModelStat {
  model: string;
  calls: number;
  success: number;
  errors: number;
  tokens: number;
  avg_latency_ms: number;
  daily_limit: number;
  usage_pct: number;
}

interface TelemetryOpStat {
  operation: string;
  calls: number;
  errors: number;
  avg_latency_ms: number;
}

interface TelemetryRecentEvent {
  operation: string;
  model: string;
  success: boolean;
  latency_ms: number;
  error_message: string;
  time_kst: string;
}

interface QuotaResetInfo {
  tz_label: string;
  label: string;
  remaining_text: string;
}

export interface ProviderTelemetry {
  calls: number;
  today_calls: number;
  today_success: number;
  today_errors: number;
  today_fallbacks: number;
  today_prompt_tokens: number;
  today_completion_tokens: number;
  today_tokens: number;
  daily_limit: number;
  daily_token_limit: number;
  usage_pct: number;
  token_usage_pct: number;
  success_rate_pct: number;
  rate_limit_429: number;
  errors: number;
  fallbacks: number;
  avg_latency_ms: number;
  today_avg_latency_ms: number;
  recent_latency_ms: number;
  max_latency_ms: number;
  total_tokens: number;
  calls_last_1m: number;
  calls_last_1s: number;
  configured: boolean;
  online: boolean;
  primary_model: string;
  endpoint: string;
  timeout_s: number;
  quota_reset: QuotaResetInfo | null;
  top_error: string;
  recent_event: TelemetryRecentEvent | null;
  models: TelemetryModelStat[];
  operations: TelemetryOpStat[];
}

interface Props {
  telemetry: Record<string, ProviderTelemetry>;
  referenceDate?: string;
}

const DEFAULT_PROVIDER = (primaryModel: string, dailyLimit = 0, dailyTokenLimit = 0): ProviderTelemetry => ({
  calls: 0,
  today_calls: 0,
  today_success: 0,
  today_errors: 0,
  today_fallbacks: 0,
  today_prompt_tokens: 0,
  today_completion_tokens: 0,
  today_tokens: 0,
  daily_limit: dailyLimit,
  daily_token_limit: dailyTokenLimit,
  usage_pct: 0,
  token_usage_pct: 0,
  success_rate_pct: 100,
  rate_limit_429: 0,
  errors: 0,
  fallbacks: 0,
  avg_latency_ms: 0,
  today_avg_latency_ms: 0,
  recent_latency_ms: 0,
  max_latency_ms: 0,
  total_tokens: 0,
  calls_last_1m: 0,
  calls_last_1s: 0,
  configured: false,
  online: false,
  primary_model: primaryModel,
  endpoint: "",
  timeout_s: 20,
  quota_reset: null,
  top_error: "",
  recent_event: null,
  models: [{ model: primaryModel, calls: 0, success: 0, errors: 0, tokens: 0, avg_latency_ms: 0, daily_limit: dailyLimit, usage_pct: 0 }],
  operations: [],
});

const fmtNum = (n: number) => Math.round(n || 0).toLocaleString("ko-KR");
const fmtSec = (ms: number) => `${((ms || 0) / 1000).toFixed(2)}s`;

const opLabel = (op: string): string => {
  const map: Record<string, string> = {
    screen_candidates: "후보 종목 스크리닝",
    decide_trade: "최종 매매 의사결정",
    daily_quant_report: "일일 퀀트 보고서",
    stock_24h_report: "24h 종목 분석 보고서",
    report: "AI 보고서 생성",
    get_quote: "실시간 시세 조회",
    get_balance: "계좌 잔고 조회",
    get_positions: "보유 포지션 조회",
    place_order: "주문 실행",
    inference: "AI 추론",
  };
  return map[op] || op;
};

const barColor = (pct: number, defaultColor = "bg-sky-400") => {
  if (pct >= 80) return "bg-rose-500";
  if (pct >= 50) return "bg-amber-400";
  return defaultColor;
};

const formatRecentEvent = (ev: TelemetryRecentEvent | null): string => {
  if (!ev) return "기록 없음";
  const status = ev.success ? "성공" : "실패";
  return `${opLabel(ev.operation)} · ${status} (${fmtSec(ev.latency_ms)})`;
};

export const TelemetryMonitoringPanel: React.FC<Props> = ({ telemetry, referenceDate }) => {
  const toss = telemetry.toss || DEFAULT_PROVIDER("open-api", 0, 0);
  const gemini = telemetry.gemini || DEFAULT_PROVIDER("gemini-2.5-flash", 1000, 0);
  const ollama = telemetry.ollama || DEFAULT_PROVIDER("qwen3.5:9b", 0, 0);
  const refDate = referenceDate || new Date().toISOString().slice(0, 10);

  return (
    <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
      {/* Left Large Panel: API 일일 사용량 & 쿼터 모니터링 (Toss Open API + Gemini AI) */}
      <div className="flex flex-col gap-3 rounded-xl border border-slate-800 bg-slate-900/70 p-4">
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div>
            <h3 className="flex items-center gap-1.5 text-sm font-semibold text-slate-100">
              <Zap className="h-4 w-4 text-amber-400" /> API 일일 사용량 &amp; 쿼터 모니터링
            </h3>
            <p className="mt-0.5 text-[11px] text-slate-400">
              실제 응답 한도 기준 실시간 REST 및 AI API 누적 호출 현황
            </p>
          </div>
          <span className="rounded-full border border-slate-700 bg-slate-950/80 px-2.5 py-0.5 text-[11px] text-slate-300">
            {refDate} 기준
          </span>
        </div>

        {/* Subcard 1: 토스증권 Open API */}
        <div className="rounded-xl border border-slate-800 bg-slate-950/60 p-3.5 text-xs">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 font-semibold text-slate-100">
              <span className="h-2.5 w-2.5 rounded-full bg-sky-400 shadow-[0_0_8px_rgba(56,189,248,0.6)]" />
              토스증권 Open API
            </div>
            {!toss.configured ? (
              <span className="rounded-md border border-slate-700 bg-slate-900 px-2 py-0.5 text-[11px] font-medium text-slate-400">
                미설정 (모의투자)
              </span>
            ) : toss.rate_limit_429 > 0 ? (
              <span className="rounded-md bg-amber-500/20 px-2 py-0.5 text-[11px] font-semibold text-amber-300">
                429 주의 ({toss.rate_limit_429}회)
              </span>
            ) : toss.today_errors > 0 ? (
              <span className="rounded-md bg-rose-500/20 px-2 py-0.5 text-[11px] font-semibold text-rose-300">
                오류 {toss.today_errors}건
              </span>
            ) : (
              <span className="rounded-md bg-emerald-500/20 px-2 py-0.5 text-[11px] font-semibold text-emerald-300">
                정상
              </span>
            )}
          </div>

          <div className="mt-2.5 text-[11px] text-slate-400">오늘 누적 호출</div>
          <div className="mt-0.5 flex items-baseline gap-1.5">
            <span className="text-2xl font-bold tracking-tight text-slate-100">{fmtNum(toss.today_calls)}</span>
            <span className="text-xs text-slate-400">회</span>
            <span className="ml-auto text-[11px] text-slate-500">전체 누적 {fmtNum(toss.calls)}회</span>
          </div>

          <div className="mt-3 space-y-1.5 border-t border-slate-800/80 pt-2.5 text-[11px]">
            <div className="flex justify-between">
              <span className="text-slate-400">실시간 호출 빈도</span>
              <span className="font-medium text-emerald-400">
                초당: {toss.calls_last_1s}회 / 분당: {toss.calls_last_1m}회
              </span>
            </div>
            <div className="flex justify-between">
              <span className="text-slate-400">오류 / 429 제한</span>
              <span className={toss.today_errors > 0 || toss.rate_limit_429 > 0 ? "font-medium text-amber-300" : "text-slate-200"}>
                {toss.today_errors} / 429: {toss.rate_limit_429}회
              </span>
            </div>
            <div className="flex justify-between">
              <span className="text-slate-400">평균 / 최근 지연</span>
              <span className="text-slate-200">
                {fmtSec(toss.today_avg_latency_ms)} / {fmtSec(toss.recent_latency_ms)}
              </span>
            </div>
            <div className="flex justify-between gap-2">
              <span className="shrink-0 text-slate-400">최근 요청</span>
              <span className="truncate text-slate-200">{formatRecentEvent(toss.recent_event)}</span>
            </div>
          </div>
        </div>

        {/* Subcard 2: Gemini AI */}
        <div className="rounded-xl border border-slate-800 bg-slate-950/60 p-3.5 text-xs">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 font-semibold text-slate-100">
              <span className="h-2.5 w-2.5 rounded-full bg-purple-400 shadow-[0_0_8px_rgba(192,132,252,0.6)]" />
              Gemini AI (최종 매매 의사결정)
            </div>
            {!gemini.configured ? (
              <span className="rounded-md border border-slate-700 bg-slate-900 px-2 py-0.5 text-[11px] font-medium text-slate-400">
                API 키 미설정
              </span>
            ) : gemini.rate_limit_429 > 0 ? (
              <span className="rounded-md bg-rose-500/20 px-2 py-0.5 text-[11px] font-semibold text-rose-300">
                429 주의 ({gemini.rate_limit_429}회)
              </span>
            ) : (
              <span className="rounded-md bg-purple-500/20 px-2 py-0.5 text-[11px] font-semibold text-purple-300">
                {gemini.usage_pct}% 소진
              </span>
            )}
          </div>

          <div className="mt-2.5 flex items-center justify-between text-[11px]">
            <span className="text-slate-400">일일 유효 사용량 (구글 콘솔 RPD)</span>
            <span className="font-semibold text-slate-200">
              {fmtNum(gemini.today_calls)} / {fmtNum(gemini.daily_limit)}회
            </span>
          </div>
          <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-slate-800">
            <div
              className={`h-full rounded-full transition-all ${barColor(gemini.usage_pct, "bg-purple-400")}`}
              style={{ width: `${Math.min(100, gemini.usage_pct)}%` }}
            />
          </div>

          {/* Per-model breakdown */}
          <div className="mt-2.5 space-y-1.5">
            {(gemini.models || []).map((m) => (
              <div key={m.model} className="rounded-lg border border-slate-800/80 bg-slate-900/70 px-2.5 py-2">
                <div className="flex items-center justify-between text-[11px]">
                  <span className="flex items-center gap-1 font-medium text-amber-300">
                    <Zap className="h-3 w-3" /> {m.model}
                  </span>
                  <span className="text-slate-300">
                    {fmtNum(m.calls)} / {fmtNum(m.daily_limit || 1000)}회 ({m.usage_pct}%)
                  </span>
                </div>
                <div className="mt-1 h-1 w-full overflow-hidden rounded-full bg-slate-800">
                  <div
                    className={`h-full rounded-full ${barColor(m.usage_pct, "bg-purple-400")}`}
                    style={{ width: `${Math.min(100, m.usage_pct)}%` }}
                  />
                </div>
              </div>
            ))}
          </div>

          <div className="mt-3 space-y-1.5 border-t border-slate-800/80 pt-2.5 text-[11px]">
            <div className="flex justify-between">
              <span className="text-slate-400">성공 / 실패 · 폴백</span>
              <span className="text-slate-200">
                <span className="text-emerald-400">{gemini.today_success}</span> / {gemini.today_errors} · 폴백 {gemini.today_fallbacks}회
              </span>
            </div>
            <div className="flex justify-between">
              <span className="text-slate-400">토큰 (입력 / 출력)</span>
              <span className="text-slate-200">
                {fmtNum(gemini.today_prompt_tokens)} / {fmtNum(gemini.today_completion_tokens)} tok
              </span>
            </div>
            <div className="flex justify-between">
              <span className="text-slate-400">429 제한 / 평균 지연</span>
              <span className="text-slate-200">
                429: {gemini.rate_limit_429}회 · {fmtSec(gemini.today_avg_latency_ms)}
              </span>
            </div>
            {gemini.quota_reset && (
              <div className="flex justify-between">
                <span className="text-slate-400">쿼터 리셋({gemini.quota_reset.tz_label})</span>
                <span className="text-slate-200">
                  {gemini.quota_reset.label} ({gemini.quota_reset.remaining_text})
                </span>
              </div>
            )}
            <div className="flex justify-between gap-2">
              <span className="shrink-0 text-slate-400">최근 이벤트</span>
              <span className="truncate text-slate-200">{formatRecentEvent(gemini.recent_event)}</span>
            </div>
          </div>
        </div>
      </div>

      {/* Right Column: Ollama */}
      <div className="flex flex-col gap-4">
        {/* 공용 로컬 LLM 일일 사용량 및 모니터링 */}
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div>
              <h3 className="flex items-center gap-1.5 text-sm font-semibold text-slate-100">
                <Brain className="h-4 w-4 text-pink-400" /> 공용 로컬 LLM 일일 사용량 및 모니터링
              </h3>
              <p className="mt-0.5 text-[11px] text-slate-400">
                보고서 전용 Ollama 가용 상태 · 일일 추론 누적 · 지연시간
              </p>
            </div>
            <div className="flex items-center gap-1.5">
              <span
                className={`flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-[11px] font-medium ${
                  ollama.online
                    ? "border-emerald-500/40 bg-emerald-500/15 text-emerald-300"
                    : "border-rose-500/40 bg-rose-500/15 text-rose-300"
                }`}
              >
                <span className={`h-1.5 w-1.5 rounded-full ${ollama.online ? "bg-emerald-400" : "bg-rose-400"}`} />
                {ollama.online ? "Ollama 온라인" : "Ollama 오프라인"}
              </span>
              <span className="rounded-full border border-slate-700 bg-slate-950/80 px-2.5 py-0.5 text-[11px] text-slate-300">
                {refDate} 기준
              </span>
            </div>
          </div>

          <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-2">
            {/* Ollama Engine & Inference */}
            <div className="rounded-xl border border-slate-800 bg-slate-950/60 p-3 text-xs">
              <div className="flex items-center justify-between gap-1.5">
                <span className="flex items-center gap-1.5 font-semibold text-slate-200">
                  <Cpu className="h-3.5 w-3.5 text-sky-400" /> Ollama 엔진 · 추론
                </span>
                <div className="flex items-center gap-1">
                  <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] text-slate-300">보고서 전용</span>
                  <span className="rounded bg-emerald-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-300">
                    {ollama.success_rate_pct.toFixed(1)}% 성공
                  </span>
                </div>
              </div>

              <div className="mt-2.5 flex items-baseline justify-between">
                <span className="text-sm font-bold text-slate-100">{ollama.primary_model}</span>
                <span className="text-lg font-bold text-slate-100">
                  {fmtNum(ollama.today_calls)} <span className="text-xs font-normal text-slate-400">회</span>
                </span>
              </div>
              <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-slate-800">
                <div
                  className="h-full rounded-full bg-emerald-400"
                  style={{ width: `${ollama.today_calls > 0 ? ollama.success_rate_pct : 0}%` }}
                />
              </div>

              <div className="mt-3 space-y-1.5 border-t border-slate-800/80 pt-2.5 text-[11px]">
                <div className="flex justify-between">
                  <span className="text-slate-400">성공 / 실패</span>
                  <span className="text-slate-200">
                    {ollama.today_success}회 / {ollama.today_errors}회
                  </span>
                </div>
                <div className="flex justify-between gap-2">
                  <span className="shrink-0 text-slate-400">주요 오류</span>
                  <span className="truncate text-slate-300">{ollama.top_error || "없음"}</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-slate-400">엔드포인트</span>
                  <span className="text-slate-200">{ollama.endpoint || "localhost:11434"}</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-slate-400">누적 호출</span>
                  <span className="text-slate-200">{fmtNum(ollama.calls)}회</span>
                </div>
              </div>
            </div>

            {/* Latency & Per-Operation Breakdown */}
            <div className="rounded-xl border border-slate-800 bg-slate-950/60 p-3 text-xs">
              <div className="flex items-center justify-between">
                <span className="flex items-center gap-1.5 font-semibold text-slate-200">
                  <Clock className="h-3.5 w-3.5 text-slate-400" /> 응답 지연 · 용도별
                </span>
                <span className="rounded border border-slate-700 bg-slate-900 px-1.5 py-0.5 text-[10px] text-slate-300">
                  타임아웃 {ollama.timeout_s}s
                </span>
              </div>

              <div className="mt-2.5 flex items-end justify-between">
                <div>
                  <div className="text-[11px] text-slate-400">일일 평균 지연</div>
                  <div className="text-lg font-bold text-slate-100">
                    {(ollama.today_avg_latency_ms / 1000).toFixed(2)}{" "}
                    <span className="text-xs font-normal text-slate-400">초</span>
                  </div>
                </div>
                <div className="text-right">
                  <div className="text-[11px] text-slate-400">최근 / 최대</div>
                  <div className="font-semibold text-slate-200">
                    {fmtSec(ollama.recent_latency_ms)} / {fmtSec(ollama.max_latency_ms)}
                  </div>
                </div>
              </div>

              <div className="mt-2.5 max-h-20 space-y-1 overflow-y-auto rounded-lg border border-slate-800/80 bg-slate-900/70 px-2.5 py-1.5 text-[11px]">
                {(ollama.operations || []).length === 0 ? (
                  <div className="py-1 text-center text-slate-500">오늘 추론 내역 없음</div>
                ) : (
                  ollama.operations.map((op) => (
                    <div key={op.operation} className="flex items-center justify-between">
                      <span className="truncate text-slate-300">{opLabel(op.operation)}</span>
                      <span className="shrink-0 font-semibold text-slate-100">{op.calls}회</span>
                    </div>
                  ))
                )}
              </div>

              <div className="mt-2.5 space-y-1 border-t border-slate-800/80 pt-2 text-[11px]">
                <div className="flex justify-between">
                  <span className="text-slate-400">누적 입·출력</span>
                  <span className="text-slate-200">
                    {fmtNum(ollama.today_prompt_tokens)} / {fmtNum(ollama.today_completion_tokens)} tok
                  </span>
                </div>
                <div className="flex justify-between gap-2">
                  <span className="shrink-0 text-slate-400">
                    최근 {ollama.recent_event ? `(${ollama.recent_event.time_kst})` : ""}
                  </span>
                  <span className="truncate text-slate-200">{formatRecentEvent(ollama.recent_event)}</span>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};
