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
from .metrics import LLM_CALLS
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
_clients: dict[tuple, OpenAI] = {}
_clients_lock = threading.Lock()


def _client() -> OpenAI:
    """One HTTP client per (endpoint, key): reuses connections instead of building a client per call."""
    key = (OpenAI, settings.llm_base_url, settings.llm_api_key)
    with _clients_lock:
        if key not in _clients:
            _clients[key] = OpenAI(base_url=settings.llm_base_url, api_key=settings.llm_api_key, timeout=90)
        return _clients[key]


def _models(model: str | None) -> list[str]:
    """An explicitly chosen model is used alone; otherwise the main model, then the fallbacks."""
    if model:
        return [model]
    extra = [m.strip() for m in settings.llm_fallback_models.split(",") if m.strip()]
    return [settings.llm_model, *[m for m in extra if m != settings.llm_model]]


def _rate_limited(e: Exception) -> bool:
    return type(e).__name__ == "RateLimitError"


def _unavailable(e: Exception) -> "LLMUnavailable":
    if type(e).__name__ in ("AuthenticationError", "PermissionDeniedError"):
        return LLMUnavailable("The AI key was rejected; showing search results only.")
    return LLMUnavailable(f"The AI is busy right now ({type(e).__name__}); showing search results only.")


def estimate_tokens(msgs: list[dict], max_tokens: int) -> int:
    """Rough count: ~3.5 characters per token for the prompt, plus the reply budget."""
    return int(sum(len(str(m.get("content", ""))) for m in msgs) / 3.5) + max_tokens


def _pace(msgs: list[dict], max_tokens: int, model: str) -> None:
    if settings.llm_tokens_per_minute > 0:
        pacer = _pacers.setdefault(model, TokenPacer())
        pacer.wait(estimate_tokens(msgs, max_tokens), settings.llm_tokens_per_minute)


def _typed(msgs: list[dict]) -> list[ChatCompletionMessageParam]:
    return cast(list[ChatCompletionMessageParam], msgs)


def chat(
    msgs: list[dict],
    max_tokens: int = 1200,
    json_mode: bool = False,
    model: str | None = None,
    info: dict | None = None,
) -> str:
    """One chat completion; every failure becomes LLMUnavailable with a message fit for users."""
    if not settings.llm_api_key:
        raise LLMUnavailable("No LLM key configured; showing search results only.")
    client = _client()
    extra: dict[str, Any] = {"response_format": {"type": "json_object"}} if json_mode else {}
    error: Exception | None = None
    for name in _models(model):
        _pace(msgs, max_tokens, name)
        started = time.perf_counter()
        try:
            r = client.chat.completions.create(
                model=name, messages=_typed(msgs), temperature=0.2, max_tokens=max_tokens, **extra
            )
        except Exception as e:
            error = e
            LLM_CALLS.labels(name, "rate_limited" if _rate_limited(e) else "error").inc()
            if _rate_limited(e):
                continue  # this model's budget is used up: try the next one
            raise _unavailable(e) from e
        LLM_CALLS.labels(name, "ok").inc()
        if info is not None:  # per call, so concurrent requests never see each other's values
            info["model"] = name
            info["finish_reason"] = getattr(r.choices[0], "finish_reason", None)  # not every provider sends it
            info["ms"] = (time.perf_counter() - started) * 1000  # the API call only, not any pacing wait
        return r.choices[0].message.content or ""
    assert error is not None
    raise _unavailable(error) from error


CITE_FIX = re.compile(r"【\s*(\d+)\s*(?:†[^】]*)?】")
CITE_DOUBLE = re.compile(r"\[(\d+)\]\s*【\s*\1\s*(?:†[^】]*)?】")  # "[8]【8†L39-L52】": the same citation twice


def fix_citations(text: str) -> str:
    """Some models cite as 【3】 instead of [3]; normalise so the website can link them."""
    return CITE_FIX.sub(r"[\1]", CITE_DOUBLE.sub(r"[\1]", text))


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


def stream_chat(msgs: list[dict], max_tokens: int = 1200, info: dict | None = None):
    """Yield the answer piece by piece as the model writes it.

    Errors before the first piece raise LLMUnavailable (same messages as chat());
    errors after it raise LLMInterrupted so the caller can keep the partial answer."""
    if not settings.llm_api_key:
        raise LLMUnavailable("No LLM key configured; showing search results only.")
    client = _client()
    stream = None
    error: Exception | None = None
    for name in _models(None):
        _pace(msgs, max_tokens, name)
        try:
            stream = client.chat.completions.create(
                model=name, messages=_typed(msgs), temperature=0.2, max_tokens=max_tokens, stream=True
            )
            LLM_CALLS.labels(name, "ok").inc()
            if info is not None:
                info["model"] = name
            break
        except Exception as e:
            LLM_CALLS.labels(name, "rate_limited" if _rate_limited(e) else "error").inc()
            if _rate_limited(e):
                error = e
                continue
            raise _unavailable(e) from e
    if stream is None:
        assert error is not None
        raise _unavailable(error) from error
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
