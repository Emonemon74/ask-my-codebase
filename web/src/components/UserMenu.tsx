"use client";

import Link from "next/link";
import { usePathname, useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";
import { api } from "@/lib/api";
import { loginHref, useMe } from "@/lib/useMe";

export function UserMenu() {
  return (
    <Suspense fallback={null}>
      <Menu />
    </Suspense>
  );
}

function Menu() {
  const me = useMe();
  const path = usePathname();
  const query = useSearchParams().toString();
  const [open, setOpen] = useState(false);

  if (!me || !me.login_enabled) return null; // loading, or sign-in not configured on this server
  if (!me.user) {
    return (
      <a
        href={loginHref(query ? `${path}?${query}` : path)}
        className="rounded-lg border border-line px-3 py-1.5 text-sm font-medium hover:bg-surface-2"
      >
        Sign in with GitHub
      </a>
    );
  }
  const u = me.user;
  return (
    <div className="relative">
      <button
        type="button"
        onClick={() => setOpen(!open)}
        className="flex items-center gap-2 rounded-lg px-2 py-1 text-sm hover:bg-surface-2"
        aria-expanded={open}
      >
        {u.avatar_url && (
          // eslint-disable-next-line @next/next/no-img-element -- small external avatar, no optimisation needed
          <img src={u.avatar_url} alt="" className="h-6 w-6 rounded-full" />
        )}
        {u.login}
      </button>
      {open && (
        <div className="absolute right-0 z-20 mt-1 w-44 rounded-lg border border-line bg-surface py-1 text-sm shadow-lg">
          <Link href="/history" onClick={() => setOpen(false)} className="block px-3 py-2 hover:bg-surface-2">
            My history
          </Link>
          <button
            type="button"
            onClick={async () => {
              await api("/auth/logout", { method: "POST" });
              // A full reload on purpose: every component that cached "who is signed in" starts fresh.
              // eslint-disable-next-line @next/next/no-location-assign-relative-destination
              window.location.href = "/";
            }}
            className="block w-full px-3 py-2 text-left hover:bg-surface-2"
          >
            Sign out
          </button>
        </div>
      )}
    </div>
  );
}
