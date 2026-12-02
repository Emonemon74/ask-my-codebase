"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";
import { api } from "@/lib/api";
import type { Job } from "@/lib/types";
import { Button, Notice, TextInput } from "./ui";

const STEP: Record<string, string> = {
  queued: "Waiting for a free indexing slot…",
  downloading: "Downloading the repo…",
  chunking: "Splitting code into functions…",
  embedding: "Understanding the code…",
};

/** Paste a GitHub URL → index it (with live progress) → open the repo page. */
export function IndexRepoForm() {
  const router = useRouter();
  const [url, setUrl] = useState("");
  const [job, setJob] = useState<Job | null>(null);
  const [err, setErr] = useState("");
  const busy = job !== null && job.status !== "error";

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setErr("");
    try {
      let j = await api<Job>("/repos", { method: "POST", json: { url } });
      setJob(j);
      while (j.status !== "ready" && j.status !== "error") {
        await new Promise((r) => setTimeout(r, 1000));
        j = await api<Job>(`/repos/${j.id}/status`);
        setJob(j);
      }
      if (j.status === "error") throw new Error(j.message);
      router.push(`/repos/${j.id}`);
    } catch (e) {
      setErr((e as Error).message);
      setJob(null);
    }
  }

  const pct = job?.total ? Math.round((100 * job.done) / job.total) : job?.status === "downloading" ? 5 : 10;
  return (
    <form onSubmit={submit} className="space-y-2">
      <div className="flex gap-2">
        <TextInput
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          placeholder="https://github.com/owner/repo"
          aria-label="GitHub repository URL"
          required
          disabled={busy}
        />
        <Button disabled={busy}>{busy ? "Indexing…" : "Index repo"}</Button>
      </div>
      {busy && job && (
        <div>
          <div className="h-1.5 overflow-hidden rounded-full bg-line">
            <div className="h-full bg-accent transition-all" style={{ width: `${pct}%` }} />
          </div>
          <p className="mt-1 text-xs text-muted">
            {STEP[job.status] ?? job.status}
            {job.status === "embedding" && job.total ? ` ${job.done}/${job.total} pieces` : ""}
          </p>
        </div>
      )}
      {err && <Notice tone="danger">{err}</Notice>}
    </form>
  );
}
