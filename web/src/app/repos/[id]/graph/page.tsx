"use client";

import Link from "next/link";
import { useParams, useRouter, useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useState } from "react";
import { CallGraph, GraphSummary } from "@/components/CallGraph";
import { Card, Notice, SectionTitle, Spinner, TextInput } from "@/components/ui";
import { api, shortPath } from "@/lib/api";
import type { GraphRef, SymbolMatch, SymbolResult } from "@/lib/types";

export default function GraphPage() {
  return (
    <Suspense fallback={<Spinner label="Loading…" />}>
      <GraphExplorer />
    </Suspense>
  );
}

/** Load a function's call graph. Loading/error are derived from which request the stored result belongs to,
 *  so the effect only sets state from the request's callbacks. */
function useSymbolGraph(id: string, name: string, path: string) {
  const key = name ? `${id}|${name}|${path}` : "";
  const [state, setState] = useState<{ key: string; data?: SymbolResult; error?: string }>({ key: "" });
  useEffect(() => {
    if (!key) return;
    let alive = true;
    api<SymbolResult>(`/repos/${id}/symbol?name=${encodeURIComponent(name)}${path ? `&path=${encodeURIComponent(path)}` : ""}`).then(
      (data) => alive && setState({ key, data }),
      (e: Error) => alive && setState({ key, error: e.message }),
    );
    return () => {
      alive = false;
    };
  }, [key, id, name, path]);
  const current = state.key === key ? state : undefined;
  return { loading: !!key && !current, result: current?.data, error: current?.error };
}

/** Name search with autocomplete. Remounted (key) whenever the selected function changes. */
function SymbolSearch({ repoId, initial, onPick }: { repoId: string; initial: string; onPick: (m: SymbolMatch) => void }) {
  const [q, setQ] = useState(initial);
  const [found, setFound] = useState<{ q: string; items: SymbolMatch[] }>({ q: "", items: [] });
  useEffect(() => {
    if (q.trim().length < 2 || q === initial) return;
    const t = setTimeout(() => {
      api<SymbolMatch[]>(`/repos/${repoId}/symbols?q=${encodeURIComponent(q)}&limit=12`).then(
        (items) => setFound({ q, items }),
        () => setFound({ q, items: [] }),
      );
    }, 200);
    return () => clearTimeout(t);
  }, [q, repoId, initial]);
  const matches = found.q === q && q !== initial ? found.items : [];
  return (
    <div className="relative max-w-xl">
      <TextInput
        value={q}
        onChange={(e) => setQ(e.target.value)}
        placeholder="Type a function or class name, e.g. get_current_user"
        aria-label="Function name"
        autoFocus={!initial}
      />
      {matches.length > 0 && (
        <ul className="absolute z-10 mt-1 max-h-80 w-full overflow-auto rounded-lg border border-line bg-surface shadow-lg">
          {matches.map((m) => (
            <li key={m.path + m.name}>
              <button
                type="button"
                onClick={() => onPick(m)}
                className="flex w-full items-baseline gap-2 px-3 py-2 text-left text-sm hover:bg-surface-2"
              >
                <span className="font-mono">{m.name}</span>
                <span className="truncate text-xs text-muted">
                  {m.kind} · {shortPath(m.path, 3)}:{m.start}
                  {m.is_test ? " · test" : ""}
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** Search a function, see callers → it → callees, click any box to walk the graph. The URL keeps the
 *  current function, so the browser's back button walks back and links are shareable. */
function GraphExplorer() {
  const { id } = useParams<{ id: string }>();
  const params = useSearchParams();
  const router = useRouter();
  const name = params.get("name") ?? "";
  const path = params.get("path") ?? "";
  const { loading, result, error } = useSymbolGraph(id, name, path);

  const go = useCallback(
    (n: string, p: string) => router.push(`/repos/${id}/graph?name=${encodeURIComponent(n)}&path=${encodeURIComponent(p)}`),
    [id, router],
  );
  const pick = useCallback((r: GraphRef) => go(r.name, r.path), [go]);
  const d = result?.detail;

  return (
    <div className="space-y-5">
      <div className="flex items-baseline gap-4">
        <h1 className="text-2xl font-semibold">Call-graph explorer</h1>
        <Link href={`/repos/${id}`} className="text-sm text-accent hover:underline">
          ← Back to repo
        </Link>
      </div>

      <SymbolSearch key={name + path} repoId={id} initial={name} onPick={(m) => go(m.name, m.path)} />

      {!name && <p className="text-sm text-muted">Pick a function to see who calls it and what it calls. Click any box to move there.</p>}
      {loading && <Spinner label="Loading call graph…" />}
      {error && <Notice tone="danger">{error}</Notice>}

      {d && result && !loading && (
        <>
          <div>
            <h2 className="font-mono text-lg font-semibold">{d.symbol.name}</h2>
            <GraphSummary detail={d} />
            {result.matches.length > 1 && (
              <p className="mt-1 text-xs text-muted">
                Also defined in:{" "}
                {result.matches
                  .filter((m) => m.path !== d.symbol.path)
                  .slice(0, 5)
                  .map((m, k) => (
                    <span key={m.path}>
                      {k > 0 && ", "}
                      <button type="button" className="text-accent hover:underline" onClick={() => go(m.name, m.path)}>
                        {shortPath(m.path, 3)}
                      </button>
                    </span>
                  ))}
              </p>
            )}
          </div>
          <CallGraph detail={d} onPick={pick} height={520} />
          <div className="grid gap-4 md:grid-cols-2">
            <Card>
              <SectionTitle>If you change it ({d.impact.non_test} definitions could be affected)</SectionTitle>
              <ul className="space-y-1 text-sm">
                {d.impact.items
                  .filter((x) => !x.is_test)
                  .slice(0, 15)
                  .map((x) => (
                    <li key={x.path + x.name}>
                      <button type="button" onClick={() => pick(x)} className="font-mono text-accent hover:underline">
                        {x.name}
                      </button>{" "}
                      <span className="text-xs text-muted">
                        {shortPath(x.path, 3)} · {x.depth} level{x.depth === 1 ? "" : "s"} away
                      </span>
                    </li>
                  ))}
                {d.impact.non_test === 0 && <li className="text-muted">Nothing else in the repo depends on it.</li>}
              </ul>
            </Card>
            <Card>
              <SectionTitle>Tests that exercise it ({d.tested_by.length})</SectionTitle>
              <ul className="space-y-1 text-sm">
                {d.tested_by.slice(0, 15).map((x) => (
                  <li key={x.path + x.name}>
                    <a href={x.url} target="_blank" rel="noopener" className="font-mono text-accent hover:underline">
                      {x.name}
                    </a>{" "}
                    <span className="text-xs text-muted">{shortPath(x.path, 3)}</span>
                  </li>
                ))}
                {d.tested_by.length === 0 && <li className="text-muted">No test calls it directly.</li>}
              </ul>
            </Card>
          </div>
        </>
      )}
    </div>
  );
}
