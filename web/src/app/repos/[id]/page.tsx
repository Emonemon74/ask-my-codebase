"use client";

import Link from "next/link";
import { useParams, useRouter, useSearchParams } from "next/navigation";
import { Suspense, useEffect, useRef, useState } from "react";
import { Chat, type ChatHandle } from "@/components/Chat";
import { ShareButton } from "@/components/ShareButton";
import { Tour } from "@/components/Tour";
import { Notice, Spinner } from "@/components/ui";
import { api, shortSha } from "@/lib/api";
import type { Conversation, RepoMeta } from "@/lib/types";
import { useMe } from "@/lib/useMe";

export default function RepoPage() {
  return (
    <Suspense fallback={<Spinner label="Loading…" />}>
      <RepoInner />
    </Suspense>
  );
}

type Loaded = { key: string; conversation: Conversation | null; error?: string };

function RepoInner() {
  const { id } = useParams<{ id: string }>();
  const c = useSearchParams().get("c");
  const router = useRouter();
  const me = useMe();
  const [meta, setMeta] = useState<RepoMeta | null>(null);
  const [err, setErr] = useState("");
  const chat = useRef<ChatHandle>(null);
  // The conversation the chat is showing. When the chat starts a new one we only update the URL (no reload),
  // so a fresh `?c=` that equals this id must not reload and remount the chat mid-answer.
  const [active, setActive] = useState<string | null>(c);
  const [loaded, setLoaded] = useState<Loaded>({ key: "new", conversation: null });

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

  // Open a saved conversation from ?c= (signed-in users).
  useEffect(() => {
    if (!c || !me?.user || c === loaded.conversation?.id || (c === active && loaded.key !== "new")) return;
    let alive = true;
    api<Conversation>(`/conversations/${c}`).then(
      (conv) => {
        if (!alive) return;
        if (conv.repo_id !== id) {
          router.replace(`/repos/${conv.repo_id}?c=${conv.id}`); // opened on another repo's page
          return;
        }
        setLoaded({ key: conv.id, conversation: conv });
        setActive(conv.id);
      },
      (e: Error) => alive && setLoaded({ key: "missing", conversation: null, error: e.message }),
    );
    return () => {
      alive = false;
    };
  }, [c, me?.user, active, loaded, id, router]);

  function started(cid: string) {
    setActive(cid);
    window.history.replaceState(null, "", `/repos/${id}?c=${cid}`); // a reload or a shared tab resumes it
  }

  if (err) return <Notice tone="danger">{err}</Notice>;
  if (!meta) return <Spinner label="Loading repo…" />;
  const waitingForSaved = !!c && !!me?.user && c !== active && !loaded.error;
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
        <Link href={`/repos/${id}/health`} className="text-sm font-medium text-accent hover:underline">
          Code health →
        </Link>
      </div>
      <Tour repoId={id} slug={meta.slug} onAsk={(q) => chat.current?.ask(q)} />

      {me?.user && active && (
        <div className="flex flex-wrap items-center gap-3 text-sm">
          <span className="text-muted">Saved to your history.</span>
          <ShareButton kind="conversations" id={active} initialToken={loaded.conversation?.id === active ? loaded.conversation.share_token : null} />
          <Link href={`/repos/${id}`} onClick={() => { setActive(null); setLoaded({ key: `new-${Date.now()}`, conversation: null }); }} className="text-accent hover:underline">
            New conversation
          </Link>
        </div>
      )}
      {me && !me.user && me.login_enabled && (
        <p className="text-xs text-muted">Sign in with GitHub to keep your conversations and share them.</p>
      )}
      {loaded.error && <Notice>Couldn&apos;t open that conversation: {loaded.error}</Notice>}

      {waitingForSaved ? (
        <Spinner label="Opening your conversation…" />
      ) : (
        <Chat
          key={loaded.key}
          repoId={id}
          ref={chat}
          initial={loaded.conversation?.messages ?? []}
          conversationId={loaded.conversation?.id ?? null}
          onConversation={started}
        />
      )}
    </div>
  );
}
