"use client";

import { useState } from "react";
import { shortPath, shortSha } from "@/lib/api";
import type { ImpactResult } from "@/lib/types";
import { Markdown } from "./Markdown";
import { Card, CopyButton, Notice, RiskBadge, SectionTitle } from "./ui";

function testCommand(r: ImpactResult): string {
  const py = r.tests.filter((t) => t.framework === "pytest").map((t) => t.id);
  const other = r.tests.filter((t) => t.framework !== "pytest").map((t) => t.id);
  return [py.length ? `pytest ${py.join(" ")}` : "", ...other].filter(Boolean).join("\n");
}

const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;

export function ImpactReport({ r }: { r: ImpactResult }) {
  const [showAll, setShowAll] = useState(false);
  const s = r.summary;
  const affected = showAll ? r.affected : r.affected.slice(0, 12);
  const cmd = testCommand(r);
  return (
    <div className="space-y-4">
      <Card>
        {r.pr && (
          <h2 className="text-lg font-semibold">
            {r.pr.title}{" "}
            <span className="text-sm font-normal text-muted">
              #{r.pr.number} · {r.repo?.slug} @ {shortSha(r.pr.head_sha)} · {r.pr.state}
            </span>
          </h2>
        )}
        <div className="mt-3 grid grid-cols-2 gap-3 sm:grid-cols-4">
          {[
            [s.changed_symbols, "functions changed"],
            [s.affected, "could be affected"],
            [s.affected_confident, "high-confidence"],
            [s.tests, "tests to run"],
          ].map(([n, label]) => (
            <div key={label as string} className="rounded-lg bg-surface-2 p-3">
              <div className="text-2xl font-semibold">{n}</div>
              <div className="text-xs text-muted">{label}</div>
            </div>
          ))}
        </div>
        {r.removed_still_called.map((b) => (
          <p key={b.name} className="mt-3 rounded-lg border border-danger/40 bg-danger/5 p-3 text-sm">
            <strong className="text-danger">Likely broken:</strong> <code className="font-mono">{b.name}</code> was removed but
            is still called at{" "}
            {b.uses.slice(0, 5).map((u, k) => (
              <span key={u.path + u.line}>
                {k > 0 && ", "}
                <a href={u.url} target="_blank" rel="noopener" className="font-mono text-accent">
                  {u.path}:{u.line}
                </a>
              </span>
            ))}
          </p>
        ))}
        {(r.docs_drift ?? []).map((d) => (
          <p key={d.name} className="mt-3 rounded-lg border border-line p-3 text-sm">
            <strong>Docs still mention</strong> <code className="font-mono">{d.name}</code>, deleted in this change:{" "}
            {d.mentions.slice(0, 5).map((m, k) => (
              <span key={m.path + m.line}>
                {k > 0 && ", "}
                <a href={m.url} target="_blank" rel="noopener" className="font-mono text-accent" title={m.text}>
                  {m.path}:{m.line}
                </a>
              </span>
            ))}
          </p>
        ))}
        {(r.signature_changes ?? []).map((sc) => {
          const parts = sc.name.split(".");
          // how it's called: a constructor shows as `Vault(...)`, not `__init__(...)`
          const short = parts.at(-1) === "__init__" && parts.length > 1 ? parts.at(-2) : parts.at(-1);
          return (
            <div
              key={sc.path + sc.name}
              className={`mt-3 rounded-lg border p-3 text-sm ${sc.broken_calls.length ? "border-danger/40 bg-danger/5" : "border-line"}`}
            >
              <p>
                <strong className={sc.broken_calls.length ? "text-danger" : ""}>Signature changed:</strong>{" "}
                <code className="font-mono">
                  {short}
                  {sc.old}
                </code>{" "}
                →{" "}
                <code className="font-mono">
                  {short}
                  {sc.new}
                </code>
                {sc.changes.length > 0 && <span className="text-muted"> · {sc.changes.join("; ")}</span>}
              </p>
              {sc.broken_calls.map((b) => (
                <p key={b.path + b.line} className="mt-1">
                  <strong className="text-danger">Likely broken call:</strong>{" "}
                  <a href={b.url} target="_blank" rel="noopener" className="font-mono text-accent">
                    {b.path}:{b.line}
                  </a>{" "}
                  in <code className="font-mono">{b.caller}</code>: {b.reason}
                </p>
              ))}
              {!sc.broken_calls.length && (
                <p className="mt-1 text-xs text-muted">{sc.skipped ?? `All ${sc.checked_calls} checked calls still fit.`}</p>
              )}
            </div>
          );
        })}
        {r.review && (
          <div className="mt-4 border-t border-line pt-4">
            <Markdown text={r.review} />
          </div>
        )}
        {r.notice && <div className="mt-3"><Notice>{r.notice}</Notice></div>}
      </Card>

      {r.changed.length > 0 && (
        <Card>
          <SectionTitle>Changed</SectionTitle>
          <ul className="space-y-2 text-sm">
            {r.changed.map((c) => (
              <li key={c.path + c.name}>
                <RiskBadge level={c.risk.level} />
                <a href={c.url} target="_blank" rel="noopener" className="font-mono text-accent">
                  {c.name}
                </a>{" "}
                <span className="text-xs text-muted">{c.path}:{c.start}</span>
                {c.risk.reasons.length > 0 && <div className="ml-1 text-xs text-muted">{c.risk.reasons.join(" · ")}</div>}
              </li>
            ))}
          </ul>
        </Card>
      )}

      {r.affected.length > 0 && (
        <Card>
          <SectionTitle>Could be affected (callers, nearest first)</SectionTitle>
          <ul className="space-y-1.5 text-sm">
            {affected.map((a) => (
              <li key={a.path + a.name}>
                <a href={a.url} target="_blank" rel="noopener" className="font-mono text-accent">
                  {a.name}
                </a>{" "}
                <span className="text-xs text-muted">
                  {shortPath(a.path, 3)}:{a.start} · {plural(a.depth, "level")} away via {a.via.slice().reverse().join(" ← ")}
                  {a.confident ? "" : " · uncertain link"}
                </span>
              </li>
            ))}
          </ul>
          {r.affected.length > 12 && (
            <button type="button" onClick={() => setShowAll(!showAll)} className="mt-2 text-xs text-accent hover:underline">
              {showAll ? "Show fewer" : `Show ${r.affected.length - 12} more`}
            </button>
          )}
        </Card>
      )}

      <Card>
        <div className="flex items-center justify-between">
          <SectionTitle>Tests to run</SectionTitle>
          {cmd && <CopyButton text={cmd} />}
        </div>
        {cmd ? (
          <pre className="overflow-x-auto rounded-lg bg-code p-3 font-mono text-xs">{cmd}</pre>
        ) : (
          <p className="text-sm text-muted">No tests reach these changes through the call graph.</p>
        )}
      </Card>

      <div className="space-y-1 text-xs text-muted">
        {r.removed_definitions.length > 0 && <p>Removed: {r.removed_definitions.join(", ")}</p>}
        {r.deleted_files.length > 0 && <p>Deleted files: {r.deleted_files.join(", ")}</p>}
        {(r.no_patch ?? []).length > 0 && <p>GitHub sent no diff for (binary or too large): {r.no_patch!.join(", ")}</p>}
        {r.module_level_only.length > 0 && <p>Only top-level code changed in: {r.module_level_only.join(", ")}</p>}
        {r.not_analysed.length > 0 && <p>Not analysed (docs, config…): {r.not_analysed.slice(0, 10).join(", ")}</p>}
        <p>Static, name-based analysis: calls through callbacks or dynamic dispatch can be missing.</p>
      </div>
    </div>
  );
}
