"use client";

// 执行图谱：主 Agent → 子 Agent(→工具调用) → 汇总 的有向图。
// 纯 SVG 绘制节点与连线（零依赖），节点内容用 foreignObject 嵌入 HTML 排版。
// 视觉语言：深色面板 + 细线节点 + 状态点/左标（不再整块填充）；
// running 节点行军蚁虚线边框、running 连线琥珀流光；实时计时用等宽数字。
import { useMemo } from "react";

import { ChevronIcon } from "./icons";
import { useNow } from "@/hooks/useNow";
import type { ExecutionGraphModel, GraphNodeStatus, SubAgentNode } from "@/lib/types";

// 状态 → 信号色（GitHub Dark 降饱和系）：点 / 左标 / 文字共用
const STATUS: Record<GraphNodeStatus, { dot: string; text: string; label: string }> = {
  pending: { dot: "#6e7681", text: "#8b949e", label: "等待" },
  running: { dot: "#d29922", text: "#d29922", label: "执行中" },
  ok: { dot: "#3fb950", text: "#3fb950", label: "完成" },
  failed: { dot: "#f85149", text: "#f85149", label: "失败" },
};

// 表面与线条
const NODE_FILL = "#141920";
const NODE_STROKE = "#2c3440";
const LINE = "#2a323d";
const ACCENT = "#e3b341";

// 布局常量（单位 px）
const NODE_W = 176;
const NODE_H = 64;
const TOOL_H = 34;
const GAP_X = 16;
const GAP_Y = 46;
const MAIN_H = 56;
const SUMMARY_H = 56;

