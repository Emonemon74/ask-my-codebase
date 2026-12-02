"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { api, shortSha } from "@/lib/api";
import type { RepoMeta } from "@/lib/types";
import { Notice, Spinner } from "./ui";

export function RepoList() {
  const [repos, setRepos] = useState<RepoMeta[] | null>(null);
  const [err, setErr] = useState("");
  useEffect(() => {
    api<RepoMeta[]>("/repos").then(setRepos, (e: Error) => setErr(e.message));
  }, []);

  if (err) return <Notice tone="danger">Couldn&apos;t reach the API: {err}</Notice>;
  if (!repos) return <Spinner label="Loading repos…" />;
  if (!repos.length) return <p className="text-sm text-muted">No repos indexed yet. Paste one above.</p>;

  // The same repo can be indexed at several commits (e.g. PR heads). The API lists newest first, so the
  // first entry per repo is its latest index; older commits are shown as small links on the same card.
  const groups = new Map<string, RepoMeta[]>();
  for (const r of repos) groups.set(r.slug, [...(groups.get(r.slug) ?? []), r]);

  return (
    <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
      {[...groups.values()].map(([latest, ...older]) => (
        <div key={latest.slug} className="group rounded-xl border border-line bg-surface p-4 transition hover:border-accent">
          <Link href={`/repos/${latest.id}`} className="block">
            <div className="truncate font-semibold group-hover:text-accent">{latest.slug}</div>
            <div className="mt-1 font-mono text-xs text-muted">@ {shortSha(latest.sha)}</div>
            <div className="mt-3 flex gap-3 text-xs text-muted">
              <span>{latest.files} files</span>
              <span>{latest.chunks.toLocaleString()} code pieces</span>
            </div>
          </Link>
          {older.length > 0 && (
            <div className="mt-2 flex flex-wrap items-center gap-1.5 border-t border-line pt-2 text-xs text-muted">
              <span>Other commits:</span>
              {older.map((o) => (
                <Link key={o.id} href={`/repos/${o.id}`} className="font-mono text-accent hover:underline">
                  {shortSha(o.sha)}
                </Link>
              ))}
            </div>
          )}
        </div>
      ))}
    </div>
  );
}
