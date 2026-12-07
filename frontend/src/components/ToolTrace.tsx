"use client";

// 工具轨迹折叠面板：每次调用一行，展开可见参数与结果预览
import { ChevronIcon } from "./icons";
import type { ToolTraceItem } from "@/lib/types";

const STATUS_META: Record<ToolTraceItem["status"], { label: string; dot: string; text: string }> = {
  running: { label: "执行中…", dot: "#d29922", text: "#d29922" },
  awaiting_approval: { label: "待审批", dot: "#e3b341", text: "#e3b341" },
  ok: { label: "完成", dot: "#3fb950", text: "#3fb950" },
  failed: { label: "失败/拒绝", dot: "#f85149", text: "#f85149" },
};

function TierBadge({ tier }: { tier: string }) {
  const cls =
    tier === "danger"
      ? "border-bad/40 text-bad"
      : tier === "write"
        ? "border-accent/40 text-accent"
        : "border-edge-strong text-ink-3";
  return (
    <span className={`rounded border px-1 font-mono text-[11px] leading-4 ${cls}`}>
      {tier || "read"}
    </span>
  );
}

export default function ToolTrace({ tools }: { tools: ToolTraceItem[] }) {
  if (tools.length === 0) return null;
  return (
    <details className="mt-3 overflow-hidden rounded-xl border border-edge bg-panel">
      <summary className="group flex cursor-pointer select-none items-center gap-2 px-3 py-2">
        <ChevronIcon className="h-3 w-3 shrink-0 text-ink-3 transition-transform group-open:rotate-90" />
        <span className="text-xs font-medium text-ink-2">工具轨迹</span>
        <span className="font-mono text-[11px] text-ink-3">×{tools.length}</span>
      </summary>
      <ul className="divide-y divide-edge border-t border-edge">
        {tools.map((t) => {
          const meta = STATUS_META[t.status];
          const running = t.status === "running";
          return (
            <li key={t.callId}>
              <details className="group/row">
                <summary className="flex cursor-pointer select-none flex-wrap items-center gap-1.5 px-3 py-2 transition hover:bg-hover/50">
                  <span
                    className={`inline-block h-1.5 w-1.5 shrink-0 rounded-full ${running ? "animate-pulse" : ""}`}
                    style={{ background: meta.dot }}
                    aria-hidden
                  />
                  <span className="font-mono text-xs font-semibold text-ink-2">{t.tool}</span>
                  <TierBadge tier={t.tier} />
                  <span className="text-[11px] text-ink-3">{t.origin}</span>
                  <span
                    className={`ml-auto font-mono text-[11px] tabular-nums ${running ? "animate-pulse" : ""}`}
                    style={{ color: meta.text }}
                  >
                    {meta.label}
                    {typeof t.ms === "number" && t.ms > 0 ? ` · ${t.ms}ms` : ""}
                  </span>
                  <ChevronIcon className="h-3 w-3 shrink-0 text-ink-3 opacity-0 transition-transform group-open/row:rotate-90 group-hover/row:opacity-100" />
                </summary>
                <div className="space-y-1.5 px-3 pb-2.5">
                  <pre className="overflow-x-auto rounded-lg border border-edge bg-canvas p-2 font-mono text-[11px] leading-5 text-ink-3">
                    {JSON.stringify(t.args, null, 2)}
                  </pre>
                  {t.preview ? (
                    <pre className="max-h-40 overflow-auto whitespace-pre-wrap rounded-lg border border-edge bg-canvas p-2 font-mono text-[11px] leading-5 text-ink-2">
                      {t.preview}
                    </pre>
                  ) : null}
                </div>
              </details>
            </li>
          );
        })}
      </ul>
    </details>
  );
}
