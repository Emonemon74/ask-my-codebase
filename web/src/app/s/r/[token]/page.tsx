"use client";

import { useParams } from "next/navigation";
import { Suspense, useEffect, useState } from "react";
import { ImpactReport } from "@/components/ImpactReport";
import { Notice, Spinner } from "@/components/ui";
import { api, timeAgo } from "@/lib/api";
import type { SharedReview } from "@/lib/types";

export default function SharedReviewPage() {
  return (
    <Suspense fallback={<Spinner label="Loading…" />}>
      <Inner />
    </Suspense>
  );
}

function Inner() {
  const { token } = useParams<{ token: string }>();
  const [review, setReview] = useState<SharedReview | null>(null);
  const [err, setErr] = useState("");
  useEffect(() => {
    api<SharedReview>(`/shared/r/${token}`).then(setReview, (e: Error) => setErr(e.message));
  }, [token]);

  if (err) return <Notice tone="danger">{err}</Notice>;
  if (!review) return <Spinner label="Loading…" />;
  return (
    <div className="space-y-4">
      <p className="text-xs uppercase tracking-wider text-muted">
        Shared PR review{review.owner ? ` by ${review.owner}` : ""} · {timeAgo(review.created_at)} · read-only
      </p>
      <ImpactReport r={review.result} />
    </div>
  );
}
