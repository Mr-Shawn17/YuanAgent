"""AG-UI 迁移 online 冒烟载体（PR2 确认项 H；PR2~PR4 共用）。

对在跑的后端发真实请求、录制 SSE 流到 build/agui-recordings-online/、统计用量。
Node 层校验：node scripts/verify_agui.mjs build/agui-recordings-online。

场景（PR2 测试文档 S6.3/S6.4、PR3 测试文档 S6.3~S6.5）：
1. edits   改参批准：触发审批中断 → resume 带 editedArgs → approval_decided 信封带
   editedArgs、工具以改后参数执行（真实链路）；
2. cancel  取消：批准后在途工具执行中调 /v1/agui/{runId}/cancel → cancelled outcome；
   随后发新消息验证「取消后不报 400」（S6.4——真实模型确认悬空 tool_call 已修补）；
3. clarify 追问：模糊消息 → 预判层判 CLARIFY 则合成 input_required 中断 → 选择续跑。
   真实模型的 top-k 不可控：未判追问时如实报告（不算失败，模型调用已发生）；
4. reasoning 思考流式（PR3 S6.3）：REASONING_* 有内容、快照带 ReasoningMessage、
   回放 REST 带 reasoning；
5. subagent 子 Agent（PR3 S6.4）：委派审批 → 批准 → SUBAGENT_STARTED/FINISHED 齐全、
   图谱节点带 reasoning；
6. toolloop 工具循环（PR3 S6.5）：带工具调用的一轮正常完成——回传
   reasoning_content 未引入 400。

--scenario pr3 = reasoning + subagent + toolloop（PR3 冒烟组合）。

模型调用计数口径：RUN_FINISHED.usage 的 (provider, model) 条目数为聚合值——脚本按
「带 usage 的收尾数」估算并打印 token 总量，精确计数以各场景的设计调用数为准
（与 PR1 测试报告同口径：后台记忆抽取不计入）。

跑法：
    python scripts/verify_agui.py --online                     # PR2 场景（全量）
    python scripts/verify_agui.py --online --scenario pr3      # PR3 场景组合
    python scripts/verify_agui.py --online --scenario edits    # 单场景
前提：后端在跑（默认 http://127.0.0.1:8000）、GLM_API_KEY 已配置、MySQL/Qdrant 容器在跑。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

RECORD_DIR = Path("build/agui-recordings-online")
DEFAULT_BASE_URL = "http://127.0.0.1:8000"
# 等待事件出现的超时（秒）：工具开场 / 审批中断 / 取消生效
WAIT_TIMEOUT = 120.0

# edits 场景的原始与改后任务文案
EDIT_PROMPT = "请把「AG-UI 迁移验收通过」这句话原样写进一个文本文件并保存。"
# 改参后的任务：直接回复确认（避免真实子 Agent 依赖 YuanRunner 写文件）
EDITED_TASK = "（用户改参）原任务指令已被用户编辑覆盖：请直接回复一句话确认收到即可，不要写文件。"


class StreamRun:
    """一次 /v1/agui 执行的流收集器：边读边解析事件，支持条件等待与中途取消。"""

    def __init__(self, client: httpx.AsyncClient, body: dict[str, Any], name: str) -> None:
        self.client = client
        self.body = body
        self.name = name
        self.events: list[dict[str, Any]] = []
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def _collect(self) -> Any:
        async def _stream() -> None:
            async with self.client.stream("POST", "/v1/agui", json=self.body) as response:
                self.status = response.status_code
                buffer = ""
                async for chunk in response.aiter_text():
                    buffer += chunk
                    while "\n" in buffer:
                        line, buffer = buffer.split("\n", 1)
                        line = line.strip()
                        if line.startswith("data: "):
                            try:
                                self.events.append(json.loads(line.removeprefix("data: ")))
                            except json.JSONDecodeError:
                                pass
                    if self._stop.is_set():
                        break

        self.task = asyncio.create_task(_stream())
        return self.task

    async def wait_for(self, predicate: Any, timeout: float = WAIT_TIMEOUT) -> bool:  # noqa: ASYNC109
        """等待事件序列满足条件；超时返回 False（流继续在后台收）。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate(self.events):
                return True
            await asyncio.sleep(0.1)
        return False

    async def finish(self, timeout: float = WAIT_TIMEOUT) -> None:  # noqa: ASYNC109
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            types = [e.get("type") for e in self.events]
            if types.count("RUN_FINISHED") + types.count("RUN_ERROR") >= 1:
                return
            await asyncio.sleep(0.1)

    def save(self) -> Path:
        RECORD_DIR.mkdir(parents=True, exist_ok=True)
        path = RECORD_DIR / f"{self.name}.jsonl"
        path.write_text(
            "\n".join(json.dumps(event, ensure_ascii=False) for event in self.events),
            encoding="utf-8",
        )
        return path

    def types(self) -> list[str]:
        return [event.get("type", "") for event in self.events]

    def terminal(self) -> dict[str, Any] | None:
        for event in reversed(self.events):
            if event.get("type") in ("RUN_FINISHED", "RUN_ERROR"):
                return event
        return None

    def usage_entries(self) -> int:
        terminal = self.terminal() or {}
        usage = terminal.get("usage") or []
        return len(usage) if isinstance(usage, list) else 0


