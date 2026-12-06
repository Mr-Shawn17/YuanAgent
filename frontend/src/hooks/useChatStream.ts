"use client";

// AG-UI 主 hook（PR4 Step 3）：@ag-ui/client 的 HttpAgent 事件流直喂自研归约器
// （票 13 Route A：不用 client 内置消息归并）。替代旧 /v1/chat 帧状态机。
//
// 契约要点（spec §3.3/§6 + 确认项 C/D）：
// - 发送只带本轮新消息（checkpoint 是权威，服务端按票 10 对账）；
// - 续跑：全部待决中断的决定**一次提交**（规范要求一次 resume 覆盖全部，遗漏不等于放弃）；
// - 停止走服务端取消端点 POST /v1/agui/{runId}/cancel（前端断开 = 「连接中断」，不是「已停止」）；
// - 加载：有待决中断的会话走 GET /v1/sessions/{id}/pending 重建（中断轮不落业务表），
//   普通会话走历史回放 REST。
import { useCallback, useEffect, useRef, useState } from "react";

import type { HttpAgent } from "@ag-ui/client";
import type { BaseEvent, Event as AguiEvent, RunAgentInput } from "@ag-ui/core";

import { fetchSessionMessages, listSessions } from "@/lib/api";
import {
  initialState,
  reduce,
  restoreFromPending,
  type AguiAction,
  type AguiState,
  type RunStatus,
} from "@/lib/agui/reducer";
import type { ChatMessage, PendingInterrupt, SessionInfo } from "@/lib/types";

function newSessionId(): string {
  return crypto.randomUUID();
}

/** 挂起中的会话描述（GET /v1/sessions/{id}/pending 响应） */
interface PendingResponse {
  interrupts: Record<string, unknown>[];
  messages: Record<string, unknown>[];
}

/** 一个待决中断的用户决定（面板逐卡累积后一次提交） */
export interface InterruptDecision {
  interruptId: string;
  /** resolved（允许/追问作答）或 cancelled（放弃作答） */
  status: "resolved" | "cancelled";
  /** 审批：{approved, editedArgs?}；追问：{choice, freeText?}；放弃时省略 */
  payload?: Record<string, unknown>;
}

