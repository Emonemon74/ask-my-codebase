"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { Card, Notice, SectionTitle, Spinner } from "@/components/ui";
import { api, timeAgo } from "@/lib/api";
import type { ConversationSummary, ReviewSummary } from "@/lib/types";
import { loginHref, useMe } from "@/lib/useMe";

type Data = { conversations: ConversationSummary[]; reviews: ReviewSummary[] };

export default function HistoryPage() {
  const me = useMe();
  const [data, setData] = useState<Data | null>(null);
  const [err, setErr] = useState("");

  useEffect(() => {
    if (!me?.user) return;
    Promise.all([api<ConversationSummary[]>("/conversations"), api<ReviewSummary[]>("/reviews")]).then(
      ([conversations, reviews]) => setData({ conversations, reviews }),
      (e: Error) => setErr(e.message),
    );
  }, [me?.user]);

  async function remove(kind: "conversations" | "reviews", id: string) {
    if (!window.confirm("Delete this permanently?")) return;
    await api(`/${kind}/${id}`, { method: "DELETE" });
    setData((d) =>
      d && {
        conversations: kind === "conversations" ? d.conversations.filter((c) => c.id !== id) : d.conversations,
        reviews: kind === "reviews" ? d.reviews.filter((r) => r.id !== id) : d.reviews,
      },
    );
  }

  if (!me) return <Spinner label="Loading…" />;
  if (!me.user) {
    return (
      <Card className="max-w-lg">
        <p className="text-sm">Your saved conversations and PR reviews appear here once you sign in.</p>
        {me.login_enabled && (
          <a href={loginHref("/history")} className="mt-3 inline-block text-sm font-medium text-accent hover:underline">
            Sign in with GitHub →
          </a>
        )}
      </Card>
    );
  }
  if (err) return <Notice tone="danger">{err}</Notice>;
  if (!data) return <Spinner label="Loading your history…" />;

  return (
    <div className="space-y-6">
      <h1 className="text-2xl font-semibold">My history</h1>
      <div className="grid gap-6 lg:grid-cols-2">
        <Card>
          <SectionTitle>Conversations ({data.conversations.length})</SectionTitle>
          {data.conversations.length === 0 && <p className="text-sm text-muted">Ask a question on any repo page.</p>}
          <ul className="divide-y divide-line">
            {data.conversations.map((c) => (
              <li key={c.id} className="flex items-start gap-3 py-2.5">
                <Link href={`/repos/${c.repo_id}?c=${c.id}`} className="min-w-0 flex-1">
                  <div className="truncate text-sm font-medium hover:text-accent">{c.title}</div>
                  <div className="text-xs text-muted">
                    {c.repo_slug} · {timeAgo(c.updated_at)}
                    {c.shared ? " · shared" : ""}
                  </div>
                </Link>
                <button type="button" onClick={() => remove("conversations", c.id)} className="text-xs text-muted hover:text-danger">
                  Delete
                </button>
              </li>
            ))}
          </ul>
        </Card>
        <Card>
          <SectionTitle>PR reviews ({data.reviews.length})</SectionTitle>
          {data.reviews.length === 0 && (
            <p className="text-sm text-muted">
              <Link href="/review" className="text-accent hover:underline">Review a pull request</Link> to see it here.
            </p>
          )}
          <ul className="divide-y divide-line">
            {data.reviews.map((r) => (
              <li key={r.id} className="flex items-start gap-3 py-2.5">
                <Link href={`/reviews/${r.id}`} className="min-w-0 flex-1">
                  <div className="truncate text-sm font-medium hover:text-accent">{r.title}</div>
                  <div className="text-xs text-muted">
                    {r.changed} changed · {r.affected} affected · {r.tests} tests
                    {r.likely_broken ? ` · ${r.likely_broken} likely broken` : ""} · {timeAgo(r.created_at)}
                    {r.shared ? " · shared" : ""}
                  </div>
                </Link>
                <button type="button" onClick={() => remove("reviews", r.id)} className="text-xs text-muted hover:text-danger">
                  Delete
                </button>
              </li>
            ))}
          </ul>
        </Card>
      </div>
    </div>
  );
}
