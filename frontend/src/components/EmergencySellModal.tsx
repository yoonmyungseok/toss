import React, { useState } from "react";
import { api, EmergencySellResponse } from "../api/client";

interface EmergencySellModalProps {
  open: boolean;
  activeMode: "paper" | "live";
  onClose: () => void;
  onSuccess: (message: string) => void;
}

/**
 * Shared confirmation modal for executing an emergency market sell-all in the active mode.
 */
export const EmergencySellModal: React.FC<EmergencySellModalProps> = ({
  open,
  activeMode,
  onClose,
  onSuccess,
}) => {
  const [confirmText, setConfirmText] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState("");
  const [warningResult, setWarningResult] = useState<EmergencySellResponse | null>(null);

  if (!open) return null;

  const handleConfirm = async () => {
    setSubmitting(true);
    setErrorMsg("");
    try {
      const res = await api.emergencySell(activeMode, confirmText);
      const { summary } = res;
      const hasIncomplete =
        (summary.partial ?? 0) + (summary.pending ?? 0) + (summary.rejected ?? 0) > 0;

      if (hasIncomplete) {
        setConfirmText("");
        setWarningResult(res);
      } else {
        setConfirmText("");
        setWarningResult(null);
        onClose();
        onSuccess(
          `[${activeMode.toUpperCase()}] 긴급 전량 매도가 완료되었습니다. (체결 ${summary.filled}건, 매수취소 ${summary.cancelled_buys}건)`
        );
      }
    } catch (e: any) {
      setErrorMsg(e?.message || "긴급 전량 매도 실행 중 오류가 발생했습니다.");
    } finally {
      setSubmitting(false);
    }
  };

  const handleClose = () => {
    setConfirmText("");
    setErrorMsg("");
    setWarningResult(null);
    onClose();
  };

  if (warningResult) {
    const { summary, liquidated } = warningResult;
    const incompleteItems = liquidated.filter(
      (item) => (item.status || "").toUpperCase() !== "FILLED"
    );

    return (
      <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4">
        <div className="w-full max-w-md rounded-xl border border-amber-500/50 bg-slate-900 p-6 shadow-2xl">
          <h4 className="text-base font-bold text-amber-400">
            긴급 전량 매도 주의 — 미체결/실패 발생 ({activeMode === "live" ? "실전투자 LIVE" : "모의투자 PAPER"})
          </h4>
          <p className="mt-2 text-xs leading-relaxed text-amber-200/90">
            일부 주문이 즉시 전량 체결되지 않았습니다. 신규 매수는 자동 중지되었으며, 아래 건수 상세와
            계좌 잔고를 반드시 확인하세요.
          </p>

          <div className="mt-3 grid grid-cols-2 gap-2 rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-xs">
            <div className="flex justify-between text-emerald-300">
              <span>체결 (FILLED)</span>
              <span className="font-semibold">{summary.filled}건</span>
            </div>
            <div className="flex justify-between text-amber-300">
              <span>부분체결 (PARTIAL)</span>
              <span className="font-semibold">{summary.partial}건</span>
            </div>
            <div className="flex justify-between text-amber-300">
              <span>대기 (PENDING)</span>
              <span className="font-semibold">{summary.pending}건</span>
            </div>
            <div className="flex justify-between text-rose-300">
              <span>실패/거부 (REJECTED)</span>
              <span className="font-semibold">{summary.rejected}건</span>
            </div>
            <div className="col-span-2 flex justify-between border-t border-amber-500/20 pt-2 text-slate-300">
              <span>미체결 매수 취소</span>
              <span className="font-semibold">{summary.cancelled_buys}건</span>
            </div>
          </div>

          {incompleteItems.length > 0 && (
            <div className="mt-3 max-h-32 space-y-1 overflow-y-auto rounded-lg border border-slate-800 bg-slate-950/70 p-2.5 text-[11px]">
              {incompleteItems.map((item) => (
                <div key={`${item.symbol}-${item.status}`} className="flex items-center justify-between gap-2 text-slate-300">
                  <span className="truncate">
                    {item.name} ({item.symbol})
                  </span>
                  <span className="shrink-0 font-semibold text-amber-300">{item.status}</span>
                </div>
              ))}
            </div>
          )}

          <div className="mt-4 flex justify-end">
            <button
              onClick={handleClose}
              className="rounded bg-amber-600 px-4 py-2 text-xs font-semibold text-white hover:bg-amber-500"
            >
              확인 후 닫기
            </button>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4">
      <div className="w-full max-w-md rounded-xl border border-rose-500/40 bg-slate-900 p-6 shadow-2xl">
        <h4 className="text-base font-bold text-rose-400">
          긴급 전량 매도 확인 ({activeMode === "live" ? "실전투자 LIVE" : "모의투자 PAPER"})
        </h4>
        <p className="mt-2 text-xs leading-relaxed text-slate-300">
          현재 <span className="font-semibold text-white">{activeMode.toUpperCase()}</span> 계좌에서 보유 중인 모든
          종목을 시장가로 즉시 청산합니다. 계속하려면 아래에 <b>전량매도</b> 를 입력하세요.
        </p>
        {errorMsg && (
          <div className="mt-3 rounded border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-300">
            {errorMsg}
          </div>
        )}
        <input
          value={confirmText}
          onChange={(e) => setConfirmText(e.target.value)}
          placeholder="전량매도"
          className="mt-3 w-full rounded border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white focus:border-rose-500 focus:outline-none"
        />
        <div className="mt-4 flex justify-end gap-2">
          <button
            onClick={handleClose}
            disabled={submitting}
            className="rounded bg-slate-800 px-4 py-2 text-xs text-slate-300 hover:bg-slate-700 disabled:opacity-50"
          >
            취소
          </button>
          <button
            onClick={handleConfirm}
            disabled={submitting}
            className="rounded bg-rose-600 px-4 py-2 text-xs font-semibold text-white hover:bg-rose-500 disabled:opacity-50"
          >
            {submitting ? "청산 중..." : "전량 매도 실행"}
          </button>
        </div>
      </div>
    </div>
  );
};
