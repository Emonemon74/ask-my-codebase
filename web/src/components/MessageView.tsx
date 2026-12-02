"use client";

import Link from "next/link";
import { useState } from "react";
import type { GraphDetail, Source } from "@/lib/types";
import { CallGraph, GraphSummary } from "./CallGraph";
import { Markdown } from "./Markdown";
import { Sources } from "./Sources";
import { Notice, Spinner } from "./ui";

export type MessageData = {
  question: string;
  answer: string;
  sources: Source[];
  graph: GraphDetail[];
  notice?: string;
  phase?: "searching" | "writing" | "done";
  firstMs?: number | null;
  totalMs?: number | null;
  model?: string | null;
};

/** One question + answer with its call graphs and sources. Used live (Chat) and read-only (shared pages). */
export function MessageView({ m, repoId, anchor }: { m: MessageData; repoId: string; anchor: string }) {
  const [open, setOpen] = useState<Set<number>>(new Set());
  const phase = m.phase ?? "done";

  function cite(n: number) {
    setOpen((o) => new Set(o).add(n));
    setTimeout(() => document.getElementById(`${anchor}-${n}`)?.scrollIntoView({ behavior: "smooth", block: "center" }), 50);
  }
  function toggle(n: number) {
    setOpen((o) => {
      const s = new Set(o);
      if (s.has(n)) s.delete(n);
      else s.add(n);
      return s;
    });
  }

  return (
    <article>
      <p className="font-semibold">
        <span className="font-normal text-muted">Q: </span>
        {m.question}
      </p>
      <div className="mt-2">
        {phase === "searching" && <Spinner label="Searching the code…" />}
        {phase === "writing" && !m.answer && <Spinner label="Writing the answer…" />}
        {m.answer && <Markdown text={m.answer} onCite={cite} />}
        {m.notice && <Notice>{m.notice}</Notice>}
        {phase === "done" && m.firstMs != null && (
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
      {m.sources.length > 0 && <Sources sources={m.sources} repoId={repoId} anchor={anchor} open={open} onToggle={toggle} />}
    </article>
  );
}
