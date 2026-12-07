"""API 运行时装配容器：一次组装（lifespan），每个请求轻量派生 agent。

设计对齐 cli.py 的 _chat_loop：checkpointer/store/MCP/模型是进程级共享资源，
而 EventBus、ToolContext、中间件与编译后的图按请求新建（成本低、无跨会话串扰）。
HITL 审批从 CLI 的同步询问换成 LangGraph 的 interrupt()/Command(resume=...)：
AG-UI 线由 routes_agui 的 resume 载荷恢复执行（旧 /v1/chat 端点已在 PR4 下线）。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from langchain.agents.middleware import (
    ModelCallLimitMiddleware,
    SummarizationMiddleware,
    ToolCallLimitMiddleware,
)
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.tools import BaseTool

from app.agents.builder import build_agent
from app.agents.subagents import apply_routing, load_routing_config, routing_note
from app.api.local_hub import LocalTaskHub
from app.api.run_support import RunSignals, make_web_approval
from app.core.config import AgentFileConfig, Settings
from app.core.events import EventBus
from app.core.logging import get_logger
from app.db.engine import Database
from app.db.session_repo import SessionRepo
from app.llm.factory import get_chat_model
from app.memory import MemoryExtractor
from app.middleware.guardrail import GuardrailMiddleware
from app.middleware.intent_note import IntentNoteMiddleware
from app.middleware.memory_recall import MemoryRecallMiddleware
from app.middleware.persona import PersonaMiddleware
from app.middleware.skill import make_skill_middleware
from app.middleware.telemetry import TelemetryMiddleware
from app.middleware.tool_permission import ToolAuditWriter, ToolPermissionMiddleware
from app.skills import load_skills
from app.tools.base import ToolContext
from app.tools.permissions import ApprovalCallback, PermissionTier, extract_tool_args_schema
from app.tools.registry import build_tools

logger = get_logger(__name__)

# 等待在途记忆抽取任务的最长秒数（与 CLI 的 MEMORY_FLUSH_TIMEOUT 一致）
EXTRACTION_FLUSH_TIMEOUT = 30.0


@dataclass(slots=True)
class ActiveRun:
    """一个正在流式执行的 run：取消端点据 runId 找到线程与信号（票 08）。

    仅 AG-UI 线登记；流结束（任意结局）即由调用方注销。
    """

    run_id: str
    thread_id: str
    signals: RunSignals


@dataclass(slots=True)
class SyntheticPending:
    """一条图外合成的挂起追问（票 07，进程内单副本内存态）。

    追问轮图不跑：原始用户消息不在 checkpoint 里，由本记录保存并在续跑时补回
    （确认项 E）；重启即丢失（票 07 已接受，用户重问即可）。
    """

    interrupt_id: str
    response_schema: dict[str, Any]
    question: str
    original_messages: list[dict[str, Any]]
    question_message_id: str


class RunRegistry:
    """进程内 run 注册表：活跃线程互斥 + 待审批 run 的 run_id 映射 + 已开场工具集合。

    只做单进程内存态：服务重启后待审批 run_id 失效（返回 404），
    但图的挂起状态在 MySQL checkpoint 里，数据不丢。
    """

    def __init__(self) -> None:
        self._active_threads: set[str] = set()
        # 每个 thread 已发过 TOOL_CALL_START 的 call_id：AG-UI 线续跑时 LangGraph 会
        # 重放审批之前的代码，同一 call_id 的 tool_start 会再来一次，不能重复开场（票 15）。
        # 重启后由 mapper 从 checkpoint 懒重建（resume 半边；pending 查询半边归 PR2）
        self._announced: dict[str, set[str]] = {}
        # AG-UI 活跃 run：runId → 线程与取消信号（/v1/agui/{runId}/cancel 用）
        self._active_runs: dict[str, ActiveRun] = {}
        # 合成 pending（票 07）：thread → 挂起追问（checkpoint tasks ∪ 内存集合判挂起）
        self._synthetic: dict[str, SyntheticPending] = {}

    def acquire(self, thread_id: str) -> bool:
        """占住一个线程的执行权；已有活跃 run 时返回 False（调用方回 409）。"""
        if thread_id in self._active_threads:
            return False
        self._active_threads.add(thread_id)
        return True

    def release(self, thread_id: str) -> None:
        self._active_threads.discard(thread_id)

    def announced_for(self, thread_id: str) -> set[str]:
        """get-or-create 该线程的已开场集合（mapper 直接持有引用去重）。"""
        return self._announced.setdefault(thread_id, set())

    def has_announced(self, thread_id: str) -> bool:
        return thread_id in self._announced

    def pop_announced(self, thread_id: str) -> None:
        """run 成功收尾或出错后清空该线程集合（失败只清当前线程，不影响别的会话）。"""
        self._announced.pop(thread_id, None)

    def register_active(self, run_id: str, thread_id: str, signals: RunSignals) -> None:
        """登记一个正在流式执行的 AG-UI run（cancel 端点的查找表）。"""
        self._active_runs[run_id] = ActiveRun(run_id=run_id, thread_id=thread_id, signals=signals)

    def pop_active(self, run_id: str) -> ActiveRun | None:
        """流结束（任意结局）后注销活跃 run。"""
        return self._active_runs.pop(run_id, None)

    def request_cancel(self, run_id: str) -> bool:
        """对活跃 run 置取消信号；runId 未知或已结束返回 False（端点回 404）。"""
        run = self._active_runs.get(run_id)
        if run is None:
            return False
        run.signals.request_cancel()
        return True

    def set_synthetic(self, thread_id: str, pending: SyntheticPending) -> None:
        """登记一条合成 pending（追问中断，图不跑）。"""
        self._synthetic[thread_id] = pending

    def get_synthetic(self, thread_id: str) -> SyntheticPending | None:
        return self._synthetic.get(thread_id)

    def pop_synthetic(self, thread_id: str) -> SyntheticPending | None:
        """续跑作答或放弃后清除该线程的合成 pending。"""
        return self._synthetic.pop(thread_id, None)


class _SignalToolCallLimitMiddleware(ToolCallLimitMiddleware[Any, Any]):
    """工具限额中间件的信号版（票 08）：钩子「跳到 end」时置位限额信号。

    signals=None（旧端点）时行为与基类完全一致；AG-UI 线传入 RunScope.signals，
    收尾据 limit_hit 改报 cancelled outcome（确认项 I 的说明文本补发也在收尾做）。
    """

    def __init__(self, *, signals: RunSignals | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._signals = signals

    def _mark(self) -> None:
        if self._signals is not None:
            self._signals.limit_hit = True

    def after_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        result = super().after_model(state, runtime)
        if isinstance(result, dict) and result.get("jump_to") == "end":
            self._mark()
        return result

    async def aafter_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        result = await super().aafter_model(state, runtime)
        if isinstance(result, dict) and result.get("jump_to") == "end":
            self._mark()
        return result


class _SignalModelCallLimitMiddleware(ModelCallLimitMiddleware[Any, Any]):
    """模型限额中间件的信号版（票 08）：钩子「跳到 end」时置位限额信号，同上。"""

    def __init__(self, *, signals: RunSignals | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._signals = signals

    def _mark(self) -> None:
        if self._signals is not None:
            self._signals.limit_hit = True

    def before_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        result = super().before_model(state, runtime)
        if isinstance(result, dict) and result.get("jump_to") == "end":
            self._mark()
        return result

    async def abefore_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        result = await super().abefore_model(state, runtime)
        if isinstance(result, dict) and result.get("jump_to") == "end":
            self._mark()
        return result


def make_audit_writer(database: Database | None) -> ToolAuditWriter | None:
    """把审计写入桥接到 MySQL（与 CLI 的 _make_audit_writer 相同策略）。"""
    if database is None:
        return None
    db = database

    async def _write(
        *,
        session_id: str,
        tool_name: str,
        tier: str,
        status: str,
        args_redacted: dict[str, Any],
        approved_by_user: bool,
        latency_ms: int,
        error_message: str | None,
        edited_args_redacted: dict[str, Any] | None = None,
    ) -> None:
        async with db.session() as session:
            await SessionRepo(session).record_tool_audit(
                session_id=session_id or "unknown",
                tool_name=tool_name,
                tier=tier,
                status=status,
                args_redacted=args_redacted,
                approved_by_user=approved_by_user,
                latency_ms=latency_ms,
                error_message=error_message,
                edited_args_redacted=edited_args_redacted,
            )

    return _write


@dataclass
class AgentRuntime:
    """进程级共享资源 + 按请求派生 agent 的工厂。"""

    settings: Settings
    agent_config: AgentFileConfig
    checkpointer: Any
    store: Any
    model: BaseChatModel
    fast_model: BaseChatModel
    database: Database | None = None
    mcp_tools: list[BaseTool] = field(default_factory=list)
    mcp_tiers: dict[str, PermissionTier] = field(default_factory=dict)
    runs: RunRegistry = field(default_factory=RunRegistry)
    extract_tasks: set[asyncio.Task[None]] = field(default_factory=set)
    extractor: MemoryExtractor | None = None
    local_hub: LocalTaskHub = field(default_factory=LocalTaskHub)

    def __post_init__(self) -> None:
        if self.extractor is None:
            self.extractor = MemoryExtractor(
                store=self.store,
                user_id=self.settings.default_user_id,
                model=self.fast_model,
            )
        # 对齐 settings 的下发超时配置（hub 默认 120s，可用 local_dispatch_timeout 覆盖）
        self.local_hub.set_dispatch_timeout(self.settings.local_dispatch_timeout)

    @property
    def user_id(self) -> str:
        return self.settings.default_user_id

    def build_run_agent(
        self,
        *,
        session_id: str,
        event_bus: EventBus,
        approval: ApprovalCallback | None,
        workspace: str = "",
        signals: RunSignals | None = None,
    ) -> tuple[Any, ToolPermissionMiddleware]:
        """按请求装配一个 agent（中间件顺序与 CLI 完全一致），返回 (agent, 权限中间件)。

        signals：过程信号（取消事件 + 限额标记）。旧端点不传（None），限额中间件
        行为不变；AG-UI 线传入后限额「跳到 end」会置位，收尾改报 cancelled（票 08）。
        """
        user_id = self.user_id
        # 技能目录：进程级加载一次（启动到重启之间技能集合不变），空目录不装配
        skill_catalog = load_skills()
        tool_context = ToolContext(
            settings=self.settings,
            user_id=user_id,
            session_id=session_id,
            store=self.store,
            event_bus=event_bus,
            skill_catalog=skill_catalog,
            workspace=workspace,
        )
        # 文件工具 local 模式：任务经 hub 转发到该用户的本地执行器。
        # 必须在 build_tools 之前注入——文件工具工厂在装配期就据
        # context.local_router 判定 use_local，之后注入会让 mode=local 退化为 server 直连。
        if self.settings.local_runner_enabled:
            tool_context.local_router = self.local_hub
        registry = build_tools(tool_context)
        registry.tools.extend(self.mcp_tools)
        registry.tiers.update(self.mcp_tiers)

        # P6' 子 Agent 分流：装配 delegate 工具并收缩主 Agent 工具集（未启用时返回 None）
        routing_config = load_routing_config()
        routing = apply_routing(
            registry=registry,
            config=routing_config,
            model_for=self._model_for(),
            event_bus=event_bus,
            audit_writer=make_audit_writer(self.database),
        )
        routing_notes = ""
        if routing is not None:
            registry.tools = routing.main_tools
            registry.tiers.update(routing.delegate_tiers)
            routing_notes = routing_note(routing, routing_config)

        # 属性级 responseSchema（票 06，PR2）：工具名 → {"properties","required"} 提取，
        # 权限中间件构造 ToolCallRequest 时据此生成（无 schema 退回常量）
        tool_schemas = {
            str(tool.name): schema
            for tool in registry.tools
            if (schema := extract_tool_args_schema(tool)) is not None
        }
        limits = self.agent_config.limits
        tool_limit_mw = _SignalToolCallLimitMiddleware(
            signals=signals,
            run_limit=limits.max_tool_calls_per_turn,
            exit_behavior="end",
        )
        model_limit_mw = _SignalModelCallLimitMiddleware(
            signals=signals,
            run_limit=limits.max_model_calls_per_turn,
            exit_behavior="end",
        )
        permission_mw = ToolPermissionMiddleware(
            tiers=registry.tiers,
            approval=approval,
            audit_writer=make_audit_writer(self.database),
            event_bus=event_bus,
            tool_schemas=tool_schemas,
        )
        persona = self.agent_config.persona
        persona_mw = PersonaMiddleware(
            persona_name=persona.name,
            persona_role=persona.role,
            persona_style=persona.style,
            persona_boundaries=persona.boundaries,
        )
        # 意图预判层的路由指令/强提示注入（每轮 run_intent_gate 写 state.intent_note）
        intent_note_mw = IntentNoteMiddleware()
        recall_mw = MemoryRecallMiddleware(store=self.store, user_id=user_id, event_bus=event_bus)
        skill_mw = make_skill_middleware(skill_catalog.records)
        telemetry_mw = TelemetryMiddleware(user_id=user_id, session_id=session_id)
        guardrail_mw = GuardrailMiddleware()
        summarization_mw = SummarizationMiddleware(
            self.fast_model,
            trigger=("tokens", self.agent_config.history.summarize_trigger_tokens),
            keep=("messages", self.agent_config.history.keep_messages),
        )
        agent = build_agent(
            model=self.model,
            tools=registry.tools,
            middleware=[
                tool_limit_mw,
                model_limit_mw,
                permission_mw,
                persona_mw,
                intent_note_mw,
                recall_mw,
                skill_mw,
                telemetry_mw,
                guardrail_mw,
                summarization_mw,
            ],
            settings=self.settings,
            agent_config=self.agent_config,
            checkpointer=self.checkpointer,
            store=self.store,
            user_id=user_id,
            notes=routing_notes,
        )
        return agent, permission_mw

    def _model_for(self) -> Callable[[str], BaseChatModel]:
        """子 Agent 的模型工厂：fast 档关流式（子 Agent 不需要 token 流）。"""

        def factory(tier: str) -> BaseChatModel:
            if tier == "fast":
                return get_chat_model("fast", settings=self.settings, streaming=False)
            return get_chat_model(tier, settings=self.settings)

        return factory

    def schedule_extraction(self, messages: list[Any]) -> None:
        """轮结束后 fire-and-forget 调度记忆抽取（与 CLI 的 _schedule_extraction 一致）。"""
        extractor = self.extractor
        if extractor is None or not messages:
            return

        async def _run() -> None:
            try:
                written = await extractor.extract_and_merge(messages)
            except Exception:
                logger.warning("memory_extract_failed", exc_info=True)
                return
            if written:
                logger.info("memory_extracted", written=written)

        task = asyncio.create_task(_run())
        self.extract_tasks.add(task)
        task.add_done_callback(self.extract_tasks.discard)

    async def shutdown(self) -> None:
        """服务关停前等待在途抽取任务，超时则取消（消息在 checkpoint 里，不丢）。"""
        await self.local_hub.aclose()
        pending = {task for task in self.extract_tasks if not task.done()}
        if pending:
            _, unfinished = await asyncio.wait(pending, timeout=EXTRACTION_FLUSH_TIMEOUT)
            for task in unfinished:
                task.cancel()


__all__ = [
    "EXTRACTION_FLUSH_TIMEOUT",
    "ActiveRun",
    "AgentRuntime",
    "RunRegistry",
    "SyntheticPending",
    "make_audit_writer",
    "make_web_approval",
]

# 信号版限额中间件不进 __all__（装配内部使用；测试经 runtime_mod 直接引用）
