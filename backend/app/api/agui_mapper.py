"""AG-UI 1.0 事件映射器（PR1）：一次执行的 pump 产出 → AG-UI 事件（票 01 B 路线）。

T01 原型 b_custom.py 的修正版（方案 §7 逐条）：
- 中断字段全部取自中断载荷（call_id 经 ToolCallRequest 进 payload，票 06），
  不再读总线上的审批事件，也不再用 ContextVar；
- resume 的覆盖判定与映射在本模块纯函数化（proceed/empty_run/partial/invalid）；
- announced 集合由调用方传入（RunRegistry per-thread，失败只清当前线程）；
- usage 走 ag-ui 的 token_usage_from_langchain_metadata + aggregate（含子 Agent，
  回调收集；model 取消息 response_metadata["model_name"]，provider 固定 zhipuai）；
- 信封 yuan.tool_started / yuan.tool_finished / yuan.approval_decided / yuan.memory_recalled。

PR1 不发：REASONING_*、SUBAGENT_*、fanout 信封、yuan.citation（spec §9 归 PR3）。
pump 主循环在 routes_agui.py（与旧 _stream_run 同构），本模块只做翻译。
"""

from __future__ import annotations

import json
from typing import Any, Literal

from ag_ui.core import (
    AssistantMessage,
    CustomEvent,
    EventType,
    Interrupt,
    MessagesSnapshotEvent,
    ReasoningEndEvent,
    ReasoningMessage,
    ReasoningMessageContentEvent,
    ReasoningMessageEndEvent,
    ReasoningMessageStartEvent,
    ReasoningStartEvent,
    RunErrorEvent,
    RunFinishedCancelledOutcome,
    RunFinishedEvent,
    RunFinishedInterruptOutcome,
    SubagentErrorEvent,
    SubagentFinishedEvent,
    SubagentStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    TokenUsage,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
    UserMessage,
)
from ag_ui.core.token_usage import (
    aggregate_token_usage,
    token_usage_from_langchain_metadata,
)
from jsonschema import Draft202012Validator
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    ToolMessage,
)
from langchain_core.outputs import LLMResult

from app.api.run_support import text_of
from app.llm.reasoning_capture import reasoning_of
from app.tools.permissions import APPROVAL_SCHEMA_FALLBACK

CUSTOM_PREFIX = "yuan."
PROTOCOL_VERSION = "1.0"
# T15 拍板：provider 不直用 ls_provider（自定义 ChatOpenAI 子类会报 langchain_openai 系值，
# 对智谱模型有误导），改取配置侧固定值
PROVIDER = "zhipuai"

# PR1 审批应答 schema 常量（spec §3.1）：只有 approved；editedArgs/属性级 schema 归 PR2
APPROVAL_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"approved": {"type": "boolean"}},
    "required": ["approved"],
}

# 取消时在途工具调用的收口文案（RESULT 的 content 与状态修补 ToolMessage 共用，确认项 B/C）
CANCELLED_TOOL_NOTE = "本次工具调用已被用户停止，未执行完成。"

# resume 覆盖判定结论（票 04/06 + 2026-11-28 确认项 7）：
# proceed    挂起中断全覆盖 → Command(resume=mapping) 续跑（未知 id 只记警告）
# empty_run  全部对不上号（迟到/重复 resume）→ 空跑正常收尾
# partial    只覆盖一部分 → 端点发 RUN_ERROR(invalid_resume)，图不动
# invalid    载荷非法或缺 approved/非布尔/带 editedArgs/resume 与新消息并存 → 同上
ResumeVerdict = Literal["proceed", "empty_run", "partial", "invalid"]


class UsageCollector(BaseCallbackHandler):
    """一次 run 内全部模型调用的用量（含子 Agent）：回调收集，收尾聚合。

    astream 路径 on_llm_end 只带装配后的消息（langchain-core 不带 llm_output），
    model 从消息 response_metadata["model_name"] 取——langchain-core 会把请求模型名
    写进去（与 ls_model_name 同源）；非流式路径退回 llm_output["model_name"]。
    """

    def __init__(self) -> None:
        self.entries: list[TokenUsage] = []

    def on_llm_end(self, response: LLMResult, **kwargs: Any) -> None:
        llm_output = response.llm_output if isinstance(response.llm_output, dict) else {}
        fallback_model = llm_output.get("model_name")
        for generations in response.generations:
            for generation in generations:
                message = getattr(generation, "message", None)
                if message is None:
                    continue
                meta = getattr(message, "response_metadata", None) or {}
                model = meta.get("model_name") or fallback_model
                entry = token_usage_from_langchain_metadata(
                    getattr(message, "usage_metadata", None),
                    provider=PROVIDER,
                    model=model,
                )
                if entry is not None:
                    self.entries.append(entry)

    def aggregate(self) -> list[TokenUsage] | None:
        """聚合为每个 (provider, model) 一条；一次用量都没有时返回 None（省略 usage）。"""
        if not self.entries:
            return None
        return aggregate_token_usage(self.entries)

    def totals(self) -> dict[str, int]:
        """业务表同步用的 {"in","out"} 汇总（finish_run 的 usage 参数口径）。"""
        return {
            "in": sum(entry.input_tokens or 0 for entry in self.entries),
            "out": sum(entry.output_tokens or 0 for entry in self.entries),
        }


