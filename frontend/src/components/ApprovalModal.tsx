"use client";

// 中断面板（票 13 / spec §3.3）：审批与追问共用的并列待决 UI。
// 提交规则（2026-11-28 拍板）：逐卡决定先在本地累积，**全部待决中断都有决定后一次提交**
//（规范要求一次 resume 覆盖全部中断，遗漏不等于放弃）；「一键全拒」是快捷方式；
// 「放弃作答」是单卡操作（status=cancelled）。
import { useMemo, useState } from "react";

import { ThinkIcon, WarnIcon } from "./icons";
import type { InterruptDecision } from "@/hooks/useChatStream";
import type { PendingInterrupt } from "@/lib/types";

/** 改参表单的初值（票 13：取自工具轨迹的原始入参；callId → args） */
interface Props {
  interrupts: PendingInterrupt[];
  busy: boolean;
  argsByCall: Record<string, Record<string, unknown>>;
  onSubmit: (decisions: InterruptDecision[]) => void;
}

/** responseSchema 的窄化读取（追问枚举与改参属性级表单共用） */
function schemaOf(interrupt: PendingInterrupt): {
  edited?: { properties?: Record<string, { type?: string }>; required?: string[] };
  choiceEnum?: string[];
  hasFreeText?: boolean;
} {
  const schema = interrupt.responseSchema as
    | {
        properties?: {
          editedArgs?: { properties?: Record<string, { type?: string }>; required?: string[] };
          choice?: { enum?: string[] };
          freeText?: unknown;
        };
        required?: string[];
      }
    | undefined;
  return {
    edited: schema?.properties?.editedArgs,
    choiceEnum: schema?.properties?.choice?.enum,
    hasFreeText: Boolean(schema?.properties?.freeText),
  };
}

/** 单卡输入态：值随字段编辑累积，提交时组装成 payload */
interface CardState {
  decided: boolean;
  approved?: boolean;
  editedArgs?: Record<string, unknown>;
  choice?: string;
  freeText?: string;
}

export default function ApprovalModal({ interrupts, busy, argsByCall, onSubmit }: Props) {
  // 逐卡决定：本地累积，全部有决定才可一次提交（spec §3.3 提交规则）
  const [cards, setCards] = useState<Record<string, CardState>>({});
  const [editingCall, setEditingCall] = useState<string | null>(null);

  const allDecided = interrupts.every((it) => cards[it.interruptId]?.decided);
  const isClarify = interrupts.some((it) => it.reason === "input_required");

  const setCard = (interruptId: string, patch: Partial<CardState>) => {
    setCards((prev) => ({
      ...prev,
      [interruptId]: { ...prev[interruptId], decided: true, ...patch },
    }));
  };

  const submit = () => {
    if (!allDecided || busy) return;
    const decisions: InterruptDecision[] = interrupts.map((it) => {
      const card = cards[it.interruptId] ?? {};
      if (it.reason === "input_required") {
        const freeText = (card.freeText ?? "").trim();
        const choice = card.choice ?? "";
        return {
          interruptId: it.interruptId,
          status: "resolved",
          payload: {
            choice,
            ...(choice === "其他" && freeText ? { freeText } : {}),
          },
        };
      }
      // 审批卡：拒绝忽略改参（票 06：拒绝不生效、不落库）
      const payload: Record<string, unknown> = { approved: Boolean(card.approved) };
      if (card.approved && card.editedArgs) payload.editedArgs = card.editedArgs;
      return { interruptId: it.interruptId, status: "resolved", payload };
    });
    onSubmit(decisions);
  };

  const rejectAll = () => {
    const next: Record<string, CardState> = {};
    for (const it of interrupts) next[it.interruptId] = { decided: true, approved: false };
    setCards(next);
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/45 p-4 animate-fade-in">
      <div className="max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-2xl border border-edge-strong bg-raised p-5 shadow-2xl shadow-black/60 animate-modal-in">
        <div className="flex items-center gap-3">
          <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl border border-accent/40 bg-accent/10">
            {isClarify ? (
              <ThinkIcon className="h-4 w-4 text-accent" />
            ) : (
              <WarnIcon className="h-4 w-4 text-accent" />
            )}
          </span>
          <div>
            <h2 className="text-base font-semibold text-ink">
              {isClarify ? "想先确认你的意图" : `需要你的确认（${interrupts.length}）`}
            </h2>
            <p className="mt-0.5 font-mono text-[11px] uppercase tracking-[0.15em] text-ink-3">
              human-in-the-loop · 执行已暂停
            </p>
          </div>
        </div>

        <div className="mt-4 space-y-3">
          {interrupts.map((it) => (
            <InterruptCard
              key={it.interruptId}
              interrupt={it}
              card={cards[it.interruptId]}
              editing={editingCall === it.callId}
              argsByCall={argsByCall}
              onToggleEdit={() => setEditingCall(editingCall === it.callId ? null : (it.callId ?? null))}
              onChange={(patch) => setCard(it.interruptId, patch)}
            />
          ))}
        </div>

        <div className="mt-5 flex items-center justify-between gap-2">
          <button
            type="button"
            disabled={busy}
            onClick={rejectAll}
            className="rounded-lg border border-edge-strong px-3 py-1.5 text-xs font-medium text-ink-2 transition hover:bg-hover active:scale-[0.98] disabled:opacity-50"
          >
            一键全拒
          </button>
          <button
            type="button"
            disabled={!allDecided || busy}
            onClick={submit}
            title={allDecided ? undefined : "全部待决项都有决定后才能提交"}
            className="rounded-lg bg-accent px-4 py-2 text-sm font-semibold text-canvas transition hover:brightness-110 active:scale-[0.98] disabled:opacity-50"
          >
            提交决定
          </button>
        </div>
      </div>
    </div>
  );
}

