"use client";

// 引用卡片：RAG 检索来源，可点开看片段全文；有 uri 时可跳转原文
import type { KnowledgeChunk } from "@/lib/types";

export default function CitationCards({ items }: { items: KnowledgeChunk[] }) {
  if (items.length === 0) return null;
  return (
    <div className="mt-3 space-y-1.5">
      {items.map((c, i) => {
        const src = c.source ?? {};
        const title = src.title || src.doc_id || c.point_id || "未命名来源";
        const locator = [src.section, src.page ? `第 ${src.page} 页` : ""]
          .filter(Boolean)
          .join(" · ");
        const body = (
          <>
            <div className="flex items-center gap-1.5 text-xs">
              <span className="flex h-4 w-4 shrink-0 items-center justify-center rounded-full bg-accent/15 font-mono text-[11px] font-bold leading-4 text-accent">
                {i + 1}
              </span>
              <span className="truncate font-medium text-ink-2">{title}</span>
              {locator ? (
                <span className="shrink-0 font-mono text-[11px] text-ink-3">{locator}</span>
              ) : null}
            </div>
            <p className="mt-1 line-clamp-2 pl-5.5 text-[11px] leading-4 text-ink-3">{c.text}</p>
          </>
        );
        return src.uri ? (
          <a
            key={c.point_id || i}
            href={src.uri}
            target="_blank"
            rel="noreferrer"
            className="block rounded-lg border border-edge bg-panel p-2.5 transition hover:border-edge-strong hover:bg-hover/60"
          >
            {body}
          </a>
        ) : (
          <details
            key={c.point_id || i}
            className="group rounded-lg border border-edge bg-panel p-2.5 transition open:border-edge-strong"
          >
            <summary className="cursor-pointer list-none [&::-webkit-details-marker]:hidden">
              {body}
            </summary>
            <p className="mt-1.5 whitespace-pre-wrap border-t border-edge pl-5 pt-1.5 text-[11px] leading-5 text-ink-2">
              {c.text}
            </p>
          </details>
        );
      })}
    </div>
  );
}
