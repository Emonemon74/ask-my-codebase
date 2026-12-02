"use client";

import Link from "next/link";
import type { Source } from "@/lib/types";

const CALLABLE = new Set(["function", "method", "class"]);

/** Search results behind an answer. `open` controls which ones are expanded (citations open them). */
export function Sources({
  sources,
  repoId,
  anchor,
  open,
  onToggle,
}: {
  sources: Source[];
  repoId: string;
  anchor: string; // unique per answer, so [3] in answer 2 jumps to answer 2's source 3
  open: Set<number>;
  onToggle: (n: number) => void;
}) {
  return (
    <div className="mt-3 space-y-1.5">
      <div className="text-xs font-semibold uppercase tracking-wider text-muted">Sources</div>
      {sources.map((s) => (
        <div key={s.n} id={`${anchor}-${s.n}`} className="rounded-lg border border-line bg-surface">
          <div className="flex items-center gap-2 px-3 py-2 text-sm">
            <button type="button" onClick={() => onToggle(s.n)} className="flex min-w-0 flex-1 items-baseline gap-2 text-left">
              <span className="text-muted">[{s.n}]</span>
              <span className="truncate font-mono text-[13px]">
                {s.path}:{s.start}-{s.end}
              </span>
              {s.name && <code className="truncate rounded bg-code px-1.5 text-xs">{s.name}</code>}
            </button>
            {s.name && CALLABLE.has(s.kind) && (
              <Link
                href={`/repos/${repoId}/graph?name=${encodeURIComponent(s.name)}&path=${encodeURIComponent(s.path)}`}
                className="shrink-0 text-xs text-accent hover:underline"
              >
                Who calls this?
              </Link>
            )}
            <a href={s.url} target="_blank" rel="noopener" className="shrink-0 text-xs text-accent hover:underline">
              GitHub ↗
            </a>
          </div>
          {open.has(s.n) && (
            <pre className="mx-3 mb-3 max-h-96 overflow-auto rounded-lg bg-code p-3 font-mono text-xs leading-relaxed">
              <code>{s.code}</code>
            </pre>
          )}
        </div>
      ))}
    </div>
  );
}
