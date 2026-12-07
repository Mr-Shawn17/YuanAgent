"""端到端验证多工作目录：绑定会话 → 触发写文件 → 验证文件落在指定目录。

用法：python scripts/verify_workspace.py（PR4 起走 /v1/agui，原 /v1/chat 已下线）

流程：
1. 绑定会话到 %USERPROFILE%\\Desktop（桌面）
2. 通过 /v1/agui 触发写文件（threadId 复用绑定过的）
3. 捕获 RUN_FINISHED 的 interrupt outcome，resume 允许
4. 验证文件确实写到桌面目录（而非默认 ~/YuanAgent-workspace）
"""

from __future__ import annotations

import json
import sys
import urllib.request
import uuid
from pathlib import Path

BASE = "http://127.0.0.1:8000"

DESKTOP = str((Path.home() / "Desktop").resolve())
# 每次全新 threadId：复用旧会话会被遗留的挂起审批拒绝（pending_interrupts）
SESSION_ID = uuid.uuid4().hex
TARGET_FILE = "ws_verify_hello.txt"


def put(url: str, body: dict) -> str:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="PUT",
    )
    return urllib.request.urlopen(req).read().decode("utf-8")


def post_agui(body: dict) -> tuple[list[dict], list[dict]]:
    """POST /v1/agui 读一轮事件流，返回 (全部事件, 末轮 interrupts)。"""
    req = urllib.request.Request(
        BASE + "/v1/agui",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    events: list[dict] = []
    interrupts: list[dict] = []
    with urllib.request.urlopen(req, timeout=300) as resp:
        for raw in resp:
            line = raw.decode("utf-8").strip()
            if not line.startswith("data: "):
                continue
            try:
                ev = json.loads(line[6:])
            except json.JSONDecodeError:
                continue
            events.append(ev)
            if ev.get("type") == "RUN_FINISHED":
                outcome = ev.get("outcome") or {}
                if outcome.get("type") == "interrupt":
                    interrupts = list(outcome.get("interrupts") or [])
    return events, interrupts


def main() -> int:
    # 1. 绑定会话到桌面
    put(f"{BASE}/v1/sessions/{SESSION_ID}/workspace", {"workspace": DESKTOP})
    print(f"1. 已绑定会话 {SESSION_ID} 到 {DESKTOP}")

    # 2. 触发写文件（threadId 复用已绑定的会话）
    message = f"请在工作目录写一个文件 {TARGET_FILE}，内容：多工作目录验证成功"
    payload: dict = {
        "threadId": SESSION_ID,
        "runId": uuid.uuid4().hex,
        "messages": [{"id": uuid.uuid4().hex, "role": "user", "content": message}],
        "tools": [],
        "context": [],
    }
    events, interrupts = post_agui(payload)

    if not interrupts:
        print("2. 未出现审批中断，事件类型：")
        for ev in events:
            print("   ", ev.get("type"))
        return 1
    print(f"2. 触发写文件，捕获审批中断 {len(interrupts)} 个")

    # 3. 全部待决一次 resume 批准（规范：一次 resume 覆盖全部中断）
    _, resume_interrupts = post_agui(
        {
            "threadId": SESSION_ID,
            "runId": uuid.uuid4().hex,
            "messages": [],
            "resume": [
                {"interruptId": it["id"], "status": "resolved", "payload": {"approved": True}}
                for it in interrupts
            ],
            "tools": [],
            "context": [],
        }
    )
    if resume_interrupts:
        print(f"3. 批准后又出现新审批 {len(resume_interrupts)} 个，继续全部批准（最多 3 轮）")
        for _ in range(3):
            if not resume_interrupts:
                break
            _, resume_interrupts = post_agui(
                {
                    "threadId": SESSION_ID,
                    "runId": uuid.uuid4().hex,
                    "messages": [],
                    "resume": [
                        {
                            "interruptId": it["id"],
                            "status": "resolved",
                            "payload": {"approved": True},
                        }
                        for it in resume_interrupts
                    ],
                    "tools": [],
                    "context": [],
                }
            )
    else:
        print("3. 已批准写文件")

    # 4. 验证文件落在桌面（而非默认目录）
    target = Path(DESKTOP) / TARGET_FILE
    if target.exists():
        content = target.read_text(encoding="utf-8")
        print(f"4. ✅ 文件已写入桌面：{target}")
        print(f"   内容：{content}")
        target.unlink()  # 清理
        print("   （已清理验证文件）")
        return 0
    print(f"4. ❌ 桌面未发现文件：{target}")
    print("   请检查是否写到默认目录：")
    default = Path.home() / "YuanAgent-workspace" / TARGET_FILE
    print(f"   默认目录存在：{default.exists()}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
