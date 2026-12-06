// 与后端 SSE 协议（v1 计划 §6.3）和 api/schemas.py 一一对应的类型定义

/** RAG 知识库统一契约（计划 §7.2 KnowledgeChunk） */
export interface ChunkSource {
  doc_id?: string;
  title?: string;
  section?: string;
  page?: number;
  uri?: string;
  extra?: Record<string, unknown>;
}

export interface KnowledgeChunk {
  point_id: string;
  text: string;
  source: ChunkSource;
  rrf_score?: number;
  rerank_score?: number;
  rerank_rank?: number;
}

/** GET /v1/sessions 单条会话 */
export interface SessionInfo {
  thread_id: string;
  updated_at: string;
  message_count: number;
  title: string;
  workspace?: string;
}

/** GET /v1/workspaces 单条可用工作目录 */
export interface WorkspaceOption {
  path: string;
  name: string;
  kind: string;
}

/** GET /v1/sessions/{id}/messages 回放消息 */
export interface SessionMessage {
  role: "user" | "assistant" | string;
  content: string;
  /** 执行链路图谱（assistant 消息，后端落库的完成态快照；无委派时为 null） */
  graph?: ExecutionGraphModel | null;
  /** 思考文本（票 09，PR3：旧消息/无思考轮为 null/缺省，前端按「无」处理） */
  reasoning?: string | null;
}

/** 前端展示用：一次工具调用的完整轨迹 */
export interface ToolTraceItem {
  callId: string;
  tool: string;
  tier: string;
  origin: string;
  args: Record<string, unknown>;
  status: "running" | "awaiting_approval" | "ok" | "failed";
  preview?: string;
  ms?: number;
  /** fan_out 子任务归属：非空时该工具调用发生在对应子任务泳道内 */
  taskId?: string;
}

/** 执行链路图：fan_out 并行批次的子任务泳道 */
export interface FanoutTaskNode {
  taskId: string;
  agent: string;
  task: string;
  status: "pending" | "running" | "ok" | "failed";
  ms?: number;
  error?: string;
  /** 该子任务内部发生的工具调用（B+ 粒度归属） */
  tools: ToolTraceItem[];
}

/** 执行链路图：一次 fan_out 批次 */
export interface FanoutGraph {
  fanoutId: string;
  status: "running" | "done";
  okCount: number;
  failCount: number;
  totalMs?: number;
  tasks: FanoutTaskNode[];
}

/** 图谱节点统一状态：等待 / 执行中 / 完成 / 失败 */
export type GraphNodeStatus = "pending" | "running" | "ok" | "failed";

/** 执行图谱：统一的「主 Agent → 子 Agent(→工具调用)」有向图节点模型。
 *
 * 一次对话轮次内可能有多段委派（fan_out 并行批次 与 串行 delegate 并存），
 * 每段是一个 SubAgentNode；主 Agent 作为唯一根节点，汇总作为唯一叶子节点。
 */
export interface GraphToolNode {
  callId: string;
  tool: string;
  status: GraphNodeStatus;
  ms?: number;
  preview?: string;
  /** 工具入参（TOOL_CALL_ARGS 整份解析；泳道内与主轨迹同源） */
  args?: Record<string, unknown>;
  /** 权限档位（yuan.tool_started 信封） */
  tier?: string;
  /** 进入 running 的客户端时间戳，驱动实时计时 */
  startedAt?: number;
}

export interface SubAgentNode {
  /** 委派 id（fanout_id 或 delegate_id） */
  id: string;
  agent: string;
  task: string;
  status: GraphNodeStatus;
  ms?: number;
  error?: string;
  /** 并行批次内的子任务归属 id（fan_out 用），串行 delegate 为空 */
  taskId?: string;
  tools: GraphToolNode[];
  /** 进入 running 的客户端时间戳，驱动实时计时 */
  startedAt?: number;
}

/** 执行图谱整体：一轮对话的委派拓扑 */
export interface ExecutionGraphModel {
  status: "running" | "done";
  subAgents: SubAgentNode[];
  okCount: number;
  failCount: number;
  totalMs?: number;
  /** 主 Agent 节点进入 running 的客户端时间戳，驱动全程实时计时（send 即刻创建） */
  mainStartedAt?: number;
}

/** 前端展示用：一条聊天气泡 */
export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  tools: ToolTraceItem[];
  /** 主图流程的工具调用（不含 fan_out 子任务内部调用，避免重复展示） */
  citations: KnowledgeChunk[];
  memoryCount: number;
  usage?: { tokensIn: number; tokensOut: number };
  error?: string;
  streaming?: boolean;
  /** 思考文本（REASONING_* 流式拼接；快照 ReasoningMessage 回填同源，票 09） */
  reasoning?: string;
  /** 中性收尾标记（票 08：cancelled→stopped、断流→disconnected；两者不得呈现为成功/失败） */
  stopped?: "stopped" | "disconnected";
  /** 执行链路图（本轮有子 Agent 委派时非空，含 fan_out 并行与串行 delegate） */
  graph?: ExecutionGraphModel;
}

/** 待决中断（审批 / 意图追问共用，票 06/07） */
export interface PendingInterrupt {
  interruptId: string;
  /** 审批类中断对应的工具调用 id；追问类为空 */
  callId?: string;
  /** 工具名（追问为「意图追问」） */
  tool: string;
  tier: string;
  /** tool_call / input_required */
  reason: string;
  message: string;
  /** 属性级应答 schema（改参表单与追问选择部件的渲染依据） */
  responseSchema?: Record<string, unknown>;
}