def judge_resume(
    *,
    pending_ids: set[str],
    entries: list[dict[str, Any]],
    has_new_messages: bool,
    payload_schemas: dict[str, dict[str, Any]] | None = None,
) -> tuple[ResumeVerdict, dict[str, dict[str, Any]], list[str]]:
    """判定 resume 与挂起中断的覆盖关系。

    entries 是归一后的 dict（interrupt_id/status/payload）。返回 (verdict, mapping,
    unknown_ids)：mapping 只在 proceed 时有意义（中断 id → 应答 dict）；
    unknown_ids 是对不上挂起集合的 entry id（proceed 时记日志警告用）。

    payload_schemas（PR2）：中断 id → responseSchema，载荷按它校验（票 06：进图前
    校验，失败 invalid_resume 图不动）。某中断没有 schema 时退回常量形态。
    """
    if entries and has_new_messages:
        # resume 与新消息并存（确认项 7）：静默忽略会让用户以为已生效
        return "invalid", {}, []
    if not entries:
        return "empty_run", {}, []

    mapping: dict[str, dict[str, Any]] = {}
    unknown: list[str] = []
    for entry in entries:
        interrupt_id = str(entry.get("interrupt_id", "") or "")
        status = str(entry.get("status", "") or "resolved")
        payload = entry.get("payload")
        if status == "cancelled":
            # cancelled ≡ 拒绝（同拒绝 ToolMessage 路径，spec §3.1）
            if interrupt_id and interrupt_id in pending_ids:
                mapping[interrupt_id] = {"approved": False, "cancelled": True}
            elif interrupt_id:
                unknown.append(interrupt_id)
            continue
        # 载荷合法性按中断的 responseSchema 校验（票 06/07：进图前把关，失败图不动）。
        # approval 中断的 required=[approved] 由 schema 表达（缺 approved / 非布尔 → invalid）；
        # 追问中断的 required=[choice] 同理；无 schema 的旧中断退回常量形态。
        # （PR2：editedArgs 合法形态放行——S5.15 旧口径「带 editedArgs → invalid」改写为 S3.13）
        if not isinstance(payload, dict):
            return "invalid", {}, []
        schema = (payload_schemas or {}).get(interrupt_id)
        if not isinstance(schema, dict):
            schema = APPROVAL_SCHEMA_FALLBACK
        if not Draft202012Validator(schema).is_valid(payload):
            return "invalid", {}, []
        if interrupt_id and interrupt_id in pending_ids:
            mapping[interrupt_id] = payload
        elif interrupt_id:
            unknown.append(interrupt_id)

    covered = set(mapping)
    unknown = sorted(set(unknown))
    if covered == pending_ids and pending_ids:
        return "proceed", mapping, unknown
    if not covered:
        return "empty_run", {}, unknown
    return "partial", mapping, unknown


def rebuild_announced_from_messages(messages: list[Any]) -> set[str]:
    """从 checkpoint 的 AIMessage.tool_calls 重建已开场集合（票 15 懒重建 resume 半边）。"""
    ids: set[str] = set()
    for message in messages:
        if isinstance(message, AIMessage):
            for call in message.tool_calls or []:
                if call.get("id"):
                    ids.add(str(call["id"]))
    return ids


def langchain_message_to_agui(message: BaseMessage, *, id_fallback: str = "") -> dict[str, Any]:
    """checkpoint 消息 → AG-UI Message dict（票 10 混合映射）。

    - ToolMessage 的 id 取 tool_call_id（快照口径：ToolMessage.id == toolCallId）；
    - assistant 保留模型消息 id；user 保留客户端回传 id；
    - 无 id 的消息用 id_fallback（调用方派生，保证同一次快照内确定）。
    """
    mid = str(getattr(message, "id", None) or "")
    if isinstance(message, HumanMessage):
        return {"id": mid or id_fallback, "role": "user", "content": text_of(message.content)}
    if isinstance(message, ToolMessage):
        call_id = str(message.tool_call_id or "")
        out: dict[str, Any] = {
            "id": call_id or mid or id_fallback,
            "role": "tool",
            "content": text_of(message.content),
            "toolCallId": call_id,
        }
        if message.status == "error":
            out["error"] = "error"
        return out
    if isinstance(message, AIMessage):
        out = {"id": mid or id_fallback, "role": "assistant", "content": text_of(message.content)}
        if message.tool_calls:
            out["toolCalls"] = [
                {
                    "id": str(call.get("id", "")),
                    "type": "function",
                    "function": {
                        "name": str(call.get("name", "")),
                        "arguments": json.dumps(call.get("args", {}), ensure_ascii=False),
                    },
                }
                for call in message.tool_calls
            ]
        return out
    # SystemMessage 等不进快照（PR1 快照只含 user/assistant/tool）
    return {}