/** 单卡：审批（允许/拒绝/改参/放弃）或追问（枚举选择/其他自由文本/放弃） */
function InterruptCard({
  interrupt,
  card,
  editing,
  argsByCall,
  onToggleEdit,
  onChange,
}: {
  interrupt: PendingInterrupt;
  card?: CardState;
  editing: boolean;
  argsByCall: Record<string, Record<string, unknown>>;
  onToggleEdit: () => void;
  onChange: (patch: Partial<CardState>) => void;
}) {
  const isClarify = interrupt.reason === "input_required";
  const schema = useMemo(() => schemaOf(interrupt), [interrupt]);
  const initialArgs = interrupt.callId ? argsByCall[interrupt.callId] : undefined;
  const [draft, setDraft] = useState<Record<string, string>>({});

  const decided = card?.decided ?? false;

  const setEditedField = (key: string, value: string) => {
    const next = { ...draft, [key]: value };
    setDraft(next);
    const parsed: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(next)) {
      const fieldType = schema.edited?.properties?.[k]?.type;
      const text = v.trim();
      parsed[k] = fieldType === "number" || fieldType === "integer" ? Number(text) : text;
    }
    // 只累积 editedArgs，不判「已决定」：决定仍由允许/拒绝按钮给出
    //（P-06：编辑即 decided 会把允许/拒绝按钮区换成撤销重选，approved 永远缺省 → 提交成拒绝）
    onChange({ editedArgs: parsed, decided: false });
  };

  return (
    <div
      className={`rounded-xl border p-3 transition ${
        decided ? "border-edge bg-canvas/60 opacity-80" : "border-edge-strong bg-canvas"
      }`}
    >
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          {isClarify ? (
            <p className="text-sm leading-6 text-ink">{interrupt.message || "想确认一下你的意图"}</p>
          ) : (
            <p className="text-sm leading-6 text-ink">
              智能体请求执行
              <span className="mx-1.5 rounded border border-accent/40 bg-accent/10 px-1.5 py-0.5 font-mono text-[13px] font-semibold text-accent">
                {interrupt.tool}
              </span>
              {interrupt.tier ? (
                <span className="ml-1 font-mono text-[11px] text-ink-3">（{interrupt.tier} 档）</span>
              ) : null}
            </p>
          )}
        </div>
        {decided ? (
          <span className="shrink-0 rounded border border-edge bg-panel px-1.5 py-0.5 font-mono text-[10px] text-ink-3">
            已决定
          </span>
        ) : null}
      </div>

      {!isClarify && interrupt.message ? (
        <pre className="mt-2 max-h-32 overflow-auto whitespace-pre-wrap rounded-lg border border-edge bg-canvas p-2 font-mono text-xs leading-5 text-ink-2">
          {interrupt.message}
        </pre>
      ) : null}

      {/* 追问：枚举选项 + 「其他」自由文本（S4.4） */}
      {isClarify && schema.choiceEnum ? (
        <div className="mt-2 space-y-1.5">
          {schema.choiceEnum.map((label) => (
            <label key={label} className="flex cursor-pointer items-center gap-2 text-sm text-ink">
              <input
                type="radio"
                name={`choice-${interrupt.interruptId}`}
                checked={card?.choice === label}
                onChange={() => onChange({ choice: label })}
                className="accent-[var(--accent)]"
              />
              {label}
            </label>
          ))}
          {card?.choice === "其他" ? (
            <input
              type="text"
              value={card?.freeText ?? ""}
              onChange={(e) => onChange({ freeText: e.target.value })}
              placeholder="补充说明…"
              className="mt-1 w-full rounded-lg border border-edge bg-canvas px-2.5 py-1.5 text-sm text-ink placeholder:text-ink-3 focus:border-accent/50 focus:outline-none"
            />
          ) : null}
        </div>
      ) : null}

      {/* 审批：改参表单（S4.3，字段来自 editedArgs 属性级 schema，初值取原始入参） */}
      {!isClarify && interrupt.callId && schema.edited?.properties ? (
        <div className="mt-2">
          {!editing ? (
            <button
              type="button"
              onClick={onToggleEdit}
              className="rounded-lg border border-edge px-2.5 py-1 text-xs text-ink-2 transition hover:bg-hover"
            >
              修改参数后允许
            </button>
          ) : (
            <div className="space-y-2 rounded-lg border border-edge bg-canvas p-2.5">
              {Object.entries(schema.edited.properties).map(([key]) => (
                <label key={key} className="block text-xs text-ink-2">
                  <span className="font-mono text-ink-3">{key}</span>
                  {(schema.edited?.required ?? []).includes(key) ? (
                    <span className="ml-0.5 text-bad">*</span>
                  ) : null}
                  <input
                    type="text"
                    value={draft[key] ?? String(initialArgs?.[key] ?? "")}
                    onChange={(e) => setEditedField(key, e.target.value)}
                    className="mt-0.5 w-full rounded-lg border border-edge bg-panel px-2.5 py-1.5 font-mono text-[13px] text-ink focus:border-accent/50 focus:outline-none"
                  />
                </label>
              ))}
              <p className="text-[11px] text-ink-3">提交后整份替换工具入参（不是合并）</p>
            </div>
          )}
        </div>
      ) : null}

      {/* 单卡操作区（放弃作答 = cancelled，单卡操作；已决定后可撤销重选） */}
      <div className="mt-2.5 flex items-center gap-2">
        {decided ? (
          <button
            type="button"
            onClick={() => onChange({ decided: false })}
            className="rounded-lg border border-edge px-2.5 py-1 text-xs text-ink-3 transition hover:bg-hover"
          >
            撤销重选
          </button>
        ) : isClarify ? (
          <button
            type="button"
            onClick={() => onChange({ approved: false })}
            className="rounded-lg border border-edge-strong px-2.5 py-1 text-xs text-ink-2 transition hover:bg-hover"
          >
            放弃作答
          </button>
        ) : (
          <>
            <button
              type="button"
              onClick={() => onChange({ approved: false })}
              className="rounded-lg border border-edge-strong px-2.5 py-1 text-xs font-medium text-ink-2 transition hover:bg-hover"
            >
              拒绝
            </button>
            <button
              type="button"
              onClick={() => onChange({ approved: true })}
              className="rounded-lg bg-accent px-2.5 py-1 text-xs font-semibold text-canvas transition hover:brightness-110"
            >
              允许
            </button>
            <button
              type="button"
              onClick={() => onChange({ approved: false })}
              className="ml-auto rounded-lg px-2 py-1 text-[11px] text-ink-3 transition hover:bg-hover"
            >
              放弃作答
            </button>
          </>
        )}
        {decided && card?.approved === false ? (
          <span className="ml-auto font-mono text-[11px] text-ink-3">拒绝</span>
        ) : null}
        {decided && card?.approved ? (
          <span className="ml-auto font-mono text-[11px] text-accent">
            允许{card.editedArgs ? "（改参）" : ""}
          </span>
        ) : null}
      </div>
    </div>
  );
}
