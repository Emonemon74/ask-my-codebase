"use client";

import { useEffect, useState } from "react";
import { Card, Notice, SectionTitle, Spinner } from "@/components/ui";
import { api, timeAgo } from "@/lib/api";
import type { BotRuns } from "@/lib/types";

const STATUS: Record<string, string> = {
  done: "text-ok",
  error: "text-danger",
  running: "text-accent",
  queued: "text-muted",
};

/** The GitHub PR bot: what it does, how to install it, and its recent activity (public repos only). */
export default function BotPage() {
  const [data, setData] = useState<BotRuns | null>(null);
  const [err, setErr] = useState("");
  useEffect(() => {
    api<BotRuns>("/github/runs?limit=30").then(setData, (e: Error) => setErr(e.message));
  }, []);

  return (
    <div className="space-y-6">
      <section className="max-w-3xl">
        <h1 className="text-2xl font-semibold">PR bot</h1>
        <p className="mt-2 text-[15px] leading-relaxed text-muted">
          Install the GitHub App on a repository and every pull request gets a comment: which functions it changes (with a
          risk level), calls it could break, other code that could be affected, the exact tests to run, and a short AI
          review. New pushes update the same comment. The lists come from the call graph; the AI only explains them.
        </p>
      </section>

      <Card className="max-w-3xl">
        <SectionTitle>Example comment</SectionTitle>
        <div className="rounded-lg border border-line bg-bg p-4 text-sm">
          <p className="font-semibold">Ask My Codebase: change impact</p>
          <p className="mt-1">
            <strong>4</strong> functions changed · <strong>2</strong> could be affected (2 high-confidence) · <strong>12</strong>{" "}
            tests to run · commit <code className="font-mono">7f4dcf8</code>
          </p>
          <table className="mt-2 w-full text-left text-xs">
            <thead className="text-muted">
              <tr><th className="py-1">Risk</th><th>Changed</th><th>Why</th></tr>
            </thead>
            <tbody>
              <tr><td className="py-1">🟢 low</td><td className="font-mono">HMACAlgorithm</td><td>public entry point or exported</td></tr>
              <tr><td className="py-1">🟢 low</td><td className="font-mono">Signer</td><td>public entry point or exported</td></tr>
            </tbody>
          </table>
          <p className="mt-2 text-xs text-muted">▸ Could be affected (2) · ▸ Tests to run (12) · ▸ AI review</p>
        </div>
        <p className="mt-2 text-xs text-muted">From a real run on pallets/itsdangerous#378 (&quot;support FIPS builds without SHA-1&quot;).</p>
      </Card>

      <Card className="max-w-3xl">
        <SectionTitle>Status on this server</SectionTitle>
        {!data && !err && <Spinner label="Checking…" />}
        {err && <Notice tone="danger">{err}</Notice>}
        {data &&
          (data.configured ? (
            <p className="text-sm">✅ The GitHub App is configured. Install it on a public repository to get comments.</p>
          ) : (
            <p className="text-sm text-muted">
              Not set up yet. Run <code className="rounded bg-code px-1.5 font-mono text-xs">uv run amc-bot-setup --webhook-url https://&lt;your-domain&gt;/api/github/webhook</code>{" "}
              to create the App in one click (see <code className="font-mono text-xs">docs/BOT.md</code>).
            </p>
          ))}
        <p className="mt-2 text-xs text-muted">Only public repositories are analysed for now: indexed code is visible on this site.</p>
      </Card>

      {data && (
        <section>
          <h2 className="mb-3 text-sm font-semibold uppercase tracking-wider text-muted">Recent activity</h2>
          {data.runs.length === 0 ? (
            <p className="text-sm text-muted">No pull requests analysed yet.</p>
          ) : (
            <div className="overflow-x-auto rounded-xl border border-line bg-surface">
              <table className="w-full text-left text-sm">
                <thead className="border-b border-line text-xs uppercase tracking-wider text-muted">
                  <tr>
                    <th className="px-4 py-2">Pull request</th><th>Commit</th><th>Result</th><th>Changed</th><th>Affected</th><th>Tests</th><th>When</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-line">
                  {data.runs.map((r) => (
                    <tr key={`${r.repo}-${r.pr}-${r.head_sha}`}>
                      <td className="px-4 py-2">
                        <a href={`https://github.com/${r.repo}/pull/${r.pr}`} target="_blank" rel="noopener" className="text-accent hover:underline">
                          {r.repo}#{r.pr}
                        </a>
                      </td>
                      <td className="font-mono text-xs">{r.head_sha.slice(0, 7)}</td>
                      <td className={STATUS[r.status] ?? ""} title={r.detail}>
                        {r.status}
                        {r.summary.likely_broken ? ` · ${r.summary.likely_broken} likely broken` : ""}
                      </td>
                      <td>{r.summary.changed_symbols ?? "–"}</td>
                      <td>{r.summary.affected ?? "–"}</td>
                      <td>{r.summary.tests ?? "–"}</td>
                      <td className="text-xs text-muted">{timeAgo(r.created_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}
    </div>
  );
}
