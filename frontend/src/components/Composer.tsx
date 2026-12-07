"use client";

// 输入区：Enter 发送、Shift+Enter 换行；流进行中输入禁用、发送键变停止键（票 08：
// 停止走服务端取消端点，前端不断流——断开等于「连接中断」而非「已停止」）
import { useState } from "react";

import { ArrowUpIcon, StopIcon } from "./icons";

interface Props {
  busy: boolean;
  onSend: (text: string) => void;
  onStop: () => void;
}

export default function Composer({ busy, onSend, onStop }: Props) {
  const [text, setText] = useState("");

  const submit = () => {
    const value = text.trim();
    if (!value || busy) return;
    setText("");
    onSend(value);
  };

  return (
    <div className="shrink-0 border-t border-edge bg-canvas px-3 pb-3 pt-2.5">
      <div className="mx-auto max-w-3xl">
        <div className="flex items-end gap-2 rounded-2xl border border-edge-strong bg-panel py-1.5 pl-4 pr-1.5 transition-colors focus-within:border-accent/50">
          <textarea
            value={text}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault();
                submit();
              }
            }}
            rows={Math.min(6, Math.max(1, text.split("\n").length))}
            placeholder={busy ? "正在生成中…（可点右侧停止）" : "给阿元说点什么…"}
            disabled={busy}
            className="min-w-0 flex-1 resize-none bg-transparent py-1.5 text-sm leading-6 text-ink placeholder:text-ink-3 focus:outline-none disabled:opacity-60"
          />
          {busy ? (
            <button
              type="button"
              onClick={onStop}
              aria-label="停止"
              className="mb-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-xl border border-edge-strong bg-raised text-ink-2 transition hover:border-bad/50 hover:text-bad active:scale-95"
            >
              <StopIcon className="h-3.5 w-3.5" />
            </button>
          ) : (
            <button
              type="button"
              onClick={submit}
              disabled={!text.trim()}
              aria-label="发送"
              className="mb-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-accent text-canvas transition hover:brightness-110 active:scale-95 disabled:opacity-30 disabled:hover:brightness-100"
            >
              <ArrowUpIcon className="h-4 w-4" />
            </button>
          )}
        </div>
        <p className="keyboard-hint mt-1.5 text-center font-mono text-[11px] tracking-wide text-ink-3">
          Enter 发送 · Shift+Enter 换行
        </p>
      </div>
    </div>
  );
}
