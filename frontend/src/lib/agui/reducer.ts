// AG-UI 1.0 事件流 → 现有视图模型（ChatMessage/ToolTraceItem/ExecutionGraphModel）。
// 自 T13 原型 aguiReducer.ts 移植（PR4 Step 2），按实施方案补全四项：
//   yuan.memory_recalled（S2.8）、runId 记录（S2.13）、restoreFromPending（S2.12，原在
//   simulateServer.ts）、argsBuf 沿用原型。
// 契约来源：spec v1.1 + 票 01/05/06/07/08/09/10/11 的 Resolution；协议类型 @ag-ui/core。
// 纯函数、不碰 DOM；hook（Step 3）与测试（录制流回放）都只往里喂事件。
import type { Event } from "@ag-ui/core";

import type {
  ChatMessage,
  ExecutionGraphModel,
  GraphToolNode,
  KnowledgeChunk,
  PendingInterrupt,
  SubAgentNode,
  ToolTraceItem,
} from "@/lib/types";

// ---------------------------------------------------------------------------
// 动作与状态

/** 归约器入参：AG-UI 事件 + 传输层事实（断流/HTTP 错误）+ 会话编排（开轮/用户消息） */
export type AguiAction =
  | { t: "reset" }
  | { t: "restore"; state: AguiState }
  | { t: "user"; id: string; content: string }
  /** 开一轮：resume=false 新建 assistant 气泡；resume=true 续用当前气泡（审批/追问续跑） */
  | { t: "beginRun"; resume: boolean; now: number }
  | { t: "agui"; ev: Event; now: number }
  /** 用户已提交决定：立即收起中断面板 */
  | { t: "decide" }
  /** 流结束但没等到 RUN_FINISHED —— truncated run（票 08：呈现为「连接中断」） */
  | { t: "truncated"; now: number }
  /** 流前 HTTP 错误（409/422/401 等） */
  | { t: "httpError"; status: number; message: string };

export type RunStatus =
  | "idle"
  | "running"
  | "awaiting_input"
  | "done"
  | "stopped"
  | "disconnected"
  | "error";

export interface AguiState {
  messages: ChatMessage[];
  /** 当前正在接收流式更新的 assistant 消息 id（续跑复用同一条） */
  activeId: string;
  pendingInterrupts: PendingInterrupt[];
  runStatus: RunStatus;
  /** 流前错误（fatalError：弹窗区域展示） */
  fatalError: string;
  /** fanout_start 的任务文案映射（task_id → task），SUBAGENT_STARTED.description 之外的兜底 */
  fanoutTasks: Record<string, string>;
  /** TOOL_CALL_ARGS 增量累积缓冲（callId → 已收片段；ARGS 语义是增量累积，票 11） */
  argsBuf: Record<string, string>;
  /** 最近一次 RUN_STARTED 的 runId（停止按钮调取消端点用，S2.13） */
  runId: string;
  /** 已消费事件计数（走查状态面板用） */
  eventCount: number;
}

export const initialState: AguiState = {
  messages: [],
  activeId: "",
  pendingInterrupts: [],
  runStatus: "idle",
  fatalError: "",
  fanoutTasks: {},
  argsBuf: {},
  runId: "",
  eventCount: 0,
};

// ---------------------------------------------------------------------------
// 小工具

function emptyAssistant(id: string): ChatMessage {
  return {
    id,
    role: "assistant",
    content: "",
    tools: [],
    citations: [],
    memoryCount: 0,
    streaming: true,
    graph: { status: "running", subAgents: [], okCount: 0, failCount: 0, mainStartedAt: Date.now() },
  };
}

/** 主图工具轨迹里找 callId；子 Agent 泳道内单独处理 */
function patchMainTool(
  tools: ToolTraceItem[],
  callId: string,
  patch: Partial<ToolTraceItem>,
): ToolTraceItem[] {
  return tools.map((t) => (t.callId === callId ? { ...t, ...patch } : t));
}

function patchLaneTool(
  graph: ExecutionGraphModel,
  callId: string,
  patch: Partial<GraphToolNode>,
): ExecutionGraphModel {
  return {
    ...graph,
    subAgents: graph.subAgents.map((n) => ({
      ...n,
      tools: n.tools.map((it) => (it.callId === callId ? { ...it, ...patch } : it)),
    })),
  };
}

