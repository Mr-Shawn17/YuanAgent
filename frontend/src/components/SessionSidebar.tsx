"use client";

// 会话侧栏：品牌区 + 新对话入口 + 历史会话列表（深色面板，活动项琥珀左标）
import { PlusIcon } from "./icons";
import type { SessionInfo } from "@/lib/types";

interface Props {
  sessions: SessionInfo[];
  activeId: string;
  busy: boolean;
  onSelect: (id: string) => void;
  onNew: () => void;
}

function formatTime(iso: string): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 16);
  return `${(d.getMonth() + 1).toString().padStart(2, "0")}-${d.getDate().toString().padStart(2, "0")} ${d.getHours().toString().padStart(2, "0")}:${d.getMinutes().toString().padStart(2, "0")}`;
}

export default function SessionSidebar({ sessions, activeId, busy, onSelect, onNew }: Props) {
  return (
    <aside className="flex h-full w-64 shrink-0 flex-col border-r border-edge bg-panel">
      {/* 品牌区 */}
      <div className="flex items-center gap-2.5 px-4 pb-3 pt-4">
        <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-accent/40 bg-accent/10 text-sm font-bold text-accent">
          元
        </div>
        <div className="min-w-0">
          <p className="text-sm font-semibold leading-4 text-ink">阿元</p>
          <p className="mt-0.5 font-mono text-[11px] uppercase tracking-[0.18em] text-ink-3">
            agent console
          </p>
        </div>
      </div>

      <div className="px-3 pb-2">
        <button
          type="button"
          onClick={onNew}
          disabled={busy}
          className="flex w-full items-center justify-center gap-1.5 rounded-lg bg-accent px-3 py-2 text-sm font-semibold text-canvas transition hover:brightness-110 active:scale-[0.98] disabled:opacity-40"
        >
          <PlusIcon className="h-4 w-4" />
          新对话
        </button>
      </div>

      <nav className="flex-1 space-y-0.5 overflow-y-auto px-2 pb-3">
        {sessions.length === 0 ? (
          <p className="px-2 py-4 text-xs leading-5 text-ink-3">还没有历史会话</p>
        ) : null}
        {sessions.map((s) => {
          const active = s.thread_id === activeId;
          return (
            <button
              key={s.thread_id}
              type="button"
              disabled={busy}
              onClick={() => onSelect(s.thread_id)}
              className={`relative block w-full overflow-hidden rounded-lg px-3 py-2 text-left transition disabled:cursor-not-allowed ${
                active ? "bg-hover" : "hover:bg-hover/60"
              }`}
            >
              {active ? (
                <span className="absolute inset-y-1 left-0 w-0.5 rounded-full bg-accent" aria-hidden />
              ) : null}
              <span
                className={`block truncate text-[13px] leading-5 ${
                  active ? "font-medium text-ink" : "text-ink-2"
                }`}
              >
                {s.title || "(无标题)"}
              </span>
              <span className="mt-0.5 block font-mono text-[11px] leading-4 text-ink-3">
                {formatTime(s.updated_at)} · {s.message_count} 条
              </span>
            </button>
          );
        })}
      </nav>
    </aside>
  );
}
