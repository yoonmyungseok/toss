import type {
  BacktestCompareResponse,
  DashboardOverview,
  FunnelResponse,
  LinkBrokerOrderRequest,
  LinkBrokerOrderResponse,
  ReportItem,
  RiskConfig,
  RuntimeConfig,
  SettingHistoryItem,
  SettingPreset,
  SystemLogItem,
  UnresolvedLiveOrdersResponse,
} from "../types/api";

export const DASHBOARD_AUTH_TOKEN_KEY = "toss_dashboard_auth_token";

export interface EmergencySellItem {
  symbol: string;
  name: string;
  status: string;
  pnl: number | null;
  message?: string | null;
}

export interface EmergencySellSummary {
  filled: number;
  partial: number;
  pending: number;
  rejected: number;
  cancelled_buys: number;
}

export interface EmergencySellResponse {
  liquidated: EmergencySellItem[];
  summary: EmergencySellSummary;
}

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

export function getDashboardAuthToken(): string {
  if (typeof window !== "undefined") {
    const stored =
      window.localStorage.getItem(DASHBOARD_AUTH_TOKEN_KEY) ||
      window.localStorage.getItem("dashboard_auth_token");
    if (stored && stored.trim()) {
      return stored.trim();
    }
  }
  const envToken = (import.meta as { env?: Record<string, string | undefined> }).env
    ?.VITE_DASHBOARD_AUTH_TOKEN;
  return envToken ? envToken.trim() : "";
}

export function setDashboardAuthToken(token: string): void {
  if (typeof window !== "undefined") {
    const trimmed = token.trim();
    if (trimmed) {
      window.localStorage.setItem(DASHBOARD_AUTH_TOKEN_KEY, trimmed);
    } else {
      window.localStorage.removeItem(DASHBOARD_AUTH_TOKEN_KEY);
    }
  }
}

function formatApiErrorDetail(errText: string, status: number): string {
  if (!errText) return `HTTP ${status}`;
  try {
    const parsed = JSON.parse(errText);
    if (typeof parsed?.detail === "string") {
      return parsed.detail;
    }
    if (parsed?.detail && typeof parsed.detail === "object" && !Array.isArray(parsed.detail)) {
      const msg = typeof parsed.detail.message === "string" ? parsed.detail.message : "";
      const mismatches = Array.isArray(parsed.detail.mismatches)
        ? parsed.detail.mismatches.filter((m: unknown) => typeof m === "string")
        : [];
      if (msg && mismatches.length > 0) {
        return `${msg} (${mismatches.join(" / ")})`;
      }
      if (msg) {
        return msg;
      }
    }
    if (Array.isArray(parsed?.detail)) {
      const messages = parsed.detail.map((item: { loc?: unknown[]; msg?: string }) => {
        const loc = Array.isArray(item.loc)
          ? item.loc.filter((part) => part !== "body").join(".")
          : "";
        return loc ? `${loc}: ${item.msg || "유효하지 않은 값"}` : item.msg || "유효하지 않은 값";
      });
      if (messages.length > 0) {
        return messages.join(" / ");
      }
    }
  } catch {
    // Fallback to raw text when response is not JSON.
  }
  return errText;
}

export async function apiFetch<T>(path: string, options?: RequestInit): Promise<T> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...((options?.headers as Record<string, string> | undefined) || {}),
  };
  const token = getDashboardAuthToken();
  if (token && !headers["Authorization"] && !headers["authorization"]) {
    headers["Authorization"] = `Bearer ${token}`;
  }

  const res = await fetch(path, {
    ...options,
    headers,
  });
  if (!res.ok) {
    const errText = await res.text();
    const detail = formatApiErrorDetail(errText, res.status);
    if (res.status === 401) {
      throw new ApiError(
        401,
        `인증이 필요합니다 (401: ${detail}). localStorage('${DASHBOARD_AUTH_TOKEN_KEY}') 또는 환경 설정(VITE_DASHBOARD_AUTH_TOKEN)에 유효한 대시보드 인증 토큰을 입력·재설정해주세요.`
      );
    }
    throw new ApiError(res.status, detail || `HTTP ${res.status}`);
  }
  return res.json() as Promise<T>;
}

export const api = {
  getOverview: (mode?: string) =>
    apiFetch<DashboardOverview>(`/api/dashboard/overview${mode ? `?mode=${mode}` : ""}`),
  switchMode: (mode: "paper" | "live") =>
    apiFetch<{ trading_mode: "paper" | "live" }>("/api/control/mode", {
      method: "POST",
      body: JSON.stringify({ mode }),
    }),
  pauseBuying: (reason: string) =>
    apiFetch<{ status: string }>("/api/control/pause", {
      method: "POST",
      body: JSON.stringify({ reason }),
    }),
  resumeBuying: () => apiFetch<{ status: string }>("/api/control/resume", { method: "POST" }),
  emergencySell: (mode: string, confirm_text: string) =>
    apiFetch<EmergencySellResponse>("/api/control/emergency-sell", {
      method: "POST",
      body: JSON.stringify({ mode, confirm_text }),
    }),
  runScanNow: () => apiFetch<Record<string, unknown>>("/api/control/run-scan?ignore_hours=true", { method: "POST" }),
  monitorPositionsNow: () => apiFetch<Record<string, unknown>>("/api/control/monitor-positions", { method: "POST" }),
  getSettings: () => apiFetch<RuntimeConfig>("/api/settings"),
  updateSettings: (cfg: RuntimeConfig) =>
    apiFetch<RuntimeConfig>("/api/settings", { method: "PUT", body: JSON.stringify(cfg) }),
  getSettingHistory: () => apiFetch<SettingHistoryItem[]>("/api/settings/history"),
  getPresets: () => apiFetch<SettingPreset[]>("/api/settings/presets"),
  applyPreset: (name: string) =>
    apiFetch<RuntimeConfig>(`/api/settings/presets/${encodeURIComponent(name)}/apply`, { method: "POST" }),
  savePreset: (name: string, description: string, config: RuntimeConfig) =>
    apiFetch<{ status: string; name: string }>("/api/settings/presets", {
      method: "POST",
      body: JSON.stringify({ name, description, config }),
    }),
  compareBacktest: (symbol: string, days: number, candidate_risk: Partial<RiskConfig>) =>
    apiFetch<BacktestCompareResponse>("/api/backtest/compare", {
      method: "POST",
      body: JSON.stringify({ symbol, days, candidate_risk }),
    }),
  getFunnel: (mode: string, days = 14) =>
    apiFetch<FunnelResponse>(`/api/analytics/funnel?mode=${mode}&days=${days}`),
  getReports: (reportType?: string) =>
    apiFetch<ReportItem[]>(`/api/reports${reportType ? `?report_type=${reportType}` : ""}`),
  generateReports: (symbol?: string) =>
    apiFetch<{ generated: number; ids: number[] }>("/api/reports/generate", {
      method: "POST",
      body: JSON.stringify({ symbol: symbol || null }),
    }),
  getLogs: (level?: string, q?: string) => {
    const params = new URLSearchParams();
    if (level) params.set("level", level);
    if (q) params.set("q", q);
    const qs = params.toString();
    return apiFetch<SystemLogItem[]>(`/api/logs${qs ? `?${qs}` : ""}`);
  },
  getUnresolvedLiveOrders: () =>
    apiFetch<UnresolvedLiveOrdersResponse>("/api/live-orders/unresolved"),
  linkBrokerOrder: (journalId: number, payload: LinkBrokerOrderRequest) =>
    apiFetch<LinkBrokerOrderResponse>(`/api/live-orders/${journalId}/link-broker-order`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
};