function patchSubAgent(
  graph: ExecutionGraphModel,
  subagentRunId: string,
  patch: Partial<SubAgentNode>,
): ExecutionGraphModel {
  return {
    ...graph,
    subAgents: graph.subAgents.map((n) => (n.id === subagentRunId ? { ...n, ...patch } : n)),
  };
}

function laneNode(graph: ExecutionGraphModel, subagentRunId: string): SubAgentNode | undefined {
  return graph.subAgents.find((n) => n.id === subagentRunId);
}

const ORCHESTRATOR = /^(fan_out|delegate_to_.+)$/;

/** Interrupt（协议对象）→ 视图模型 PendingInterrupt */
function toPendingInterrupt(it: Record<string, unknown>): PendingInterrupt {
  const meta = (it.metadata ?? {}) as Record<string, unknown>;
  return {
    interruptId: String(it.id ?? ""),
    callId: it.toolCallId ? String(it.toolCallId) : undefined,
    tool:
      (meta.tool as string) ??
      (it.reason === "input_required" ? "意图追问" : String(it.message ?? "").split("(")[0]),
    tier: (meta.tier as string) ?? "",
    reason: String(it.reason ?? ""),
    message: String(it.message ?? ""),
    responseSchema: it.responseSchema as Record<string, unknown> | undefined,
  };
}

function safeParse(raw: string): Record<string, unknown> {
  try {
    const value = JSON.parse(raw) as unknown;
    return value && typeof value === "object" ? (value as Record<string, unknown>) : {};
  } catch {
    return { _raw: raw };
  }
}

// ---------------------------------------------------------------------------
// 归约器本体

export function reduce(state: AguiState, action: AguiAction): AguiState {
  switch (action.t) {
    case "reset":
      return { ...initialState };

    case "restore":
      return action.state;

    case "user":
      return {
        ...state,
        messages: [
          ...state.messages,
          {
            id: action.id,
            role: "user",
            content: action.content,
            tools: [],
            citations: [],
            memoryCount: 0,
          },
        ],
      };

    case "beginRun": {
      if (action.resume && state.activeId) {
        // 续跑：复用当前 assistant 气泡（审批/追问续跑语义，S2.11）
        return {
          ...state,
          runStatus: "running",
          fatalError: "",
          messages: state.messages.map((m) =>
            m.id === state.activeId ? { ...m, streaming: true, error: undefined } : m,
          ),
        };
      }
      const bot = emptyAssistant(`bot-${action.now}-${state.messages.length}`);
      return {
        ...state,
        messages: [...state.messages, bot],
        activeId: bot.id,
        runStatus: "running",
        fatalError: "",
      };
    }

    case "decide":
      return { ...state, pendingInterrupts: [] };

    case "truncated": {
      // 只在 running 态生效：已终态的 run 不被流结束覆盖（S2.10）
      if (state.runStatus !== "running") return state;
      return {
        ...state,
        runStatus: "disconnected",
        pendingInterrupts: [],
        messages: state.messages.map((m) =>
          m.id === state.activeId
            ? {
                ...m,
                streaming: false,
                stopped: "disconnected",
                graph: m.graph ? { ...m.graph, status: "done" } : undefined,
              }
            : m,
        ),
      };
    }

    case "httpError":
      return {
        ...state,
        runStatus: "error",
        fatalError: action.message,
        messages: state.messages.map((m) =>
          m.id === state.activeId ? { ...m, streaming: false } : m,
        ),
      };

    case "agui":
      return reduceEvent(state, action.ev, action.now);
  }
}

