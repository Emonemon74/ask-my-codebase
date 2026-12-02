"use client";

import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useEffect, useState } from "react";
import Link from "next/link";
import { ImpactReport } from "@/components/ImpactReport";
import { ShareButton } from "@/components/ShareButton";
import { Button, Notice, Spinner, TextInput } from "@/components/ui";
import { apiWithStatus } from "@/lib/api";
import type { ImpactPending, ImpactResult } from "@/lib/types";

export default function ReviewPage() {
  return (
    <Suspense fallback={<Spinner label="Loading…" />}>
      <Review />
    </Suspense>
  );
}

const STEP: Record<string, string> = {
  queued: "Waiting for a free indexing slot…",
  downloading: "Downloading the PR's code…",
  chunking: "Splitting code into functions…",
  embedding: "Understanding the code…",
};

/** Paste a PR link → what it could break and which tests to run. ?pr=<url> makes results shareable. */
function Review() {
  const params = useSearchParams();
  const router = useRouter();
  const pr = params.get("pr") ?? "";
  const [url, setUrl] = useState(pr);
  const [status, setStatus] = useState("");
  const [result, setResult] = useState<ImpactResult | null>(null);
  const [err, setErr] = useState("");

  useEffect(() => {
    if (!pr) return;
    let alive = true;
    (async () => {
      setResult(null);
      setErr("");
      setStatus("Reading the pull request…");
      try {
        for (let tries = 0; tries < 300 && alive; tries++) {
          const { status, data } = await apiWithStatus<ImpactResult | ImpactPending>("/impact", { pr_url: pr });
          if (status === 202) {
            const j = (data as ImpactPending).job;
            setStatus(`${STEP[j.status] ?? "Indexing…"}${j.status === "embedding" && j.total ? ` ${j.done}/${j.total}` : ""}`);
            await new Promise((r) => setTimeout(r, 1500));
            continue;
          }
          if (alive) setResult(data as ImpactResult);
          return;
        }
        throw new Error("Indexing is taking too long, please try again later.");
      } catch (e) {
        if (alive) setErr((e as Error).message);
      } finally {
        if (alive) setStatus("");
      }
    })();
    return () => {
      alive = false;
    };
  }, [pr]);

  return (
    <div className="space-y-6">
      <section className="max-w-3xl">
        <h1 className="text-2xl font-semibold">Review a pull request</h1>
        <p className="mt-1 text-sm text-muted">
          Which functions it changes, which callers could break, which tests to run, and a short review. The lists come from
          the call graph; the AI only explains them.
        </p>
        <form
          className="mt-4 flex gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            router.push(`/review?pr=${encodeURIComponent(url.trim())}`);
          }}
        >
          <TextInput
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            placeholder="https://github.com/owner/repo/pull/123"
            aria-label="Pull request URL"
            required
          />
          <Button disabled={!!status}>Analyse PR</Button>
        </form>
      </section>
      {status && <Spinner label={status} />}
      {err && <Notice tone="danger">{err}</Notice>}
      {result?.review_id && (
        <div className="flex flex-wrap items-center gap-3 text-sm">
          <span className="text-muted">
            Saved to <Link href="/history" className="text-accent hover:underline">your history</Link>.
          </span>
          <ShareButton kind="reviews" id={result.review_id} />
        </div>
      )}
      {result && <ImpactReport r={result} />}
    </div>
  );
}
