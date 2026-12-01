"""Turn search hits into a plain-English answer that cites files and lines."""

import re
import threading
import time
from collections import deque
from typing import Any, cast

from openai import OpenAI
from openai.types.chat import ChatCompletionMessageParam

from .config import settings
from .index import Hit
from .registry import blob_url

SYSTEM = """You explain a codebase to a developer who is new to it.
Answer ONLY from the code excerpts given. Each excerpt is labelled [n] with its file and lines.
- Cite excerpts inline like [1] or [2][3] right after the claim they support.
- Name the exact file and function, e.g. `auth/deps.py` -> `get_current_user`.
- Call graph facts (who calls what) may also be given; use them for "who uses / what breaks" questions.
- If the excerpts don't contain the answer, say so plainly and suggest what to search for instead.
- Be concise: a short direct answer first, then a few bullet points if useful. Use Markdown."""

MAX_CONTEXT_CHARS = 24000


class LLMUnavailable(Exception):
    pass


class LLMInterrupted(Exception):
    pass


def build_context(hits: list[Hit]) -> str:
    parts, used = [], 0
    for n, h in enumerate(hits, 1):
        c = h.chunk
        label = f"[{n}] {c.path} lines {c.start}-{c.end}" + (f" ({c.kind} {c.name})" if c.name else "")
        block = f"{label}\n```\n{c.text}\n```"
        if used + len(block) > MAX_CONTEXT_CHARS:
            break
        parts.append(block)
        used += len(block)
    return "\n\n".join(parts)


class TokenPacer:
    """Rolling one-minute token budget. `wait()` blocks until a call of `tokens` fits under the limit."""

    def __init__(self) -> None:
        self.window: deque[tuple[float, int]] = deque()
        self.lock = threading.Lock()

    def wait(self, tokens: int, limit: int) -> float:
        waited = 0.0
        while True:
            with self.lock:
                now = time.monotonic()
                while self.window and now - self.window[0][0] > 60:
                    self.window.popleft()
                used = sum(t for _, t in self.window)
                if used + tokens <= limit or not self.window:
                    self.window.append((now, tokens))
                    return waited
                pause = 60 - (now - self.window[0][0]) + 0.05
            time.sleep(pause)
            waited += pause


_pacers: dict[str, TokenPacer] = {}  # Groq counts the token budget per model
last_call_ms = 0.0  # duration of the most recent chat() API call, excluding any pacing wait


def estimate_tokens(msgs: list[dict], max_tokens: int) -> int:
    """Rough count: ~3.5 characters per token for the prompt, plus the reply budget."""
    return int(sum(len(str(m.get("content", ""))) for m in msgs) / 3.5) + max_tokens


def _pace(msgs: list[dict], max_tokens: int, model: str) -> None:
    if settings.llm_tokens_per_minute > 0:
        pacer = _pacers.setdefault(model, TokenPacer())
        pacer.wait(estimate_tokens(msgs, max_tokens), settings.llm_tokens_per_minute)


def _typed(msgs: list[dict]) -> list[ChatCompletionMessageParam]:
    return cast(list[ChatCompletionMessageParam], msgs)


def chat(msgs: list[dict], max_tokens: int = 1200, json_mode: bool = False, model: str | None = None) -> str:
    """One chat completion; every failure becomes LLMUnavailable with a message fit for users."""
    if not settings.llm_api_key:
        raise LLMUnavailable("No LLM key configured; showing search results only.")
    client = OpenAI(base_url=settings.llm_base_url, api_key=settings.llm_api_key, timeout=90)
    extra: dict[str, Any] = {"response_format": {"type": "json_object"}} if json_mode else {}
    model = model or settings.llm_model
    _pace(msgs, max_tokens, model)
    global last_call_ms
    started = time.perf_counter()
    try:
        r = client.chat.completions.create(
            model=model, messages=_typed(msgs), temperature=0.2, max_tokens=max_tokens, **extra
        )
    except Exception as e:
        if type(e).__name__ in ("AuthenticationError", "PermissionDeniedError"):
            raise LLMUnavailable("The AI key was rejected; showing search results only.") from e
        raise LLMUnavailable(f"The AI is busy right now ({type(e).__name__}); showing search results only.") from e
    last_call_ms = (time.perf_counter() - started) * 1000
    return r.choices[0].message.content or ""


CITE_FIX = re.compile(r"【\s*(\d+)\s*(?:†[^】]*)?】")


def fix_citations(text: str) -> str:
    """Some models cite as 【3】 instead of [3]; normalise so the website can link them."""
    return CITE_FIX.sub(r"[\1]", text)


def build_messages(
    question: str, hits: list[Hit], meta: dict, history: list[dict] | None = None, graph_facts: str = ""
) -> list[dict]:
    msgs = [{"role": "system", "content": SYSTEM}]
    for m in (history or [])[-6:]:
        if m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str):
            msgs.append({"role": m["role"], "content": m["content"][:4000]})
    msgs.append(
        {
            "role": "user",
            "content": f"Repository: {meta['slug']}\n\nCode excerpts:\n\n{build_context(hits)}\n\n"
            + (f"{graph_facts}\n\n" if graph_facts else "")
            + f"Question: {question}",
        }
    )
    return msgs


def answer(question: str, hits: list[Hit], meta: dict, history: list[dict] | None = None, graph_facts: str = "") -> str:
    return fix_citations(chat(build_messages(question, hits, meta, history, graph_facts)))


def stream_chat(msgs: list[dict], max_tokens: int = 1200):
    """Yield the answer piece by piece as the model writes it.

    Errors before the first piece raise LLMUnavailable (same messages as chat());
    errors after it raise LLMInterrupted so the caller can keep the partial answer."""
    if not settings.llm_api_key:
        raise LLMUnavailable("No LLM key configured; showing search results only.")
    client = OpenAI(base_url=settings.llm_base_url, api_key=settings.llm_api_key, timeout=90)
    _pace(msgs, max_tokens, settings.llm_model)
    try:
        stream = client.chat.completions.create(
            model=settings.llm_model, messages=_typed(msgs), temperature=0.2, max_tokens=max_tokens, stream=True
        )
    except Exception as e:
        if type(e).__name__ in ("AuthenticationError", "PermissionDeniedError"):
            raise LLMUnavailable("The AI key was rejected; showing search results only.") from e
        raise LLMUnavailable(f"The AI is busy right now ({type(e).__name__}); showing search results only.") from e
    try:
        for event in stream:
            if not event.choices:
                continue
            piece = event.choices[0].delta.content
            if piece:
                yield piece
    except Exception as e:
        raise LLMInterrupted(f"The answer was cut off ({type(e).__name__}).") from e
    finally:
        stream.close()  # stop paying for tokens if the browser went away


def sources(hits: list[Hit], meta: dict) -> list[dict]:
    return [
        {
            "n": n,
            "path": h.chunk.path,
            "start": h.chunk.start,
            "end": h.chunk.end,
            "kind": h.chunk.kind,
            "name": h.chunk.name,
            "score": round(h.score, 4),
            "url": blob_url(meta, h.chunk.path, h.chunk.start, h.chunk.end),
            "code": h.chunk.text,
        }
        for n, h in enumerate(hits, 1)
    ]