function reduceEvent(state: AguiState, ev: Event, now: number): AguiState {
  const active = state.messages.find((m) => m.id === state.activeId);
  const next = { ...state, eventCount: state.eventCount + 1 };

  switch (ev.type) {
    // ------------------------------------------------------------------ runId（S2.13）
    case "RUN_STARTED":
      return { ...next, runId: ev.runId };

    // ------------------------------------------------------------------ 文本
    case "TEXT_MESSAGE_CONTENT":
      if (!active) return state;
      return {
        ...next,
        messages: state.messages.map((m) =>
          m.id === active.id ? { ...m, content: m.content + ev.delta } : m,
        ),
      };

    // ------------------------------------------------------------------ 思考（票 09：REASONING_* 流式拼接；快照回填同源，S2.6）
    case "REASONING_MESSAGE_CONTENT":
      if (!active) return state;
      return {
        ...next,
        messages: state.messages.map((m) =>
          m.id === active.id ? { ...m, reasoning: (m.reasoning ?? "") + ev.delta } : m,
        ),
      };
    case "REASONING_END":
      if (!active) return state;
      return {
        ...next,
        messages: state.messages.map((m) =>
          m.id === active.id ? { ...m, reasoning: (m.reasoning ?? "") + "\n\n" } : m,
        ),
      };

    // ------------------------------------------------------------------ 工具调用（票 11：执行时发射、ARGS 增量累积、原始参数）
    case "TOOL_CALL_START": {
      if (!active) return state;
      const callId = ev.toolCallId;
      const lane = ev.subagentRunId;
      return {
        ...next,
        messages: state.messages.map((m) => {
          if (m.id !== active.id) return m;
          // 子 Agent 泳道：归入对应 SUBAGENT 节点（S2.5）
          if (lane && m.graph && laneNode(m.graph, lane)) {
            const item: GraphToolNode = {
              callId,
              tool: ev.toolCallName,
              status: "running",
              startedAt: now,
            };
            return {
              ...m,
              graph: patchSubAgent(m.graph, lane, {
                tools: [...(laneNode(m.graph, lane)?.tools ?? []), item],
              }),
            };
          }
          // 委派调度工具已在图谱中表达，不进主轨迹
          if (ORCHESTRATOR.test(ev.toolCallName)) return m;
          const item: ToolTraceItem = {
            callId,
            tool: ev.toolCallName,
            tier: "",
            origin: "main",
            args: {},
            status: "running",
          };
          return { ...m, tools: [...m.tools, item] };
        }),
      };
    }
    case "TOOL_CALL_ARGS":
      // 增量累积（兼容整份单条），END 到达时统一解析（S2.3）
      return {
        ...next,
        argsBuf: { ...state.argsBuf, [ev.toolCallId]: (state.argsBuf[ev.toolCallId] ?? "") + ev.delta },
      };
    case "TOOL_CALL_END": {
      if (!active) return next;
      const args = safeParse(state.argsBuf[ev.toolCallId] ?? "");
      return {
        ...next,
        messages: state.messages.map((m) => {
          if (m.id !== active.id) return m;
          if (m.graph?.subAgents.some((n) => n.tools.some((it) => it.callId === ev.toolCallId))) {
            return { ...m, graph: patchLaneTool(m.graph, ev.toolCallId, { args }) };
          }
          return { ...m, tools: patchMainTool(m.tools, ev.toolCallId, { args }) };
        }),
      };
    }
    case "TOOL_CALL_RESULT": {
      if (!active) return next;
      const preview = typeof ev.content === "string" ? ev.content : JSON.stringify(ev.content);
      return {
        ...next,
        messages: state.messages.map((m) => {
          if (m.id !== active.id) return m;
          if (m.graph?.subAgents.some((n) => n.tools.some((it) => it.callId === ev.toolCallId))) {
            return { ...m, graph: patchLaneTool(m.graph, ev.toolCallId, { preview }) };
          }
          return { ...m, tools: patchMainTool(m.tools, ev.toolCallId, { preview }) };
        }),
      };
    }

    // ------------------------------------------------------------------ CUSTOM 信封（票 11）+ 批次 + 引用 + 记忆 + 改参回放（票 06）
    case "CUSTOM": {
      const v = (ev.value ?? {}) as Record<string, unknown>;
      switch (ev.name) {
        case "yuan.tool_started": {
          if (!active) return next;
          const callId = String(v.callId ?? "");
          return {
            ...next,
            messages: state.messages.map((m) => {
              if (m.id !== active.id) return m;
              if (m.graph?.subAgents.some((n) => n.tools.some((it) => it.callId === callId))) {
                return { ...m, graph: patchLaneTool(m.graph, callId, { tier: String(v.tier ?? "") }) };
              }
              return {
                ...m,
                tools: patchMainTool(m.tools, callId, {
                  tier: String(v.tier ?? ""),
                  origin: String(v.origin ?? "main"),
                }),
              };
            }),
          };
        }
        case "yuan.tool_finished": {
          if (!active) return next;
          const callId = String(v.callId ?? "");
          const ok = Boolean(v.ok);
          const ms = Number(v.latencyMs ?? 0);
          return {
            ...next,
            messages: state.messages.map((m) => {
              if (m.id !== active.id) return m;
              if (m.graph?.subAgents.some((n) => n.tools.some((it) => it.callId === callId))) {
                return {
                  ...m,
                  graph: patchLaneTool(m.graph, callId, { status: ok ? "ok" : "failed", ms }),
                };
              }
              return { ...m, tools: patchMainTool(m.tools, callId, { status: ok ? "ok" : "failed", ms }) };
            }),
          };
        }
        case "yuan.fanout_start": {
          const tasks = (v.tasks ?? []) as { task_id: string; task: string }[];
          return {
            ...next,
            fanoutTasks: Object.fromEntries(tasks.map((t) => [t.task_id, t.task])),
          };
        }
        case "yuan.fanout_end": {
          if (!active?.graph) return next;
          return {
            ...next,
            messages: state.messages.map((m) =>
              m.id === active.id
                ? {
                    ...m,
                    graph: {
                      ...m.graph!,
                      status: "done",
                      okCount: Number(v.okCount ?? m.graph!.okCount),
                      failCount: Number(v.failCount ?? m.graph!.failCount),
                      totalMs: Number(v.ms ?? 0) || m.graph!.totalMs,
                    },
                  }
                : m,
            ),
          };
        }
        case "yuan.citation": {
          if (!active) return next;
          const items = (v.items ?? []) as unknown as KnowledgeChunk[];
          return {
            ...next,
            messages: state.messages.map((m) =>
              m.id === active.id ? { ...m, citations: items } : m,
            ),
          };
        }
        case "yuan.memory_recalled": {
          // 记忆召回（S2.8：旧协议 memory_recalled 帧的平移，原型缺）
          if (!active) return next;
          return {
            ...next,
            messages: state.messages.map((m) =>
              m.id === active.id ? { ...m, memoryCount: Number(v.count ?? 0) } : m,
            ),
          };
        }
        case "yuan.approval_decided": {
          // 续跑流还原决定：改参批准 → 轨迹入参整体替换（S2.4，票 06）
          if (!active) return next;
          const callId = String(v.callId ?? "");
          const approved = Boolean(v.approved);
          const edited = v.editedArgs as Record<string, unknown> | undefined;
          return {
            ...next,
            messages: state.messages.map((m) => {
              if (m.id !== active.id) return m;
              const laneHit = m.graph?.subAgents.some((n) => n.tools.some((it) => it.callId === callId));
              const patch: Partial<ToolTraceItem> = {
                ...(approved ? { status: "running" as const } : {}),
                ...(edited ? { args: edited } : {}),
              };
              if (laneHit && m.graph) {
                return { ...m, graph: patchLaneTool(m.graph, callId, patch as Partial<GraphToolNode>) };
              }
              return { ...m, tools: patchMainTool(m.tools, callId, patch) };
            }),
          };
        }
        default:
          return next;
      }
    }

    // ------------------------------------------------------------------ 子 Agent（票 05）
    case "SUBAGENT_STARTED": {
      if (!active) return next;
      const node: SubAgentNode = {
        id: ev.subagentRunId,
        agent: ev.name,
        task: ev.description ?? state.fanoutTasks[ev.subagentRunId] ?? "",
        status: "running",
        startedAt: now,
        taskId: ev.subagentRunId,
        tools: [],
      };
      return {
        ...next,
        messages: state.messages.map((m) =>
          m.id === active.id && m.graph
            ? { ...m, graph: { ...m.graph, subAgents: [...m.graph.subAgents, node] } }
            : m,
        ),
      };
    }
    case "SUBAGENT_FINISHED": {
      if (!active?.graph) return next;
      const result = (ev.result ?? {}) as { ms?: number };
      return {
        ...next,
        messages: state.messages.map((m) =>
          m.id === active.id && m.graph
            ? {
                ...m,
                graph: {
                  ...patchSubAgent(m.graph, ev.subagentRunId, { status: "ok", ms: result.ms }),
                  okCount: m.graph.okCount + 1,
                },
              }
            : m,
        ),
      };
    }
    case "SUBAGENT_ERROR": {
      if (!active?.graph) return next;
      return {
        ...next,
        messages: state.messages.map((m) =>
          m.id === active.id && m.graph
            ? {
                ...m,
                graph: {
                  ...patchSubAgent(m.graph, ev.subagentRunId, { status: "failed", error: ev.message }),
                  failCount: m.graph.failCount + 1,
                },
              }
            : m,
        ),
      };
    }

    // ------------------------------------------------------------------ 快照（票 10/11：补全预览；票 09：思考回填同源）
    case "MESSAGES_SNAPSHOT": {
      if (!active) return next;
      const toolContents = new Map<string, string>();
      const reasoningTexts: string[] = [];
      for (const msg of ev.messages) {
        if (msg.role === "tool" && msg.toolCallId) {
          toolContents.set(String(msg.toolCallId), String(msg.content ?? ""));
        } else if (msg.role === "reasoning") {
          reasoningTexts.push(String(msg.content ?? ""));
        }
      }
      return {
        ...next,
        messages: state.messages.map((m) => {
          if (m.id !== active.id) return m;
          const patch = (x: ChatMessage): ChatMessage => ({
            ...x,
            tools: x.tools.map((t) =>
              toolContents.has(t.callId) ? { ...t, preview: toolContents.get(t.callId)! } : t,
            ),
            reasoning: x.reasoning || (reasoningTexts.length ? reasoningTexts.join("\n\n") : undefined),
            graph: x.graph
              ? {
                  ...x.graph,
                  subAgents: x.graph.subAgents.map((n) => ({
                    ...n,
                    tools: n.tools.map((t) =>
                      toolContents.has(t.callId) ? { ...t, preview: toolContents.get(t.callId)! } : t,
                    ),
                  })),
                }
              : undefined,
          });
          return patch(m);
        }),
      };
    }

    // ------------------------------------------------------------------ 收尾三分（S2.10，票 08）
    case "RUN_FINISHED": {
      const usageArr = ev.usage ?? [];
      const tokensIn = usageArr.reduce((s, u) => s + (u.inputTokens ?? 0), 0);
      const tokensOut = usageArr.reduce((s, u) => s + (u.outputTokens ?? 0), 0);
      const outcome = ev.outcome;

      if (outcome?.type === "interrupt") {
        // 中断边界 → pendingInterrupts 驱动审批/追问 UI；被中断的工具标待审批（S2.9）
        const interrupts = (outcome.interrupts ?? []) as unknown as Record<string, unknown>[];
        const interruptedCalls = new Set(interrupts.map((it) => String(it.toolCallId ?? "")));
        return {
          ...next,
          runStatus: "awaiting_input",
          pendingInterrupts: interrupts.map(toPendingInterrupt),
          messages: state.messages.map((m) =>
            m.id === state.activeId
              ? {
                  ...m,
                  streaming: false,
                  tools: m.tools.map((t) =>
                    interruptedCalls.has(t.callId) ? { ...t, status: "awaiting_approval" as const } : t,
                  ),
                }
              : m,
          ),
        };
      }

      if (outcome?.type === "cancelled") {
        // 取消 → 中性「已停止」，不得呈现为成功/失败；在途调用收口
        return {
          ...next,
          runStatus: "stopped",
          pendingInterrupts: [],
          messages: state.messages.map((m) =>
            m.id === state.activeId
              ? {
                  ...m,
                  streaming: false,
                  stopped: "stopped",
                  usage: usageArr.length ? { tokensIn, tokensOut } : m.usage,
                  graph: m.graph
                    ? {
                        ...m.graph,
                        status: "done",
                        subAgents: m.graph.subAgents.map((n) => ({
                          ...n,
                          tools: n.tools.map((t) =>
                            t.status === "running"
                              ? { ...t, status: "failed" as const, preview: t.preview ?? "（已停止，未产生结果）" }
                              : t,
                          ),
                        })),
                      }
                    : undefined,
                  tools: m.tools.map((t) =>
                    t.status === "running"
                      ? { ...t, status: "failed" as const, preview: t.preview ?? "（已停止，未产生结果）" }
                      : t,
                  ),
                }
              : m,
          ),
        };
      }

      // success（或未带 outcome 的兼容收尾）
      return {
        ...next,
        runStatus: "done",
        pendingInterrupts: [],
        messages: state.messages.map((m) =>
          m.id === state.activeId
            ? {
                ...m,
                streaming: false,
                usage: usageArr.length ? { tokensIn, tokensOut } : m.usage,
                graph: m.graph ? { ...m.graph, status: "done" } : undefined,
              }
            : m,
        ),
      };
    }

    case "RUN_ERROR":
      return {
        ...next,
        runStatus: "error",
        pendingInterrupts: [],
        messages: state.messages.map((m) =>
          m.id === state.activeId
            ? {
                ...m,
                streaming: false,
                error: ev.message,
                // 图谱同步收口（P-08：漏了这步 error 轮会永远显示「执行中…」）
                graph: m.graph ? { ...m.graph, status: "done" } : undefined,
              }
            : m,
        ),
      };

    default:
      return next;
  }
}

