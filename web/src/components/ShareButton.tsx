"use client";

import { useState } from "react";
import { api } from "@/lib/api";
import { CopyButton } from "./ui";

/** Create / show / revoke a read-only link for a saved conversation or review. */
export function ShareButton({
  kind,
  id,
  initialToken = null,
}: {
  kind: "conversations" | "reviews";
  id: string;
  initialToken?: string | null;
}) {
  const [token, setToken] = useState<string | null>(initialToken);
  const [busy, setBusy] = useState(false);
  const path = kind === "conversations" ? "c" : "r";
  const origin = typeof window === "undefined" ? "" : window.location.origin; // no window during server rendering
  const url = token ? `${origin}/s/${path}/${token}` : "";

  async function share() {
    setBusy(true);
    try {
      setToken((await api<{ token: string }>(`/${kind}/${id}/share`, { method: "POST" })).token);
    } finally {
      setBusy(false);
    }
  }
  async function stop() {
    setBusy(true);
    try {
      await api(`/${kind}/${id}/share`, { method: "DELETE" });
      setToken(null);
    } finally {
      setBusy(false);
    }
  }

  if (!token) {
    return (
      <button type="button" disabled={busy} onClick={share} className="rounded-md border border-line px-2.5 py-1 text-xs hover:bg-surface-2">
        Share link
      </button>
    );
  }
  return (
    <span className="inline-flex flex-wrap items-center gap-2 text-xs">
      <code className="max-w-[18rem] truncate rounded bg-code px-2 py-1">{url}</code>
      <CopyButton text={url} />
      <button type="button" disabled={busy} onClick={stop} className="text-muted hover:text-danger">
        Stop sharing
      </button>
    </span>
  );
}
