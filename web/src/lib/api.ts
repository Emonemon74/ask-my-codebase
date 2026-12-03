import type { ChatTurn, GraphDetail, Source } from "./types";

export class ApiError extends Error {
  constructor(
    message: string,
    public status: number,
  ) {
    super(message);
  }
}

async function errorFrom(res: Response): Promise<ApiError> {
  const body = await res.json().catch(() => ({}));
  const detail = typeof body?.detail === "string" ? body.detail : `Request failed (${res.status})`;
  return new ApiError(detail, res.status);
}

/** JSON call to the Python API (proxied under /api by next.config.ts). */
export async function api<T>(path: string, init?: RequestInit & { json?: unknown }): Promise<T> {
  const { json, ...rest } = init ?? {};
  const res = await fetch(`/api${path}`, {
    ...rest,
    headers: { ...(json !== undefined ? { "Content-Type": "application/json" } : {}), ...rest.headers },
    body: json !== undefined ? JSON.stringify(json) : rest.body,
  });
  if (!res.ok && res.status !== 202) throw await errorFrom(res);
  return (await res.json()) as T;
}

/** Like api(), but also returns the HTTP status (impact answers 202 while a PR's commit is indexing). */
export async function apiWithStatus<T>(path: string, json: unknown): Promise<{ status: number; data: T }> {
  const res = await fetch(`/api${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(json),
  });
  if (!res.ok && res.status !== 202) throw await errorFrom(res);
  return { status: res.status, data: (await res.json()) as T };
}

/** Read Server-Sent Events from a fetch() response (EventSource can't POST). */
export async function* sseEvents(res: Response): AsyncGenerator<{ event: string; data: unknown }> {
  if (!res.body) return;
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let i: number;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const block = buf.slice(0, i);
      buf = buf.slice(i + 2);
      let event = "message";
      let data = "";
      for (const line of block.split("\n")) {
        if (line.startsWith("event: ")) event = line.slice(7);
        else if (line.startsWith("data: ")) data += line.slice(6);
      }
      if (data) yield { event, data: JSON.parse(data) };
    }
  }
}

export type StreamHandlers = {
  onMeta: (m: { sources: Source[]; graph: GraphDetail[]; search_ms: number; conversation_id: string | null }) => void;
  onToken: (t: string) => void;
  onDone: (d: {
    answer: string;
    first_token_ms: number | null;
    total_ms: number;
    model?: string | null;
    conversation_id?: string | null;
  }) => void;
  onError: (e: { notice: string; partial?: boolean }) => void;
};

/** Ask a question; the answer streams in word by word. */
export async function askStream(
  body: { repo: string; question: string; history: ChatTurn[]; conversation_id?: string | null },
  h: StreamHandlers,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetch("/api/ask/stream", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  if (!res.ok) throw await errorFrom(res);
  for await (const { event, data } of sseEvents(res)) {
    if (event === "meta") h.onMeta(data as Parameters<StreamHandlers["onMeta"]>[0]);
    else if (event === "token") h.onToken((data as { t: string }).t);
    else if (event === "done") h.onDone(data as Parameters<StreamHandlers["onDone"]>[0]);
    else if (event === "error") h.onError(data as Parameters<StreamHandlers["onError"]>[0]);
  }
}

/** Some models cite as 【3】; the API fixes final answers, this fixes text while it streams. */
export const fixCitations = (t: string) =>
  t.replace(/\[(\d+)\]\s*【\s*\1\s*(?:†[^】]*)?】/g, "[$1]").replace(/【\s*(\d+)\s*(?:†[^】]*)?】/g, "[$1]");

export const shortSha = (sha: string) => sha.slice(0, 7);

export function shortPath(p: string, keep = 2): string {
  const parts = p.split("/");
  return parts.length > keep ? "…/" + parts.slice(-keep).join("/") : p;
}

export const timeAgo = (iso: string): string => {
  const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return new Date(iso).toLocaleDateString();
};
