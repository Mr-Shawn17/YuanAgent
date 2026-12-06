"""新旧聊天端点（/v1/chat 与 /v1/agui）共用的一次执行装配、收尾与工具函数。

票 04 的共用件下沉：error_payload / text_of / schedule_post_run / load_session_workspace /
make_web_approval 与 RunScope + open_run/close_run/finish_run
（原 routes_chat 件下沉至此；routes_chat 已在 PR4 随旧端点删除）
与 T01 原型 routes/common.py 同构（装配与收尾单一来源，PR2 接取消信号时只改这里）。

注意：本模块不能在模块级导入 app.api.runtime 之外的 api 路由模块——runtime.py 反向
导入本模块（re-export make_web_approval），routes_sessions → deps → runtime 的链
会让模块级导入形成环，故 WORKSPACE_META_KEY 在 load_session_workspace 内局部导入。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from time import perf_counter
from typing import TYPE_CHECKING, Any, cast

from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt

from app.agents.builder import thread_config
from app.api.graph_aggregator import ExecutionGraphAggregator
from app.core.errors import AppError
from app.core.events import AgentEvent, EventBus, make_event_logger
from app.core.logging import get_logger
from app.db.message_sync import persist_new_messages
from app.db.session_repo import SessionRepo
from app.intent.gate import GATE_HISTORY_LIMIT
from app.middleware.tool_permission import ToolPermissionMiddleware
from app.observability import make_callbacks
from app.tools.permissions import ApprovalCallback, ApprovalDecision, ToolCallRequest

if TYPE_CHECKING:
    from app.api.runtime import AgentRuntime

logger = get_logger(__name__)


def text_of(content: Any) -> str:
    """从消息 content（str 或多模态块列表）里提取纯文本。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "".join(parts)
    return ""


async def load_session_workspace(runtime: AgentRuntime, session_id: str) -> str:
    """读会话绑定的工作目录；数据库不可用 / 会话不存在 / 未绑定 返回空串。"""
    if runtime.database is None or not session_id:
        return ""
    # 局部导入破环：routes_sessions → deps → runtime → 本模块（见模块 docstring）
    from app.api.routes_sessions import WORKSPACE_META_KEY

    try:
        async with runtime.database.session() as session:
            record = await SessionRepo(session).get_session(session_id)
            if record is None:
                return ""
            meta = record.meta or {}
            return str(meta.get(WORKSPACE_META_KEY, "")) if isinstance(meta, dict) else ""
    except Exception:
        logger.warning("load_session_workspace_failed", session_id=session_id, exc_info=True)
        return ""


def error_payload(exc: Exception) -> dict[str, Any]:
    """异常 → {"code","message","status"}；AppError 保留原始语义，其余归为内部错误。"""
    if isinstance(exc, AppError):
        return {"code": exc.code, "message": exc.message, "status": exc.status_code}
    logger.error("chat_stream_failed", exc_info=exc)
    return {
        "code": "internal_error",
        "message": str(exc) or type(exc).__name__,
        "status": 500,
    }


async def schedule_post_run(
    runtime: AgentRuntime,
    agent: Any,
    config: dict[str, Any],
    *,
    before_messages: list[Any] | None = None,
    usage: dict[str, int] | None = None,
    execution_graph: dict[str, Any] | None = None,
) -> None:
    """轮次成功结束后从 checkpoint 取全量消息，调度后台记忆抽取 + 同步业务表 messages。

    失败只记日志：副本写入与记忆抽取都不影响 checkpoint 权威数据。
    """
    try:
        state = await agent.aget_state(cast(RunnableConfig, config))
    except Exception:
        logger.warning("post_run_state_failed", exc_info=True)
        return
    messages = list((getattr(state, "values", None) or {}).get("messages") or [])
    runtime.schedule_extraction(messages)

    # 同步业务表 messages（冗余副本）：diff 本轮新增后写入
    usage = usage or {"in": 0, "out": 0}
    thread_id = str((cast(RunnableConfig, config).get("configurable") or {}).get("thread_id", ""))
    await persist_new_messages(
        runtime.database,
        session_id=thread_id,
        user_id=runtime.user_id,
        before_messages=list(before_messages or []),
        after_messages=messages,
        tokens_in=usage.get("in", 0),
        tokens_out=usage.get("out", 0),
        execution_graph=execution_graph,
    )


