"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { Suspense, useEffect, useState } from "react";
import { Card, Notice, SectionTitle, Spinner } from "@/components/ui";
import { api } from "@/lib/api";
import type { HealthItem, HealthReport } from "@/lib/types";

export default function HealthPage() {
  return (
    <Suspense fallback={<Spinner label="Loading…" />}>
      <Health />
    </Suspense>
  );
}

function Health() {
  const { id } = useParams<{ id: string }>();
  const [state, setState] = useState<{ id: string; data?: HealthReport; error?: string }>({ id: "" });
  useEffect(() => {
    let alive = true;
    api<HealthReport>(`/repos/${id}/health`).then(
      (data) => alive && setState({ id, data }),
      (e: Error) => alive && setState({ id, error: e.message }),
    );
    return () => {
      alive = false;
    };
  }, [id]);
  const current = state.id === id ? state : undefined;
  const r = current?.data;

  return (
    <div className="space-y-5">
      <div className="flex items-baseline gap-4">
        <h1 className="text-2xl font-semibold">Code health</h1>
        <Link href={`/repos/${id}`} className="text-sm text-accent hover:underline">
          ← Back to repo
        </Link>
      </div>
      {!current && <Spinner label="Reading the call graph…" />}
      {current?.error && <Notice tone="danger">{current.error}</Notice>}
      {r && (
        <>
          <p className="text-sm text-muted">
            {r.repo.slug} · {r.summary.definitions} definitions in {r.summary.files} files. {r.notes}
          </p>
          <div className="grid gap-3 sm:grid-cols-2">
            {(
              [
                [r.summary.unused_private, "private definitions look unused"],
                [r.summary.unused_public, "public ones have no caller in the repo"],
              ] as const
            ).map(([n, label]) => (
              <div key={label} className="rounded-lg bg-surface-2 p-3">
                <div className="text-2xl font-semibold">{n}</div>
                <div className="text-xs text-muted">{label}</div>
              </div>
            ))}
          </div>
          <List title="Hotspots: most callers, so a change spreads furthest" items={r.hotspots} extra={(x) => `${x.callers} callers in ${x.caller_files} files`} />
          <List title="Possibly unused (private)" items={r.unused} extra={(x) => `${x.lines} lines`} empty="Nothing private looks unused." />
          <List
            title="No caller in the repo (public: may be API used from outside)"
            items={r.unused_public}
            extra={(x) => `${x.lines} lines`}
            empty="Every public definition has a caller."
          />
          <Card>
            <SectionTitle>Untested code</SectionTitle>
            <p className="text-sm text-muted">
              Which functions no test runs comes from real coverage, not from the call graph: measured on this project,
              74% of the functions the call graph alone called &quot;untested&quot; were in fact run by tests (through routes, the
              CLI and runtime wiring it can&apos;t follow). Locally:{" "}
              <code className="rounded bg-code px-1.5 font-mono text-xs">pytest --cov=&lt;package&gt; && amc health --coverage .coverage</code>
            </p>
          </Card>
        </>
      )}
    </div>
  );
}

function List({ title, items, extra, empty }: { title: string; items: HealthItem[]; extra: (x: HealthItem) => string; empty?: string }) {
  return (
    <Card>
      <SectionTitle>{title}</SectionTitle>
      {items.length === 0 ? (
        <p className="text-sm text-muted">{empty}</p>
      ) : (
        <ul className="space-y-1 text-sm">
          {items.slice(0, 25).map((x) => (
            <li key={x.path + x.name + x.start}>
              <a href={x.url} target="_blank" rel="noopener" className="font-mono text-accent hover:underline">
                {x.name}
              </a>{" "}
              <span className="text-xs text-muted">
                {x.path}:{x.start} · {extra(x)}
              </span>
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}
