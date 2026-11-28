"""聊天主链路 HTTP 端点：SSE 流式对话、HITL 审批恢复、历史回放。

SSE 事件协议见 v1 计划 §6.3：每条 data: 一个 JSON 帧，
type ∈ session/token/tool_start/tool_end/approval_required/citation/
memory_recalled/usage/done/error。

HITL 流程：审批回调里 interrupt() 挂起图 → 流内发 approval_required（带 run_id）
→ 前端 POST /v1/chat/{run_id}/approve → Command(resume=布尔) 恢复同一线程。
resume 后 interrupt 之前的代码会重新执行（LangGraph 语义），因此重发的
approval_required（同 call_id）被 suppress_call_id 过滤，approval_decided
一律跳过（决定结果前端已从 approve 请求得知）。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage
from langgraph.errors import GraphInterrupt
from langgraph.types import Command

from app.agents.builder import thread_config
from app.agents.state import initial_state_fields
from app.api.deps import get_runtime
from app.api.run_support import (
    close_run,
    error_payload,
    finish_run,
    make_web_approval,
    open_run,
    schedule_post_run,
    text_of,
)
from app.api.runtime import AgentRuntime
from app.api.schemas import ApproveRequest, ChatRequest
from app.api.sse import SSE_HEADERS, sse_event, with_heartbeat
from app.core.errors import AppError, InputValidationError, NotFoundError
from app.core.logging import get_logger
from app.db.models import ROLE_ASSISTANT, ROLE_USER
from app.db.session_repo import SessionRepo
from app.intent.config import load_intent_config
from app.intent.gate import GATE_HISTORY_LIMIT, IntentGateResult, run_intent_gate
from app.middleware.telemetry import usage_of

logger = get_logger(__name__)
router = APIRouter()


def _translate_event(event: dict[str, Any]) -> dict[str, Any] | None:
    """EventBus 事件 dict → SSE 协议帧（§6.3 字段名）；返回 None 表示跳过该事件。"""
    kind = str(event.get("type", ""))
    if kind == "tool_start":
        return {
            "type": "tool_start",
            "call_id": event.get("call_id", ""),
            "tool": event.get("tool_name", ""),
            "tier": event.get("tier", ""),
            "origin": event.get("origin", "builtin"),
            "args": event.get("args") or {},
            "task_id": event.get("task_id", ""),
        }
    if kind == "tool_end":
        return {
            "type": "tool_end",
            "call_id": event.get("call_id", ""),
            "ok": bool(event.get("ok")),
            "preview": event.get("preview", ""),
            "ms": event.get("latency_ms", 0),
            "task_id": event.get("task_id", ""),
        }
    if kind == "fanout_start":
        return {
            "type": "fanout_start",
            "fanout_id": event.get("fanout_id", ""),
            "tasks": event.get("tasks") or [],
        }
    if kind == "fanout_task_start":
        return {
            "type": "fanout_task_start",
            "fanout_id": event.get("fanout_id", ""),
            "task_id": event.get("task_id", ""),
            "agent": event.get("agent", ""),
        }
    if kind == "fanout_task_end":
        return {
            "type": "fanout_task_end",
            "fanout_id": event.get("fanout_id", ""),
            "task_id": event.get("task_id", ""),
            "agent": event.get("agent", ""),
            "ok": bool(event.get("ok")),
            "ms": event.get("latency_ms", 0),
            "error": event.get("error", ""),
        }
    if kind == "fanout_end":
        return {
            "type": "fanout_end",
            "fanout_id": event.get("fanout_id", ""),
            "ok_count": event.get("ok_count", 0),
            "fail_count": event.get("fail_count", 0),
            "ms": event.get("total_ms", 0),
        }
    if kind == "delegate_start":
        return {
            "type": "delegate_start",
            "delegate_id": event.get("delegate_id", ""),
            "agent": event.get("agent", ""),
            "task": event.get("task", ""),
        }
    if kind == "delegate_end":
        return {
            "type": "delegate_end",
            "delegate_id": event.get("delegate_id", ""),
            "agent": event.get("agent", ""),
            "ok": bool(event.get("ok")),
            "ms": event.get("latency_ms", 0),
            "error": event.get("error", ""),
        }
    if kind == "citation":
        return {"type": "citation", "items": event.get("items") or []}
    if kind == "memory_recalled":
        return {"type": "memory_recalled", "count": event.get("count", 0)}
    # approval_required 由调用方缓冲（要等 interrupt 确认后附 run_id），
    # approval_decided / memory_extracted 不进 SSE 流。
    return None


def _interrupt_value(raw: Any) -> dict[str, Any]:
    """从 __interrupt__ 载荷或 GraphInterrupt 异常里取出 interrupt 值 dict。"""
    first = raw[0] if isinstance(raw, (list, tuple)) and raw else raw
    value = getattr(first, "value", None)
    return value if isinstance(value, dict) else {}


async def _load_gate_context(
    runtime: AgentRuntime, session_id: str
) -> tuple[list[BaseMessage], int]:
    """预判层用的会话历史与轮次计数（checkpoint 无该线程 / 读失败时视为首轮）。"""
    try:
        entry = await runtime.checkpointer.aget_tuple(thread_config(session_id))
    except Exception:
        logger.warning("intent_gate_history_failed", exc_info=True)
        return [], 1
    if entry is None:
        return [], 1
    messages = list((entry.checkpoint.get("channel_values") or {}).get("messages") or [])
    history: list[BaseMessage] = []
    for message in messages:
        if isinstance(message, (HumanMessage, AIMessage)) and text_of(message.content).strip():
            history.append(message)
    turn_count = sum(1 for message in messages if isinstance(message, HumanMessage)) + 1
    return history[-GATE_HISTORY_LIMIT:], turn_count


def _clarify_frames(session_id: str, title: str, reply: str) -> list[str]:
    """追问/转人工短路的 SSE 帧序列（协议与正常流一致，不调主 Agent）。"""
    session_frame: dict[str, Any] = {"type": "session", "session_id": session_id}
    if title:
        session_frame["title"] = title
    return [
        sse_event(session_frame),
        sse_event({"type": "token", "delta": reply}),
        sse_event({"type": "done", "session_id": session_id}),
    ]


async def _stream_run(
    runtime: AgentRuntime,
    *,
    session_id: str,
    user_id: str,
    graph_input: Any,
    title: str = "",
    suppress_call_id: str = "",
) -> AsyncIterator[str]:
    """执行一轮图并把过程转成 SSE 帧序列。

    事件双通道：EventBus（工具/审批/引用等业务事件）走内存队列，
    agent.astream(stream_mode=["messages","updates"]) 走 token 流与 interrupt 检测；
    业务事件优先排空，保证 tool_start 先于其后的 token 到达前端。
    调用方必须已 runs.acquire(session_id)，本生成器在 finally 里经 close_run 释放。
    """
    # 前奏（装配 + 事件订阅 + 工作目录 + before 快照）统一走共用件（票 04 下沉）
    scope = await open_run(
        runtime, thread_id=session_id, user_id=user_id, approval=make_web_approval()
    )

    session_frame: dict[str, Any] = {"type": "session", "session_id": session_id}
    if title:
        session_frame["title"] = title
    yield sse_event(session_frame)

    stream_q: asyncio.Queue[Any] = asyncio.Queue()
    interrupted: dict[str, Any] | None = None

    async def _pump() -> None:
        nonlocal interrupted
        try:
            async for item in scope.agent.astream(
                graph_input,
                scope.config,
                stream_mode=["messages", "updates"],
            ):
                await stream_q.put(item)
        except GraphInterrupt as exc:
            # 部分执行路径会把 interrupt 以异常形式抛出（与 updates 通道双保险）
            interrupted = _interrupt_value(getattr(exc, "interrupts", ()) or ())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await stream_q.put(exc)
        finally:
            await stream_q.put(None)

    pump = asyncio.create_task(_pump())
    usage = {"in": 0, "out": 0}
    pending_approval: dict[str, Any] | None = None
    failure: dict[str, Any] | None = None
    stream_done = False

    try:
        while True:
            # ① 先排空已到达的业务事件（保证 tool_start 先于其后的 token 到达前端）
            while True:
                try:
                    event = scope.events.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if event.get("type") == "approval_required":
                    # resume 重放时同 call_id 的审批请求不再打扰前端
                    if event.get("call_id") != suppress_call_id:
                        pending_approval = event
                    continue
                scope.graph_agg.handle_event(event)
                frame = _translate_event(event)
                if frame is not None:
                    yield sse_event(frame)
            # 排空后清空就绪标记：若排空期间又有新事件到达，_on_event 会重新 set，
            # 使下一轮 event_wait 立即就绪，不丢失信号
            scope.events_ready.clear()

            if stream_done:
                break

            # ② 并发等待 token 流与事件队列：任一就绪立即处理，事件不再被 token 阻塞
            stream_get = asyncio.create_task(stream_q.get())
            event_wait = asyncio.create_task(scope.events_ready.wait())
            done, pending = await asyncio.wait(
                {stream_get, event_wait},
                return_when=asyncio.FIRST_COMPLETED,
            )
            # 回收未完成的任务，避免泄漏（asyncio.Queue.get 被取消时 item 会安全回队列）
            for task in pending:
                task.cancel()
            # 若事件先就绪，回到循环顶部排空事件；若 token 先就绪，则处理 token
            if stream_get in done:
                item = stream_get.result()
                if item is None:
                    stream_done = True
                    continue
                if isinstance(item, Exception):
                    failure = error_payload(item)
                    break
                mode, chunk = item
                if mode == "messages":
                    message = chunk[0] if isinstance(chunk, tuple) else chunk
                    if isinstance(message, AIMessageChunk):
                        delta = text_of(message.content)
                        if delta:
                            yield sse_event({"type": "token", "delta": delta})
                        used = usage_of(message)
                        usage["in"] += used.get("input_tokens", 0)
                        usage["out"] += used.get("output_tokens", 0)
                elif mode == "updates" and isinstance(chunk, dict) and "__interrupt__" in chunk:
                    interrupted = _interrupt_value(chunk["__interrupt__"])
            # event_wait 就绪则无需额外处理：下一轮循环顶部会排空 events 队列

        if failure is not None:
            yield sse_event({"type": "error", **failure})
        elif interrupted is not None:
            run_id = runtime.runs.register_pending(session_id, user_id)
            approval = pending_approval or {}
            yield sse_event(
                {
                    "type": "approval_required",
                    "run_id": run_id,
                    "call_id": approval.get("call_id", ""),
                    "tool": approval.get("tool_name", ""),
                    "tier": approval.get("tier", ""),
                    "reason": approval.get("summary", ""),
                }
            )
        else:
            if usage["in"] or usage["out"]:
                yield sse_event(
                    {
                        "type": "usage",
                        "tokens_in": usage["in"],
                        "tokens_out": usage["out"],
                    }
                )
            # 执行图谱落库 + 记忆抽取调度（共用件收尾）
            await finish_run(scope, usage=usage)
        yield sse_event({"type": "done", "session_id": session_id})
    finally:
        if not pump.done():
            pump.cancel()
        await close_run(scope)


def _sse_response(frames: AsyncIterator[str]) -> StreamingResponse:
    # with_heartbeat：流空闲期间每 5s 插入 ": ping" 注释帧保活，
    # 防止代理层（Next dev rewrites 等）因空闲掐断 SSE 连接
    return StreamingResponse(
        with_heartbeat(frames),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@router.post("/v1/chat")
async def chat(
    payload: ChatRequest,
    runtime: AgentRuntime = Depends(get_runtime),
) -> StreamingResponse:
    """主聊天端点：SSE 流式返回本轮生成过程（协议 §6.3）。"""
    message = payload.message.strip()
    if not message:
        raise InputValidationError("message 不能为空")
    session_id = payload.session_id.strip() or uuid.uuid4().hex
    user_id = payload.user_id.strip() or runtime.user_id
    if not runtime.runs.acquire(session_id):
        raise AppError("该会话正在处理中，请稍后再试", code="conflict", status_code=409)
    # 用户问题入口日志：记录问题内容（截断防超长）、会话与用户标识，供排查
    logger.info(
        "chat_request",
        session_id=session_id,
        user_id=user_id,
        message=" ".join(message.split())[:200],
    )
    graph_input = {
        "messages": [HumanMessage(content=message)],
        **initial_state_fields(
            session_id=session_id,
            user_id=user_id,
        ),
    }
    title = " ".join(message.split())[:32]

    async def _gated_stream() -> AsyncIterator[str]:
        """预判层门控：追问/转人工短路本轮；否则带 intent_note 走正常流（D9）。"""
        gate: IntentGateResult | None = None
        intent_config = load_intent_config()
        if intent_config.enabled:
            try:
                history, turn_count = await _load_gate_context(runtime, session_id)
                gate = await run_intent_gate(
                    text=message,
                    history=history,
                    session_id=session_id,
                    turn_count=turn_count,
                    intent_config=intent_config,
                    fast_model=runtime.fast_model,
                )
            except Exception:
                # 预判层任何异常都不阻断主链路：等价于未启用预判层
                logger.warning("intent_gate_failed", exc_info=True)
                gate = None
        if gate is not None and gate.short_reply:
            # 短路本轮（不进 _stream_run），释放已持有的会话执行权
            runtime.runs.release(session_id)
            for frame in _clarify_frames(session_id, title, gate.short_reply):
                yield frame
            return
        if gate is not None:
            graph_input["intent_note"] = gate.note
        async for frame in _stream_run(
            runtime,
            session_id=session_id,
            user_id=user_id,
            graph_input=graph_input,
            title=title,
        ):
            yield frame

    return _sse_response(_gated_stream())


@router.post("/v1/chat/{run_id}/approve")
async def approve_run(
    run_id: str,
    payload: ApproveRequest,
    runtime: AgentRuntime = Depends(get_runtime),
) -> StreamingResponse:
    """审批回调：Command(resume=布尔) 恢复被 interrupt 挂起的图，继续 SSE 流式返回。"""
    pending = runtime.runs.pop_pending(run_id)
    if pending is None:
        raise NotFoundError("run_id 不存在或已过期，请重新发起对话")
    # 挂起的 run 在首个流结束时已 release，同线程正常不会冲突；
    # 万一冲突（并发重复 approve），pop 掉的 pending 直接作废，客户端可重发消息。
    if not runtime.runs.acquire(pending.thread_id):
        raise AppError("该会话正在处理中，请稍后再试", code="conflict", status_code=409)
    graph_input: Any = Command(resume=(payload.decision == "allow"))
    return _sse_response(
        _stream_run(
            runtime,
            session_id=pending.thread_id,
            user_id=pending.user_id,
            graph_input=graph_input,
            suppress_call_id=payload.call_id,
        )
    )


@router.get("/v1/sessions/{session_id}/messages")
async def session_messages(
    session_id: str,
    runtime: AgentRuntime = Depends(get_runtime),
) -> dict[str, Any]:
    """回放会话历史（user/assistant 文本 + assistant 的执行链路图谱）。

    优先从业务表 messages 读（含图谱快照）；数据库不可用（database=None，如离线
    测试）时降级回 checkpoint 读（只含文本，无图谱，与旧行为一致）。
    """
    if runtime.database is not None:
        messages = await _messages_from_business_table(runtime, session_id)
    else:
        messages = await _messages_from_checkpoint(runtime, session_id)
    return {"session_id": session_id, "messages": messages}


async def _messages_from_business_table(
    runtime: AgentRuntime, session_id: str
) -> list[dict[str, Any]]:
    """从业务表 messages 读历史（含图谱快照）。会话不存在时返回空列表。"""
    assert runtime.database is not None
    try:
        async with runtime.database.session() as session:
            rows = await SessionRepo(session).list_messages(session_id, limit=500)
    except Exception:
        logger.warning("replay_business_table_failed", session_id=session_id, exc_info=True)
        return []
    messages: list[dict[str, Any]] = []
    for row in rows:
        if row.role not in (ROLE_USER, ROLE_ASSISTANT):
            continue
        messages.append(
            {
                "role": row.role,
                "content": row.content,
                "graph": row.execution_graph,
            }
        )
    return messages


async def _messages_from_checkpoint(
    runtime: AgentRuntime, session_id: str
) -> list[dict[str, Any]]:
    """从 checkpoint 读历史（只含文本，无图谱）——数据库不可用时的降级路径。"""
    entry = await runtime.checkpointer.aget_tuple(thread_config(session_id))
    if entry is None:
        raise NotFoundError("会话不存在")
    raw_messages = list((entry.checkpoint.get("channel_values") or {}).get("messages") or [])
    messages: list[dict[str, Any]] = []
    for message in raw_messages:
        if isinstance(message, HumanMessage):
            text = text_of(message.content).strip()
            if text:
                messages.append({"role": "user", "content": text, "graph": None})
        elif isinstance(message, AIMessage) and not message.tool_calls:
            text = text_of(message.content).strip()
            if text:
                messages.append({"role": "assistant", "content": text, "graph": None})
    return messages


__all__ = [
    "error_payload",
    "router",
    "schedule_post_run",
    "text_of",
]
