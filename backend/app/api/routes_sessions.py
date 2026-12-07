"""会话与工作目录相关端点。

- GET /v1/sessions：会话列表（与 CLI /sessions 共用 builder.list_sessions）
- GET /v1/workspaces：在线执行器上报的可用工作目录（网页下拉用）
- PUT /v1/sessions/{id}/workspace：绑定/更新会话的工作目录
- GET /v1/sessions/{id}/workspace：读取会话当前绑定的工作目录
- GET /v1/sessions/{id}/messages：回放会话历史（原 routes_chat，PR4 迁入）
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from langchain_core.messages import AIMessage, HumanMessage

from app.agents.builder import list_sessions, thread_config
from app.api.deps import get_runtime
from app.api.local_hub import WorkspaceInfo
from app.api.run_support import text_of
from app.api.runtime import AgentRuntime
from app.api.schemas import SessionInfo, WorkspaceBindRequest
from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.db.models import ROLE_ASSISTANT, ROLE_USER
from app.db.session_repo import SessionRepo

logger = get_logger(__name__)

router = APIRouter()

# sessions.meta 里存工作目录的键名
WORKSPACE_META_KEY = "workspace"


@router.get("/v1/sessions")
async def sessions(
    limit: int = 50,
    runtime: AgentRuntime = Depends(get_runtime),
) -> dict[str, Any]:
    """按最近更新倒序列出历史会话（thread_id/标题/消息数/更新时间/工作目录）。"""
    rows = await list_sessions(runtime.checkpointer, limit=max(1, min(limit, 400)))
    items = []
    for row in rows:
        info = SessionInfo(**row).model_dump()
        info["workspace"] = _workspace_of(row)
        items.append(info)
    return {"sessions": items}


@router.get("/v1/workspaces")
async def workspaces(
    runtime: AgentRuntime = Depends(get_runtime),
) -> dict[str, Any]:
    """返回在线执行器上报的可用工作目录列表（去重、保持顺序）。"""
    items: list[WorkspaceInfo] = runtime.local_hub.list_workspaces(runtime.user_id)
    return {
        "workspaces": [{"path": w.path, "name": w.name, "kind": w.kind} for w in items]
    }


@router.get("/v1/sessions/{session_id}/workspace")
async def get_session_workspace(
    session_id: str,
    runtime: AgentRuntime = Depends(get_runtime),
) -> dict[str, Any]:
    """读取会话当前绑定的工作目录（未绑定返回空串）。"""
    workspace = await _load_workspace(runtime, session_id)
    return {"session_id": session_id, "workspace": workspace}


@router.put("/v1/sessions/{session_id}/workspace")
async def set_session_workspace(
    session_id: str,
    payload: WorkspaceBindRequest,
    runtime: AgentRuntime = Depends(get_runtime),
) -> dict[str, Any]:
    """绑定/更新会话的工作目录（持久化到 sessions.meta）。"""
    workspace = payload.workspace.strip()
    if not workspace:
        raise NotFoundError("workspace 不能为空")
    await _save_workspace(runtime, session_id, workspace)
    return {"session_id": session_id, "workspace": workspace}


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
                # 思考文本（票 09，PR3）：旧消息/无思考轮为 None，前端按「无」处理
                "reasoning": row.reasoning,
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


def _workspace_of(row: Any) -> str:
    """从会话行读取绑定的工作目录。"""
    meta = getattr(row, "meta", None) or {}
    if isinstance(meta, dict):
        return str(meta.get(WORKSPACE_META_KEY, ""))
    return ""


async def _load_workspace(runtime: AgentRuntime, session_id: str) -> str:
    """读会话绑定的工作目录；数据库不可用或会话不存在返回空串。"""
    if runtime.database is None:
        return ""
    try:
        async with runtime.database.session() as session:
            record = await SessionRepo(session).get_session(session_id)
            if record is None:
                return ""
            return _workspace_of(record)
    except Exception:
        return ""


async def _save_workspace(runtime: AgentRuntime, session_id: str, workspace: str) -> None:
    """写会话绑定的工作目录；数据库不可用时静默跳过（不阻断对话）。"""
    if runtime.database is None:
        return
    async with runtime.database.session() as session:
        repo = SessionRepo(session)
        await repo.set_meta(session_id, WORKSPACE_META_KEY, workspace, user_id=runtime.user_id)


__all__ = ["WORKSPACE_META_KEY", "router"]