def _answer_to_decision(answer: Any) -> ApprovalDecision:
    """审批应答 → ApprovalDecision：dict（AG-UI resume 载荷）取 approved + editedArgs。

    旧链路的布尔应答没有改参；editedArgs 为空 dict / 非法形态时视为未改参。
    """
    if isinstance(answer, dict):
        approved = bool(answer.get("approved"))
        edited = answer.get("editedArgs")
        return ApprovalDecision(
            approved=approved,
            edited_args=dict(edited) if isinstance(edited, dict) and edited else None,
        )
    return ApprovalDecision(approved=bool(answer))


def make_web_approval() -> ApprovalCallback:
    """Web 场景的审批回调：interrupt 挂起图，等待 Command(resume=…) 恢复。

    中断载荷带 call_id（票 06）与 response_schema（PR2 属性级）：AG-UI 线据此生成
    Interrupt 的 toolCallId 与 responseSchema，客户端把决定（含改参）放进 resume[]
    的同 id 槽位。旧链路 resume 的是布尔，不受影响。

    interrupt 之前的代码在 resume 后会重新执行（LangGraph 语义），
    因此 ToolStart/ApprovalRequired 事件可能重发一次，前端按 call_id 幂等处理。
    """

    async def _approve(request: ToolCallRequest) -> ApprovalDecision:
        value = interrupt(
            {
                "kind": "tool_approval",
                "tool_name": request.tool_name,
                "tier": request.tier,
                "summary": request.summary(),
                "call_id": request.call_id,
                "response_schema": request.response_schema,
            }
        )
        return _answer_to_decision(value)

    return _approve


@dataclass
class RunSignals:
    """一次执行的过程信号：取消事件与限额标记（票 08；AG-UI 线消费，旧端点不读）。

    cancel_event 由取消端点经 RunRegistry 置位，_run_stream 在等待点观察到后走取消收尾；
    limit_hit 由限额中间件子类在「跳到 end」时置位，收尾据此改报 cancelled（PR2 Step 2）。
    """

    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    limit_hit: bool = False

    def request_cancel(self) -> None:
        self.cancel_event.set()


@dataclass
class RunScope:
    """一次执行的装配产物：pump 主循环需要的全部上下文（原型 routes/common.py 同构）。"""

    runtime: AgentRuntime
    thread_id: str
    user_id: str
    bus: EventBus
    events: asyncio.Queue[dict[str, Any]]
    events_ready: asyncio.Event
    agent: Any
    permission_mw: ToolPermissionMiddleware
    config: dict[str, Any]
    # 本轮开始前的消息快照：轮次结束后 diff 出新增消息写入业务表
    before_messages: list[Any]
    graph_agg: ExecutionGraphAggregator
    unsub: list[Callable[[], None]]
    started: float
    # 客户端生成的执行 id（AG-UI 线必带；旧端点为空串，注册表只登记 AG-UI 的 run）
    run_id: str = ""
    signals: RunSignals = field(default_factory=RunSignals)

    def drain_bus(self) -> list[dict[str, Any]]:
        """一次性排空事件队列（AG-UI mapper 用；旧端点在主循环里逐条 get_nowait）。"""
        out: list[dict[str, Any]] = []
        while True:
            try:
                out.append(self.events.get_nowait())
            except asyncio.QueueEmpty:
                return out


