"""One place that turns a question into ranked code pieces, so the website, the API and the evaluation
use exactly the same pipeline:

    search(question) [+ search(rewritten question) fused by RRF] [-> cross-encoder rerank of the top N]
"""

import time
from dataclasses import dataclass, field

from . import rerank as rerank_mod
from . import rewrite as rewrite_mod
from .config import settings
from .index import Hit, RepoIndex

POOL = 30  # how many first-stage candidates to keep when a later stage may reorder them


@dataclass
class Retrieval:
    hits: list[Hit]
    ms: dict[str, float] = field(default_factory=dict)  # time spent per stage
    rewritten: str = ""


def retrieve(
    idx: RepoIndex,
    question: str,
    k: int = 8,
    *,
    rewrite: bool | None = None,
    rerank_model: str | None = None,
    rerank_top: int | None = None,
    rerank_fuse: bool | None = None,
    allow_llm: bool = True,
    path_prefix: str | None = None,
) -> Retrieval:
    """Pass `rewrite`, `rerank_model`, `rerank_top` to override the settings (the evaluation does)."""
    rewrite = settings.rewrite_queries if rewrite is None else rewrite
    rerank_model = settings.rerank_model if rerank_model is None else rerank_model
    rerank_top = settings.rerank_top if rerank_top is None else rerank_top
    rerank_fuse = settings.rerank_fuse if rerank_fuse is None else rerank_fuse
    ms: dict[str, float] = {}
    pool = max(k, POOL if (rewrite or rerank_model) else k)

    t = time.perf_counter()
    hits = idx.search(question, k=pool, path_prefix=path_prefix)
    ms["search"] = (time.perf_counter() - t) * 1000

    rewritten = ""
    if rewrite:
        rewritten, rewrite_ms = rewrite_mod.rewrite(question, allow_llm=allow_llm)
        ms["rewrite"] = rewrite_ms  # includes the AI call (stored with the cached entry)
        if rewritten:
            t = time.perf_counter()
            more = idx.search(rewritten, k=pool, path_prefix=path_prefix)
            ms["search"] += (time.perf_counter() - t) * 1000
            hits = _fuse([hits, more], pool)

    if rerank_model:
        t = time.perf_counter()
        hits = rerank_mod.rerank(question, hits, rerank_model, rerank_top, fuse=rerank_fuse)
        ms["rerank"] = (time.perf_counter() - t) * 1000

    return Retrieval(hits[:k], ms, rewritten)


def _fuse(rankings: list[list[Hit]], limit: int) -> list[Hit]:
    """Reciprocal rank fusion of several result lists (same constant as inside the index)."""
    score: dict[int, float] = {}
    keep: dict[int, Hit] = {}
    for hits in rankings:
        for rank, h in enumerate(hits):
            key = id(h.chunk)
            score[key] = score.get(key, 0.0) + 1 / (60 + rank + 1)
            keep.setdefault(key, h)
    best = sorted(score, key=lambda i: -score[i])[:limit]
    return [Hit(keep[i].chunk, score[i], keep[i].dense_rank, keep[i].keyword_rank) for i in best]
