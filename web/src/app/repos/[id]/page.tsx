"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { Suspense, useEffect, useRef, useState } from "react";
import { Chat, type ChatHandle } from "@/components/Chat";
import { Tour } from "@/components/Tour";
import { Notice, Spinner } from "@/components/ui";
import { api, shortSha } from "@/lib/api";
import type { RepoMeta } from "@/lib/types";

export default function RepoPage() {
  return (
    <Suspense fallback={<Spinner label="Loading…" />}>
      <RepoInner />
    </Suspense>
  );
}

function RepoInner() {
  const { id } = useParams<{ id: string }>();
  const [meta, setMeta] = useState<RepoMeta | null>(null);
  const [err, setErr] = useState("");
  const chat = useRef<ChatHandle>(null);

  useEffect(() => {
    api<RepoMeta[]>("/repos").then(
      (all) => {
        const m = all.find((r) => r.id === id);
        if (m) setMeta(m);
        else setErr("This repo isn't indexed (or was removed to save space). Index it again from the home page.");
      },
      (e: Error) => setErr(e.message),
    );
  }, [id]);

  if (err) return <Notice tone="danger">{err}</Notice>;
  if (!meta) return <Spinner label="Loading repo…" />;
  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-baseline gap-x-4 gap-y-1">
        <h1 className="text-2xl font-semibold">{meta.slug}</h1>
        <a
          href={`https://github.com/${meta.slug}/tree/${meta.sha}`}
          target="_blank"
          rel="noopener"
          className="font-mono text-sm text-muted hover:text-accent"
        >
          @ {shortSha(meta.sha)}
        </a>
        <span className="text-sm text-muted">
          {meta.files} files · {meta.chunks.toLocaleString()} code pieces
        </span>
        <Link href={`/repos/${id}/graph`} className="ml-auto text-sm font-medium text-accent hover:underline">
          Call-graph explorer →
        </Link>
      </div>
      <Tour repoId={id} slug={meta.slug} onAsk={(q) => chat.current?.ask(q)} />
      <Chat repoId={id} ref={chat} />
    </div>
  );
}
