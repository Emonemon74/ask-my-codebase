"""Query rewriting: turn a plain-English question into the words the code probably uses.

"where are env settings loaded" -> "settings BaseSettings env_file config environ load .env"
Search then runs on both the original and the rewritten text and fuses the two rankings.
Skipped when the question already names a code identifier (exact-match search handles those).
Rewrites are cached (memory + a JSON file), so repeated questions cost nothing and evaluations
are reproducible without an API key. The first call's latency is stored with the entry so
cached runs still report realistic timings.
"""

import hashlib
import json
import threading
from pathlib import Path

from . import llm
from .config import settings
from .index import CODE_TOKEN

PROMPT = """A developer searches a code repository with this question:
"{q}"
List 8-14 words or identifiers that the matching code probably contains (function names, class names, config keys,
library terms, in snake_case/camelCase as appropriate). Output only the words separated by spaces, no sentence."""

_lock = threading.Lock()
_mem: dict[str, dict] = {}
_loaded_from: Path | None = None


def _key(question: str) -> str:
    return hashlib.sha1(f"{settings.llm_model}\n{question}".encode()).hexdigest()


def cache_path() -> Path:
    return Path(settings.rewrite_cache) if settings.rewrite_cache else settings.data_dir / "rewrites.json"


def _load() -> None:
    global _loaded_from
    path = cache_path()
    if _loaded_from == path:
        return
    _mem.clear()
    if path.exists():
        _mem.update(json.loads(path.read_text()))
    _loaded_from = path


def _save() -> None:
    path = cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_mem, indent=0, sort_keys=True))


def needs_rewrite(question: str) -> bool:
    return not CODE_TOKEN.search(question)


def rewrite(question: str, allow_llm: bool = True) -> tuple[str, float]:
    """Return (rewritten text, milliseconds it took). ("", ms) when skipped or when the AI is unavailable."""
    if not needs_rewrite(question):
        return "", 0.0
    with _lock:
        _load()
        hit = _mem.get(_key(question))
    if hit is not None:
        return hit["text"], hit["ms"]
    if not allow_llm:
        return "", 0.0
    info: dict = {}
    try:
        text = llm.chat([{"role": "user", "content": PROMPT.format(q=question[:500])}], max_tokens=80, info=info)
    except llm.LLMUnavailable:
        return "", 0.0
    ms = info.get("ms", 0.0)  # the API call only: batch scripts may also wait for their token budget first
    text = " ".join(text.replace(",", " ").replace("`", " ").split())[:300]
    with _lock:
        _mem[_key(question)] = {"text": text, "ms": round(ms)}
        _save()
    return text, ms
