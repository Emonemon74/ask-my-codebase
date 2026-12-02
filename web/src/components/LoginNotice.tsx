"use client";

import { useSearchParams } from "next/navigation";
import { Suspense } from "react";
import { Notice } from "./ui";

const WHY: Record<string, string> = {
  cancelled: "Sign-in was cancelled.",
  expired: "The sign-in took too long. Please try again.",
  state: "That sign-in link wasn't started from this browser, so it was refused. Please try again.",
  github: "GitHub didn't confirm the sign-in. Please try again.",
};

export function LoginNotice() {
  return (
    <Suspense fallback={null}>
      <Inner />
    </Suspense>
  );
}

function Inner() {
  const q = useSearchParams();
  if (q.get("login") !== "failed") return null;
  return <Notice tone="danger">{WHY[q.get("reason") ?? ""] ?? "Sign-in failed. Please try again."}</Notice>;
}
