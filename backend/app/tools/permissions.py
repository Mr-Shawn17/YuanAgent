from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, cast

PermissionTier = Literal["read", "write", "danger"]

TIER_READ: PermissionTier = "read"
TIER_WRITE: PermissionTier = "write"
TIER_DANGER: PermissionTier = "danger"

PERMISSION_TIERS: frozenset[str] = frozenset({TIER_READ, TIER_WRITE, TIER_DANGER})
# write / danger 两档在执行前必须获得用户确认（计划 §6：调用前判档 → 触发确认 → 全量审计）
CONFIRM_REQUIRED_TIERS: frozenset[str] = frozenset({TIER_WRITE, TIER_DANGER})


def normalize_tier(value: str, default: PermissionTier = TIER_READ) -> PermissionTier:
    tier = value.strip().lower()
    if not tier:
        return default
    if tier not in PERMISSION_TIERS:
        msg = f"未知的工具权限档位：{value}，可选 read/write/danger"
        raise ValueError(msg)
    return cast("PermissionTier", tier)


def requires_confirmation(tier: str) -> bool:
    return tier.strip().lower() in CONFIRM_REQUIRED_TIERS


@dataclass(frozen=True, slots=True)
class ToolCallRequest:
    """一次待审批的工具调用描述，由权限中间件构造后交给审批回调。

    call_id：本次工具调用的 id（模型给的 tool_call id）。审批中断载荷携带它，
    AG-UI 线据此把 Interrupt 与 TOOL_CALL_* 事件对上（票 06）；旧链路不使用（空串）。
    response_schema：审批中断的属性级 responseSchema（票 06，PR2）——由中间件按
    工具参数 schema 生成并带进中断载荷；None 表示未生成（CLI 等非 AG-UI 链路）。
    """

    tool_name: str
    tier: PermissionTier
    tool_args: dict[str, Any] = field(default_factory=dict)
    call_id: str = ""
    response_schema: dict[str, Any] | None = None

    def summary(self, max_length: int = 200) -> str:
        parts: list[str] = []
        for key, value in self.tool_args.items():
            text = repr(value)
            if len(text) > 60:
                text = text[:57] + "..."
            parts.append(f"{key}={text}")
        rendered = f"{self.tool_name}({', '.join(parts)})"
        if len(rendered) > max_length:
            rendered = rendered[: max_length - 1] + "…"
        return rendered


@dataclass(frozen=True, slots=True)
class ApprovalDecision:
    """结构化审批应答（票 06，PR2）：approved + 可选改参。

    edited_args 非空时中间件在执行前整份替换工具入参；拒绝时忽略。
    cancelled 不单独出现——resume 的 cancelled ≡ 拒绝，在映射层已归一为 approved=False。
    """

    approved: bool
    edited_args: dict[str, Any] | None = None


def _strip_schema_titles(schema: dict[str, Any]) -> dict[str, Any]:
    """剥掉 JSON schema 里的 title 键（pydantic 自动生成，对客户端表单是噪音）。"""
    return {key: value for key, value in schema.items() if key != "title"}


# 无参数 schema 的工具（或 schema 无可编辑属性）的退回形态（票 06）
APPROVAL_SCHEMA_FALLBACK: dict[str, Any] = {
    "type": "object",
    "properties": {
        "approved": {"type": "boolean"},
        "editedArgs": {"type": "object"},
    },
    "required": ["approved"],
}


def approval_response_schema(tool_schema: dict[str, Any] | None) -> dict[str, Any]:
    """从工具参数 JSON schema 生成审批中断的属性级 responseSchema（票 06）。

    tool_schema 是 {"properties": …, "required": […]} 形态（build_run_agent 从
    tool_call_schema 提取）；无 schema 或无属性时退回常量（editedArgs 仅 object）。
    """
    if not tool_schema:
        return APPROVAL_SCHEMA_FALLBACK
    properties = tool_schema.get("properties") or {}
    if not properties:
        return APPROVAL_SCHEMA_FALLBACK
    edited_props: dict[str, Any] = {
        "type": "object",
        "properties": {
            key: _strip_schema_titles(value) if isinstance(value, dict) else value
            for key, value in properties.items()
        },
    }
    if tool_schema.get("required"):
        edited_props["required"] = list(tool_schema["required"])
    return {
        "type": "object",
        "properties": {
            "approved": {"type": "boolean"},
            "editedArgs": edited_props,
        },
        "required": ["approved"],
    }


def extract_tool_args_schema(tool: Any) -> dict[str, Any] | None:
    """BaseTool → 工具参数 JSON schema 的 {"properties","required"} 提取。

    产物是 approval_response_schema 的输入；无 tool_call_schema / 空 schema /
    生成失败 → None（退回常量）。
    """
    schema_obj = getattr(tool, "tool_call_schema", None)
    if schema_obj is None:
        return None
    try:
        raw = schema_obj.model_json_schema()
    except Exception:
        return None
    properties = raw.get("properties") or {}
    if not properties:
        return None
    return {
        "properties": {
            key: _strip_schema_titles(value) if isinstance(value, dict) else value
            for key, value in properties.items()
        },
        "required": [str(item) for item in raw.get("required") or []],
    }


# 审批回调协议：CLI 场景传同步询问（asyncio.to_thread(console.input)），
# P5' Web 场景换成基于 interrupt 的异步等待；PR2 起应答可扩成 ApprovalDecision。
ApprovalCallback = Callable[[ToolCallRequest], Awaitable["bool | ApprovalDecision"]]


async def approve_everything(request: ToolCallRequest) -> bool:
    """全部放行，仅用于测试或用户显式开启的自动模式。"""
    return True


async def deny_everything(request: ToolCallRequest) -> bool:
    """无人值守且未配置审批人时的兜底：write/danger 一律拒绝，避免静默执行敏感操作。"""
    return False


__all__ = [
    "APPROVAL_SCHEMA_FALLBACK",
    "CONFIRM_REQUIRED_TIERS",
    "PERMISSION_TIERS",
    "TIER_DANGER",
    "TIER_READ",
    "TIER_WRITE",
    "ApprovalCallback",
    "ApprovalDecision",
    "PermissionTier",
    "ToolCallRequest",
    "approval_response_schema",
    "approve_everything",
    "deny_everything",
    "extract_tool_args_schema",
    "normalize_tier",
    "requires_confirmation",
]
