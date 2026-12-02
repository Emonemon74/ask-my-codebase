"use client";

import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { fixCitations } from "@/lib/api";

/**
 * Renders an answer. react-markdown never renders raw HTML from the text, so model output can't inject markup.
 * Citations like [3] become buttons that jump to source 3.
 */
export function Markdown({ text, onCite }: { text: string; onCite?: (n: number) => void }) {
  // [3] -> a link to "#cite-3" (unless it's already a Markdown link like [3](...)).
  const linked = fixCitations(text).replace(/\[(\d{1,2})\](?!\()/g, "[[$1]](#cite-$1)");
  return (
    <div className="prose-answer text-[15px] leading-relaxed">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          a({ href, children }) {
            const m = href?.match(/^#cite-(\d+)$/);
            if (m) {
              return (
                <button
                  type="button"
                  onClick={() => onCite?.(Number(m[1]))}
                  className="mx-0.5 align-super text-[11px] font-semibold text-accent hover:underline"
                >
                  {children}
                </button>
              );
            }
            return (
              <a href={href} target="_blank" rel="noopener noreferrer">
                {children}
              </a>
            );
          },
        }}
      >
        {linked}
      </ReactMarkdown>
    </div>
  );
}
