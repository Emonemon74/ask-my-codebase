"""Cross-encoder reranking: re-score the top few search results by reading question and code together.

The first-stage search (FAISS + BM25) compares a question with each piece separately, which is fast but coarse.
A cross-encoder reads (question, piece) as one input, which is slower but sharper, so it only sees the top N.
"""

import threading

from .chunker import embed_text
from .config import settings
from .index import Hit

_models: dict[str, object] = {}
_lock = threading.Lock()


def get_model(name: str):
    with _lock:
        if name not in _models:
            from fastembed.rerank.cross_encoder import TextCrossEncoder

            _models[name] = TextCrossEncoder(name, cache_dir=settings.models_dir or str(settings.data_dir / "models"))
        return _models[name]


def rerank(question: str, hits: list[Hit], model: str, top_n: int, fuse: bool = False) -> list[Hit]:
    """Reorder the first `top_n` hits by cross-encoder score; the rest keep their order after them.
    With `fuse`, the new order is blended with the original one (reciprocal rank fusion) instead of replacing it."""
    head, tail = hits[:top_n], hits[top_n:]
    if len(head) < 2:
        return hits
    scores = list(get_model(model).rerank(question, [embed_text(h.chunk) for h in head]))  # type: ignore[attr-defined]
    order = sorted(range(len(head)), key=lambda i: -scores[i])
    if fuse:
        new_rank = {i: r for r, i in enumerate(order)}
        blended = {i: 1 / (60 + i + 1) + 1 / (60 + new_rank[i] + 1) for i in range(len(head))}
        order = sorted(range(len(head)), key=lambda i: -blended[i])
    return [Hit(head[i].chunk, float(scores[i]), head[i].dense_rank, head[i].keyword_rank) for i in order] + tail
