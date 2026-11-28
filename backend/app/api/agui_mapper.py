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
    RunErrorEvent,
    RunFinishedEvent,
    RunFinishedInterruptOutcome,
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
) -> tuple[ResumeVerdict, dict[str, dict[str, Any]], list[str]]:
    """判定 resume 与挂起中断的覆盖关系。

    entries 是归一后的 dict（interrupt_id/status/payload）。返回 (verdict, mapping,
    unknown_ids)：mapping 只在 proceed 时有意义（中断 id → 应答 dict）；
    unknown_ids 是对不上挂起集合的 entry id（proceed 时记日志警告用）。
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
        # 载荷合法性（确认项 7）：缺 approved / approved 非布尔 / 带 editedArgs → invalid
        if not isinstance(payload, dict) or "approved" not in payload:
            return "invalid", {}, []
        if not isinstance(payload["approved"], bool):
            return "invalid", {}, []
        if "editedArgs" in payload:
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
        self.decisions: dict[str, bool] = {}

    # ------------------------------------------------ 模型流（messages 通道）
    def on_chunk(self, message: Any) -> list[Any]:
        """AIMessageChunk → TEXT_MESSAGE_*；子 Agent 思考/文本不流式（票 05）。"""
        if not isinstance(message, AIMessageChunk):
            return []
        out: list[Any] = []
        meaningful = bool(getattr(message, "tool_call_chunks", None)) or bool(
            text_of(message.content)
        )
        if meaningful and getattr(message, "id", None):
            self.last_assistant_id = str(message.id)
        delta = text_of(message.content)
        if delta:
            if self.open_text is None:
                mid = str(getattr(message, "id", None) or f"{self.run_id}-msg")
                self.open_text = mid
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
        """开着的文本段收口（节点更新/收尾时调用，一段模型消息一个 START/END 对）。"""
        if self.open_text is None:
            return []
        event = TextMessageEndEvent(type=EventType.TEXT_MESSAGE_END, message_id=self.open_text)
        self.open_text = None
        return [event]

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
                self.decisions[call_id] = bool(event.get("approved"))
            return []
        if kind == "memory_recalled":
            return [
                CustomEvent(
                    type=EventType.CUSTOM,
                    name=f"{CUSTOM_PREFIX}memory_recalled",
                    value={"count": event.get("count", 0)},
                )
            ]
        # approval_required：PR1 的中断字段全部取自中断载荷，不读总线审批事件（方案 §7-1）
        # citation / fanout_* / delegate_* / memory_extracted：PR3 范围
        return []

    def _lane(self, event: dict[str, Any]) -> str | None:
        """子任务归属：带 task_id 的工具事件按票 05 归到子 Agent（S5.24 决定去留）。"""
        return str(event.get("task_id", "")) or None

    def _on_tool_start(self, event: dict[str, Any]) -> list[Any]:
        call_id = str(event.get("call_id", ""))
        if not call_id:
            return []
        # 先记 tier/origin 再做续跑去重：resume 重放的 tool_start 不再开场，
        # 但本轮的 tool_finished 信封仍需要 tier（ToolEndEvent 本身不带）
        if call_id not in self.meta_by_call:
            self.meta_by_call[call_id] = {
                "tier": str(event.get("tier", "") or ""),
                "origin": str(event.get("origin", "") or "builtin"),
            }
        if call_id in self.announced:
            return []
        self.announced.add(call_id)
        lane = self._lane(event)
        return [
            ToolCallStartEvent(
                type=EventType.TOOL_CALL_START,
                tool_call_id=call_id,
                tool_call_name=str(event.get("tool_name", "")),
                parent_message_id=self.last_assistant_id,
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

    def _on_tool_end(self, event: dict[str, Any]) -> list[Any]:
        call_id = str(event.get("call_id", ""))
        if not call_id or call_id not in self.announced:
            return []  # 防御：没在本轮开过场的结果不发
        meta = self.meta_by_call.get(call_id, {})
        lane = self._lane(event)
        out: list[Any] = []
        if call_id in self.decisions:
            out.append(
                CustomEvent(
                    type=EventType.CUSTOM,
                    name=f"{CUSTOM_PREFIX}approval_decided",
                    value={"callId": call_id, "approved": self.decisions[call_id]},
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
        return [self._to_interrupt(item) for item in self.interrupt_items]

    def _to_interrupt(self, item: Any) -> Interrupt:
        raw = getattr(item, "value", None)
        raw = raw if isinstance(raw, dict) else {}
        # 部署前已在 checkpoint 里的旧中断没有 call_id：toolCallId 传 None → 序列化时省略
        return Interrupt(
            id=str(getattr(item, "id", "") or ""),
            reason=str(raw.get("reason") or "tool_call"),
            message=str(raw.get("summary") or raw.get("message") or ""),
            tool_call_id=str(raw["call_id"]) if raw.get("call_id") else None,
            response_schema=APPROVAL_RESPONSE_SCHEMA,
            metadata={
                "ag-ui:tool-execution": "server",
                "tier": raw.get("tier") or "",
                "tool": raw.get("tool_name") or "",
            },
        )

    def build_run_finished(self) -> RunFinishedEvent:
        """收尾事件：有中断 → interrupt outcome；否则 success。usage 聚合自全部模型调用。"""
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
        return RunFinishedEvent(
            type=EventType.RUN_FINISHED,
            thread_id=self.thread_id,
            run_id=self.run_id,
            usage=usage,
        )

    @staticmethod
    def build_run_error(code: str, message: str) -> RunErrorEvent:
        return RunErrorEvent(type=EventType.RUN_ERROR, message=message, code=code)


async def snapshot_messages(
    agent: Any, config: dict[str, Any], *, run_id: str
) -> MessagesSnapshotEvent:
    """从 checkpoint 读全量消息 → MESSAGES_SNAPSHOT（每轮 RUN_FINISHED 前必发，票 10）。

    user/assistant 构造成 SDK 消息模型；tool 留 dict（pydantic 按 role 判别收敛成 ToolMessage）。
    """
    state = await agent.aget_state(config)
    raw_messages = list((getattr(state, "values", None) or {}).get("messages") or [])
    messages: list[Any] = []
    for index, message in enumerate(raw_messages):
        mapped = langchain_message_to_agui(message, id_fallback=f"{run_id}-m{index}")
        if not mapped:
            continue
        role = mapped.get("role")
        if role == "user":
            messages.append(UserMessage(**mapped))
        elif role == "assistant":
            messages.append(AssistantMessage(**mapped))
        else:
            messages.append(mapped)
    return MessagesSnapshotEvent(type=EventType.MESSAGES_SNAPSHOT, messages=messages)


async def pending_interrupt_ids(agent: Any, config: dict[str, Any]) -> set[str]:
    """checkpoint 挂起中断的 id 集合（pending_interrupts 判定 + resume 覆盖判定用）。"""
    state = await agent.aget_state(config)
    ids: set[str] = set()
    for task in getattr(state, "tasks", None) or ():
        for item in getattr(task, "interrupts", None) or ():
            iid = str(getattr(item, "id", "") or "")
            if iid:
                ids.add(iid)
    return ids


__all__ = [
    "APPROVAL_RESPONSE_SCHEMA",
    "CUSTOM_PREFIX",
    "PROTOCOL_VERSION",
    "PROVIDER",
    "AguiMapper",
    "ResumeVerdict",
    "UsageCollector",
    "agui_to_langchain",
    "judge_resume",
    "langchain_message_to_agui",
    "pending_interrupt_ids",
    "rebuild_announced_from_messages",
    "snapshot_messages",
]