async def open_run(
    runtime: AgentRuntime,
    *,
    thread_id: str,
    user_id: str,
    approval: ApprovalCallback | None,
    run_id: str = "",
) -> RunScope:
    """装配一次执行的完整上下文（与旧 _stream_run 前奏逐一对应，调用方必须先 acquire 线程）。"""
    bus = EventBus()
    events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    # 事件到达通知：_on_event 放入事件后置位，主循环据此立刻排空，无需等 token 流动。
    # 这是「子 Agent 节点实时出现」的关键——fan_out/delegate 事件在子任务启动即发布，
    # 而此刻 astream 的 token 流是静止的（主 Agent 在等工具返回），
    # 若主循环只阻塞在 stream_q.get() 上，事件会堆积到全部子任务结束才一次性透传。
    events_ready = asyncio.Event()

    def _on_event(event: AgentEvent) -> None:
        events.put_nowait(event.to_dict())
        events_ready.set()

    unsub: list[Callable[[], None]] = [
        bus.subscribe(_on_event),
        # 事件日志：工具调用 / 子 Agent 拆分等关键事件统一落运行日志（供事后排查）
        bus.subscribe(make_event_logger(session_id=thread_id, user_id=user_id)),
    ]
    # 读会话绑定的工作目录（供文件工具 local 模式携带；未绑定/读失败为空串）
    workspace = await load_session_workspace(runtime, thread_id)
    signals = RunSignals()
    agent, permission_mw = runtime.build_run_agent(
        session_id=thread_id,
        event_bus=bus,
        approval=approval,
        workspace=workspace,
        signals=signals,
    )
    config = thread_config(thread_id)
    # Langfuse 可观测：把 CallbackHandler 挂到 config.callbacks，整条链自动捕获为嵌套 trace。
    # 未启用时 make_callbacks 返回空列表，等价于无观测，不影响现有执行图谱/日志行为。
    callbacks = list(make_callbacks(session_id=thread_id, user_id=user_id))
    if callbacks:
        config = {**config, "callbacks": callbacks}

    before_messages: list[Any] = []
    try:
        before_state = await agent.aget_state(cast(RunnableConfig, config))
        before_messages = list(
            (getattr(before_state, "values", None) or {}).get("messages") or []
        )
    except Exception:
        logger.warning("pre_run_state_failed", exc_info=True)

    return RunScope(
        runtime=runtime,
        thread_id=thread_id,
        user_id=user_id,
        bus=bus,
        events=events,
        events_ready=events_ready,
        agent=agent,
        permission_mw=permission_mw,
        config=config,
        before_messages=before_messages,
        graph_agg=ExecutionGraphAggregator(),
        unsub=unsub,
        started=perf_counter(),
        run_id=run_id,
        signals=signals,
    )


async def load_gate_context(runtime: AgentRuntime, session_id: str) -> tuple[list[Any], int]:
    """预判层用的会话历史与轮次计数（checkpoint 无该线程 / 读失败时视为首轮）。

    原为旧 /v1/chat 线的私有 _load_gate_context，PR2 下沉到共用件（AG-UI 线同用）。
    """
    try:
        entry = await runtime.checkpointer.aget_tuple(thread_config(session_id))
    except Exception:
        logger.warning("intent_gate_history_failed", exc_info=True)
        return [], 1
    if entry is None:
        return [], 1
    messages = list((entry.checkpoint.get("channel_values") or {}).get("messages") or [])
    history: list[Any] = []
    for message in messages:
        if isinstance(message, (HumanMessage, AIMessage)) and text_of(message.content).strip():
            history.append(message)
    turn_count = sum(1 for message in messages if isinstance(message, HumanMessage)) + 1
    return history[-GATE_HISTORY_LIMIT:], turn_count


async def peek_state(
    runtime: AgentRuntime, *, thread_id: str
) -> tuple[Any, dict[str, Any], list[Any]]:
    """pending 查询用的只读装配（票 12/10）：建图 + 读 checkpoint，不碰线程互斥。

    关键约束：不 acquire 也不 release——release 会把活跃 run 持有的互斥错误放掉
    （S4.5）。返回 (agent, config, messages)；state 读失败时 messages 为空列表
    （端点返回两个空数组，不 500）。
    """
    agent, _ = runtime.build_run_agent(session_id=thread_id, event_bus=EventBus(), approval=None)
    config = thread_config(thread_id)
    messages: list[Any] = []
    try:
        state = await agent.aget_state(cast(RunnableConfig, config))
        messages = list((getattr(state, "values", None) or {}).get("messages") or [])
    except Exception:
        logger.warning("pending_state_failed", session_id=thread_id, exc_info=True)
    return agent, config, messages


async def close_run(scope: RunScope) -> None:
    """收尾：退订事件、等在途审计落库、释放线程互斥（与旧 _stream_run 的 finally 一致）。"""
    for off in scope.unsub:
        off()
    await scope.permission_mw.wait_pending_audits()
    scope.runtime.runs.release(scope.thread_id)


async def finish_run(scope: RunScope, *, usage: dict[str, int] | None = None) -> None:
    """轮次正常结束后的钩子（与旧 _stream_run 相同）：执行图谱落库 + 记忆抽取调度。"""
    execution_graph = scope.graph_agg.finalize(
        total_ms=int((perf_counter() - scope.started) * 1000)
    )
    await schedule_post_run(
        scope.runtime,
        scope.agent,
        scope.config,
        before_messages=scope.before_messages,
        usage=usage,
        execution_graph=execution_graph,
    )


__all__ = [
    "RunScope",
    "RunSignals",
    "close_run",
    "error_payload",
    "finish_run",
    "load_gate_context",
    "load_session_workspace",
    "make_web_approval",
    "open_run",
    "peek_state",
    "schedule_post_run",
    "text_of",
]
