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
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

from ag_ui.core import (
    AgentCapabilities,
    AssistantMessage,
    EventType,
    HumanInTheLoopCapabilities,
    IdentityCapabilities,
    MessagesSnapshotEvent,
    MultiAgentCapabilities,
    ReasoningCapabilities,
    RunAgentInput,
    RunFinishedEvent,
    RunFinishedInterruptOutcome,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolsCapabilities,
    TransportCapabilities,
    UserMessage,
)
from ag_ui.encoder import EventEncoder
from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.errors import GraphInterrupt
from langgraph.types import Command
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.agents.state import initial_state_fields
from app.api.agui_mapper import (
    CANCELLED_TOOL_NOTE,
    PROTOCOL_VERSION,
    AguiMapper,
    agui_to_langchain,
    interrupt_from_payload,
    judge_resume,
    langchain_message_to_agui,
    message_to_agui_items,
    pending_interrupt_items,
    rebuild_announced_from_messages,
    snapshot_messages,
)
from app.api.deps import get_runtime
from app.api.run_support import (
    close_run,
    error_payload,
    finish_run,
    load_gate_context,
    make_web_approval,
    open_run,
    peek_state,
    text_of,
)
from app.api.runtime import AgentRuntime, SyntheticPending
from app.api.sse import SSE_HEADERS, SSE_HEARTBEAT_SECONDS, with_heartbeat
from app.core.errors import AppError, InputValidationError
from app.core.logging import get_logger
from app.intent.config import load_intent_config
from app.intent.fallback import get_clarify_tracker
from app.intent.gate import IntentGateResult, clarify_response_schema, run_intent_gate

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
    pending_items = await pending_interrupt_items(scope.agent, config)
    synthetic = runtime.runs.get_synthetic(thread_id)
    synthetic_id = synthetic.interrupt_id if synthetic is not None else ""
    # 挂起判定取并集（票 07）：checkpoint 中断 ∪ 内存合成 pending
    pending = set(pending_items) | ({synthetic_id} if synthetic_id else set())

    if not entries and pending:
        # 挂起中拒绝新输入（票 04）：图不动，checkpoint 原样保留
        logger.info("agui_pending_interrupts_blocked", thread_id=thread_id, run_id=run_id)
        yield AguiMapper.build_run_error(
            "pending_interrupts", "该会话有未处理的审批，新请求必须带 resume"
        )
        return

    graph_input: Any
    if entries:
        known_ids = {str(getattr(m, "id", "") or "") for m in scope.before_messages}
        # 「resume 与新消息并存 → invalid」（票 06）拒的是用户在续跑的同时提交新任务。
        # 通用客户端全量回传历史（票 10 兼容语义），assistant/tool/reasoning 的 id 是
        # 客户端合成、不与 checkpoint 对齐——「新输入」的可靠判据 = 未见过的 user 消息
        # （PR4 P-01：先豁免 reasoning，inspector/assistant-ui 实测后收紧为只看 user）
        has_new_messages = any(
            str(getattr(m, "id", "") or "") not in known_ids
            and str(getattr(m, "role", "") or "") == "user"
            for m in (input_model.messages or [])
        )
        # 中断自带的 responseSchema（票 06：进图前校验，schema 缺失时 judge_resume 退回常量）
        payload_schemas = {
            iid: value["response_schema"]
            for iid, value in pending_items.items()
            if isinstance(value.get("response_schema"), dict)
        }
        if synthetic is not None:
            payload_schemas[synthetic_id] = synthetic.response_schema
        verdict, mapping, unknown = judge_resume(
            pending_ids=pending,
            entries=entries,
            has_new_messages=has_new_messages,
            payload_schemas=payload_schemas,
        )
        if unknown:
            logger.warning("agui_unknown_resume_ids", thread_id=thread_id, unknown=unknown)
        if verdict in ("partial", "invalid"):
            logger.info(
                "agui_invalid_resume",
                thread_id=thread_id,
                run_id=run_id,
                verdict=verdict,
                pending=sorted(pending),
                entry_ids=[str(entry.get("interrupt_id", "")) for entry in entries],
                entry_payloads=[
                    json.dumps(entry.get("payload"), ensure_ascii=False)[:120] for entry in entries
                ],
                has_new_messages=has_new_messages,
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
        if synthetic is not None and synthetic_id in mapping:
            if set(mapping) - {synthetic_id}:  # pragma: no cover - 当前流程不可达（防御）
                logger.warning(
                    "agui_clarify_resume_with_checkpoint_pending",
                    thread_id=thread_id,
                    leftover=sorted(set(mapping) - {synthetic_id}),
                )
            payload = mapping.pop(synthetic_id)
            graph_input = _graph_input_for_clarify_resume(scope, synthetic, payload)
        else:
            graph_input = Command(resume=mapping)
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
        # 意图预判层（票 07 + PR2 确认项 E）：进图前门控，只对新输入生效
        gate = await _run_intent_gate(runtime, thread_id, fresh)
        if gate is not None and gate.clarify_action == "ask":
            # 追问 → input_required 合成中断（图不跑）：文本 → 快照 → interrupt 收尾
            for event in _clarify_interrupt_events(scope, mapper, fresh, gate):
                yield event
            return
        if gate is not None and gate.clarify_action == "handoff":
            # 转人工（票 07）：纯文本 success 收尾，不进图不表单化
            for event in await _handoff_text_events(scope, mapper, gate.short_reply):
                yield event
            return
        graph_input = {
            "messages": fresh,
            **initial_state_fields(session_id=thread_id, user_id=scope.user_id),
        }
        if gate is not None and gate.note:
            # DIRECT/ESCALATE：路由指令/强提示写进本轮 state.intent_note（D9）
            graph_input["intent_note"] = gate.note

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
    # ③ 取消等待（票 08）：cancel 端点置位 signals.cancel_event 后本循环立即退出主流程
    cancel_wait = asyncio.create_task(scope.signals.cancel_event.wait())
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

            # ② 并发等待 token 流、事件队列与取消信号（与旧 _stream_run 同构 + 取消）
            # cancel_wait 是循环外创建的长命任务，不进 pending_tasks 清理（否则第一轮
            # 就被 cancel，下一轮 wait 立即返回 done，误判为取消请求）
            stream_get = asyncio.create_task(stream_q.get())
            event_wait = asyncio.create_task(scope.events_ready.wait())
            done, pending_tasks = await asyncio.wait(
                {stream_get, event_wait, cancel_wait}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending_tasks:
                if task is not cancel_wait:
                    task.cancel()
            if cancel_wait in done:
                break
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

        if (
            (cancel_wait.done() or scope.signals.cancel_event.is_set())
            and not mapper.interrupt_items
            and failure is None
        ):
            # 用户取消（票 08）：停 pump → 文本收口 → 在途调用收口 → 状态修补（确认项 B）→
            # 快照 → RUN_FINISHED{cancelled, usage}。取消轮不落业务表、不调记忆抽取（确认项 C）
            if not pump.done():
                pump.cancel()
            await asyncio.gather(pump, return_exceptions=True)
            for mapped in mapper.close_open_subagents("子 Agent 随运行被用户停止"):
                yield mapped
            for mapped in mapper.close_text():
                yield mapped
            for mapped in mapper.on_cancel():
                yield mapped
            await _repair_cancelled_tool_calls(scope, mapper)
            yield await snapshot_messages(scope.agent, config, run_id=run_id)
            yield mapper.build_run_finished(cancelled=True)
            runtime.runs.pop_announced(thread_id)
            return

        if failure is not None:
            # 四种收尾前都要闭合开着的段（S2.3）与子 Agent（S4.5）：error 收尾同理
            for mapped in mapper.close_open_subagents("子 Agent 随运行出错终止"):
                yield mapped
            for mapped in mapper.close_text():
                yield mapped
            runtime.runs.pop_announced(thread_id)
            yield AguiMapper.build_run_error(
                str(failure.get("code", "internal_error")),
                str(failure.get("message", "error")),
            )
            return

        for mapped in mapper.close_open_subagents("子 Agent 随运行结束被中断"):
            yield mapped
        for mapped in mapper.close_text():
            yield mapped
        if scope.signals.limit_hit:
            # 限额提前结束（票 08）：补发本轮未流式的 AI 文本（限额说明，确认项 I），
            # id 与快照同源；照常落库（S2.6），收尾改报 cancelled
            for mapped in await _unstreamed_text_events(scope, mapper):
                yield mapped
        # 中断边界与正常收尾都发快照（票 10：每轮 RUN_FINISHED 前）
        yield await snapshot_messages(scope.agent, config, run_id=run_id)
        yield mapper.build_run_finished(cancelled=scope.signals.limit_hit)
        if not mapper.interrupt_items:
            # 成功轮：执行图谱落库 + 记忆抽取调度（S5.20）；清 announced。
            # 中断轮两样都不做：集合留给续跑去重，checkpoint 挂起态不动
            await finish_run(scope, usage=mapper.usage.totals())
            runtime.runs.pop_announced(thread_id)
    except (asyncio.CancelledError, GeneratorExit):
        # 断流/服务端关闭（票 08：服务端处理与取消一致，只是无人接收事件）：
        # 同样的状态修补，之后原样上抛（async generator 收尾契约：不再 yield）
        if not pump.done():
            pump.cancel()
        await asyncio.gather(pump, return_exceptions=True)
        await _repair_cancelled_tool_calls(scope, mapper)
        raise
    finally:
        cancel_wait.cancel()
        if not pump.done():
            pump.cancel()


async def _run_intent_gate(
    runtime: AgentRuntime, thread_id: str, fresh: list[Any]
) -> IntentGateResult | None:
    """进图前的意图门控（票 07）：预判层关闭或任何异常 → None（与未启用等价，S5.15）。

    只对新输入调用（resume 续跑不重复门控）。text 取最后一条新用户消息。
    """
    intent_config = load_intent_config()
    if not intent_config.enabled:
        return None
    text = ""
    for message in reversed(fresh):
        if isinstance(message, HumanMessage):
            text = text_of(message.content).strip()
            break
    if not text:
        return None
    try:
        history, turn_count = await load_gate_context(runtime, thread_id)
        return await run_intent_gate(
            text=text,
            history=history,
            session_id=thread_id,
            turn_count=turn_count,
            intent_config=intent_config,
            fast_model=runtime.fast_model,
        )
    except Exception:
        # 预判层任何异常都不阻断主链路（与旧端点同口径）
        logger.warning("intent_gate_failed", session_id=thread_id, exc_info=True)
        return None


def _clarify_interrupt_events(
    scope: Any, mapper: AguiMapper, fresh: list[Any], gate: IntentGateResult
) -> list[Any]:
    """追问轮的事件序列（确认项 E）：一段 TEXT_MESSAGE → 快照 → RUN_FINISHED{interrupt}。

    图不跑：合成 input_required 中断（票 07），登记 SyntheticPending 保存追问文本、
    responseSchema 与这一轮的原始用户消息（续跑时补回）；主模型调用 0 次。
    """
    assert gate.verdict is not None
    schema = clarify_response_schema(gate.verdict)
    interrupt_id = uuid.uuid4().hex
    question = gate.short_reply
    question_message_id = f"{mapper.run_id}-clarify"
    original: list[dict[str, Any]] = []
    for index, message in enumerate(fresh):
        mapped = langchain_message_to_agui(message, id_fallback=f"{mapper.run_id}-u{index}")
        if mapped:
            original.append(mapped)
    scope.runtime.runs.set_synthetic(
        scope.thread_id,
        SyntheticPending(
            interrupt_id=interrupt_id,
            response_schema=schema,
            question=question,
            original_messages=original,
            question_message_id=question_message_id,
        ),
    )
    messages: list[Any] = []
    for item in original:
        if item.get("role") == "user":
            messages.append(UserMessage(id=str(item["id"]), content=str(item["content"])))
    messages.append(AssistantMessage(id=question_message_id, content=question))
    logger.info("agui_clarify_pending", session_id=scope.thread_id, run_id=mapper.run_id)
    return [
        TextMessageStartEvent(
            type=EventType.TEXT_MESSAGE_START, role="assistant", message_id=question_message_id
        ),
        TextMessageContentEvent(
            type=EventType.TEXT_MESSAGE_CONTENT, message_id=question_message_id, delta=question
        ),
        TextMessageEndEvent(
            type=EventType.TEXT_MESSAGE_END, message_id=question_message_id
        ),
        MessagesSnapshotEvent(type=EventType.MESSAGES_SNAPSHOT, messages=messages),
        RunFinishedEvent(
            type=EventType.RUN_FINISHED,
            thread_id=scope.thread_id,
            run_id=mapper.run_id,
            outcome=RunFinishedInterruptOutcome(
                type="interrupt",
                interrupts=[
                    interrupt_from_payload(
                        interrupt_id,
                        {
                            "reason": "input_required",
                            "message": question,
                            "response_schema": schema,
                        },
                    )
                ],
            ),
        ),
    ]


async def _handoff_text_events(
    scope: Any, mapper: AguiMapper, reply: str
) -> list[Any]:
    """转人工轮的事件序列（票 07）：纯文本 → 快照 → success 收尾，不进图、不表单化。

    回复文本不进 checkpoint（图没跑）；快照发 checkpoint 既有消息，满足
    「每个 RUN_FINISHED 前有 MESSAGES_SNAPSHOT」不变量。
    """
    mid = f"{mapper.run_id}-handoff"
    return [
        TextMessageStartEvent(type=EventType.TEXT_MESSAGE_START, role="assistant", message_id=mid),
        TextMessageContentEvent(
            type=EventType.TEXT_MESSAGE_CONTENT, message_id=mid, delta=reply
        ),
        TextMessageEndEvent(type=EventType.TEXT_MESSAGE_END, message_id=mid),
        await snapshot_messages(scope.agent, scope.config, run_id=mapper.run_id),
        RunFinishedEvent(
            type=EventType.RUN_FINISHED,
            thread_id=scope.thread_id,
            run_id=mapper.run_id,
        ),
    ]


def _graph_input_for_clarify_resume(
    scope: Any, synthetic: SyntheticPending, payload: dict[str, Any]
) -> dict[str, Any]:
    """合成 pending 的续跑输入（确认项 E）：补回原始消息 + 选择记 HumanMessage + intent_note。

    合成中断图不挂起 → 重放式续接（规范：checkpoint 式续接只是实现优化）。
    status=cancelled → 按原始消息正常进图，无澄清提示（S5.10）。
    """
    runtime: AgentRuntime = scope.runtime
    popped = runtime.runs.pop_synthetic(scope.thread_id)
    assert popped is not None and popped.interrupt_id == synthetic.interrupt_id
    known_ids = {str(getattr(m, "id", "") or "") for m in scope.before_messages}
    original = [
        message
        for message in agui_to_langchain(synthetic.original_messages)
        if str(getattr(message, "id", "") or "") not in known_ids
    ]
    if payload.get("cancelled"):
        # 放弃作答（S5.10）：合成 pending 清掉，但 ClarifyTracker 不解除——
        # 追问已经发生过，用户下次再低置信应转人工（fallback 状态机「先追后转」）
        return {
            "messages": original,
            **initial_state_fields(session_id=scope.thread_id, user_id=scope.user_id),
        }
    get_clarify_tracker().resolve(scope.thread_id)
    choice = str(payload.get("choice", "") or "")
    free_text = str(payload.get("freeText") or "")
    if choice == "其他" and free_text:
        followup: list[Any] = [HumanMessage(content=free_text)]
        note = f"【意图澄清】用户选择了「其他」并补充说明：{free_text}。请据此处理本轮请求。"
    elif choice == "其他":
        followup = [HumanMessage(content=choice)]
        note = "【意图澄清】用户选择了「其他」但未提供补充说明，请自行判断用户意图并处理本轮请求。"
    else:
        followup = [HumanMessage(content=choice)]
        note = f"【意图澄清】用户已澄清本轮意图为「{choice}」，请按该意图直接处理本轮请求。"
    logger.info(
        "agui_clarify_resumed",
        session_id=scope.thread_id,
        choice=choice,
        has_free_text=bool(free_text),
    )
    return {
        "messages": [*original, *followup],
        **initial_state_fields(session_id=scope.thread_id, user_id=scope.user_id),
        "intent_note": note,
    }


async def _unstreamed_text_events(scope: Any, mapper: AguiMapper) -> list[Any]:
    """限额收尾前补发本轮未流式的 AI 文本（确认项 I）：限额说明这类经 updates 注入的消息。

    以快照同源的映射取 id（模型消息 id，无 id 时 run_id-序号派生），只补本轮新增
    （id 不在 before_messages）且 mapper 没流式过的（S2.4/S2.5）。
    """
    state = await scope.agent.aget_state(scope.config)
    messages = list((getattr(state, "values", None) or {}).get("messages") or [])
    before_ids = {str(getattr(m, "id", "") or "") for m in scope.before_messages}
    out: list[Any] = []
    for index, message in enumerate(messages):
        if not isinstance(message, AIMessage):
            continue
        text = text_of(message.content)
        if not text:
            continue
        mid = str(getattr(message, "id", "") or "") or f"{mapper.run_id}-m{index}"
        if mid in before_ids or mid in mapper.streamed_message_ids:
            continue
        out.append(
            TextMessageStartEvent(
                type=EventType.TEXT_MESSAGE_START, role="assistant", message_id=mid
            )
        )
        out.append(
            TextMessageContentEvent(
                type=EventType.TEXT_MESSAGE_CONTENT, message_id=mid, delta=text
            )
        )
        out.append(TextMessageEndEvent(type=EventType.TEXT_MESSAGE_END, message_id=mid))
    return out


async def _repair_cancelled_tool_calls(scope: Any, mapper: AguiMapper) -> None:
    """取消/断流后的状态修补（确认项 B）：给本轮在途未收口的 tool_call 补 ToolMessage。

    否则 checkpoint 留下「提了调用但没有结果」的悬空态，下一次发消息会被模型接口
    以 400 拒绝。只补 mapper 记录的本轮在途调用；checkpoint 里有挂起中断时绝不动——
    挂起审批的 AIMessage(tool_calls) 天然没有 ToolMessage（S1.12）。
    aupdate_state 指定 as_node="tools"，让补写消息被当作工具节点输出（S1.8 探针验证）。
    """
    if mapper.interrupt_items or not mapper.open_calls:
        return
    state = await scope.agent.aget_state(scope.config)
    if any(getattr(task, "interrupts", None) for task in getattr(state, "tasks", None) or ()):
        return
    messages = list((getattr(state, "values", None) or {}).get("messages") or [])
    answered = {str(m.tool_call_id) for m in messages if isinstance(m, ToolMessage)}
    dangling: list[tuple[str, str]] = []
    for message in messages:
        if isinstance(message, AIMessage):
            for call in message.tool_calls or []:
                call_id = str(call.get("id", ""))
                if call_id and call_id in mapper.open_calls and call_id not in answered:
                    dangling.append((call_id, str(call.get("name", ""))))
    if not dangling:
        return
    tool_messages = [
        ToolMessage(
            content=CANCELLED_TOOL_NOTE,
            tool_call_id=call_id,
            name=name,
            status="error",
        )
        for call_id, name in dangling
    ]
    await scope.agent.aupdate_state(scope.config, {"messages": tool_messages}, as_node="tools")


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
            run_id=run_id,
        )
    except BaseException:
        runtime.runs.release(thread_id)
        raise
    # 活跃 run 登记（票 08）：cancel 端点据 runId 找到线程与取消信号；流结束在 gen finally 注销
    runtime.runs.register_active(run_id, thread_id, scope.signals)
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
            runtime.runs.pop_active(run_id)
            await close_run(scope)

    # with_heartbeat：流空闲期间每 5s 插入 ": ping" 注释帧保活（interval 模块常量可测注入）
    return StreamingResponse(
        with_heartbeat(gen(), interval=AGUI_HEARTBEAT_SECONDS),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@router.post("/v1/agui/{run_id}/cancel")
async def agui_cancel(
    run_id: str,
    runtime: AgentRuntime = Depends(get_runtime),
) -> dict[str, str]:
    """取消活跃 run（票 08）：置取消信号 → 流内 RUN_FINISHED{cancelled} 后正常关闭。

    runId 未知或已结束（含挂起审批态——那不是活跃 run）→ 404 not_found；
    取消后下一次是普通新执行，pending 审批态与取消通道互不相干。
    """
    run_id = run_id.strip()
    if not run_id:
        raise InputValidationError("runId 不能为空")
    if not runtime.runs.request_cancel(run_id):
        raise AppError(f"执行 {run_id} 不存在或已结束", code="not_found", status_code=404)
    logger.info("agui_run_cancel_requested", run_id=run_id)
    return {"runId": run_id}


@router.get("/v1/sessions/{session_id}/pending")
async def session_pending(
    session_id: str,
    runtime: AgentRuntime = Depends(get_runtime),
) -> dict[str, Any]:
    """挂起查询（票 12 + 票 10 修订）：{interrupts, messages}，重启后可用。

    interrupts 读 checkpoint tasks（∪ 内存合成 pending，Step 5 接入）重建成
    AG-UI Interrupt（与流内 RUN_FINISHED 的同一构造）；messages 是 checkpoint 全量
    消息（= 流内 MESSAGES_SNAPSHOT 的 REST 版，含原始 toolCalls 供改参表单取初值）。
    查询顺带做 announced 懒重建的 pending 半边（票 15），不碰线程互斥（S4.5）。
    """
    session_id = session_id.strip()
    if not session_id:
        raise InputValidationError("session_id 不能为空")
    agent, config, messages = await peek_state(runtime, thread_id=session_id)
    items = await pending_interrupt_items(agent, config)
    # 合成 pending 并入（票 07）：追问中断在内存（重启丢失），pending 查询如实返回
    synthetic = runtime.runs.get_synthetic(session_id)
    if synthetic is not None:
        items = {
            **items,
            synthetic.interrupt_id: {
                "reason": "input_required",
                "message": synthetic.question,
                "response_schema": synthetic.response_schema,
            },
        }
        # 这一轮的原始用户消息 + 追问文本（S5.13：挂起轮不落业务表，messages 补全上下文）
        messages = [
            *messages,
            *synthetic.original_messages,
            {
                "id": synthetic.question_message_id,
                "role": "assistant",
                "content": synthetic.question,
            },
        ]
    interrupts = [
        interrupt_from_payload(iid, value).model_dump(by_alias=True, exclude_none=True)
        for iid, value in sorted(items.items())
    ]
    # announced 懒重建的 pending 半边：重启后首次 pending 查询 / resume 均可触发
    if not runtime.runs.has_announced(session_id):
        runtime.runs.announced_for(session_id).update(rebuild_announced_from_messages(messages))
    out_messages: list[dict[str, Any]] = []
    fallback_index = 0
    for message in messages:
        if isinstance(message, dict):
            # 合成 pending 的原始用户消息与追问文本：已是 agui 形态，原样透传
            out_messages.append(message)
            continue
        # pending 查询与快照同一构造（票 09：带思考的 AI 消息先插 ReasoningMessage）
        for mapped in message_to_agui_items(
            message, id_fallback=f"{session_id}-m{fallback_index}"
        ):
            out_messages.append(mapped)
        fallback_index += 1
    return {"interrupts": interrupts, "messages": out_messages}


@router.get("/v1/agui/capabilities")
async def agui_capabilities() -> dict[str, Any]:
    """能力声明按阶段如实取值（spec §1 + 确认项 8）。

    PR3：不声明 state / multimodal / execution / interventions / feedback；
    multiAgent{delegation} 与 reasoning{streaming} 翻开（对应事件已上线）；
    approveWithEdits=true（PR2：属性级 responseSchema + 整份替换）。
    """
    capabilities = AgentCapabilities(
        identity=IdentityCapabilities(type="custom"),
        transport=TransportCapabilities(streaming=True),
        tools=ToolsCapabilities(supported=True),
        human_in_the_loop=HumanInTheLoopCapabilities(
            approvals=True, interrupts=True, approve_with_edits=True
        ),
        multi_agent=MultiAgentCapabilities(supported=True, delegation=True),
        reasoning=ReasoningCapabilities(supported=True, streaming=True),
    )
    return capabilities.model_dump(by_alias=True, exclude_none=True)


__all__ = ["AguiRunRequest", "router"]
