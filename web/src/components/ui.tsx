"use client";

import { useState, type ReactNode } from "react";
import type { Risk } from "@/lib/types";

export function Card({ children, className = "" }: { children: ReactNode; className?: string }) {
  return <section className={`rounded-xl border border-line bg-surface p-5 ${className}`}>{children}</section>;
}

export function SectionTitle({ children }: { children: ReactNode }) {
  return <h3 className="mb-2 mt-5 text-xs font-semibold uppercase tracking-wider text-muted first:mt-0">{children}</h3>;
}

export function Spinner({ label }: { label?: string }) {
  return (
    <span className="inline-flex items-center gap-2 text-sm text-muted" role="status">
      <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-line border-t-accent" />
      {label}
    </span>
  );
}

export function Notice({ children, tone = "warn" }: { children: ReactNode; tone?: "warn" | "danger" }) {
  return <p className={`text-sm ${tone === "danger" ? "text-danger" : "text-warn"}`}>{children}</p>;
}

const riskStyle: Record<Risk["level"], string> = {
  high: "bg-red-100 text-red-900 dark:bg-red-950 dark:text-red-200",
  medium: "bg-amber-100 text-amber-900 dark:bg-amber-950 dark:text-amber-200",
  low: "bg-emerald-100 text-emerald-900 dark:bg-emerald-950 dark:text-emerald-200",
  none: "bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-300",
};

export function RiskBadge({ level }: { level: Risk["level"] }) {
  return (
    <span className={`mr-2 inline-block rounded-full px-2 py-0.5 text-[11px] font-semibold uppercase ${riskStyle[level]}`}>
      {level === "none" ? "docs only" : level}
    </span>
  );
}

export function CopyButton({ text, label = "Copy" }: { text: string; label?: string }) {
  const [done, setDone] = useState(false);
  return (
    <button
      type="button"
      className="rounded-md border border-line px-2.5 py-1 text-xs hover:bg-surface-2"
      onClick={async () => {
        await navigator.clipboard.writeText(text);
        setDone(true);
        setTimeout(() => setDone(false), 1500);
      }}
    >
      {done ? "Copied" : label}
    </button>
  );
}

export function Button({
  children,
  disabled,
  type = "submit",
  onClick,
  variant = "primary",
}: {
  children: ReactNode;
  disabled?: boolean;
  type?: "submit" | "button";
  onClick?: () => void;
  variant?: "primary" | "ghost";
}) {
  const style =
    variant === "primary"
      ? "bg-accent text-accent-ink hover:opacity-90"
      : "border border-line text-ink hover:bg-surface-2";
  return (
    <button
      type={type}
      disabled={disabled}
      onClick={onClick}
      className={`whitespace-nowrap rounded-lg px-4 py-2 text-sm font-semibold transition disabled:cursor-default disabled:opacity-50 ${style}`}
    >
      {children}
    </button>
  );
}

export function TextInput(props: React.InputHTMLAttributes<HTMLInputElement>) {
  return (
    <input
      {...props}
      className={`min-w-0 flex-1 rounded-lg border border-line bg-bg px-3 py-2 text-sm outline-none focus:ring-2 focus:ring-accent ${props.className ?? ""}`}
    />
  );
}
