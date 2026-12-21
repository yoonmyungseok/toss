import React, { useState } from "react";
import { AlertTriangle, CheckCircle2, Link2, Search } from "lucide-react";
import { api } from "../api/client";
import type { LinkBrokerOrderResponse, UnresolvedLiveOrder } from "../types/api";

interface LinkBrokerOrderModalProps {
  open: boolean;
  order: UnresolvedLiveOrder | null;
  allowLiveTrading: boolean;
  onClose: () => void;
  onLinked: (message: string) => void;
}

const fmtVal = (v: unknown, suffix = "") => {
  if (v === null || v === undefined || v === "") return "-";
  const num = Number(v);
  if (!Number.isNaN(num)) {
    return `${num.toLocaleString("ko-KR")}${suffix}`;
  }
  return `${String(v)}${suffix}`;
};

/**
 * 미해결 UNKNOWN/SUBMITTING 실주문에 브로커 orderId를 안전하게 수동 연결하는 2단계 모달입니다.
 * 1단계: dry_run=true로 브로커 단건 상세 조회 및 정합성 미리보기
 * 2단계: 확인 후 dry_run=false로 연결 확정 및 즉시 체결 동기화
 */
export const LinkBrokerOrderModal: React.FC<LinkBrokerOrderModalProps> = ({
  open,
  order,
  allowLiveTrading,
  onClose,
  onLinked,
}) => {
  const [brokerOrderId, setBrokerOrderId] = useState("");
  const [operatorNote, setOperatorNote] = useState("");
  const [preview, setPreview] = useState<LinkBrokerOrderResponse | null>(null);
  const [confirmPriceMismatch, setConfirmPriceMismatch] = useState(false);
  const [loading, setLoading] = useState(false);
  const [errorMsg, setErrorMsg] = useState("");

  if (!open || !order) return null;

  const resetAndClose = () => {
    setBrokerOrderId("");
    setOperatorNote("");
    setPreview(null);
    setConfirmPriceMismatch(false);
    setErrorMsg("");
    setLoading(false);
    onClose();
  };

  const trimmedOid = brokerOrderId.trim();
  const trimmedNote = operatorNote.trim();
  const canPreview = allowLiveTrading && trimmedOid.length >= 4 && trimmedNote.length >= 2 && !loading;
  const needsPriceConfirm = Boolean(preview?.requires_price_mismatch_confirmation);
  const canCommit =
    allowLiveTrading &&
    Boolean(preview?.matched) &&
    (!needsPriceConfirm || confirmPriceMismatch) &&
    !loading;

  const handleDryRun = async () => {
    setLoading(true);
    setErrorMsg("");
    setPreview(null);
    setConfirmPriceMismatch(false);
    try {
      const res = await api.linkBrokerOrder(order.journal_id, {
        broker_order_id: trimmedOid,
        operator_note: trimmedNote,
        dry_run: true,
      });
      setPreview(res);
    } catch (e: unknown) {
      const msg = e instanceof Error ? e.message : "브로커 주문 미리보기 조회 중 오류가 발생했습니다.";
      setErrorMsg(msg);
    } finally {
      setLoading(false);
    }
  };

  const handleCommit = async () => {
    setLoading(true);
    setErrorMsg("");
    try {
      const res = await api.linkBrokerOrder(order.journal_id, {
        broker_order_id: trimmedOid,
        operator_note: trimmedNote,
        dry_run: false,
        confirm_price_mismatch: confirmPriceMismatch,
      });
      const summary = `${order.name}(${order.symbol}) 실주문 수동 연결 완료 — 상태: ${res.status ?? "확인됨"}, 체결: ${res.filled_quantity ?? 0}주`;
      resetAndClose();
      onLinked(summary);
    } catch (e: unknown) {
      const msg = e instanceof Error ? e.message : "실주문 수동 연결 확정 중 오류가 발생했습니다.";
      setErrorMsg(msg);
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 p-4">
      <div className="w-full max-w-lg rounded-xl border border-amber-500/40 bg-slate-900 p-6 shadow-2xl">
        <div className="flex items-start justify-between gap-3">
          <div>
            <h4 className="flex items-center gap-2 text-base font-bold text-amber-300">
              <Link2 className="h-4 w-4" />
              실주문 브로커 orderId 수동 연결
            </h4>
            <p className="mt-1 text-xs text-slate-400">
              저널 #{order.journal_id} · {order.name} ({order.symbol}) · {order.side} {order.quantity}주 · 상태{" "}
              <span className="font-semibold text-amber-300">{order.status}</span>
            </p>
          </div>
          <span className="rounded bg-slate-800 px-2 py-0.5 text-[11px] font-semibold text-slate-300">
            {preview ? "2/2 연결 확정" : "1/2 조회 검증"}
          </span>
        </div>

        <div className="mt-3 rounded-lg border border-slate-800 bg-slate-950/70 p-3 text-[11px] text-slate-300">
          <div className="grid grid-cols-2 gap-x-4 gap-y-1">
            <div>
              <span className="text-slate-500">로컬 주문 ID:</span>{" "}
              <span className="font-mono text-slate-200">{order.order_id}</span>
            </div>
            <div>
              <span className="text-slate-500">주문 유형/가격:</span>{" "}
              <span className="text-slate-200">
                {order.order_type} / {fmtVal(order.price, "원")}
              </span>
            </div>
            <div className="col-span-2 text-slate-400">진단: {order.diagnosis || "-"}</div>
          </div>
        </div>

        {!allowLiveTrading && (
          <div className="mt-3 flex items-start gap-2 rounded-lg border border-sky-500/40 bg-sky-500/10 p-3 text-xs text-sky-200">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-sky-300" />
            <span>
              현재 모의 운용 모드(<b>ALLOW_LIVE_TRADING=False</b>)이므로 브로커 단건 조회 및 수동 연결이 구조적으로 차단되어 있습니다.
            </span>
          </div>
        )}

        {errorMsg && (
          <div className="mt-3 rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-300">
            {errorMsg}
          </div>
        )}

        <div className="mt-4 space-y-3">
          <div>
            <label className="mb-1 block text-xs font-medium text-slate-300">
              토스증권 브로커 orderId
            </label>
            <input
              value={brokerOrderId}
              onChange={(e) => {
                setBrokerOrderId(e.target.value);
                setPreview(null);
                setConfirmPriceMismatch(false);
              }}
              disabled={loading || !allowLiveTrading}
              placeholder="예: 0d5QIHjmtksbsmM-..."
              className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-white focus:border-amber-500 focus:outline-none disabled:opacity-50"
            />
          </div>

          <div>
            <label className="mb-1 block text-xs font-medium text-slate-300">
              운영자 확인 메모 (감사 로그에 기록됨)
            </label>
            <input
              value={operatorNote}
              onChange={(e) => {
                setOperatorNote(e.target.value);
                setPreview(null);
                setConfirmPriceMismatch(false);
              }}
              disabled={loading || !allowLiveTrading}
              placeholder="예: 토스증권 앱 주문내역에서 동일 주문 확인"
              className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-white focus:border-amber-500 focus:outline-none disabled:opacity-50"
            />
          </div>
        </div>

        {preview && (
          <div className="mt-4 rounded-lg border border-emerald-500/40 bg-emerald-950/20 p-3 text-xs">
            <div className="mb-2 flex items-center gap-1.5 font-semibold text-emerald-300">
              <CheckCircle2 className="h-4 w-4" />
              브로커 단건 조회 정합성 확인 완료 (DB 미변경 미리보기)
            </div>
            <div className="grid grid-cols-2 gap-x-4 gap-y-1 text-[11px] text-slate-300">
              <div>
                <span className="text-slate-400">종목/방향:</span>{" "}
                {preview.broker_order.symbol} / {preview.broker_order.side}
              </div>
              <div>
                <span className="text-slate-400">상태:</span>{" "}
                <strong className="text-white">{preview.broker_order.status}</strong>
              </div>
              <div>
                <span className="text-slate-400">주문수량/가격:</span>{" "}
                {fmtVal(preview.broker_order.quantity, "주")} / {fmtVal(preview.broker_order.price, "원")}
              </div>
              <div>
                <span className="text-slate-400">체결수량/평균가:</span>{" "}
                {fmtVal(preview.broker_order.filled_quantity, "주")} /{" "}
                {fmtVal(preview.broker_order.average_filled_price, "원")}
              </div>
              <div className="col-span-2">
                <span className="text-slate-400">시각 차이:</span>{" "}
                {preview.time_diff_seconds != null ? `${preview.time_diff_seconds}초` : "-"}
              </div>
            </div>

            {needsPriceConfirm && (
              <label className="mt-3 flex cursor-pointer items-start gap-2 rounded border border-amber-500/40 bg-amber-500/10 p-2 text-[11px] text-amber-200">
                <input
                  type="checkbox"
                  checked={confirmPriceMismatch}
                  onChange={(e) => setConfirmPriceMismatch(e.target.checked)}
                  className="mt-0.5 accent-amber-500"
                />
                <span>
                  지정가 주문 가격이 로컬 저널({fmtVal(order.price, "원")})과 다릅니다. 동일 주문임을 확인했으며 연결을 진행합니다.
                </span>
              </label>
            )}
          </div>
        )}

        <div className="mt-5 flex items-center justify-end gap-2">
          <button
            onClick={resetAndClose}
            disabled={loading}
            className="rounded-lg bg-slate-800 px-4 py-2 text-xs text-slate-300 hover:bg-slate-700 disabled:opacity-50"
          >
            취소
          </button>
          {!preview ? (
            <button
              onClick={handleDryRun}
              disabled={!canPreview}
              className="flex items-center gap-1.5 rounded-lg bg-sky-600 px-4 py-2 text-xs font-semibold text-white hover:bg-sky-500 disabled:opacity-40"
            >
              <Search className="h-3.5 w-3.5" />
              {loading ? "조회 중..." : "브로커 주문 조회·검증"}
            </button>
          ) : (
            <>
              <button
                onClick={handleDryRun}
                disabled={loading}
                className="rounded-lg bg-slate-700 px-3 py-2 text-xs text-slate-200 hover:bg-slate-600 disabled:opacity-50"
              >
                다시 조회
              </button>
              <button
                onClick={handleCommit}
                disabled={!canCommit}
                className="flex items-center gap-1.5 rounded-lg bg-amber-600 px-4 py-2 text-xs font-semibold text-white hover:bg-amber-500 disabled:opacity-40"
              >
                <Link2 className="h-3.5 w-3.5" />
                {loading ? "연결 중..." : "수동 연결 확정 및 동기화"}
              </button>
            </>
          )}
        </div>
      </div>
    </div>
  );
};