export function useChatStream() {
  const [sessions, setSessions] = useState<SessionInfo[]>([]);
  const [sessionId, setSessionId] = useState("");
  const [workspace, setWorkspace] = useState("");
  const [state, setState] = useState<AguiState>(initialState);
  const [busy, setBusy] = useState(false);
  // 当前会话回放为空（区分「新会话的欢迎页」与「切到无消息历史会话的空态」）
  const [replayEmpty, setReplayEmpty] = useState(false);
  const [fatalError, setFatalError] = useState("");

  // HttpAgent 单例：url 走 next 代理（/v1 → 后端），鉴权头经 apiHeaders 同源注入。
  // 动态 import（包体拍板 D-01 后的优化）：@ag-ui/client（连带 rxjs + zod）拆出首屏
  // 主包进异步 chunk，首次发送/续跑时才加载——本地与内网加载无感。
  const agentRef = useRef<HttpAgent | undefined>(undefined);
  const getAgent = useCallback(async (): Promise<HttpAgent> => {
    if (!agentRef.current) {
      const { HttpAgent: HttpAgentCtor } = await import("@ag-ui/client");
      agentRef.current = new HttpAgentCtor({ url: "/v1/agui" });
    }
    return agentRef.current;
  }, []);

  const dispatch = useCallback((action: AguiAction) => {
    setState((prev) => reduce(prev, action));
  }, []);

  /**
   * 一次 BaseEvent 流消费：RAW 解包后逐事件喂归约器（票 13 Route A）。
   * Observable error = 传输/HTTP 层错误（S3.9）；流内 RUN_ERROR 由归约器呈现，
   * 其中 pending_interrupts（S3.8）经返回值告知调用方重拉 pending。
   * 收尾兜底（P-07，S3.5）：流结束但没等到终止事件（RUN_FINISHED/RUN_ERROR）→
   * 归约器 truncated（「连接中断」横幅）；事件静默超时则 abort 解除挂起的 await，
   * 保证 busy 一定会释放（S3.9「不留下卡住的 busy」）。
   */
  const consumeRun = useCallback(
    async (input: RunAgentInput): Promise<{ pendingInterruptsError: boolean }> => {
      const agent = await getAgent();
      dispatch({ t: "beginRun", resume: Boolean(input.resume?.length), now: Date.now() });
      let pendingInterruptsError = false;
      let sawTerminator = false;
      let aborted = false;
      let lastEventAt = Date.now();
      const watchdog = setInterval(() => {
        // 45s：真实模型思考期首 token 延迟（glm 强制思考 + 网络）可超 30s，
        // 阈值须显著大于最慢的正常静默，只兜住传输层真僵死（P-07 复测教训：10s 误杀）
        if (Date.now() - lastEventAt > 45_000 && !sawTerminator) {
          aborted = true;
          agent.abortRun();
        }
      }, 2_000);
      try {
        await agent.run(input).forEach((base: BaseEvent) => {
          lastEventAt = Date.now();
          // HttpAgent 的事件可能是 RAW 包装（base.event）或已解包的协议事件
          const raw = base as { type?: string; event?: AguiEvent };
          const ev: AguiEvent = (raw.type === "RAW" && raw.event ? raw.event : base) as AguiEvent;
          if (ev.type === "RUN_FINISHED" || ev.type === "RUN_ERROR") sawTerminator = true;
          if (ev.type === "RUN_ERROR" && (ev as { code?: string }).code === "pending_interrupts") {
            pendingInterruptsError = true;
          }
          dispatch({ t: "agui", ev, now: Date.now() });
        });
      } catch (error) {
        if (!aborted) throw error;
      } finally {
        clearInterval(watchdog);
      }
      // 流已结束但没等到终止事件：truncated（S2.10 三分；S3.5 断连横幅）
      if (!sawTerminator) dispatch({ t: "truncated", now: Date.now() });
      return { pendingInterruptsError };
    },
    [getAgent, dispatch],
  );

  const refreshSessions = useCallback(async () => {
    try {
      setSessions(await listSessions());
    } catch {
      // 侧栏刷新失败不打断聊天
    }
  }, []);

  useEffect(() => {
    void refreshSessions();
    // 初始化即生成一个会话 id，保证「发送前绑定工作目录」始终有合法目标
    setSessionId((cur) => cur || newSessionId());
  }, [refreshSessions]);

  /** 挂起中发新输入被拒（S3.8）：重新拉 pending、重弹面板 */
  const reloadPending = useCallback(
    async (id: string) => {
      try {
        const res = await fetch(`/v1/sessions/${encodeURIComponent(id)}/pending`);
        if (!res.ok) return;
        const data = (await res.json()) as PendingResponse;
        if (data.interrupts?.length) {
          dispatch({ t: "restore", state: restoreFromPending(data) });
        }
      } catch {
        // pending 拉取失败不打断
      }
    },
    [dispatch],
  );

  /** 发送（确认项 C）：只发本轮新消息；checkpoint 是权威 */
  const send = useCallback(
    async (text: string) => {
      const content = text.trim();
      if (!content || busy) return;
      setFatalError("");
      setBusy(true);
      const userMessage: ChatMessage = {
        id: crypto.randomUUID(),
        role: "user",
        content,
        tools: [],
        citations: [],
        memoryCount: 0,
      };
      dispatch({ t: "user", id: userMessage.id, content });
      try {
        const { pendingInterruptsError } = await consumeRun({
          threadId: sessionId,
          runId: crypto.randomUUID(),
          messages: [{ id: userMessage.id, role: "user", content }],
          tools: [],
          context: [],
        } as unknown as RunAgentInput);
        if (pendingInterruptsError) {
          // S3.8：挂起中发新输入 → 提示（面板重弹）+ 重新拉 pending
          setFatalError("该会话有未处理的审批，请先在面板中完成决定");
          await reloadPending(sessionId);
        }
      } catch (error) {
        // 传输层中止类错误（主动停止/代理断开）呈现为中性文案（O-01：不直出英文原始错误）
        const raw = error instanceof Error ? error.message : String(error);
        const message = /abort|BodyStreamBuffer/i.test(raw) ? "连接已中断" : raw;
        dispatch({ t: "httpError", status: 0, message });
        setFatalError(message);
      } finally {
        setBusy(false);
        void refreshSessions();
      }
    },
    [busy, sessionId, consumeRun, dispatch, refreshSessions, reloadPending],
  );

  /** 续跑（S3.3）：全部待决中断的决定一次提交（规范：一次 resume 覆盖全部） */
  const submitDecisions = useCallback(
    async (decisions: InterruptDecision[]) => {
      if (busy || decisions.length === 0) return;
      setBusy(true);
      try {
        await consumeRun({
          threadId: sessionId,
          runId: crypto.randomUUID(),
          messages: [],
          resume: decisions.map((d) => ({
            interruptId: d.interruptId,
            status: d.status,
            ...(d.payload !== undefined ? { payload: d.payload } : {}),
          })),
          tools: [],
          context: [],
        } as unknown as RunAgentInput);
        dispatch({ t: "decide" });
      } catch (error) {
        const raw = error instanceof Error ? error.message : String(error);
        const message = /abort|BodyStreamBuffer/i.test(raw) ? "连接已中断" : raw;
        dispatch({ t: "httpError", status: 0, message });
        setFatalError(message);
      } finally {
        setBusy(false);
      }
    },
    [busy, sessionId, consumeRun, dispatch],
  );

  /** 停止（S3.4）：服务端取消端点；流以 cancelled 收尾 → 「已停止」。不用 abortRun（那是断流） */
  const stop = useCallback(async () => {
    const runId = state.runId;
    if (!runId || !busy) return;
    try {
      await fetch(`/v1/agui/${encodeURIComponent(runId)}/cancel`, { method: "POST" });
    } catch {
      // 取消端点失败不打断：下一次流结束自然收口
    }
  }, [state.runId, busy]);

  /** 切换会话（S3.6/S3.7）：先查 pending（挂起会话重建+重弹面板），否则走历史回放 */
  const selectSession = useCallback(
    async (id: string) => {
      if (busy) return;
      setSessionId(id);
      setFatalError("");
      setWorkspace(sessions.find((s) => s.thread_id === id)?.workspace ?? "");
      try {
        const res = await fetch(`/v1/sessions/${encodeURIComponent(id)}/pending`);
        const data = res.ok ? ((await res.json()) as PendingResponse) : { interrupts: [], messages: [] };
        if (data.interrupts?.length) {
          // 有待决中断：pending 重建（改参表单初值在 messages 的原始 toolCalls 里，确认项 D）
          dispatch({ t: "restore", state: restoreFromPending(data) });
          setReplayEmpty(false);
          await refreshSessions();
          return;
        }
        // 普通会话：历史回放 REST（S3.7，不弹面板）
        const history = await fetchSessionMessages(id);
        setReplayEmpty(history.length === 0);
        dispatch({ t: "reset" });
        setState({
          ...initialState,
          messages: history.map((m) => ({
            id: crypto.randomUUID(),
            role: m.role === "user" ? ("user" as const) : ("assistant" as const),
            content: m.content,
            tools: [],
            citations: [],
            memoryCount: 0,
            // 回填思考折叠与执行图谱（完成态快照）
            reasoning: m.reasoning ?? undefined,
            graph: m.graph ?? undefined,
          })),
        });
      } catch (error) {
        dispatch({ t: "reset" });
        setFatalError(error instanceof Error ? error.message : String(error));
      }
    },
    [busy, sessions, dispatch, refreshSessions],
  );

  const newSession = useCallback(() => {
    if (busy) return;
    setSessionId(newSessionId());
    setWorkspace("");
    setState(initialState);
    setFatalError("");
    setReplayEmpty(false);
  }, [busy]);

  /** 绑定/切换工作目录后更新本地状态（持久化已在 api 层完成） */
  const bindWorkspace = useCallback(
    (path: string) => {
      setWorkspace(path);
      setSessions((prev) =>
        prev.map((s) => (s.thread_id === sessionId ? { ...s, workspace: path } : s)),
      );
    },
    [sessionId],
  );

  return {
    sessions,
    sessionId,
    workspace,
    messages: state.messages,
    /** 待决中断（并列多卡；空数组 = 无面板） */
    pendingInterrupts: state.pendingInterrupts,
    /** TOOL_CALL_ARGS 增量缓冲（callId → 原始 JSON 串）：编排类工具不进主轨迹，
     *  改参初值从这里兜底解析（P-09） */
    argsRaw: state.argsBuf,
    runId: state.runId,
    /** running = busy；awaiting_input 期间输入可用（提交决定走 submitDecisions） */
    busy,
    fatalError,
    replayEmpty,
    runStatus: state.runStatus as RunStatus,
    send,
    submitDecisions,
    stop,
    reloadPending,
    selectSession,
    newSession,
    bindWorkspace,
  };
}

// PendingInterrupt 类型仅作面板 props 的对外出口（归约器已产出）
export type { PendingInterrupt };
