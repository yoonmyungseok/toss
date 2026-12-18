import React, { useEffect, useState } from "react";
import { ChevronLeft, ChevronRight, Copy, Download, FileText, Sparkles } from "lucide-react";
import { api } from "../api/client";
import type { ReportItem } from "../types/api";

function renderInline(text: string): React.ReactNode[] {
  const parts = text.split(/(\*\*[^*]+\*\*|`[^`]+`)/g);
  return parts.map((part, i) => {
    if (part.startsWith("**") && part.endsWith("**") && part.length > 4) {
      return (
        <strong key={i} className="font-semibold text-white">
          {part.slice(2, -2)}
        </strong>
      );
    }
    if (part.startsWith("`") && part.endsWith("`") && part.length > 2) {
      return (
        <code key={i} className="rounded bg-slate-800 px-1 py-0.5 font-mono text-[11px] text-sky-300">
          {part.slice(1, -1)}
        </code>
      );
    }
    return <React.Fragment key={i}>{part}</React.Fragment>;
  });
}

const MarkdownViewer: React.FC<{ content: string }> = ({ content }) => {
  const lines = (content || "").split(/\r?\n/);
  const nodes: React.ReactNode[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    if (line.trim().startsWith("```")) {
      const codeLines: string[] = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        codeLines.push(lines[i]);
        i += 1;
      }
      nodes.push(
        <pre key={`code-${i}`} className="my-2 overflow-x-auto rounded-lg border border-slate-800 bg-slate-950 p-3 font-mono text-[11px] text-slate-200">
          {codeLines.join("\n")}
        </pre>
      );
      i += 1;
      continue;
    }

    if (line.trim().startsWith("|") && i + 1 < lines.length && lines[i + 1].trim().startsWith("|")) {
      const tableLines: string[] = [];
      while (i < lines.length && lines[i].trim().startsWith("|")) {
        tableLines.push(lines[i]);
        i += 1;
      }
      const parseRow = (row: string) =>
        row
          .trim()
          .replace(/^\|/, "")
          .replace(/\|$/, "")
          .split("|")
          .map((c) => c.trim());
      const headers = parseRow(tableLines[0]);
      const bodyRows = tableLines.slice(2).map(parseRow);
      nodes.push(
        <div key={`tbl-${i}`} className="my-3 overflow-x-auto">
          <table className="w-full border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-slate-700 bg-slate-950/80 text-slate-300">
                {headers.map((h, idx) => (
                  <th key={idx} className="px-2.5 py-1.5 font-semibold">
                    {renderInline(h)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800/70">
              {bodyRows.map((row, rIdx) => (
                <tr key={rIdx}>
                  {row.map((cell, cIdx) => (
                    <td key={cIdx} className="px-2.5 py-1.5 text-slate-300">
                      {renderInline(cell)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      );
      continue;
    }

    if (/^---+$/.test(line.trim())) {
      nodes.push(<hr key={`hr-${i}`} className="my-3 border-slate-800" />);
    } else if (line.startsWith("### ")) {
      nodes.push(
        <h4 key={`h3-${i}`} className="mt-3 mb-1 text-xs font-bold text-sky-300">
          {renderInline(line.slice(4))}
        </h4>
      );
    } else if (line.startsWith("## ")) {
      nodes.push(
        <h3 key={`h2-${i}`} className="mt-4 mb-1.5 border-b border-slate-800 pb-1 text-sm font-bold text-white">
          {renderInline(line.slice(3))}
        </h3>
      );
    } else if (line.startsWith("# ")) {
      nodes.push(
        <h2 key={`h1-${i}`} className="mt-2 mb-2 text-base font-bold text-white">
          {renderInline(line.slice(2))}
        </h2>
      );
    } else if (line.startsWith("> ")) {
      nodes.push(
        <blockquote key={`bq-${i}`} className="my-2 border-l-2 border-indigo-500 bg-indigo-500/10 px-3 py-1.5 text-xs text-slate-300">
          {renderInline(line.slice(2))}
        </blockquote>
      );
    } else if (/^[-*] /.test(line.trim())) {
      nodes.push(
        <div key={`li-${i}`} className="ml-2 flex gap-2 py-0.5 text-xs text-slate-200">
          <span className="text-sky-400">•</span>
          <span>{renderInline(line.trim().slice(2))}</span>
        </div>
      );
    } else if (/^\d+\. /.test(line.trim())) {
      const m = line.trim().match(/^(\d+\.) (.*)$/);
      if (m) {
        nodes.push(
          <div key={`ol-${i}`} className="ml-2 flex gap-2 py-0.5 text-xs text-slate-200">
            <span className="font-semibold text-indigo-300">{m[1]}</span>
            <span>{renderInline(m[2])}</span>
          </div>
        );
      }
    } else if (!line.trim()) {
      nodes.push(<div key={`sp-${i}`} className="h-2" />);
    } else {
      nodes.push(
        <p key={`p-${i}`} className="py-0.5 text-xs leading-relaxed text-slate-200">
          {renderInline(line)}
        </p>
      );
    }
    i += 1;
  }

  return <div>{nodes}</div>;
};

export const ReportsTab: React.FC = () => {
  const [reports, setReports] = useState<ReportItem[]>([]);
  const [filterType, setFilterType] = useState<string>("");
  const [selected, setSelected] = useState<ReportItem | null>(null);
  const [symbolInput, setSymbolInput] = useState("");
  const [generating, setGenerating] = useState(false);
  const [copied, setCopied] = useState(false);

  const loadReports = async () => {
    const list = await api.getReports(filterType || undefined);
    setReports(list);
    if (list.length > 0 && (!selected || !list.some((r) => r.id === selected.id))) {
      setSelected(list[0]);
    } else if (list.length === 0) {
      setSelected(null);
    }
  };

  useEffect(() => {
    loadReports();
  }, [filterType]);

  const handleGenerate = async () => {
    setGenerating(true);
    try {
      await api.generateReports(symbolInput.trim() || undefined);
      await loadReports();
    } finally {
      setGenerating(false);
    }
  };

  const handleDownload = (rep: ReportItem) => {
    const blob = new Blob([rep.content_md], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${rep.report_type}_${rep.symbol || "daily"}.md`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const handleCopy = (text: string) => {
    navigator.clipboard.writeText(text);
    setCopied(true);
    setTimeout(() => setCopied(false), 1800);
  };

  const selectedIndex = selected ? reports.findIndex((r) => r.id === selected.id) : -1;
  const hasPrev = selectedIndex >= 0 && selectedIndex < reports.length - 1;
  const hasNext = selectedIndex > 0;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-800 bg-slate-900/70 p-4">
        <div className="flex flex-wrap gap-2 text-xs">
          <button
            onClick={() => setFilterType("")}
            className={`rounded-lg px-3 py-1.5 ${!filterType ? "bg-indigo-600 text-white" : "bg-slate-800 text-slate-300"}`}
          >
            전체 보고서
          </button>
          <button
            onClick={() => setFilterType("DAILY_QUANT")}
            className={`rounded-lg px-3 py-1.5 ${filterType === "DAILY_QUANT" ? "bg-indigo-600 text-white" : "bg-slate-800 text-slate-300"}`}
          >
            일일 퀀트 · 복기
          </button>
          <button
            onClick={() => setFilterType("STOCK_24H")}
            className={`rounded-lg px-3 py-1.5 ${filterType === "STOCK_24H" ? "bg-indigo-600 text-white" : "bg-slate-800 text-slate-300"}`}
          >
            24시간 종목 분석
          </button>
        </div>

        <div className="flex items-center gap-2 text-xs">
          <input
            value={symbolInput}
            onChange={(e) => setSymbolInput(e.target.value)}
            placeholder="종목코드(선택, 예: 005930)"
            className="rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
          />
          <button
            onClick={handleGenerate}
            disabled={generating}
            className="flex items-center gap-1.5 rounded-lg bg-emerald-600 px-3 py-1.5 font-semibold text-white hover:bg-emerald-500 disabled:opacity-50"
          >
            <Sparkles className="h-3.5 w-3.5" />
            {generating ? "AI 보고서 작성 중..." : "AI 보고서 생성"}
          </button>
        </div>
      </div>

      <div className="grid grid-cols-1 gap-4 xl:grid-cols-3">
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4 space-y-2 max-h-[580px] overflow-y-auto">
          {reports.length === 0 ? (
            <div className="py-10 text-center text-xs text-slate-500">생성된 보고서가 없습니다.</div>
          ) : (
            reports.map((r) => (
              <button
                key={r.id}
                onClick={() => setSelected(r)}
                className={`w-full rounded-lg border p-3 text-left text-xs transition ${
                  selected?.id === r.id
                    ? "border-indigo-500 bg-indigo-500/10"
                    : "border-slate-800 bg-slate-950/60 hover:border-slate-700"
                }`}
              >
                <div className="flex items-center gap-1.5 font-semibold text-slate-200">
                  <FileText className="h-3.5 w-3.5 shrink-0 text-indigo-400" />
                  <span className="truncate">{r.title}</span>
                </div>
                <div className="mt-1 text-[11px] text-slate-400">
                  {/* 보고서 작성 시각은 접속 기기와 무관하게 한국 시간으로 표시합니다. */}
                  {r.report_type} · {r.model_used} · {new Date(r.created_at).toLocaleString("ko-KR", { timeZone: "Asia/Seoul" })}
                </div>
              </button>
            ))
          )}
        </div>

        <div className="xl:col-span-2 rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          {selected ? (
            <div>
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 pb-3">
                <div>
                  <h4 className="text-sm font-bold text-white">{selected.title}</h4>
                  <div className="mt-1 flex flex-wrap gap-2 text-[11px] text-slate-400">
                    <span className="rounded bg-slate-800 px-1.5 py-0.5 text-slate-300">{selected.report_type}</span>
                    <span>생성 모델: {selected.model_used}</span>
                    <span>작성: {new Date(selected.created_at).toLocaleString("ko-KR", { timeZone: "Asia/Seoul" })}</span>
                    <span>용량: {(new Blob([selected.content_md || ""]).size / 1024).toFixed(1)} KB</span>
                  </div>
                </div>
                <div className="flex flex-wrap gap-1.5">
                  <button
                    onClick={() => hasPrev && setSelected(reports[selectedIndex + 1])}
                    disabled={!hasPrev}
                    className="flex items-center gap-0.5 rounded bg-slate-800 px-2 py-1 text-xs text-slate-200 hover:bg-slate-700 disabled:opacity-40"
                    title="이전(더 오래된) 보고서"
                  >
                    <ChevronLeft className="h-3.5 w-3.5" /> 이전
                  </button>
                  <button
                    onClick={() => hasNext && setSelected(reports[selectedIndex - 1])}
                    disabled={!hasNext}
                    className="flex items-center gap-0.5 rounded bg-slate-800 px-2 py-1 text-xs text-slate-200 hover:bg-slate-700 disabled:opacity-40"
                    title="다음(더 최신) 보고서"
                  >
                    다음 <ChevronRight className="h-3.5 w-3.5" />
                  </button>
                  <button
                    onClick={() => handleCopy(selected.content_md)}
                    className="flex items-center gap-1 rounded bg-slate-800 px-2.5 py-1 text-xs text-slate-200 hover:bg-slate-700"
                  >
                    <Copy className="h-3.5 w-3.5" /> {copied ? "복사됨" : "MD 복사"}
                  </button>
                  <button
                    onClick={() => handleDownload(selected)}
                    className="flex items-center gap-1 rounded bg-slate-800 px-2.5 py-1 text-xs text-slate-200 hover:bg-slate-700"
                  >
                    <Download className="h-3.5 w-3.5" /> 다운로드
                  </button>
                </div>
              </div>
              <div className="max-h-[470px] overflow-y-auto pr-1">
                <MarkdownViewer content={selected.content_md} />
              </div>
            </div>
          ) : (
            <div className="py-16 text-center text-xs text-slate-500">좌측에서 보고서를 선택하세요.</div>
          )}
        </div>
      </div>
    </div>
  );
};
