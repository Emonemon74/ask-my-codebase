"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { Suspense, useEffect, useState } from "react";
import { MessageView } from "@/components/MessageView";
import { Notice, Spinner } from "@/components/ui";
import { api, timeAgo } from "@/lib/api";
import type { SharedConversation } from "@/lib/types";

export default function SharedConversationPage() {
  return (
    <Suspense fallback={<Spinner label="Loading…" />}>
      <Inner />
    </Suspense>
  );
}

function Inner() {
  const { token } = useParams<{ token: string }>();
  const [conv, setConv] = useState<SharedConversation | null>(null);
  const [err, setErr] = useState("");
  useEffect(() => {
    api<SharedConversation>(`/shared/c/${token}`).then(setConv, (e: Error) => setErr(e.message));
  }, [token]);

  if (err) return <Notice tone="danger">{err}</Notice>;
  if (!conv) return <Spinner label="Loading…" />;
  return (
    <div className="space-y-6">
      <div>
        <p className="text-xs uppercase tracking-wider text-muted">
          Shared conversation{conv.owner ? ` by ${conv.owner}` : ""} · {timeAgo(conv.updated_at)}
        </p>
        <h1 className="mt-1 text-2xl font-semibold">{conv.title}</h1>
        <p className="text-sm text-muted">
          About{" "}
          <Link href={`/repos/${conv.repo_id}`} className="text-accent hover:underline">
            {conv.repo_slug}
          </Link>{" "}
          · read-only
        </p>
      </div>
      <div className="space-y-8">
        {conv.messages.map((m, i) => (
          <MessageView
            key={i}
            repoId={conv.repo_id}
            anchor={`s${i}-src`}
            m={{ ...m, firstMs: m.first_token_ms, totalMs: m.total_ms, phase: "done" }}
          />
        ))}
      </div>
    </div>
  );
}