function fmtMs(ms?: number): string {
  if (typeof ms !== "number" || ms <= 0) return "";
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${ms}ms`;
}

/** 节点左侧状态条（3px 圆角短棒） */
function StatusBar({ x, y, h, color }: { x: number; y: number; h: number; color: string }) {
  return (
    <rect x={x} y={y + 10} width={3} height={Math.max(0, h - 20)} rx={1.5} fill={color} />
  );
}

/** 状态点（执行中呼吸） */
function StatusDot({ color, pulse }: { color: string; pulse?: boolean }) {
  return (
    <span
      className={`inline-block h-1.5 w-1.5 shrink-0 rounded-full ${pulse ? "animate-pulse" : ""}`}
      style={{ background: color }}
      aria-hidden
    />
  );
}

/** 单个子 Agent 节点卡片（foreignObject 内 HTML，底板由 SVG rect 承担） */
function SubAgentCard({ node, liveMs }: { node: SubAgentNode; liveMs?: number }) {
  const meta = STATUS[node.status];
  const isRunning = node.status === "running";
  const elapsed = isRunning && liveMs !== undefined ? liveMs : node.ms;
  return (
    <div className="flex h-full w-full flex-col justify-between px-2.5 py-1.5">
      <div className="flex items-center gap-1.5">
        <StatusDot color={meta.dot} pulse={isRunning} />
        <span className="truncate rounded bg-mem/10 px-1 font-mono text-[11px] font-semibold leading-4 text-mem/75">
          {node.agent}
        </span>
      </div>
      <div className="truncate text-[11px] leading-4 text-ink-2" title={node.task}>
        {node.task || "…"}
      </div>
      <div className="flex items-center justify-between">
        <span className="text-[11px] leading-4" style={{ color: meta.text }}>
          {meta.label}
        </span>
        <span className="font-mono text-[11px] leading-4 tabular-nums text-ink-3">
          {elapsed !== undefined && elapsed > 0 ? fmtMs(elapsed) : isRunning ? "0ms" : ""}
        </span>
      </div>
      {node.error ? (
        <div className="truncate text-[11px] leading-4 text-bad" title={node.error}>
          {node.error}
        </div>
      ) : null}
    </div>
  );
}

/** 工具调用小节点（foreignObject 内 HTML） */
function ToolCard({
  tool,
  status,
  ms,
  liveMs,
}: {
  tool: string;
  status: GraphNodeStatus;
  ms?: number;
  liveMs?: number;
}) {
  const meta = STATUS[status];
  const isRunning = status === "running";
  const elapsed = isRunning && liveMs !== undefined ? liveMs : ms;
  return (
    <div className="flex h-full w-full items-center justify-between px-2.5">
      <span className="flex min-w-0 items-center gap-1.5">
        <StatusDot color={meta.dot} pulse={isRunning} />
        <span
          className="truncate font-mono text-[11px]"
          style={{ color: status === "failed" ? STATUS.failed.dot : "#9aa4b2" }}
          title={tool}
        >
          {tool}
        </span>
      </span>
      <span className="ml-1 shrink-0 font-mono text-[11px] tabular-nums text-ink-3">
        {elapsed !== undefined && elapsed > 0 ? fmtMs(elapsed) : isRunning ? "0ms" : ""}
      </span>
    </div>
  );
}

export default function ExecutionGraph({ graph }: { graph: ExecutionGraphModel }) {
  const hasRunning = useMemo(
    () =>
      graph.status === "running" ||
      graph.subAgents.some((n) => n.status === "running" || n.tools.some((t) => t.status === "running")),
    [graph],
  );
  const now = useNow(hasRunning);

  const subAgents = graph.subAgents;
  const count = subAgents.length;

  // 计算布局：每个子 Agent 一列，列宽 = 节点宽；工具竖排在节点下方
  // 无子 Agent 时（纯主 Agent 直接回答），仍保留「主 Agent → 汇总」单链路
  const maxTools = Math.max(1, ...subAgents.map((n) => n.tools.length));
  const colW = NODE_W + GAP_X;
  const totalW = Math.max(400, count * colW - GAP_X + 24);
  const subTop = MAIN_H + GAP_Y;
  const toolsTop = subTop + NODE_H + 10;
  // 无子 Agent 时汇总节点直接紧贴主 Agent（跳过空工具区）
  const summaryTop = count === 0 ? MAIN_H + GAP_Y : toolsTop + maxTools * (TOOL_H + 6) + 28;
  const totalH = summaryTop + SUMMARY_H + 16;

  // 各子 Agent 列的中心 X
  const centers = subAgents.map((_, i) => 12 + i * colW + NODE_W / 2);
  const mainCenterX = totalW / 2;

  // 主 Agent 状态：整体 done → 完成；否则执行中（全程实时计时）
  const mainStatus: GraphNodeStatus = graph.status === "done" ? "ok" : "running";
  const summaryStatus: GraphNodeStatus =
    graph.status === "done" ? (graph.failCount > 0 ? "failed" : "ok") : "pending";
  const mainLiveMs = graph.mainStartedAt ? now - graph.mainStartedAt : undefined;

  // 连线样式：running 流光 / ok 绿 / failed 红 / 其余暗灰
  function lineProps(status: GraphNodeStatus) {
    if (status === "running")
      return { stroke: ACCENT, strokeWidth: 1.3, className: "svg-flow" };
    if (status === "ok") return { stroke: STATUS.ok.dot, strokeWidth: 1.2, opacity: 0.45 };
    if (status === "failed") return { stroke: STATUS.failed.dot, strokeWidth: 1.2, opacity: 0.55 };
    return { stroke: LINE, strokeWidth: 1.2, strokeDasharray: "3 3" };
  }

  return (
    <details
      open={graph.status === "running"}
      className="mt-3 overflow-hidden rounded-xl border border-edge bg-panel"
    >
      <summary className="group flex cursor-pointer select-none items-center gap-2 px-3 py-2">
        <ChevronIcon className="h-3 w-3 shrink-0 text-ink-3 transition-transform group-open:rotate-90" />
        <span className="font-mono text-[11px] font-semibold uppercase tracking-[0.15em] text-accent">
          执行图谱
        </span>
        <span className="font-mono text-[11px] text-ink-3">×{count}</span>
        {graph.status === "running" ? (
          <span className="flex items-center gap-1.5 text-[11px] text-run">
            <StatusDot color={STATUS.running.dot} pulse />
            执行中…
          </span>
        ) : (
          <span className="ml-auto truncate font-mono text-[11px] text-ink-3">
            {graph.okCount > 0 ? `完成 ${graph.okCount}` : ""}
            {graph.failCount > 0 ? `${graph.okCount > 0 ? " · " : ""}失败 ${graph.failCount}` : ""}
            {graph.totalMs ? ` · ${fmtMs(graph.totalMs)}` : ""}
          </span>
        )}
      </summary>
      <div className="border-t border-edge bg-canvas/40 px-2 pb-2 pt-2">
        <svg width="100%" viewBox={`0 0 ${totalW} ${totalH}`} className="block">
          {/* 主 Agent 节点：琥珀描边 */}
          <rect
            x={mainCenterX - NODE_W / 2}
            y={0}
            width={NODE_W}
            height={MAIN_H}
            rx={10}
            fill={NODE_FILL}
            stroke={ACCENT}
            strokeWidth={1.2}
            opacity={mainStatus === "running" ? 0.85 : 1}
            className={mainStatus === "running" ? "svg-ants" : undefined}
          />
          <StatusBar
            x={mainCenterX - NODE_W / 2}
            y={0}
            h={MAIN_H}
            color={STATUS[mainStatus].dot}
          />
          <foreignObject x={mainCenterX - NODE_W / 2} y={0} width={NODE_W} height={MAIN_H}>
            <div className="flex h-full flex-col items-center justify-center gap-1">
              <span className="rounded bg-accent px-1.5 py-0.5 font-mono text-[11px] font-bold leading-4 text-canvas">
                主 AGENT
              </span>
              <span className="px-2 text-center text-[11px] leading-4 text-ink-3">
                {graph.status === "done"
                  ? count > 0
                    ? "已完成全部委派与汇总"
                    : "已直接完成回答"
                  : "分析问题并拆分/委派子任务…"}
              </span>
              {mainLiveMs !== undefined && mainLiveMs > 0 ? (
                <span
                  className={`font-mono text-[11px] leading-4 tabular-nums ${
                    mainStatus === "running" ? "animate-pulse text-accent" : "text-ink-3"
                  }`}
                >
                  {fmtMs(mainLiveMs)}
                </span>
              ) : null}
            </div>
          </foreignObject>

          {/* 主 Agent → 各子 Agent 连线 */}
          {centers.map((cx, i) => (
            <line
              key={`m2s-${i}`}
              x1={mainCenterX}
              y1={MAIN_H}
              x2={cx}
              y2={subTop}
              {...lineProps(subAgents[i].status)}
            />
          ))}

          {/* 无子 Agent 时：主 Agent → 汇总 直连（单链路） */}
          {count === 0 ? (
            <line
              x1={mainCenterX}
              y1={MAIN_H}
              x2={mainCenterX}
              y2={summaryTop}
              {...lineProps(graph.status === "running" ? "running" : "ok")}
            />
          ) : null}

          {/* 子 Agent 节点 + 工具 + 连线 */}
          {subAgents.map((node, i) => {
            const cx = centers[i];
            const meta = STATUS[node.status];
            const tools = node.tools;
            return (
              <g key={node.id}>
                {/* 子 Agent 节点 */}
                <rect
                  x={cx - NODE_W / 2}
                  y={subTop}
                  width={NODE_W}
                  height={NODE_H}
                  rx={8}
                  fill={NODE_FILL}
                  stroke={node.status === "running" ? ACCENT : NODE_STROKE}
                  strokeWidth={1.2}
                  className={node.status === "running" ? "svg-ants" : undefined}
                />
                <StatusBar x={cx - NODE_W / 2} y={subTop} h={NODE_H} color={meta.dot} />
                <foreignObject x={cx - NODE_W / 2} y={subTop} width={NODE_W} height={NODE_H}>
                  <SubAgentCard
                    node={node}
                    liveMs={node.startedAt ? now - node.startedAt : undefined}
                  />
                </foreignObject>

                {/* 工具连线（链式：节点→工具1→工具2…，避免贯穿中间卡片） */}
                {tools.map((t, ti) => {
                  const ty = toolsTop + ti * (TOOL_H + 6);
                  const fromY = ti === 0 ? subTop + NODE_H : toolsTop + (ti - 1) * (TOOL_H + 6) + TOOL_H;
                  return (
                    <g key={t.callId}>
                      <line x1={cx} y1={fromY} x2={cx} y2={ty} {...lineProps(t.status)} />
                      <rect
                        x={cx - NODE_W / 2}
                        y={ty}
                        width={NODE_W}
                        height={TOOL_H}
                        rx={6}
                        fill={NODE_FILL}
                        stroke={t.status === "running" ? ACCENT : NODE_STROKE}
                        strokeWidth={1.1}
                        className={t.status === "running" ? "svg-ants" : undefined}
                      />
                      <foreignObject x={cx - NODE_W / 2} y={ty} width={NODE_W} height={TOOL_H}>
                        <ToolCard
                          tool={t.tool}
                          status={t.status}
                          ms={t.ms}
                          liveMs={t.startedAt ? now - t.startedAt : undefined}
                        />
                      </foreignObject>
                    </g>
                  );
                })}

                {/* 子 Agent → 汇总连线 */}
                <line
                  x1={cx}
                  y1={toolsTop + tools.length * (TOOL_H + 6) - 6}
                  x2={mainCenterX}
                  y2={summaryTop}
                  {...lineProps(node.status)}
                />
              </g>
            );
          })}

          {/* 汇总节点 */}
          <rect
            x={mainCenterX - NODE_W / 2}
            y={summaryTop}
            width={NODE_W}
            height={SUMMARY_H}
            rx={10}
            fill={NODE_FILL}
            stroke={summaryStatus === "pending" ? NODE_STROKE : STATUS[summaryStatus].dot}
            strokeWidth={1.2}
            opacity={summaryStatus === "pending" ? 1 : 0.9}
          />
          <StatusBar
            x={mainCenterX - NODE_W / 2}
            y={summaryTop}
            h={SUMMARY_H}
            color={STATUS[summaryStatus].dot}
          />
          <foreignObject x={mainCenterX - NODE_W / 2} y={summaryTop} width={NODE_W} height={SUMMARY_H}>
            <div className="flex h-full flex-col items-center justify-center gap-1">
              <span className="rounded bg-accent/15 px-1.5 py-0.5 font-mono text-[11px] font-bold leading-4 text-accent">
                汇总
              </span>
              <span className="px-2 text-center text-[11px] leading-4 text-ink-3">
                {summaryStatus === "pending"
                  ? count === 0
                    ? "主 Agent 分析中…"
                    : "等待子任务结果…"
                  : summaryStatus === "failed"
                    ? `完成 ${graph.okCount} · 失败 ${graph.failCount}`
                    : count === 0
                      ? "已完成"
                      : `完成 ${graph.okCount} 个子任务`}
              </span>
            </div>
          </foreignObject>
        </svg>
      </div>
    </details>
  );
}
