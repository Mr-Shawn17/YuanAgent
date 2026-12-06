"use client";

// 主页面：左侧会话侧栏（桌面常驻 / 移动端抽屉）+ 右侧聊天流
// （气泡/执行图谱/工具轨迹/引用/审批弹窗）
import { useEffect, useMemo, useRef, useState } from "react";

import ApprovalModal from "@/components/ApprovalModal";
import Composer from "@/components/Composer";
import { CloseIcon, MenuIcon } from "@/components/icons";
import MessageBubble from "@/components/MessageBubble";
import SessionSidebar from "@/components/SessionSidebar";
import WorkspacePicker from "@/components/WorkspacePicker";
import { useChatStream } from "@/hooks/useChatStream";

export default function Home() {
  const {
    sessions,
    sessionId,
    workspace,
    messages,
    pendingInterrupts,
    argsRaw,
    busy,
    fatalError,
    replayEmpty,
    runStatus,
    send,
    submitDecisions,
    stop,
    selectSession,
    newSession,
    bindWorkspace,
  } = useChatStream();
  const bottomRef = useRef<HTMLDivElement>(null);
  const [navOpen, setNavOpen] = useState(false);

  // 新 token / 新消息到达时自动滚到底部
  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [messages, pendingInterrupts]);

  // 改参表单初值（票 13：取自工具轨迹的原始入参；callId → args）。
  // 编排类工具（delegate_to_coding/fan_out）按设计不进主轨迹（P-09：真实 danger 委派
  // 审批的改参表单初值为空），从 argsBuf 原始 JSON 兜底解析。
  const argsByCall = useMemo(() => {
    const map: Record<string, Record<string, unknown>> = {};
    for (const m of messages) {
      for (const t of m.tools) map[t.callId] = t.args;
    }
    for (const [callId, raw] of Object.entries(argsRaw)) {
      if (map[callId] !== undefined) continue;
      try {
        map[callId] = JSON.parse(raw) as Record<string, unknown>;
      } catch {
        // 坏/不完整片段：留空，表单退化手填
      }
    }
    return map;
  }, [messages, argsRaw]);

  const panelBusy = busy || runStatus === "running";

  // 选中/新建会话后收起移动端抽屉
  const handleSelect = (id: string) => {
    setNavOpen(false);
    void selectSession(id);
  };
  const handleNew = () => {
    setNavOpen(false);
    newSession();
  };

  return (
    <main className="flex h-screen overflow-hidden bg-canvas text-ink">
      {/* 移动端遮罩 */}
      {navOpen ? (
        <div
          className="fixed inset-0 z-30 bg-black/60 backdrop-blur-sm md:hidden animate-fade-in"
          onClick={() => setNavOpen(false)}
          aria-hidden
        />
      ) : null}

      {/* 侧栏：桌面常驻，移动端抽屉 */}
      <div
        className={`fixed inset-y-0 left-0 z-40 flex transition-transform duration-300 md:static md:z-auto md:translate-x-0 ${
          navOpen ? "translate-x-0" : "-translate-x-full"
        }`}
      >
        <SessionSidebar
          sessions={sessions}
          activeId={sessionId}
          busy={busy}
          onSelect={handleSelect}
          onNew={handleNew}
        />
        <button
          type="button"
          onClick={() => setNavOpen(false)}
          aria-label="关闭侧栏"
          className="absolute right-2 top-3 flex h-8 w-8 items-center justify-center rounded-lg text-ink-3 transition hover:bg-hover hover:text-ink md:hidden"
        >
          <CloseIcon className="h-4 w-4" />
        </button>
      </div>

      <section className="flex min-w-0 flex-1 flex-col">
        {/* 顶栏 */}
        <header className="flex h-12 shrink-0 items-center gap-2 border-b border-edge bg-panel px-3">
          <button
            type="button"
            onClick={() => setNavOpen(true)}
            aria-label="打开侧栏"
            className="flex h-8 w-8 items-center justify-center rounded-lg text-ink-2 transition hover:bg-hover hover:text-ink md:hidden"
          >
            <MenuIcon className="h-4 w-4" />
          </button>
          <h1 className="text-sm font-semibold text-ink">
            阿元 <span className="mx-0.5 text-ink-3">·</span>
            <span className="ml-1 font-normal text-ink-2">Agent 控制台</span>
          </h1>
          <div className="ml-3 flex items-center">
            <WorkspacePicker
              sessionId={sessionId}
              currentWorkspace={workspace}
              busy={busy}
              onBound={bindWorkspace}
            />
          </div>
          <span className="ml-auto hidden truncate font-mono text-[11px] text-ink-3 sm:block">
            {sessionId ? `session ${sessionId.slice(0, 8)}` : "新会话（发送后自动创建）"}
          </span>
        </header>

        {/* 对话流 */}
        <div className="flex-1 overflow-y-auto px-4 py-5">
          <div className="mx-auto max-w-3xl space-y-5">
            {fatalError ? (
              <p className="rounded-lg border border-bad/30 bg-bad/10 px-3 py-2 text-xs leading-5 text-bad">
                {fatalError}
              </p>
            ) : null}
            {messages.length === 0 && !fatalError ? (
              replayEmpty ? (
                <div className="flex flex-col items-center justify-center py-24 text-center">
                  <p className="font-mono text-[11px] uppercase tracking-[0.2em] text-ink-3">
                    empty session
                  </p>
                  <p className="mt-3 text-sm text-ink-2">该会话没有可回放的消息</p>
                </div>
              ) : (
                <div className="flex flex-col items-center justify-center py-20 text-center">
                  <div className="flex h-14 w-14 items-center justify-center rounded-2xl border border-accent/40 bg-accent/10 text-xl font-bold text-accent">
                    元
                  </div>
                  <h2 className="mt-5 text-lg font-semibold text-ink">你好，我是阿元</h2>
                  <p className="mt-2 max-w-sm text-sm leading-6 text-ink-2">
                    可以聊天、查知识库、执行工具；写操作会先弹出审批窗，经你确认后才执行。
                  </p>
                  <div className="mt-7 flex flex-wrap items-center justify-center gap-2">
                    {[
                      "梳理一下 runner 的启动流程",
                      "查知识库：会话池的 keepalive 机制",
                      "在当前工作目录写一个 notes.md",
                    ].map((prompt) => (
                      <button
                        key={prompt}
                        type="button"
                        disabled={busy}
                        onClick={() => void send(prompt)}
                        className="rounded-lg border border-edge bg-panel px-3 py-2 text-xs leading-5 text-ink-2 transition hover:border-edge-strong hover:bg-hover active:scale-[0.98] disabled:opacity-40"
                      >
                        {prompt}
                      </button>
                    ))}
                  </div>
                </div>
              )
            ) : null}
            {messages.map((m) => (
              <MessageBubble key={m.id} message={m} />
            ))}
            <div ref={bottomRef} />
          </div>
        </div>

        <Composer busy={panelBusy} onSend={(text) => void send(text)} onStop={() => void stop()} />
      </section>

      {pendingInterrupts.length > 0 ? (
        <ApprovalModal
          interrupts={pendingInterrupts}
          busy={busy}
          argsByCall={argsByCall}
          onSubmit={(decisions) => void submitDecisions(decisions)}
        />
      ) : null}
    </main>
  );
}
