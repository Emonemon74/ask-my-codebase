"use client";

import Link from "next/link";
import { useEffect, useImperativeHandle, useRef, useState, type Ref } from "react";
import { askStream } from "@/lib/api";
import type { ChatTurn, GraphDetail, Source } from "@/lib/types";
import { CallGraph, GraphSummary } from "./CallGraph";
import { Markdown } from "./Markdown";
import { Sources } from "./Sources";
import { Button, Notice, Spinner, TextInput } from "./ui";

type Msg = {
  question: string;
  answer: string;
  sources: Source[];
  graph: GraphDetail[];
  notice: string;
  phase: "searching" | "writing" | "done";
  firstMs?: number | null;
  totalMs?: number;
  model?: string | null;
};

export type ChatHandle = { ask: (question: string) => void };

/** Streaming Q&A about one repo. The parent can call ref.ask() (the tour's suggested questions do). */
export function Chat({ repoId, ref }: { repoId: string; ref?: Ref<ChatHandle> }) {
  const [msgs, setMsgs] = useState<Msg[]>([]);
  const [input, setInput] = useState("");
  const [open, setOpen] = useState<Record<number, Set<number>>>({});
  const busy = msgs.length > 0 && msgs[msgs.length - 1].phase !== "done";
  const abortRef = useRef<AbortController | null>(null);
  const bottomRef = useRef<HTMLDivElement>(null);

  const update = (i: number, patch: Partial<Msg> | ((m: Msg) => Partial<Msg>)) =>
    setMsgs((all) => all.map((m, k) => (k === i ? { ...m, ...(typeof patch === "function" ? patch(m) : patch) } : m)));

  async function ask(question: string) {
    if (!question.trim() || busy) return;
    const history: ChatTurn[] = msgs
      .filter((m) => m.answer)
      .flatMap((m) => [
        { role: "user" as const, content: m.question },
        { role: "assistant" as const, content: m.answer },
      ]);
    const i = msgs.length;
    setMsgs((all) => [...all, { question, answer: "", sources: [], graph: [], notice: "", phase: "searching" }]);
    setInput("");
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    try {
      await askStream(
        { repo: repoId, question, history: history.slice(-12) },
        {
          onMeta: (m) => update(i, { sources: m.sources, graph: m.graph, phase: "writing" }),
          onToken: (t) => update(i, (m) => ({ answer: m.answer + t })),
          onDone: (d) => update(i, { answer: d.answer, phase: "done", firstMs: d.first_token_ms, totalMs: d.total_ms, model: d.model }),
          onError: (e) => update(i, (m) => ({ notice: e.notice, answer: e.partial ? m.answer : "", phase: e.partial ? m.phase : "done" })),
        },
        ctrl.signal,
      );
      update(i, { phase: "done" });
    } catch (e) {
      const stopped = (e as Error).name === "AbortError";
      update(i, { phase: "done", notice: stopped ? "Stopped." : (e as Error).message });
    }
  }

  useImperativeHandle(ref, () => ({ ask: (q: string) => void ask(q) }));

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [msgs.length]);

  function cite(i: number, n: number) {
    setOpen((o) => ({ ...o, [i]: new Set(o[i] ?? []).add(n) }));
    setTimeout(() => document.getElementById(`a${i}-src-${n}`)?.scrollIntoView({ behavior: "smooth", block: "center" }), 50);
  }
  function toggle(i: number, n: number) {
    setOpen((o) => {
      const s = new Set(o[i] ?? []);
      if (s.has(n)) s.delete(n);
      else s.add(n);
      return { ...o, [i]: s };
    });
  }

  return (
    <div>
      <div className="space-y-8">
        {msgs.map((m, i) => (
          <article key={i}>
            <p className="font-semibold">
              <span className="font-normal text-muted">You: </span>
              {m.question}
            </p>
            <div className="mt-2">
              {m.phase === "searching" && <Spinner label="Searching the code…" />}
              {m.phase === "writing" && !m.answer && <Spinner label="Writing the answer…" />}
              {m.answer && <Markdown text={m.answer} onCite={(n) => cite(i, n)} />}
              {m.notice && <Notice>{m.notice}</Notice>}
              {m.phase === "done" && m.firstMs != null && (
                <p className="mt-1 text-xs text-muted">
                  First words in {(m.firstMs / 1000).toFixed(1)} s · full answer in {((m.totalMs ?? 0) / 1000).toFixed(1)} s
                  {m.model ? ` · ${m.model}` : ""}
                </p>
              )}
            </div>
            {m.graph.map((g) => (
              <div key={g.symbol.path + g.symbol.name} className="mt-4 space-y-2">
                <div className="flex items-baseline justify-between gap-2">
                  <h4 className="text-sm font-semibold">
                    Call graph: <code className="font-mono">{g.symbol.name}</code>
                  </h4>
                  <Link
                    className="text-xs text-accent hover:underline"
                    href={`/repos/${repoId}/graph?name=${encodeURIComponent(g.symbol.name)}&path=${encodeURIComponent(g.symbol.path)}`}
                  >
                    Explore →
                  </Link>
                </div>
                <GraphSummary detail={g} />
                <CallGraph detail={g} height={320} />
              </div>
            ))}
            {m.sources.length > 0 && (
              <Sources sources={m.sources} repoId={repoId} anchor={`a${i}-src`} open={open[i] ?? new Set()} onToggle={(n) => toggle(i, n)} />
            )}
          </article>
        ))}
      </div>
      <div ref={bottomRef} />
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void ask(input);
        }}
        className="sticky bottom-0 mt-6 flex gap-2 border-t border-line bg-bg py-3"
      >
        <TextInput
          value={input}
          onChange={(e) => setInput(e.target.value)}
          placeholder="Ask about this codebase…  e.g. “Where is the login checked?”"
          maxLength={1000}
          aria-label="Question"
        />
        {busy ? (
          <Button type="button" variant="ghost" onClick={() => abortRef.current?.abort()}>
            Stop
          </Button>
        ) : (
          <Button disabled={!input.trim()}>Ask</Button>
        )}
      </form>
    </div>
  );
}
