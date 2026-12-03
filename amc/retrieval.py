"""One place that turns a question into ranked code pieces, so the website, the API and the evaluation
use exactly the same pipeline:

    search(question) [+ search(rewritten question) fused by RRF] [-> cross-encoder rerank of the top N]
                     [-> graph expansion: callers/callees of the top hits compete for the k slots]
"""

import time
from dataclasses import dataclass, field

from . import callgraph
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
    graph_expand: int | None = None,
    graph_decay: float | None = None,
    graph_slots: int | None = None,
) -> Retrieval:
    """Pass `rewrite`, `rerank_model`, `rerank_top` to override the settings (the evaluation does)."""
    rewrite = settings.rewrite_queries if rewrite is None else rewrite
    rerank_model = settings.rerank_model if rerank_model is None else rerank_model
    rerank_top = settings.rerank_top if rerank_top is None else rerank_top
    rerank_fuse = settings.rerank_fuse if rerank_fuse is None else rerank_fuse
    graph_expand = settings.graph_expand if graph_expand is None else graph_expand
    graph_decay = settings.graph_decay if graph_decay is None else graph_decay
    graph_slots = settings.graph_slots if graph_slots is None else graph_slots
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

    if graph_expand > 0:
        t = time.perf_counter()
        hits = expand_with_graph(idx, hits, k, graph_expand, graph_decay, question, graph_slots)
        ms["graph"] = (time.perf_counter() - t) * 1000

    return Retrieval(hits[:k], ms, rewritten)


def expand_with_graph(
    idx: RepoIndex, hits: list[Hit], k: int, seeds: int, decay: float, question: str = "", slots: int = 0
) -> list[Hit]:
    """Graph-RAG: an answer often needs a function AND what it calls (or what calls it), and one search rarely ranks
    both. Each of the top `seeds` hits lends its direct callers and callees (confident links only) a score of
    `decay` x its own. With `slots` = 0 they compete with the first-stage hits on score; with `slots` = r the top
    k - r first-stage hits are kept as they are and the best expansions take (up to) the last r places. Either way
    the k slots stay k, so the prompt size doesn't change. Test code is only added when the question mentions tests
    (like the first stage, which demotes it)."""
    graph = callgraph.get_graph(idx)
    chunk_of = {(c.path, c.name): c for c in idx.chunks if c.name}
    node_of = {(n.path, n.name): n for n in graph.nodes if n.kind != "module"}
    want_tests = "test" in question.lower()
    have = {id(h.chunk) for h in hits}
    extra: dict[int, Hit] = {}
    backed: set[int] = set()  # first-stage hits that a seed's links also point to: search AND graph agree
    for h in hits[:seeds]:
        node = node_of.get((h.chunk.path, h.chunk.name))
        if node is None:
            continue
        edges = [(e.dst, e) for e in graph.callees_of.get(node.id, [])] + [
            (e.src, e) for e in graph.callers_of.get(node.id, [])
        ]
        for other, e in edges:
            if e.how in ("ambiguous", "override") or e.how.endswith("/ambiguous"):
                continue
            nb = graph.nodes[other]
            if nb.kind == "module" or (nb.is_test and not want_tests):
                continue
            chunk = chunk_of.get((nb.path, nb.name))
            if chunk is None:
                continue
            if id(chunk) in have:
                backed.add(id(chunk))
                continue
            score = h.score * decay
            if id(chunk) not in extra or extra[id(chunk)].score < score:
                extra[id(chunk)] = Hit(chunk, score, None, None)
    if slots > 0:
        keep = hits[: max(0, k - slots)]
        # The reserved places go first to first-stage hits the graph also points to (they were found twice and must
        # not be pushed out by weaker neighbours), then to the best expansions, then to the remaining hits.
        tail = hits[len(keep) :]
        protected = [h for h in tail if id(h.chunk) in backed]
        added = sorted(extra.values(), key=lambda x: -x.score)
        rest = [h for h in tail if id(h.chunk) not in backed]
        return keep + (protected + added)[:slots] + rest
    return sorted([*hits, *extra.values()], key=lambda x: -x.score)[: max(k, len(hits))]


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
