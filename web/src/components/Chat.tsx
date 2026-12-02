"use client";

import { useEffect, useImperativeHandle, useRef, useState, type Ref } from "react";
import { askStream } from "@/lib/api";
import type { ChatTurn, SavedMessage } from "@/lib/types";
import { MessageView, type MessageData } from "./MessageView";
import { Button, TextInput } from "./ui";

export type ChatHandle = { ask: (question: string) => void };

const fromSaved = (m: SavedMessage): MessageData => ({
  question: m.question,
  answer: m.answer,
  sources: m.sources,
  graph: m.graph,
  phase: "done",
  firstMs: m.first_token_ms,
  totalMs: m.total_ms,
  model: m.model,
});

/**
 * Streaming Q&A about one repo. For signed-in users the API saves each turn to a conversation; the first answer
 * reports its id through onConversation (the page puts it in the URL so a reload resumes it).
 * The parent can call ref.ask() (the tour's suggested questions do).
 */
export function Chat({
  repoId,
  ref,
  initial = [],
  conversationId,
  onConversation,
}: {
  repoId: string;
  ref?: Ref<ChatHandle>;
  initial?: SavedMessage[];
  conversationId?: string | null;
  onConversation?: (id: string) => void;
}) {
  const [msgs, setMsgs] = useState<MessageData[]>(() => initial.map(fromSaved));
  const [input, setInput] = useState("");
  const busy = msgs.length > 0 && msgs[msgs.length - 1].phase !== "done";
  const abortRef = useRef<AbortController | null>(null);
  const bottomRef = useRef<HTMLDivElement>(null);
  const convRef = useRef<string | null>(conversationId ?? null);

  const update = (i: number, patch: Partial<MessageData> | ((m: MessageData) => Partial<MessageData>)) =>
    setMsgs((all) => all.map((m, k) => (k === i ? { ...m, ...(typeof patch === "function" ? patch(m) : patch) } : m)));

  async function ask(question: string) {
    if (!question.trim() || busy) return;
    const history: ChatTurn[] = msgs
      .filter((m) => m.answer)
      .flatMap((m) => [
        { role: "user" as const, content: m.question },
        { role: "assistant" as const, content: m.answer },
      ]);
    const i = msgs.length;
    setMsgs((all) => [...all, { question, answer: "", sources: [], graph: [], phase: "searching" }]);
    setInput("");
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    try {
      await askStream(
        { repo: repoId, question, history: history.slice(-12), conversation_id: convRef.current },
        {
          onMeta: (m) => {
            update(i, { sources: m.sources, graph: m.graph, phase: "writing" });
            if (m.conversation_id && m.conversation_id !== convRef.current) {
              convRef.current = m.conversation_id;
              onConversation?.(m.conversation_id);
            }
          },
          onToken: (t) => update(i, (m) => ({ answer: m.answer + t })),
          onDone: (d) => {
            update(i, { answer: d.answer, phase: "done", firstMs: d.first_token_ms, totalMs: d.total_ms, model: d.model });
            if (d.conversation_id && d.conversation_id !== convRef.current) {
              convRef.current = d.conversation_id; // a new conversation is created when the first answer is saved
              onConversation?.(d.conversation_id);
            }
          },
          onError: (e) => update(i, (m) => ({ notice: e.notice, answer: e.partial ? m.answer : "", phase: e.partial ? m.phase : "done" })),
        },
        ctrl.signal,
      );
      update(i, { phase: "done" });
    } catch (e) {
      const stopped = (e as Error).name === "AbortError";
      update(i, { phase: "done", notice: stopped ? "Stopped." : (e as Error).message });
    }
  }

  useImperativeHandle(ref, () => ({ ask: (q: string) => void ask(q) }));

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [msgs.length]);

  return (
    <div>
      <div className="space-y-8">
        {msgs.map((m, i) => (
          <MessageView key={i} m={m} repoId={repoId} anchor={`a${i}-src`} />
        ))}
      </div>
      <div ref={bottomRef} />
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void ask(input);
        }}
        className="sticky bottom-0 mt-6 flex gap-2 border-t border-line bg-bg py-3"
      >
        <TextInput
          value={input}
          onChange={(e) => setInput(e.target.value)}
          placeholder="Ask about this codebase…  e.g. “Where is the login checked?”"
          maxLength={1000}
          aria-label="Question"
        />
        {busy ? (
          <Button type="button" variant="ghost" onClick={() => abortRef.current?.abort()}>
            Stop
          </Button>
        ) : (
          <Button disabled={!input.trim()}>Ask</Button>
        )}
      </form>
    </div>
  );
}
