"use client";

import { useEffect, useState } from "react";
import { api } from "./api";
import type { Me } from "./types";

/** Who is signed in. `null` while loading. */
export function useMe(): Me | null {
  const [me, setMe] = useState<Me | null>(null);
  useEffect(() => {
    let alive = true;
    api<Me>("/auth/me").then(
      (m) => alive && setMe(m),
      () => alive && setMe({ user: null, login_enabled: false }),
    );
    return () => {
      alive = false;
    };
  }, []);
  return me;
}

/** Where "Sign in with GitHub" goes: the API starts the OAuth flow and comes back to `next`. */
export const loginHref = (next: string) => `/api/auth/github/login?next=${encodeURIComponent(next)}`;