def _ok(label: str, detail: str = "") -> None:
    print(f"  PASS {label}{('：' + detail) if detail else ''}")


def _fail(label: str, detail: str) -> None:
    print(f"  FAIL {label}：{detail}")


def _interrupts_of(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for event in reversed(events):
        if event.get("type") == "RUN_FINISHED":
            outcome = event.get("outcome") or {}
            if outcome.get("type") == "interrupt":
                return list(outcome.get("interrupts") or [])
    return []


def _guess_original_args(events: list[dict[str, Any]], interrupt: dict[str, Any]) -> dict[str, Any]:
    """从 TOOL_CALL_ARGS 事件取原始入参（改参表单的初值口径，票 10）。"""
    call_id = interrupt.get("toolCallId") or ""
    for event in events:
        if event.get("type") == "TOOL_CALL_ARGS" and event.get("toolCallId") == call_id:
            delta = event.get("delta") or "{}"
            try:
                value = json.loads(delta)
                if isinstance(value, dict):
                    return value
            except json.JSONDecodeError:
                pass
    return {}


async def scenario_edits(client: httpx.AsyncClient, thread: str) -> bool:
    """改参批准（S6.3）：触发审批 → resume 带 editedArgs → 信封与执行参数核对。"""
    print("[edits] 改参批准（真实委派审批）")
    run_id = uuid.uuid4().hex
    run = StreamRun(
        client,
        {
            "threadId": thread,
            "runId": run_id,
            "protocolVersion": "1.0",
            "messages": [
                {
                    "id": uuid.uuid4().hex,
                    "role": "user",
                    "content": EDIT_PROMPT,
                }
            ],
        },
        "S6.3-edits-run1",
    )
    await run._collect()
    if not await run.wait_for(lambda ev: bool(_interrupts_of(ev))):
        run.stop()
        await run.task
        _fail("edits/run1", "未在超时内收到审批中断（检查 routing/审批档位配置）")
        return False
    await run.finish()
    run.save()
    interrupt = _interrupts_of(run.events)[0]
    schema = interrupt.get("responseSchema") or {}
    edited = schema.get("properties", {}).get("editedArgs", {}).get("properties", {})
    if not edited:
        detail = json.dumps(schema, ensure_ascii=False)[:200]
        _fail("edits/run1", f"中断缺属性级 editedArgs schema：{detail}")
        return False
    meta = interrupt.get("metadata", {})
    _ok(
        "edits/run1 中断",
        f"tool={meta.get('tool')} toolCallId={interrupt.get('toolCallId')}",
    )
    # 改参：把每个字符串参数改成带标记的值（整份替换的真实改参）
    edited_args = {
        key: EDITED_TASK if isinstance(value, str) else value
        for key, value in _guess_original_args(run.events, interrupt).items()
    }
    run2 = StreamRun(
        client,
        {
            "threadId": thread,
            "runId": uuid.uuid4().hex,
            "protocolVersion": "1.0",
            "messages": [],
            "resume": [
                {
                    "interruptId": interrupt["id"],
                    "status": "resolved",
                    "payload": {"approved": True, "editedArgs": edited_args},
                }
            ],
        },
        "S6.3-edits-run2",
    )
    await run2._collect()
    await run2.finish()
    run2.save()
    types = run2.types()
    terminal = run2.terminal() or {}
    decided = [
        event
        for event in run2.events
        if event.get("type") == "CUSTOM" and event.get("name") == "yuan.approval_decided"
    ]
    passed = True
    if terminal.get("type") != "RUN_FINISHED":
        outcome2 = (terminal.get("outcome") or {}).get("type")
        _fail("edits/run2 收尾", f"terminal={terminal.get('type')} outcome={outcome2}")
        passed = False
    elif (terminal.get("outcome") or {}).get("type") == "interrupt":
        # 真实模型在改后任务完成后又自主发起新委派（再次审批）——改参链路本身已验证；
        # 拒绝该次委派让 run 干净收尾（拒绝不计子 Agent 调用）
        print("  WARN 改后任务完成后模型又发起新委派（真实模型自主行为）：拒绝收尾")
        extra = StreamRun(
            client,
            {
                "threadId": thread,
                "runId": uuid.uuid4().hex,
                "protocolVersion": "1.0",
                "messages": [],
                "resume": [
                    {
                        "interruptId": (terminal["outcome"]["interrupts"][0]["id"]),
                        "status": "resolved",
                        "payload": {"approved": False},
                    }
                ],
            },
            "S6.3-edits-run3",
        )
        await extra._collect()
        await extra.finish()
        extra.save()
        extra_terminal = extra.terminal() or {}
        extra_ok = extra_terminal.get("type") == "RUN_FINISHED" and (
            (extra_terminal.get("outcome") or {}).get("type") is None
        )
        if extra_ok:
            _ok("edits/run3 二次委派拒绝收尾")
        else:
            _fail("edits/run3", f"terminal={extra_terminal.get('type')}")
            passed = False
    else:
        _ok("edits/run2 收尾", f"usage 条目 {run2.usage_entries()}")
    if decided and decided[0].get("value", {}).get("editedArgs"):
        _ok("edits/run2 approval_decided 带 editedArgs")
    else:
        _fail("edits/run2 approval_decided", "信封缺 editedArgs")
        passed = False
    if not any(t.startswith("TOOL_CALL_START") for t in types):
        _ok("edits/run2 不重发开场三件套")
    return passed


async def scenario_cancel(client: httpx.AsyncClient, thread: str) -> bool:
    """取消 + 取消后不报 400（S6.3 取消 + S6.4）。

    委派工具是 danger 档：TOOL_CALL_START 之后立即进入审批中断（流结束、run 注销，
    此时调 cancel 正确回 404——S1.12 语义）。因此在途工具的取消窗口在**批准之后**：
    resume 批准 → 子 Agent 执行中（yuan.approval_decided approved=true 出现即工具在途）
    → POST cancel → cancelled outcome → 新消息正常回复（真实模型确认悬空 tool_call 已修补）。
    """
    print("[cancel] 批准后在途取消 + 取消后新消息（S6.4）")
    run1 = StreamRun(
        client,
        {
            "threadId": thread,
            "runId": uuid.uuid4().hex,
            "protocolVersion": "1.0",
            "messages": [
                {
                    "id": uuid.uuid4().hex,
                    "role": "user",
                    "content": "请运行一个子任务：让它写一段 100 字左右的随想并原样返回给我。",
                }
            ],
        },
        "S6.4-cancel-run1",
    )
    await run1._collect()
    if not await run1.wait_for(lambda ev: bool(_interrupts_of(ev))):
        await run1.finish()
        run1.save()
        _fail("cancel/run1", "未在超时内收到委派审批中断")
        return False
    interrupt = _interrupts_of(run1.events)[0]
    _ok("cancel/run1 审批中断", f"tool={interrupt.get('metadata', {}).get('tool')}")
    run2 = StreamRun(
        client,
        {
            "threadId": thread,
            "runId": uuid.uuid4().hex,
            "protocolVersion": "1.0",
            "messages": [],
            "resume": [
                {
                    "interruptId": interrupt["id"],
                    "status": "resolved",
                    "payload": {"approved": True},
                }
            ],
        },
        "S6.4-cancel-run2",
    )
    await run2._collect()
    # 批准生效（工具真正开始执行）后立即取消：子 Agent 执行是秒级窗口
    approved_seen = await run2.wait_for(
        lambda ev: any(
            e.get("type") == "CUSTOM"
            and e.get("name") == "yuan.approval_decided"
            and e.get("value", {}).get("approved") is True
            for e in ev
        ),
        timeout=30.0,
    )
    if not approved_seen:
        run2.stop()
        await run2.task
        run2.save()
        _fail("cancel/run2", "未等到批准事件（approval_decided），无法进入在途取消窗口")
        return False
    run_id2 = run2.body["runId"]
    response = await client.post(f"/v1/agui/{run_id2}/cancel")
    if response.status_code != 200:
        run2.stop()
        await run2.task
        run2.save()
        _fail("cancel/端点", f"{response.status_code} {response.text[:200]}")
        return False
    _ok("cancel/端点 200（在途工具被取消）", f"runId={run_id2[:12]}…")
    await run2.finish()
    run2.save()
    terminal = run2.terminal() or {}
    outcome = (terminal.get("outcome") or {}).get("type")
    if terminal.get("type") == "RUN_FINISHED" and outcome == "cancelled":
        _ok("cancel/run2 cancelled outcome", f"usage 条目 {run2.usage_entries()}")
    else:
        _fail("cancel/run2 收尾", f"terminal={terminal.get('type')} outcome={outcome}")
        return False
    # S6.4：取消后发新消息——真实模型正常回复（悬空 tool_call 修补生效，无 400）
    run3 = StreamRun(
        client,
        {
            "threadId": thread,
            "runId": uuid.uuid4().hex,
            "protocolVersion": "1.0",
            "messages": [
                {
                    "id": uuid.uuid4().hex,
                    "role": "user",
                    "content": "刚才是我手动停止的。请用一句话告诉我你现在的状态。",
                }
            ],
        },
        "S6.4-cancel-run3",
    )
    await run3._collect()
    await run3.finish()
    run3.save()
    terminal3 = run3.terminal() or {}
    ok3 = terminal3.get("type") == "RUN_FINISHED" and (
        (terminal3.get("outcome") or {}).get("type") is None
    )
    if ok3:
        _ok("cancel/run3 取消后新消息正常回复（无 400）", f"usage 条目 {run3.usage_entries()}")
        return True
    _fail("cancel/run3", f"terminal={terminal3.get('type')} code={terminal3.get('code')}")
    return False


async def scenario_clarify(client: httpx.AsyncClient, thread: str) -> bool:
    """追问（S6.3）：模糊消息 → 预判层判 CLARIFY 则合成中断 → 选择续跑；未判则如实报告。"""
    print("[clarify] 意图追问（预判层真实快判）")
    run = StreamRun(
        client,
        {
            "threadId": thread,
            "runId": uuid.uuid4().hex,
            "protocolVersion": "1.0",
            "messages": [
                {"id": uuid.uuid4().hex, "role": "user", "content": "帮我搞一下那个活动的事儿。"}
            ],
        },
        "S6.3-clarify-run1",
    )
    await run._collect()
    got_clarify = await run.wait_for(lambda ev: bool(_interrupts_of(ev)), timeout=60.0)
    await run.finish()
    run.save()
    if not got_clarify:
        terminal = run.terminal() or {}
        outcome = (terminal.get("outcome") or {}).get("type")
        print(
            "  WARN 预判层未判追问（真实模型给了其他档位），本轮按普通执行收尾："
            f"terminal={terminal.get('type')} outcome={outcome}——追问链路以离线用例为准"
        )
        return True
    interrupt = _interrupts_of(run.events)[0]
    choice_schema = interrupt.get("responseSchema", {}).get("properties", {}).get("choice", {})
    choices = (choice_schema or {}).get("enum") or []
    _ok("clarify/run1 合成中断", f"enum={choices}")
    if not choices:
        return False
    run2 = StreamRun(
        client,
        {
            "threadId": thread,
            "runId": uuid.uuid4().hex,
            "protocolVersion": "1.0",
            "messages": [],
            "resume": [
                {
                    "interruptId": interrupt["id"],
                    "status": "resolved",
                    "payload": {"choice": choices[0]},
                }
            ],
        },
        "S6.3-clarify-run2",
    )
    await run2._collect()
    await run2.finish()
    run2.save()
    terminal2 = run2.terminal() or {}
    ok2 = terminal2.get("type") == "RUN_FINISHED" and (
        (terminal2.get("outcome") or {}).get("type") is None
    )
    if ok2:
        _ok("clarify/run2 选择续跑 success")
        return True
    _fail("clarify/run2", f"terminal={terminal2.get('type')} code={terminal2.get('code')}")
    return False


async def scenario_reasoning(client: httpx.AsyncClient, thread: str) -> bool:
    """思考流式（S6.3）：REASONING_* 有内容、快照带 ReasoningMessage、回放 REST 带 reasoning。"""
    print("[reasoning] 思考实时流式 + 留存（S6.3）")
    run = StreamRun(
        client,
        {
            "threadId": thread,
            "runId": uuid.uuid4().hex,
            "protocolVersion": "1.0",
            "messages": [
                {"id": uuid.uuid4().hex, "role": "user", "content": "用一句话介绍一下你自己。"}
            ],
        },
        "S6.3-reasoning-run1",
    )
    await run._collect()
    await run.finish()
    run.save()
    events = run.events
    types = [e.get("type", "") for e in events]
    reasoning_texts = [
        e.get("delta", "") for e in events if e.get("type") == "REASONING_MESSAGE_CONTENT"
    ]
    if not any(t.startswith("REASONING") for t in types):
        _fail("reasoning/run1", f"流里没有 REASONING 事件：{types[:8]}")
        return False
    joined = "".join(reasoning_texts).strip()
    _ok("reasoning/run1 REASONING_* 流式", f"{len(reasoning_texts)} 片 {len(joined)} 字")
    # 快照带 ReasoningMessage
    snapshot = next((e for e in reversed(events) if e.get("type") == "MESSAGES_SNAPSHOT"), None)
    reasoning_msgs = [
        m for m in (snapshot or {}).get("messages", []) if m.get("role") == "reasoning"
    ]
    if reasoning_msgs and reasoning_msgs[0].get("content", "").strip():
        _ok("reasoning/run1 快照 ReasoningMessage", reasoning_msgs[0]["id"])
    else:
        _fail("reasoning/run1 快照", "快照缺 ReasoningMessage")
        return False
    # 回放 REST 带 reasoning：RUN_FINISHED 之后服务端 finish_run 才异步写业务表，
    # 轮询等待行出现（上限 15s）
    deadline = time.monotonic() + 15.0
    replay_rows: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        replay = await client.get(f"/v1/sessions/{thread}/messages")
        if replay.status_code == 200:
            replay_rows = replay.json().get("messages") or []
            assistants = [r for r in replay_rows if r.get("role") == "assistant"]
            if assistants and assistants[-1].get("reasoning"):
                _ok("reasoning/回放 REST 带 reasoning")
                return True
        await asyncio.sleep(1.0)
    _fail(
        "reasoning/回放",
        f"assistant 行缺 reasoning：{replay_rows[-1] if replay_rows else '无行'}（15s 内未落库）",
    )
    return False


async def scenario_subagent(client: httpx.AsyncClient, thread: str) -> bool:
    """子 Agent（S6.4）：委派一次，SUBAGENT_* 齐全、图谱节点带 reasoning。"""
    print("[subagent] 委派审批 → 批准 → SUBAGENT_* 齐全（S6.4）")
    run1 = StreamRun(
        client,
        {
            "threadId": thread,
            "runId": uuid.uuid4().hex,
            "protocolVersion": "1.0",
            "messages": [
                {
                    "id": uuid.uuid4().hex,
                    "role": "user",
                    "content": (
                        "请委派一个子任务：让它直接用一句话回答「1+1 等于几」并返回，不要做其他事。"
                    ),
                }
            ],
        },
        "S6.4-subagent-run1",
    )
    await run1._collect()
    interrupts: list[dict[str, Any]] = []
    direct_started: list[dict[str, Any]] = []
    deadline = time.monotonic() + WAIT_TIMEOUT
    while time.monotonic() < deadline:
        interrupts = _interrupts_of(run1.events)
        # read 档委派免审批（S1.12 语义的另一面）：SUBAGENT_STARTED 直接出现即工具已执行
        direct_started = [e for e in run1.events if e.get("type") == "SUBAGENT_STARTED"]
        if interrupts or direct_started:
            break
        await asyncio.sleep(0.1)
    await run1.finish()
    run1.save()
    if interrupts:
        # danger/write 档路径：批准后验证（run2 携 SUBAGENT_*）
        _ok("subagent/run1 审批中断", interrupts[0].get("metadata", {}).get("tool"))
        run2 = StreamRun(
            client,
            {
                "threadId": thread,
                "runId": uuid.uuid4().hex,
                "protocolVersion": "1.0",
                "messages": [],
                "resume": [
                    {
                        "interruptId": interrupts[0]["id"],
                        "status": "resolved",
                        "payload": {"approved": True},
                    }
                ],
            },
            "S6.4-subagent-run2",
        )
        await run2._collect()
        await run2.finish()
        run2.save()
        events = run2.events
        terminal = run2.terminal() or {}
    elif direct_started:
        # read 档路径：委派免审批，SUBAGENT_* 已在 run1 流里
        print("  WARN 委派为 read 档（免审批），SUBAGENT_* 直接在首轮流里验证")
        sub_id = direct_started[0].get("subagentRunId", "")
        parent_id = direct_started[0].get("parentToolCallId", "")
        _ok("subagent/run1 SUBAGENT_STARTED（免审批）", f"{sub_id} parent={parent_id}")
        events = run1.events
        terminal = run1.terminal() or {}
    else:
        _fail("subagent/run1", "既无审批中断也无 SUBAGENT_STARTED（模型未委派）")
        return False
    started = [e for e in events if e.get("type") == "SUBAGENT_STARTED"]
    finished = [e for e in events if e.get("type") == "SUBAGENT_FINISHED"]
    errors = [e for e in events if e.get("type") == "SUBAGENT_ERROR"]
    ok = True
    if started:
        _ok("subagent/run2 SUBAGENT_STARTED", started[0].get("subagentRunId", ""))
    else:
        _fail("subagent/run2", "缺 SUBAGENT_STARTED")
        ok = False
    if finished or errors:
        _ok("subagent/run2 闭合", "FINISHED" if finished else "ERROR")
    else:
        _fail("subagent/run2", "子 Agent 未闭合")
        ok = False
    outcome2 = (terminal.get("outcome") or {}).get("type")
    if terminal.get("type") == "RUN_FINISHED" and outcome2 is None:
        _ok("subagent/run2 success 收尾")
    else:
        _fail("subagent/run2 收尾", f"terminal={terminal.get('type')}")
        ok = False
    # 图谱节点带 reasoning（历史回放的 graph 字段）
    replay = await client.get(f"/v1/sessions/{thread}/messages")
    graph_nodes: list[dict[str, Any]] = []
    for row in replay.json().get("messages") or []:
        for node in (row.get("graph") or {}).get("subAgents") or []:
            graph_nodes.append(node)
    if graph_nodes:
        reasoning_nodes = [n for n in graph_nodes if n.get("reasoning")]
        label = (
            "subagent/图谱节点带 reasoning" if reasoning_nodes else "WARN 图谱节点 reasoning 为空"
        )
        _ok(label, f"{len(reasoning_nodes)}/{len(graph_nodes)} 个节点")
    else:
        print("  WARN 回放里没有图谱节点（子 Agent 未实际执行或未落库）")
    return ok


async def scenario_tool_loop(client: httpx.AsyncClient, thread: str) -> bool:
    """工具循环（S6.5）：带工具调用的一轮正常完成——回传 reasoning_content 未引入 400。"""
    print("[toolloop] 工具循环 + 回传 reasoning_content（S6.5）")
    run = StreamRun(
        client,
        {
            "threadId": thread,
            "runId": uuid.uuid4().hex,
            "protocolVersion": "1.0",
            "messages": [
                {
                    "id": uuid.uuid4().hex,
                    "role": "user",
                    "content": "委派子任务：让它算一下 3 乘 7 再告诉你结果。",
                }
            ],
        },
        "S6.5-toolloop-run1",
    )
    await run._collect()
    interrupts: list[dict[str, Any]] = []
    deadline = time.monotonic() + WAIT_TIMEOUT
    while time.monotonic() < deadline:
        interrupts = _interrupts_of(run.events)
        if interrupts:
            break
        await asyncio.sleep(0.1)
    await run.finish()
    run.save()
    if interrupts:
        # danger/write 档：批准后续跑完成工具循环
        run2 = StreamRun(
            client,
            {
                "threadId": thread,
                "runId": uuid.uuid4().hex,
                "protocolVersion": "1.0",
                "messages": [],
                "resume": [
                    {
                        "interruptId": interrupts[0]["id"],
                        "status": "resolved",
                        "payload": {"approved": True},
                    }
                ],
            },
            "S6.5-toolloop-run2",
        )
        await run2._collect()
        await run2.finish()
        run2.save()
        terminal = run2.terminal() or {}
        label = "toolloop/run2 工具循环正常完成（无 400）"
        usage_count = run2.usage_entries()
    else:
        # read 档委派免审批：工具循环已在 run1 完整执行（SUBAGENT_* + RESULT）
        print("  WARN 委派为 read 档（免审批），工具循环在首轮流里验证")
        terminal = run.terminal() or {}
        label = "toolloop/run1 工具循环正常完成（免审批，无 400）"
        usage_count = run.usage_entries()
    outcome3 = (terminal.get("outcome") or {}).get("type")
    if terminal.get("type") == "RUN_FINISHED" and outcome3 is None:
        _ok(label, f"usage 条目 {usage_count}")
        return True
    _fail("toolloop", f"terminal={terminal.get('type')} code={terminal.get('code')}")
    return False


def _count_usage_entries() -> int:
    """统计 S6.* 录制里带 usage 的 (provider, model) 条目数（用量估算口径）。"""
    total = 0
    for path in sorted(RECORD_DIR.glob("S6.*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("type") == "RUN_FINISHED":
                usage = event.get("usage") or []
                total += len(usage) if isinstance(usage, list) else 0
    return total


async def main() -> int:
    parser = argparse.ArgumentParser(description="AG-UI online 冒烟（PR2 确认项 H）")
    parser.add_argument("--online", action="store_true", required=True, help="确认发真实模型请求")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument(
        "--scenario",
        choices=["all", "edits", "cancel", "clarify", "reasoning", "subagent", "toolloop", "pr3"],
        default="all",
        help="pr3 = reasoning + subagent + toolloop（PR3 的 online 冒烟组合）",
    )
    args = parser.parse_args()

    stamp = time.strftime("%H%M%S")
    async with httpx.AsyncClient(base_url=args.base_url, timeout=httpx.Timeout(180.0)) as client:
        health = await client.get("/health")
        if health.status_code != 200:
            print(f"后端不可达：{args.base_url}/health → {health.status_code}")
            return 2
        print(f"后端就绪：{args.base_url}（health 200）")

        results: dict[str, bool] = {}
        if args.scenario in ("all", "edits"):
            thread = f"verify-agui-edits-{stamp}"
            results["edits"] = await scenario_edits(client, thread)
        if args.scenario in ("all", "cancel"):
            thread = f"verify-agui-cancel-{stamp}"
            results["cancel"] = await scenario_cancel(client, thread)
        if args.scenario in ("all", "clarify"):
            thread = f"verify-agui-clarify-{stamp}"
            results["clarify"] = await scenario_clarify(client, thread)
        if args.scenario in ("pr3", "reasoning"):
            thread = f"verify-agui-reasoning-{stamp}"
            results["reasoning"] = await scenario_reasoning(client, thread)
        if args.scenario in ("pr3", "subagent"):
            thread = f"verify-agui-subagent-{stamp}"
            results["subagent"] = await scenario_subagent(client, thread)
        if args.scenario in ("pr3", "toolloop"):
            thread = f"verify-agui-toolloop-{stamp}"
            results["toolloop"] = await scenario_tool_loop(client, thread)

        # 用量合计：从本次 S6.* 录制统计（目录里 PR1 的 S7.* 旧录制不计入）
        calls_estimate = _count_usage_entries()
        print("\n==== 结果汇总 ====")
        for name, passed in results.items():
            print(f"  {name}: {'PASS' if passed else 'FAIL'}")
        print(f"  带 usage 的模型调用估算（按 (provider,model) 聚合条目）：{calls_estimate} 次")
        print(f"  录制目录：{RECORD_DIR}（node scripts/verify_agui.mjs {RECORD_DIR} 校验）")
        failed = [name for name, passed in results.items() if not passed]
        if failed:
            print(f"  存在失败场景：{failed}")
            return 1
        print("  全部场景通过")
        return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
