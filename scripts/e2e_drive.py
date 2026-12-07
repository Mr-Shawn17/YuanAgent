"""API 驱动的端到端验证（AG-UI 协议）：发消息 → 事件流 → 自动审批 danger 工具 → 流结束。

验证点（2026-11-08 死锁修复回归；PR4 起走 /v1/agui，原 /v1/chat 已下线）：
- delegate_to_env 审批后（RUN_FINISHED interrupt outcome → resume payload approved），
  子 Agent 内的 git_clone 经 hub.dispatch_threadsafe 下发 runner 并可靠返回
  （修复前：概率性永久挂起）。
"""

from __future__ import annotations

import json
import sys
import urllib.request
import uuid
from collections.abc import Iterator
from typing import Any

# Windows 控制台 GBK 打不住 ✅ 等字符，切 UTF-8 输出
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE = "http://127.0.0.1:8000"
MESSAGE = (
    "把 https://github.com/Mr-Shawn17/YuanAgent.git 克隆到本地，"
    "拉 feature/codex-devtools 分支"
)


def post(path: str, payload: dict) -> urllib.request.Request:
    return urllib.request.Request(
        BASE + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )


def read_sse(resp: Any) -> Iterator[dict]:
    buffer = b""
    for chunk in iter(lambda: resp.read1(4096) or resp.read(4096), b""):
        buffer += chunk
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            text = line.decode("utf-8", "replace").strip()
            if text.startswith("data: "):
                try:
                    yield json.loads(text[6:])
                except ValueError:
                    pass


def run_turn(payload: dict, *, tools: list[str], tokens: list[str]) -> list[dict]:
    """跑一轮 AG-UI 流：累积工具事件与文本，返回本轮 interrupt 列表（空=自然结束）。"""
    resp = urllib.request.urlopen(post("/v1/agui", payload), timeout=600)
    interrupts: list[dict] = []
    for ev in read_sse(resp):
        etype = ev.get("type", "")
        if etype == "TOOL_CALL_START":
            tools.append(f"start:{ev.get('toolCallName')}")
        elif etype == "TOOL_CALL_END":
            tools.append(f"end:{ev.get('toolCallId')}")
        elif etype == "TEXT_MESSAGE_CONTENT":
            tokens.append(str(ev.get("delta", "")))
        elif etype == "RUN_FINISHED":
            outcome = ev.get("outcome") or {}
            if outcome.get("type") == "interrupt":
                interrupts = list(outcome.get("interrupts") or [])
    return interrupts


def main() -> int:
    thread_id = uuid.uuid4().hex
    tools: list[str] = []
    tokens: list[str] = []
    approvals = 0
    # ① 发起对话；② 流内自动审批：最多 6 次（delegate_to_env → 内层 git_clone/install_deps…）
    payload: dict = {
        "threadId": thread_id,
        "runId": uuid.uuid4().hex,
        "messages": [{"id": uuid.uuid4().hex, "role": "user", "content": MESSAGE}],
        "tools": [],
        "context": [],
    }
    for _round in range(6):
        interrupts = run_turn(payload, tools=tools, tokens=tokens)
        if not interrupts:
            break  # 流自然结束
        approvals += 1
        for it in interrupts:
            print(f"[审批请求] {it.get('message', '')[:80]}")
        # ③ 全部待决一次 resume 批准（规范：一次 resume 覆盖全部中断）
        payload = {
            "threadId": thread_id,
            "runId": uuid.uuid4().hex,
            "messages": [],
            "resume": [
                {
                    "interruptId": it["id"],
                    "status": "resolved",
                    "payload": {"approved": True},
                }
                for it in interrupts
            ],
            "tools": [],
            "context": [],
        }

    print("=== 工具事件 ===")
    for item in tools:
        print(" ", item)
    print("=== 审批次数 ===", approvals)
    print("=== 最终回复 ===")
    print("".join(tokens)[:800])
    return 0 if tokens else 1


if __name__ == "__main__":
    sys.exit(main())
