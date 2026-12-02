"""Embeddings + FAISS index + keyword (BM25) search, saved to disk per repo commit.

Search is hybrid: FAISS finds code with a similar *meaning*, BM25 finds exact
identifiers (like `get_current_user`). The two ranked lists are merged with
reciprocal rank fusion, so a hit that either method likes ranks high.
"""

import json
import math
import re
import threading
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import faiss
import numpy as np

from .chunker import Chunk, embed_text
from .config import settings

_model = None
_model_lock = threading.Lock()


def get_model():
    global _model
    with _model_lock:
        if _model is None:
            from fastembed import TextEmbedding

            # Keep the model files in our data folder (the default is a temp dir the OS may wipe).
            _model = TextEmbedding(
                settings.embed_model, cache_dir=settings.models_dir or str(settings.data_dir / "models")
            )
        return _model


def embed(texts: list[str], query: bool = False) -> np.ndarray:
    model = get_model()
    if query and hasattr(model, "query_embed"):
        vecs = list(model.query_embed(texts))
    else:
        vecs = list(model.embed(texts, batch_size=64))
    arr = np.asarray(vecs, dtype="float32")
    faiss.normalize_L2(arr)  # cosine similarity == inner product on unit vectors
    return arr


TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|spec|e2e)(/|$)|(^|/)test_[^/]*$|_test\.\w+$|\.(test|spec)\.\w+$", re.I)
TEST_PENALTY = 0.6  # tests mention everything; rank real code first unless the user asks about tests

# Filler words in questions ("where is the ... ?") that make keyword search match everything.
STOPWORDS = set(
    """a an the is are was were be been being do does did how what where when which who whom why
can could should would will shall may might must i you we they he she it this that these those there here of
in on at to for from by with about into over under and or not no if then than so as any some all each my your
our their its me us them up out get gets got make made use used using happen happens handled done find show
work works""".split()
)
CODE_TOKEN = re.compile(r"[a-z0-9]+_[a-z0-9_]+|[a-z]+[A-Z]\w*|[A-Z][a-z]+[A-Z]\w*|\w+\.\w+\(|\w+\(\)|[A-Z]{2,}_[A-Z_]+")
KEYWORD_WEIGHT = 0.2  # plain-English questions: meaning-based search is stronger (measured, see eval/README)

TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+")
CAMEL = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")


def tokenize(text: str) -> list[str]:
    """Split identifiers too: get_current_user -> get, current, user (plus the full name)."""
    out = []
    for tok in TOKEN.findall(text):
        low = tok.lower()
        out.append(low)
        parts = [p.lower() for piece in tok.split("_") for p in CAMEL.findall(piece)]
        if len(parts) > 1:
            out.extend(parts)
    return out


class BM25:
    def __init__(self, docs: list[list[str]], k1: float = 1.2, b: float = 0.75):
        self.k1, self.b = k1, b
        self.tfs = [Counter(d) for d in docs]
        self.lens = np.array([len(d) for d in docs], dtype="float32")
        self.avg = float(self.lens.mean()) if len(docs) else 1.0
        df = Counter(t for d in self.tfs for t in d)
        n = len(docs)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    def scores(self, query: list[str]) -> np.ndarray:
        s = np.zeros(len(self.tfs), dtype="float32")
        for t in set(query):
            idf = self.idf.get(t)
            if idf is None:
                continue
            for i, tf in enumerate(self.tfs):
                f = tf.get(t)
                if f:
                    s[i] += idf * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * self.lens[i] / self.avg))
        return s


@dataclass
class Hit:
    chunk: Chunk
    score: float
    dense_rank: int | None
    keyword_rank: int | None


