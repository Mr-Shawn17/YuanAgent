"""AG-UI 1.0 主端点（票 04/10/14）：POST /v1/agui + GET /v1/agui/capabilities。

与旧 /v1/chat 并存、不改旧端点行为。流前错误走 HTTP 状态码（401 鉴权 / 409 会话忙 /
422 校验，全局中间件与异常处理器覆盖），流开始后错误走 RUN_ERROR（pending_interrupts /
invalid_resume / no_new_input / internal_error）。心跳沿用 5s ": ping" 注释帧。

resume 的校验口径（spec §1 + 2026-11-28 确认项 7）：迟到/重复 resume → 空跑正常收尾 +
日志警告；未知 id 混入但挂起全覆盖 → 正常续跑 + 警告；只覆盖一部分或载荷非法 → 流首
RUN_ERROR(invalid_resume)，图不动。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

from ag_ui.core import (
    AgentCapabilities,
    EventType,
    HumanInTheLoopCapabilities,
    IdentityCapabilities,
    RunAgentInput,
    RunStartedEvent,
    ToolsCapabilities,
    TransportCapabilities,
)
from ag_ui.encoder import EventEncoder
from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from langgraph.errors import GraphInterrupt
from langgraph.types import Command
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.agents.state import initial_state_fields
from app.api.agui_mapper import (
    PROTOCOL_VERSION,
    AguiMapper,
    agui_to_langchain,
    judge_resume,
    pending_interrupt_ids,
    rebuild_announced_from_messages,
    snapshot_messages,
)
from app.api.deps import get_runtime
from app.api.run_support import (
    close_run,
    error_payload,
    finish_run,
    make_web_approval,
    open_run,
)
from app.api.runtime import AgentRuntime
from app.api.sse import SSE_HEADERS, SSE_HEARTBEAT_SECONDS, with_heartbeat
from app.core.errors import AppError, InputValidationError
from app.core.logging import get_logger

logger = get_logger(__name__)
router = APIRouter()

# 心跳间隔：模块级常量（每次调用时读取），测试用 monkeypatch 换成小值观察心跳
AGUI_HEARTBEAT_SECONDS = SSE_HEARTBEAT_SECONDS


class AguiRunRequest(BaseModel):
    """POST /v1/agui 的入参前置模型（threadId 必填；runId 可缺省由服务端补 uuid，票 10）。

    messages/resume 先按宽松 dict 接收，构造 RunAgentInput 时再走 SDK 的严格校验
    （消息形态错 → 422）。state / forwardedProps 等 PR1 未消费的键忽略。
    """

    model_config = ConfigDict(populate_by_name=True)

    thread_id: str = Field(alias="threadId")
    run_id: str = Field(default="", alias="runId")
    protocol_version: str = Field(default="1.0", alias="protocolVersion")
    messages: list[dict[str, Any]] = Field(default_factory=list)
    resume: list[dict[str, Any]] = Field(default_factory=list)


def _build_run_input(payload: AguiRunRequest, run_id: str) -> RunAgentInput:
    """前置模型 + 服务端补齐的 runId → SDK RunAgentInput（消息形态严格校验）。"""
    body: dict[str, Any] = {
        "threadId": payload.thread_id,
        "runId": run_id,
        "messages": payload.messages,
    }
    if payload.protocol_version:
        body["protocolVersion"] = payload.protocol_version
    if payload.resume:
        body["resume"] = payload.resume
    try:
        return RunAgentInput.model_validate(body)
    except ValidationError as exc:
        raise InputValidationError(
            f"messages/resume 载荷不合法：{exc.error_count()} 处校验失败"
        ) from exc


def _normalize_resume(entries: list[Any]) -> list[dict[str, Any]]:
    """SDK ResumeEntry / 原始 dict → judge_resume 的归一形态。"""
    out: list[dict[str, Any]] = []
    for entry in entries:
        if isinstance(entry, dict):
            data = entry
        else:
            data = entry.model_dump(by_alias=True) if hasattr(entry, "model_dump") else dict(entry)
        out.append(
            {
                "interrupt_id": str(data.get("interruptId") or data.get("interrupt_id") or ""),
                "status": str(data.get("status") or "resolved"),
                "payload": data.get("payload"),
            }
        )
    return out


async def _run_stream(
    runtime: AgentRuntime,
    scope: Any,
    mapper: AguiMapper,
    input_model: RunAgentInput,
) -> AsyncIterator[Any]:
    """一轮执行的事件流：RUN_STARTED → resume 判定 → 图执行翻译 → 快照 → 终态。

    调用方必须已 acquire 线程并在 finally 里 close_run（本函数只管事件序列）。
    """
    thread_id = scope.thread_id
    run_id = mapper.run_id
    config = scope.config
    yield RunStartedEvent(
        type=EventType.RUN_STARTED,
        thread_id=thread_id,
        run_id=run_id,
        protocol_version=PROTOCOL_VERSION,
    )

    entries = _normalize_resume(input_model.resume or [])
    pending = await pending_interrupt_ids(scope.agent, config)

    if not entries and pending:
        # 挂起中拒绝新输入（票 04）：图不动，checkpoint 原样保留
        logger.info("agui_pending_interrupts_blocked", thread_id=thread_id, run_id=run_id)
        yield AguiMapper.build_run_error(
            "pending_interrupts", "该会话有未处理的审批，新请求必须带 resume"
        )
        return

    if entries:
        known_ids = {str(getattr(m, "id", "") or "") for m in scope.before_messages}
        has_new_messages = any(
            str(getattr(m, "id", "") or "") not in known_ids for m in (input_model.messages or [])
        )
        verdict, mapping, unknown = judge_resume(
            pending_ids=pending, entries=entries, has_new_messages=has_new_messages
        )
        if unknown:
            logger.warning("agui_unknown_resume_ids", thread_id=thread_id, unknown=unknown)
        if verdict in ("partial", "invalid"):
            logger.info(
                "agui_invalid_resume", thread_id=thread_id, run_id=run_id, verdict=verdict
            )
            yield AguiMapper.build_run_error(
                "invalid_resume",
                "resume 未覆盖全部挂起中断或载荷不合法，本轮不执行",
            )
            return
        if verdict == "empty_run":
            # 迟到/重复 resume（中断已消费）：空跑正常收尾 + 上面已有日志警告（票 04）
            yield await snapshot_messages(scope.agent, config, run_id=run_id)
            yield mapper.build_run_finished()
            return
        # proceed：懒重建 announced（票 15 resume 半边）——重启后该线程没有集合，
        # 从 checkpoint 的 AIMessage.tool_calls 重建，防止续跑重放开场三件套
        if not runtime.runs.has_announced(thread_id):
            runtime.runs.announced_for(thread_id).update(
                rebuild_announced_from_messages(scope.before_messages)
            )
        graph_input: Any = Command(resume=mapping)
    else:
        # 新输入：checkpoint 是历史权威，按 id 对账只吸收未见过的消息（票 10）
        known_ids = {str(getattr(m, "id", "") or "") for m in scope.before_messages}
        fresh = [
            message
            for message in agui_to_langchain(list(input_model.messages or []))
            if str(getattr(message, "id", "") or "") not in known_ids
        ]
        if not fresh:
            logger.info("agui_no_new_input", thread_id=thread_id, run_id=run_id)
            yield AguiMapper.build_run_error("no_new_input", "输入里没有新消息")
            return
        graph_input = {
            "messages": fresh,
            **initial_state_fields(session_id=thread_id, user_id=scope.user_id),
        }

    stream_q: asyncio.Queue[Any] = asyncio.Queue()
    failure: dict[str, Any] | None = None
    stream_done = False

    async def _pump() -> None:
        try:
            async for item in scope.agent.astream(
                graph_input, config, stream_mode=["messages", "updates"]
            ):
                await stream_q.put(item)
        except GraphInterrupt as exc:
            # 部分执行路径把 interrupt 以异常抛出（与 updates 通道双保险），按 id 去重
            mapper.collect_interrupts(getattr(exc, "interrupts", ()) or ())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await stream_q.put(exc)
        finally:
            await stream_q.put(None)

    pump = asyncio.create_task(_pump())
    try:
        while True:
            # ① 先排空已到达的业务事件（保证 tool_start 先于其后的 token 到达）
            for event in scope.drain_bus():
                if event.get("type") == "approval_required":
                    # PR1 的中断字段全部取自中断载荷；决定经 approval_decided 事件进 decisions
                    continue
                scope.graph_agg.handle_event(event)
                for mapped in mapper.on_bus(event):
                    yield mapped
            scope.events_ready.clear()

            if stream_done:
                break

            # ② 并发等待 token 流与事件队列（与旧 _stream_run 同构）
            stream_get = asyncio.create_task(stream_q.get())
            event_wait = asyncio.create_task(scope.events_ready.wait())
            done, pending_tasks = await asyncio.wait(
                {stream_get, event_wait}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending_tasks:
                task.cancel()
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
                    for mapped in mapper.on_chunk(message):
                        yield mapped
                elif mode == "updates" and isinstance(chunk, dict):
                    for mapped in mapper.on_update(chunk):
                        yield mapped

        if failure is not None:
            runtime.runs.pop_announced(thread_id)
            yield AguiMapper.build_run_error(
                str(failure.get("code", "internal_error")),
                str(failure.get("message", "error")),
            )
            return

        for mapped in mapper.close_text():
            yield mapped
        # 中断边界与正常收尾都发快照（票 10：每轮 RUN_FINISHED 前）
        yield await snapshot_messages(scope.agent, config, run_id=run_id)
        yield mapper.build_run_finished()
        if not mapper.interrupt_items:
            # 成功轮：执行图谱落库 + 记忆抽取调度（S5.20）；清 announced。
            # 中断轮两样都不做：集合留给续跑去重，checkpoint 挂起态不动
            await finish_run(scope, usage=mapper.usage.totals())
            runtime.runs.pop_announced(thread_id)
    finally:
        if not pump.done():
            pump.cancel()


@router.post("/v1/agui")
async def agui_run(
    payload: AguiRunRequest,
    runtime: AgentRuntime = Depends(get_runtime),
) -> StreamingResponse:
    """AG-UI 主端点：RunAgentInput → SSE 事件流（票 04）。"""
    thread_id = payload.thread_id.strip()
    if not thread_id:
        raise InputValidationError("threadId 不能为空")
    if not payload.protocol_version.strip():
        raise InputValidationError("protocolVersion 不能为空")
    run_id = payload.run_id.strip() or uuid.uuid4().hex
    input_model = _build_run_input(payload, run_id)
    if not runtime.runs.acquire(thread_id):
        raise AppError("该会话正在处理中，请稍后再试", code="conflict", status_code=409)
    try:
        scope = await open_run(
            runtime,
            thread_id=thread_id,
            user_id=runtime.user_id,
            approval=make_web_approval(),
        )
    except BaseException:
        runtime.runs.release(thread_id)
        raise
    mapper = AguiMapper(
        thread_id=thread_id, run_id=run_id, announced=runtime.runs.announced_for(thread_id)
    )
    # 用量口径：一次 run 内全部模型调用（含子 Agent）——走回调，主图 token 流看不到嵌套调用
    scope.config = {
        **scope.config,
        "callbacks": [*scope.config.get("callbacks", []), mapper.usage],
    }
    encoder = EventEncoder()

    async def gen() -> AsyncIterator[str]:
        try:
            async for event in _run_stream(runtime, scope, mapper, input_model):
                yield encoder.encode(event)
        finally:
            await close_run(scope)

    # with_heartbeat：流空闲期间每 5s 插入 ": ping" 注释帧保活（interval 模块常量可测注入）
    return StreamingResponse(
        with_heartbeat(gen(), interval=AGUI_HEARTBEAT_SECONDS),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@router.get("/v1/agui/capabilities")
async def agui_capabilities() -> dict[str, Any]:
    """能力声明按阶段如实取值（spec §1 + 确认项 8）。

    PR1：不声明 state / multimodal / execution / interventions / feedback，
    不声明 multiAgent / reasoning（对应事件 PR2/PR3 上线前声明为真会误导通用客户端）；
    approveWithEdits=false（改参归 PR2）。
    """
    capabilities = AgentCapabilities(
        identity=IdentityCapabilities(type="custom"),
        transport=TransportCapabilities(streaming=True),
        tools=ToolsCapabilities(supported=True),
        human_in_the_loop=HumanInTheLoopCapabilities(
            approvals=True, interrupts=True, approve_with_edits=False
        ),
    )
    return capabilities.model_dump(by_alias=True, exclude_none=True)


__all__ = ["AguiRunRequest", "router"]
