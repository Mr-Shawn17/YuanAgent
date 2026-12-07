"use client";

// 消息：assistant 平铺直排（图谱/工具轨迹/引用挂其下），user 琥珀气泡靠右
import { useState } from "react";

import CitationCards from "./CitationCards";
import ExecutionGraph from "./ExecutionGraph";
import { ThinkIcon } from "./icons";
import ToolTrace from "./ToolTrace";
import type { ChatMessage } from "@/lib/types";

export default function MessageBubble({ message }: { message: ChatMessage }) {
  const isUser = message.role === "user";
  // 思考折叠：默认折叠，展开可见（流式输出中内容实时增长，票 09）
  const [reasoningOpen, setReasoningOpen] = useState(false);

  if (isUser) {
    return (
      <div className="flex justify-end animate-msg-in">
        <div className="max-w-[85%] rounded-2xl rounded-br-md border border-accent/25 bg-accent/10 px-4 py-2.5 text-sm leading-6 text-ink md:max-w-[75%]">
          {message.content ? (
            <p className="whitespace-pre-wrap break-words">{message.content}</p>
          ) : null}
        </div>
      </div>
    );
  }

  return (
    <div className="flex flex-col animate-msg-in">
      {/* 发言者标记 */}
      <div className="mb-1 flex items-center gap-1.5">
        <span
          className={`h-1.5 w-1.5 rounded-full ${
            message.streaming ? "animate-pulse bg-accent" : "bg-accent/70"
          }`}
          aria-hidden
        />
        <span className="font-mono text-[11px] uppercase tracking-[0.15em] text-ink-3">阿元</span>
      </div>

      <div className="text-[15px] leading-7 text-ink">
        {message.content ? (
          <p className="whitespace-pre-wrap break-words">{message.content}</p>
        ) : null}
        {message.streaming ? (
          <span
            className="ml-0.5 inline-block h-4 w-2 animate-pulse rounded-[2px] bg-accent align-text-bottom"
            aria-hidden
          />
        ) : null}
        {!message.content && !message.streaming && !message.error ? (
          <p className="text-sm text-ink-3">（本轮无文本输出）</p>
        ) : null}
        {message.error ? (
          <p className="mt-2 rounded-lg border border-bad/30 bg-bad/10 px-3 py-2 text-xs leading-5 text-bad">
            出错了：{message.error}
          </p>
        ) : null}
        {message.stopped ? (
          <p
            className="mt-2 rounded-lg border border-edge bg-panel px-3 py-1.5 text-xs leading-5 text-ink-2"
            role="status"
          >
            {message.stopped === "stopped" ? "已停止" : "连接中断"}
          </p>
        ) : null}
      </div>

      {/* 思考折叠块（票 09）：默认折叠；流式中实时增长 */}
      {message.reasoning ? (
        <div className="mt-1">
          <button
            type="button"
            onClick={() => setReasoningOpen((open) => !open)}
            aria-expanded={reasoningOpen}
            className="flex items-center gap-1.5 rounded-lg px-1.5 py-1 text-[11px] text-ink-3 transition hover:bg-hover hover:text-ink-2"
          >
            <ThinkIcon className="h-3.5 w-3.5" />
            <span className="font-mono uppercase tracking-[0.12em]">thinking</span>
            <span
              className={`inline-block transition-transform ${reasoningOpen ? "rotate-90" : ""}`}
              aria-hidden
            >
              ›
            </span>
          </button>
          {reasoningOpen ? (
            <pre className="mt-1 max-h-64 overflow-auto whitespace-pre-wrap rounded-lg border border-edge bg-panel px-3 py-2 font-mono text-xs leading-5 text-ink-2">
              {message.reasoning}
            </pre>
          ) : null}
        </div>
      ) : null}

      <div className="mt-0.5">
        {message.memoryCount > 0 ? (
          <p className="mt-1.5 flex items-center gap-1.5 text-[11px] text-ink-3">
            <span className="h-1 w-1 rounded-full bg-mem" aria-hidden />
            已召回 <span className="font-mono text-mem">{message.memoryCount}</span> 条长期记忆
          </p>
        ) : null}
        {message.graph ? <ExecutionGraph graph={message.graph} /> : null}
        <ToolTrace tools={message.tools} />
        <CitationCards items={message.citations} />
        {message.usage ? (
          <p
            className="mt-1.5 text-right font-mono text-[11px] text-ink-3"
            title="↑ 输入 tokens / ↓ 输出 tokens"
          >
            tokens ↑{message.usage.tokensIn} ↓{message.usage.tokensOut}
          </p>
        ) : null}
      </div>
    </div>
  );
}
