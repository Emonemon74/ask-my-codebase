"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { Suspense, useEffect, useState } from "react";
import { ImpactReport } from "@/components/ImpactReport";
import { ShareButton } from "@/components/ShareButton";
import { Notice, Spinner } from "@/components/ui";
import { api, timeAgo } from "@/lib/api";
import type { SavedReview } from "@/lib/types";

export default function SavedReviewPage() {
  return (
    <Suspense fallback={<Spinner label="Loading…" />}>
      <Inner />
    </Suspense>
  );
}

function Inner() {
  const { id } = useParams<{ id: string }>();
  const [review, setReview] = useState<SavedReview | null>(null);
  const [err, setErr] = useState("");
  useEffect(() => {
    api<SavedReview>(`/reviews/${id}`).then(setReview, (e: Error) => setErr(e.message));
  }, [id]);

  if (err) return <Notice tone="danger">{err}</Notice>;
  if (!review) return <Spinner label="Loading review…" />;
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-3 text-sm">
        <Link href="/history" className="text-accent hover:underline">← My history</Link>
        <span className="text-muted">Saved {timeAgo(review.created_at)}</span>
        {review.pr_url && (
          <Link href={`/review?pr=${encodeURIComponent(review.pr_url)}`} className="text-accent hover:underline">
            Run again
          </Link>
        )}
        <span className="ml-auto">
          <ShareButton kind="reviews" id={review.id} initialToken={review.share_token} />
        </span>
      </div>
      <ImpactReport r={review.result} />
    </div>
  );
}