def agui_to_langchain(messages: list[Any]) -> list[BaseMessage]:
    """RunAgentInput.messages（SDK 模型或 camelCase dict）→ LangChain 消息。

    只认 user / assistant / tool 三种角色。
    """
    out: list[BaseMessage] = []
    for item in messages:
        data = item.model_dump(by_alias=True) if hasattr(item, "model_dump") else dict(item)
        role = data.get("role")
        mid = data.get("id")
        content = data.get("content")
        text = content if isinstance(content, str) else text_of(content)
        if role == "user":
            out.append(HumanMessage(content=text, id=mid))
        elif role == "tool":
            out.append(
                ToolMessage(content=text, tool_call_id=str(data.get("toolCallId", "")), id=mid)
            )
        elif role == "assistant":
            calls = [
                {
                    "id": str(call.get("id", "")),
                    "name": str((call.get("function") or {}).get("name", "")),
                    "args": _parse_args((call.get("function") or {}).get("arguments", "{}")),
                    "type": "tool_call",
                }
                for call in data.get("toolCalls") or []
            ]
            out.append(AIMessage(content=text, id=mid, tool_calls=calls))
    return out


def _parse_args(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


class AguiMapper:
    """一次执行一个实例：把 pump 的产出翻成 AG-UI 事件（PR1 范围，与旧 _stream_run 同构消费）。

    announced 是调用方传入的 per-thread 集合（RunRegistry.announced_for），实例内原地去重。
    """

    def __init__(
        self,
        *,
        thread_id: str,
        run_id: str,
        announced: set[str] | None = None,
    ) -> None:
        self.thread_id = thread_id
        self.run_id = run_id
        self.usage = UsageCollector()
        self.announced: set[str] = announced if announced is not None else set()
        self.open_text: str | None = None
        self.raw_args: dict[str, dict[str, Any]] = {}
        # ToolEndEvent 不带 tier/origin（events.py），从 tool_start 记下供 tool_finished 用
        self.meta_by_call: dict[str, dict[str, str]] = {}
        self.interrupt_items: list[Any] = []
        self.seen_interrupt_ids: set[str] = set()
        self.last_assistant_id: str | None = None
        # call_id → {"approved": bool, "editedArgs": dict|None}（approval_decided 事件记录）
        self.decisions: dict[str, dict[str, Any]] = {}
        # 本轮开过场但还没出结果的调用（tool_start 到 tool_end 之间）：取消时据此收口（票 08）
        self.open_calls: set[str] = set()
        # 本轮流式过的文本消息 id：限额收尾补发未流式文本时排除（确认项 I，S2.5）
        self.streamed_message_ids: set[str] = set()
        # 思考段（票 09 + 确认项 C）：段 id 与思考消息 id 两命名空间不混用
        #   段 id = {run_id}-rs{n}；思考消息 id = {AI 消息 id}-reasoning（与快照一致）
        self.open_reasoning: str | None = None
        self._reasoning_segment_id: str | None = None
        self._reasoning_ai_id: str | None = None
        self._reasoning_seq = 0
        # 子 Agent 泳道与收尾闭合（票 05 + 确认项 F）
        self._current_delegate: str | None = None
        self._last_delegate_call_id: str | None = None
        self.open_subagents: dict[str, str] = {}  # subagent_run_id → agent 名
        # fanout 批次内 task_id → 子 Agent 描述（fanout_task_start 不带 description）
        self._fanout_description: dict[str, str] = {}

    # ------------------------------------------------ 模型流（messages 通道）
    def on_chunk(self, message: Any) -> list[Any]:
        """AIMessageChunk → REASONING_*（思考增量）与 TEXT_MESSAGE_*（正文）。

        段纪律（S2.1）：REASONING_START → REASONING_MESSAGE_START → CONTENT×N →
        REASONING_MESSAGE_END → REASONING_END，之后才是正文或工具事件；
        思考后直接发工具调用（无文本分片）同样先闭合（S2.4）。
        段边界 = AI 消息 id 变化（一次模型调用一段思考）。
        """
        if not isinstance(message, AIMessageChunk):
            return []
        out: list[Any] = []
        reasoning_delta = str(
            (getattr(message, "additional_kwargs", None) or {}).get("reasoning_content") or ""
        )
        chunk_id = str(getattr(message, "id", None) or "")
        meaningful = (
            bool(getattr(message, "tool_call_chunks", None))
            or bool(text_of(message.content))
            or bool(reasoning_delta)
        )
        if meaningful and chunk_id:
            self.last_assistant_id = chunk_id
        # 新模型调用（AI 消息 id 变化）→ 先闭合上一段思考
        if (
            reasoning_delta
            and self.open_reasoning is not None
            and chunk_id
            and chunk_id != self._reasoning_ai_id
        ):
            out.extend(self.close_reasoning())
        if reasoning_delta:
            if self.open_reasoning is None:
                out.extend(self._open_reasoning(chunk_id))
            out.append(
                ReasoningMessageContentEvent(
                    type=EventType.REASONING_MESSAGE_CONTENT,
                    message_id=self.open_reasoning,
                    delta=reasoning_delta,
                )
            )
            return out
        # 非思考分片（正文/工具调用）：先闭合开着的思考段
        if self.open_reasoning is not None:
            out.extend(self.close_reasoning())
        delta = text_of(message.content)
        if delta:
            if self.open_text is None:
                mid = str(getattr(message, "id", None) or f"{self.run_id}-msg")
                self.open_text = mid
                self.streamed_message_ids.add(mid)
                out.append(
                    TextMessageStartEvent(
                        type=EventType.TEXT_MESSAGE_START, role="assistant", message_id=mid
                    )
                )
            out.append(
                TextMessageContentEvent(
                    type=EventType.TEXT_MESSAGE_CONTENT, message_id=self.open_text, delta=delta
                )
            )
        return out

    def close_text(self) -> list[Any]:
        """开着的段收口（节点更新/收尾时调用）：先思考段，再文本段。"""
        out = self.close_reasoning()
        if self.open_text is None:
            return out
        event = TextMessageEndEvent(type=EventType.TEXT_MESSAGE_END, message_id=self.open_text)
        self.open_text = None
        out.append(event)
        return out

    def close_reasoning(self) -> list[Any]:
        """思考段收口（REASONING_MESSAGE_END → REASONING_END）；没开则空。"""
        if self.open_reasoning is None:
            return []
        out = [
            ReasoningMessageEndEvent(
                type=EventType.REASONING_MESSAGE_END, message_id=self.open_reasoning
            ),
            ReasoningEndEvent(
                type=EventType.REASONING_END, message_id=self._reasoning_segment_id
            ),
        ]
        self.open_reasoning = None
        self._reasoning_segment_id = None
        self._reasoning_ai_id = None
        return out

    def _open_reasoning(self, chunk_id: str) -> list[Any]:
        """开一个思考段：段 id {run_id}-rs{n}，思考消息 id {AI 消息 id}-reasoning。"""
        self._reasoning_seq += 1
        self._reasoning_segment_id = f"{self.run_id}-rs{self._reasoning_seq}"
        self.open_reasoning = (
            f"{chunk_id}-reasoning" if chunk_id else f"{self.run_id}-reasoning"
        )
        self._reasoning_ai_id = chunk_id or None
        return [
            ReasoningStartEvent(
                type=EventType.REASONING_START, message_id=self._reasoning_segment_id
            ),
            ReasoningMessageStartEvent(
                type=EventType.REASONING_MESSAGE_START,
                message_id=self.open_reasoning,
                role="reasoning",
            ),
        ]

    # ------------------------------------------------ updates 通道
    def on_update(self, chunk: dict[str, Any]) -> list[Any]:
        out: list[Any] = []
        if "__interrupt__" in chunk:
            self.collect_interrupts(chunk["__interrupt__"])
            return out
        # 节点边界收口开着的文本段（下一段模型消息有自己的 id）
        out.extend(self.close_text())
        for value in chunk.values():
            for message in (value.get("messages") if isinstance(value, dict) else None) or []:
                if isinstance(message, AIMessage):
                    for call in message.tool_calls or []:
                        if call.get("id"):
                            self.raw_args[str(call["id"])] = call.get("args") or {}
        return out

    def collect_interrupts(self, raw: Any) -> None:
        """收集中断对象；updates 与 GraphInterrupt 异常两路按中断 id 去重（S4.7）。"""
        items = list(raw) if isinstance(raw, (list, tuple)) else [raw]
        for item in items:
            if item is None:
                continue
            iid = str(getattr(item, "id", "") or "")
            if iid and iid in self.seen_interrupt_ids:
                continue
            if iid:
                self.seen_interrupt_ids.add(iid)
            self.interrupt_items.append(item)

    # ------------------------------------------------ EventBus
    def on_bus(self, event: dict[str, Any]) -> list[Any]:
        """EventBus 事件 dict → AG-UI 事件列表。"""
        kind = str(event.get("type", ""))
        if kind == "tool_start":
            return self._on_tool_start(event)
        if kind == "tool_end":
            return self._on_tool_end(event)
        if kind == "approval_decided":
            # 记录决定，等对应 RESULT 前再发信封（spec：续跑流每个决定在对应 RESULT 前）
            call_id = str(event.get("call_id", ""))
            if call_id:
                self.decisions[call_id] = {
                    "approved": bool(event.get("approved")),
                    "editedArgs": event.get("edited_args") or None,
                }
            return []
        if kind == "memory_recalled":
            return [
                CustomEvent(
                    type=EventType.CUSTOM,
                    name=f"{CUSTOM_PREFIX}memory_recalled",
                    value={"count": event.get("count", 0)},
                )
            ]
        if kind == "citation":
            # yuan.citation（票 11）：值 = 片段数组，与旧协议 citation 帧一一对应
            return [
                CustomEvent(
                    type=EventType.CUSTOM,
                    name=f"{CUSTOM_PREFIX}citation",
                    value={"items": event.get("items") or []},
                )
            ]
        if kind == "delegate_start":
            return self._on_delegate_start(event)
        if kind == "delegate_end":
            return self._on_delegate_end(event)
        if kind == "fanout_start":
            tasks = event.get("tasks") or []
            for spec in tasks:
                if isinstance(spec, dict):
                    self._fanout_description[str(spec.get("task_id", ""))] = str(
                        spec.get("description", "")
                    )
            return [
                CustomEvent(
                    type=EventType.CUSTOM,
                    name=f"{CUSTOM_PREFIX}fanout_start",
                    value={"fanoutId": event.get("fanout_id", ""), "tasks": tasks},
                )
            ]
        if kind == "fanout_task_start":
            return self._on_subagent_started(
                subagent_run_id=str(event.get("task_id", "")),
                name=str(event.get("agent", "")),
                description=self._fanout_description.get(str(event.get("task_id", "")), ""),
            )
        if kind == "fanout_task_end":
            return self._on_subagent_finished(
                subagent_run_id=str(event.get("task_id", "")),
                ok=bool(event.get("ok")),
                latency_ms=int(event.get("latency_ms", 0)),
                error=str(event.get("error") or ""),
            )
        if kind == "fanout_end":
            return [
                CustomEvent(
                    type=EventType.CUSTOM,
                    name=f"{CUSTOM_PREFIX}fanout_end",
                    value={
                        "fanoutId": event.get("fanout_id", ""),
                        "okCount": int(event.get("ok_count", 0)),
                        "failCount": int(event.get("fail_count", 0)),
                        "ms": int(event.get("total_ms", 0)),
                    },
                )
            ]
        # approval_required：PR1 的中断字段全部取自中断载荷，不读总线审批事件（方案 §7-1）
        # memory_extracted：不进 SSE 流
        return []

    def _lane(self, event: dict[str, Any]) -> str | None:
        """子任务归属（票 05）：fan_out 子任务带 task_id；delegate 内部工具事件
        （无 task_id）按「当前委派」归到 delegate_id（PR3 修正 PR1 时归在主 run 的缺口）。"""
        task_id = str(event.get("task_id", ""))
        if task_id:
            return task_id
        return self._current_delegate

    def _on_tool_start(self, event: dict[str, Any]) -> list[Any]:
        call_id = str(event.get("call_id", ""))
        if not call_id:
            return []
        # 记最近一次委派调用（票 05：SUBAGENT_STARTED 的 parentToolCallId 取它）
        tool_name = str(event.get("tool_name", ""))
        if tool_name == "fan_out" or tool_name.startswith("delegate_to_"):
            self._last_delegate_call_id = call_id
        # 先记 tier/origin 再做续跑去重：resume 重放的 tool_start 不再开场，
        # 但本轮的 tool_finished 信封仍需要 tier（ToolEndEvent 本身不带）
        if call_id not in self.meta_by_call:
            self.meta_by_call[call_id] = {
                "tier": str(event.get("tier", "") or ""),
                "origin": str(event.get("origin", "") or "builtin"),
            }
        # 在途集合在去重之前登记：续跑重放的 tool_start 同样可能被取消（此时无结果可收）
        self.open_calls.add(call_id)
        if call_id in self.announced:
            return []
        self.announced.add(call_id)
        lane = self._lane(event)
        # 官方 verifyEvents 约束「A tool call belongs to the message that carries it」
        # （PR3 P-10）：带泳道的工具调用不属于主图消息——子 Agent 文本不流式，其消息
        # id 不在流内，parentMessageId 必须省略；主图工具（无泳道）照常挂最近 assistant。
        parent_id = self.last_assistant_id if lane is None else None
        return [
            ToolCallStartEvent(
                type=EventType.TOOL_CALL_START,
                tool_call_id=call_id,
                tool_call_name=str(event.get("tool_name", "")),
                parent_message_id=parent_id,
                subagent_run_id=lane,
            ),
            CustomEvent(
                type=EventType.CUSTOM,
                name=f"{CUSTOM_PREFIX}tool_started",
                value={
                    "callId": call_id,
                    "tier": event.get("tier", ""),
                    "origin": event.get("origin", "builtin"),
                },
            ),
            ToolCallArgsEvent(
                type=EventType.TOOL_CALL_ARGS,
                tool_call_id=call_id,
                # 主图工具有模型给的原始入参（updates 通道）；子 Agent 内部的不在主流里，
                # 退回总线上的脱敏入参（票 11）
                delta=json.dumps(
                    self.raw_args.get(call_id, event.get("args") or {}), ensure_ascii=False
                ),
                subagent_run_id=lane,
            ),
            ToolCallEndEvent(
                type=EventType.TOOL_CALL_END, tool_call_id=call_id, subagent_run_id=lane
            ),
        ]

    def _on_delegate_start(self, event: dict[str, Any]) -> list[Any]:
        """delegate_start → SUBAGENT_STARTED：泳道切到当前委派（票 05）。"""
        delegate_id = str(event.get("delegate_id", ""))
        agent = str(event.get("agent", ""))
        self._current_delegate = delegate_id or None
        return self._on_subagent_started(
            subagent_run_id=delegate_id,
            name=agent,
            description=str(event.get("description", "")),
        )

    def _on_delegate_end(self, event: dict[str, Any]) -> list[Any]:
        """delegate_end → SUBAGENT_FINISHED / SUBAGENT_ERROR；泳道切回主 run。"""
        self._current_delegate = None
        return self._on_subagent_finished(
            subagent_run_id=str(event.get("delegate_id", "")),
            ok=bool(event.get("ok")),
            latency_ms=int(event.get("latency_ms", 0)),
            error=str(event.get("error") or ""),
        )

    def _on_subagent_started(
        self, *, subagent_run_id: str, name: str, description: str
    ) -> list[Any]:
        if not subagent_run_id:
            return []
        self.open_subagents[subagent_run_id] = name
        return [
            SubagentStartedEvent(
                type=EventType.SUBAGENT_STARTED,
                subagent_run_id=subagent_run_id,
                name=name,
                description=description,
                parent_tool_call_id=self._last_delegate_call_id,
                parent_message_id=self.last_assistant_id,
            )
        ]

    def _on_subagent_finished(
        self, *, subagent_run_id: str, ok: bool, latency_ms: int, error: str
    ) -> list[Any]:
        if not subagent_run_id:
            return []
        self.open_subagents.pop(subagent_run_id, None)
        if ok:
            return [
                SubagentFinishedEvent(
                    type=EventType.SUBAGENT_FINISHED,
                    subagent_run_id=subagent_run_id,
                    result={"ms": latency_ms},
                )
            ]
        return [
            SubagentErrorEvent(
                type=EventType.SUBAGENT_ERROR,
                subagent_run_id=subagent_run_id,
                message=error or "子 Agent 失败",
            )
        ]

    def close_open_subagents(self, reason: str) -> list[Any]:
        """run 收尾前闭合仍开着的子 Agent（确认项 F）：一律用 SUBAGENT_ERROR。

        正常情况下子 Agent 随 delegate_end / fanout_task_end 闭合；被取消、
        被中断或 run 出错时结束事件可能没有到达，此处兜底。
        """
        out: list[Any] = []
        for subagent_run_id in sorted(self.open_subagents):
            out.append(
                SubagentErrorEvent(
                    type=EventType.SUBAGENT_ERROR,
                    subagent_run_id=subagent_run_id,
                    message=reason,
                )
            )
        self.open_subagents.clear()
        self._current_delegate = None
        return out

    def _on_tool_end(self, event: dict[str, Any]) -> list[Any]:
        call_id = str(event.get("call_id", ""))
        if not call_id or call_id not in self.announced:
            return []  # 防御：没在本轮开过场的结果不发
        self.open_calls.discard(call_id)
        meta = self.meta_by_call.get(call_id, {})
        lane = self._lane(event)
        out: list[Any] = []
        if call_id in self.decisions:
            decision = self.decisions[call_id]
            value: dict[str, Any] = {"callId": call_id, "approved": decision["approved"]}
            if decision.get("editedArgs") is not None:
                # 改参批准（票 06）：信封带 editedArgs，刷新回放可还原改参执行
                value["editedArgs"] = decision["editedArgs"]
            out.append(
                CustomEvent(
                    type=EventType.CUSTOM,
                    name=f"{CUSTOM_PREFIX}approval_decided",
                    value=value,
                )
            )
        # 官方 schema：TOOL_CALL_RESULT 不允许 error 字段，失败信息随 content 走（票 11/06）
        out.append(
            ToolCallResultEvent(
                type=EventType.TOOL_CALL_RESULT,
                message_id=call_id,
                tool_call_id=call_id,
                content=str(event.get("preview", "")),
                role="tool",
                subagent_run_id=lane,
            )
        )
        out.append(
            CustomEvent(
                type=EventType.CUSTOM,
                name=f"{CUSTOM_PREFIX}tool_finished",
                value={
                    "callId": call_id,
                    "tier": meta.get("tier", ""),
                    "origin": meta.get("origin", "builtin"),
                    "ok": bool(event.get("ok")),
                    "latencyMs": event.get("latency_ms", 0),
                },
            )
        )
        return out

    # ------------------------------------------------ 中断与收尾
    def build_interrupts(self) -> list[Interrupt]:
        """中断对象 → AG-UI Interrupt（字段全部取自中断载荷，票 06）。"""
        return [to_interrupt(item) for item in self.interrupt_items]

    # _to_interrupt 抽成模块级 to_interrupt（PR2 Step 4 的 pending 查询复用同一构造）

    def on_cancel(self) -> list[Any]:
        """取消收口（票 08 + 确认项 C）：在途调用各发 RESULT（取消说明）与 tool_finished{ok:false}。

        让客户端把这次调用收口；实际的状态修补（checkpoint 补 ToolMessage）由端点做，
        事件口径与之共用 CANCELLED_TOOL_NOTE。
        """
        out: list[Any] = []
        for call_id in sorted(self.open_calls):
            meta = self.meta_by_call.get(call_id, {})
            out.append(
                ToolCallResultEvent(
                    type=EventType.TOOL_CALL_RESULT,
                    message_id=call_id,
                    tool_call_id=call_id,
                    content=CANCELLED_TOOL_NOTE,
                    role="tool",
                )
            )
            out.append(
                CustomEvent(
                    type=EventType.CUSTOM,
                    name=f"{CUSTOM_PREFIX}tool_finished",
                    value={
                        "callId": call_id,
                        "tier": meta.get("tier", ""),
                        "origin": meta.get("origin", "builtin"),
                        "ok": False,
                        "latencyMs": 0,
                    },
                )
            )
        # 不清 open_calls：随后的状态修补（_repair_cancelled_tool_calls）还要用
        # 同一份在途集合定位悬空 tool_call；mapper 实例随 run 结束销毁，无复用
        return out

    def build_run_finished(self, *, cancelled: bool = False) -> RunFinishedEvent:
        """收尾事件：有中断 → interrupt outcome；取消 → cancelled；否则 success。

        usage 与任何 outcome 可并存（票 08）：取消的执行照报 token 用量。
        """
        usage = self.usage.aggregate()
        if self.interrupt_items:
            return RunFinishedEvent(
                type=EventType.RUN_FINISHED,
                thread_id=self.thread_id,
                run_id=self.run_id,
                outcome=RunFinishedInterruptOutcome(
                    type="interrupt", interrupts=self.build_interrupts()
                ),
                usage=usage,
            )
        if cancelled:
            return RunFinishedEvent(
                type=EventType.RUN_FINISHED,
                thread_id=self.thread_id,
                run_id=self.run_id,
                outcome=RunFinishedCancelledOutcome(type="cancelled"),
                usage=usage,
            )
        return RunFinishedEvent(
            type=EventType.RUN_FINISHED,
            thread_id=self.thread_id,
            run_id=self.run_id,
            usage=usage,
        )

    @staticmethod
    def build_run_error(code: str, message: str) -> RunErrorEvent:
        return RunErrorEvent(type=EventType.RUN_ERROR, message=message, code=code)


def interrupt_from_payload(iid: str, raw: dict[str, Any]) -> Interrupt:
    """中断载荷 dict → AG-UI Interrupt（票 06 字段包；pending 查询与流内构造共用）。

    responseSchema 取载荷自带的属性级 schema（PR2）；部署前已在 checkpoint 里的
    旧中断没有 schema：退回 PR1 常量。旧中断没有 call_id：toolCallId 传 None →
    序列化时省略。
    """
    raw = raw if isinstance(raw, dict) else {}
    schema = raw.get("response_schema")
    return Interrupt(
        id=iid,
        reason=str(raw.get("reason") or "tool_call"),
        message=str(raw.get("summary") or raw.get("message") or ""),
        tool_call_id=str(raw["call_id"]) if raw.get("call_id") else None,
        response_schema=schema if isinstance(schema, dict) else APPROVAL_RESPONSE_SCHEMA,
        metadata={
            "ag-ui:tool-execution": "server",
            "tier": raw.get("tier") or "",
            "tool": raw.get("tool_name") or "",
        },
    )


def to_interrupt(item: Any) -> Interrupt:
    """LangGraph 中断对象 → AG-UI Interrupt（取 .id/.value 后委托 interrupt_from_payload）。"""
    value = getattr(item, "value", None)
    return interrupt_from_payload(
        str(getattr(item, "id", "") or ""), value if isinstance(value, dict) else {}
    )


async def snapshot_messages(
    agent: Any, config: dict[str, Any], *, run_id: str
) -> MessagesSnapshotEvent:
    """从 checkpoint 读全量消息 → MESSAGES_SNAPSHOT（每轮 RUN_FINISHED 前必发，票 10）。

    user/assistant 构造成 SDK 消息模型；tool 留 dict（pydantic 按 role 判别收敛成
    ToolMessage）；带思考的 AI 消息先插一条 ReasoningMessage（票 09，PR3）。
    """
    state = await agent.aget_state(config)
    raw_messages = list((getattr(state, "values", None) or {}).get("messages") or [])
    messages: list[Any] = []
    for index, message in enumerate(raw_messages):
        items = message_to_agui_items(message, id_fallback=f"{run_id}-m{index}")
        for item in items:
            role = item.get("role")
            if role == "user":
                messages.append(UserMessage(**item))
            elif role == "assistant":
                messages.append(AssistantMessage(**item))
            elif role == "reasoning":
                messages.append(ReasoningMessage(**item))
            else:
                messages.append(item)
    return MessagesSnapshotEvent(type=EventType.MESSAGES_SNAPSHOT, messages=messages)


def message_to_agui_items(message: Any, *, id_fallback: str = "") -> list[dict[str, Any]]:
    """checkpoint 消息 → AG-UI Message dict 列表（票 09：带思考的 AI 消息先插 ReasoningMessage）。

    ReasoningMessage 的 id = {AI 消息映射 id}-reasoning，与流内思考消息 id 同源
    （S3.1）；旧消息无思考只产一条 assistant。空产出（system 等）返回空列表。
    """
    mapped = langchain_message_to_agui(message, id_fallback=id_fallback)
    if not mapped:
        return []
    reasoning = reasoning_of(message)
    if reasoning and mapped.get("role") == "assistant":
        reasoning_item = {
            "id": f"{mapped['id']}-reasoning",
            "role": "reasoning",
            "content": reasoning,
        }
        return [reasoning_item, mapped]
    return [mapped]


async def pending_interrupt_items(agent: Any, config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """checkpoint 挂起中断的载荷（id → 中断 value dict）。

    PR2 的 pending 查询与 resume 载荷校验都要中断对象本身（responseSchema 在
    载荷里），不再只是 id 集合；pending_interrupt_ids 保留为薄包装。
    """
    state = await agent.aget_state(config)
    items: dict[str, dict[str, Any]] = {}
    for task in getattr(state, "tasks", None) or ():
        for item in getattr(task, "interrupts", None) or ():
            iid = str(getattr(item, "id", "") or "")
            if not iid or iid in items:
                continue
            value = getattr(item, "value", None)
            items[iid] = value if isinstance(value, dict) else {}
    return items


async def pending_interrupt_ids(agent: Any, config: dict[str, Any]) -> set[str]:
    """checkpoint 挂起中断的 id 集合（pending_interrupts 判定 + resume 覆盖判定用）。"""
    return set(await pending_interrupt_items(agent, config))


__all__ = [
    "APPROVAL_RESPONSE_SCHEMA",
    "CANCELLED_TOOL_NOTE",
    "CUSTOM_PREFIX",
    "PROTOCOL_VERSION",
    "PROVIDER",
    "AguiMapper",
    "ResumeVerdict",
    "UsageCollector",
    "agui_to_langchain",
    "interrupt_from_payload",
    "judge_resume",
    "langchain_message_to_agui",
    "message_to_agui_items",
    "pending_interrupt_ids",
    "pending_interrupt_items",
    "rebuild_announced_from_messages",
    "snapshot_messages",
    "to_interrupt",
]