class RepoIndex:
    def __init__(self, folder: Path, chunks: list[Chunk], index: faiss.Index, meta: dict):
        self.folder, self.chunks, self.index, self.meta = folder, chunks, index, meta
        # Keyword search reads the whole chunk (embeddings only see the first part).
        self.bm25 = BM25([tokenize(f"{c.path} {c.name} {c.text}") for c in chunks])
        self.is_test = np.array([bool(TEST_PATH.search(c.path)) for c in chunks])

    # ---- build / load -------------------------------------------------
    @classmethod
    def build(cls, folder: Path, chunks: list[Chunk], meta: dict, progress=None) -> "RepoIndex":
        texts = [embed_text(c) for c in chunks]
        parts, step = [], 256
        for i in range(0, len(texts), step):
            parts.append(embed(texts[i : i + step]))
            if progress:
                progress(min(i + step, len(texts)), len(texts))
        vecs = np.vstack(parts) if parts else np.zeros((0, 384), dtype="float32")
        index = faiss.IndexFlatIP(vecs.shape[1])  # exact search; fine up to ~100k chunks
        index.add(vecs)

        folder.mkdir(parents=True, exist_ok=True)
        faiss.write_index(index, str(folder / "index.faiss"))
        (folder / "chunks.json").write_text(json.dumps([c.to_dict() for c in chunks]))
        meta = {**meta, "chunks": len(chunks), "embed_model": settings.embed_model, "dim": int(vecs.shape[1])}
        (folder / "meta.json").write_text(json.dumps(meta, indent=2))
        return cls(folder, chunks, index, meta)

    @classmethod
    def load(cls, folder: Path) -> "RepoIndex":
        chunks = [Chunk(**d) for d in json.loads((folder / "chunks.json").read_text())]
        index = faiss.read_index(str(folder / "index.faiss"))
        meta = json.loads((folder / "meta.json").read_text())
        return cls(folder, chunks, index, meta)

    # ---- search -------------------------------------------------------
    def search(
        self,
        query: str,
        k: int = 8,
        mode: str = "hybrid",
        path_prefix: str | None = None,
        keyword_weight: float | None = None,
    ) -> list[Hit]:
        n = len(self.chunks)
        if n == 0 or not query.strip():
            return []
        pool = min(n, max(50, k * 6))
        allowed = None
        if path_prefix:
            allowed = {i for i, c in enumerate(self.chunks) if c.path.startswith(path_prefix)}
            pool = n  # filter after ranking, so look at everything

        dense: list[int] = []
        if mode in ("hybrid", "dense"):
            _, ids = self.index.search(embed([query], query=True), pool)
            dense = [int(i) for i in ids[0] if i >= 0]
        keyword: list[int] = []
        if mode in ("hybrid", "keyword"):
            s = self.bm25.scores([t for t in tokenize(query) if t not in STOPWORDS])
            keyword = [int(i) for i in np.argsort(-s)[:pool] if s[i] > 0]

        if allowed is not None:
            dense = [i for i in dense if i in allowed]
            keyword = [i for i in keyword if i in allowed]

        # Reciprocal rank fusion (k=60 is the usual constant from the RRF paper).
        fused: dict[int, float] = {}
        d_rank = {i: r for r, i in enumerate(dense)}
        k_rank = {i: r for r, i in enumerate(keyword)}
        if keyword_weight is None:
            # A real code name in the question (get_current_user, useAuth, SECRET_KEY): exact match matters.
            keyword_weight = 1.0 if CODE_TOKEN.search(query) else KEYWORD_WEIGHT
        weights = ((d_rank, 1.0), (k_rank, keyword_weight if mode == "hybrid" else 1.0))
        for i in set(dense) | set(keyword):
            fused[i] = sum(w / (60 + rk[i] + 1) for rk, w in weights if i in rk)
        if not re.search(r"\btest", query, re.I):
            for i in fused:
                if self.is_test[i]:
                    fused[i] *= TEST_PENALTY
        best = sorted(fused, key=lambda i: -fused[i])[:k]
        return [Hit(self.chunks[i], fused[i], d_rank.get(i), k_rank.get(i)) for i in best]

    def file_text(self, path: str) -> str | None:
        """Return a saved source file (used by the get_file tool), refusing paths outside the repo."""
        f = self.folder / "files" / path
        if f.resolve().is_relative_to((self.folder / "files").resolve()) and f.is_file():
            return f.read_text()
        return None