// ---------------------------------------------------------------------------
// 刷新恢复（S2.12）：GET /v1/sessions/{id}/pending → 视图状态（确认项 D）
//
// 中断的那一轮不落业务表，pending.messages 是重建这一轮的唯一来源：
// user/assistant/tool 重建气泡与工具轨迹（原始入参做改参表单初值），
// reasoning 重建思考折叠；interrupts 重弹面板。
export function restoreFromPending(resp: {
  interrupts: Record<string, unknown>[];
  messages: Record<string, unknown>[];
}): AguiState {
  const messages: ChatMessage[] = [];
  let activeId = "";
  const interruptedCalls = new Set(
    resp.interrupts.map((it) => String(it.toolCallId ?? "")),
  );
  const pendingInterrupts: PendingInterrupt[] = resp.interrupts.map(toPendingInterrupt);
  for (const m of resp.messages as Array<Record<string, unknown>>) {
    if (m.role === "user") {
      messages.push({
        id: String(m.id),
        role: "user",
        content: String(m.content ?? ""),
        tools: [],
        citations: [],
        memoryCount: 0,
      });
    } else if (m.role === "reasoning") {
      // 挂起轮的思考（合成中断的追问文本不算思考，审批轮的思考在此）：附到最后一条 assistant
      for (let i = messages.length - 1; i >= 0; i -= 1) {
        const candidate = messages[i];
        if (candidate.role === "assistant") {
          candidate.reasoning = String(m.content ?? "");
          break;
        }
      }
    } else if (m.role === "assistant") {
      const calls = (m.toolCalls ?? []) as Array<{
        id: string;
        function: { name: string; arguments: string };
      }>;
      const bot: ChatMessage = {
        id: String(m.id),
        role: "assistant",
        content: String(m.content ?? ""),
        tools: calls.map((c) => ({
          callId: c.id,
          tool: c.function.name,
          tier: "",
          origin: "main",
          args: safeParse(c.function.arguments),
          status: interruptedCalls.has(c.id) ? "awaiting_approval" : "running",
        })),
        citations: [],
        memoryCount: 0,
        streaming: false,
      };
      activeId = bot.id;
      messages.push(bot);
    } else if (m.role === "tool") {
      // 预览补全：已收尾的调用（挂起中的保持 awaiting_approval）
      for (const b of messages) {
        if (b.role !== "assistant") continue;
        b.tools = b.tools.map((t) =>
          t.callId === m.toolCallId
            ? {
                ...t,
                preview: String(m.content ?? ""),
                status: t.status === "awaiting_approval" ? t.status : "ok",
              }
            : t,
        );
      }
    }
  }
  return {
    ...initialState,
    messages,
    activeId,
    pendingInterrupts,
    runStatus: pendingInterrupts.length ? "awaiting_input" : "idle",
  };
}
