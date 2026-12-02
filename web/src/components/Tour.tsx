"use client";

import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import type { Overview } from "@/lib/types";
import { Card, Notice, SectionTitle, Spinner } from "./ui";

/** The repo tour: generated once per commit by the API, cached there. */
export function Tour({ repoId, slug, onAsk }: { repoId: string; slug: string; onAsk: (q: string) => void }) {
  const [data, setData] = useState<Overview | null>(null);
  const [err, setErr] = useState("");

  useEffect(() => {
    let alive = true;
    api<Overview>(`/repos/${repoId}/overview`)
      .then((d) => alive && setData(d))
      .catch((e: Error) => alive && setErr(e.message));
    return () => {
      alive = false;
    };
  }, [repoId]);

  if (err) return <Card><Notice>Couldn&apos;t load the tour: {err}</Notice></Card>;
  if (!data) return <Card><Spinner label={`Writing a tour of ${slug}… (first time only, a few seconds)`} /></Card>;
  const t = data.tour;
  return (
    <Card>
      <h2 className="text-lg font-semibold">Tour of {slug}</h2>
      {t.summary && <p className="mt-1 text-[15px] leading-relaxed">{t.summary}</p>}
      {t.stack.length > 0 && (
        <div className="mt-3 flex flex-wrap gap-1.5">
          {t.stack.map((s) => (
            <span key={s} className="rounded-full border border-line px-2.5 py-0.5 text-xs">
              {s}
            </span>
          ))}
        </div>
      )}
      <div className="mt-2 grid gap-x-8 md:grid-cols-2">
        <div>
          {t.parts.length > 0 && (
            <>
              <SectionTitle>Main parts</SectionTitle>
              <ul className="space-y-1.5 text-sm">
                {t.parts.map((p) => (
                  <li key={p.path}>
                    <a href={p.url} target="_blank" rel="noopener" className="font-mono text-[13px] text-accent">
                      {p.path}
                    </a>{" "}
                    <span className="text-muted">— {p.purpose}</span>
                  </li>
                ))}
              </ul>
            </>
          )}
          {t.flow.length > 0 && (
            <>
              <SectionTitle>How it works</SectionTitle>
              <ol className="list-decimal space-y-1 pl-5 text-sm">
                {t.flow.map((s, i) => (
                  <li key={i}>{s}</li>
                ))}
              </ol>
            </>
          )}
        </div>
        <div>
          {t.start_here.length > 0 && (
            <>
              <SectionTitle>Read these first</SectionTitle>
              <ol className="list-decimal space-y-1.5 pl-5 text-sm">
                {t.start_here.map((p) => (
                  <li key={p.path}>
                    <a href={p.url} target="_blank" rel="noopener" className="font-mono text-[13px] text-accent">
                      {p.path}
                    </a>{" "}
                    <span className="text-muted">— {p.why}</span>
                  </li>
                ))}
              </ol>
            </>
          )}
          {t.questions.length > 0 && (
            <>
              <SectionTitle>Try asking</SectionTitle>
              <div className="flex flex-wrap gap-1.5">
                {t.questions.map((q) => (
                  <button
                    key={q}
                    type="button"
                    onClick={() => onAsk(q)}
                    className="rounded-full border border-line px-3 py-1 text-left text-xs hover:border-accent hover:text-accent"
                  >
                    {q}
                  </button>
                ))}
              </div>
            </>
          )}
        </div>
      </div>
      {data.notice && <div className="mt-3"><Notice>{data.notice}</Notice></div>}
    </Card>
  );
}
