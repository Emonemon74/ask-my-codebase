"""HTTP API + the one-page website."""

import time
from collections import defaultdict, deque
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import callgraph, llm, overview
from .config import settings
from .fetch import FetchError
from .registry import Registry, blob_url

app = FastAPI(title="Ask My Codebase")
registry = Registry()
WEB = Path(__file__).parent / "web"

# Small per-visitor limits so a public demo can't burn the free AI quota or the CPU.
_hits: dict[tuple[str, str], deque] = defaultdict(deque)
LIMITS = {"index": (5, 3600), "ask": (30, 600)}


def limit(request: Request, bucket: str) -> None:
    ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0].strip()
    n, window = LIMITS[bucket]
    q, now = _hits[(bucket, ip)], time.time()
    while q and q[0] < now - window:
        q.popleft()
    if len(q) >= n:
        raise HTTPException(429, f"Too many requests, please wait a few minutes.")
    q.append(now)


class IndexReq(BaseModel):
    url: str = Field(max_length=300)


class AskReq(BaseModel):
    repo: str = Field(max_length=300)
    question: str = Field(min_length=2, max_length=1000)
    k: int = Field(8, ge=1, le=20)
    history: list[dict] = Field(default_factory=list, max_length=12)


class SearchReq(BaseModel):
    repo: str = Field(max_length=300)
    query: str = Field(min_length=1, max_length=500)
    k: int = Field(8, ge=1, le=30)
    mode: str = Field("hybrid", pattern="^(hybrid|dense|keyword)$")


def _index_for(ref: str):
    rid = registry.resolve(ref)
    if not rid:
        raise HTTPException(404, "That repo isn't indexed yet.")
    try:
        return registry.get(rid)
    except KeyError:
        raise HTTPException(409, "This repo was indexed with an older model. Please index it again.")


@app.get("/")
def home():
    return FileResponse(WEB / "index.html")


@app.get("/api/healthz")
def healthz():
    return {"ok": True, "llm": bool(settings.llm_api_key), "embed_model": settings.embed_model}


@app.get("/api/repos")
def list_repos():
    return registry.list()


@app.post("/api/repos")
def index_repo(body: IndexReq, request: Request):
    limit(request, "index")
    try:
        job = registry.start(body.url)
    except FetchError as e:
        raise HTTPException(400, str(e))
    return job.to_dict()


@app.get("/api/repos/{rid}/status")
def status(rid: str):
    job = registry.job(rid)
    if job:
        return job.to_dict()
    if registry.resolve(rid):
        return {"id": rid, "status": "ready"}
    raise HTTPException(404, "Unknown repo")


@app.get("/api/repos/{rid}/overview")
def repo_overview(rid: str, request: Request, refresh: bool = False):
    idx = _index_for(rid)
    if refresh or not (idx.folder / "overview.json").exists():
        limit(request, "ask")  # only generating a tour costs an AI call; cached reads are free
    return overview.get_overview(idx, refresh=refresh)


@app.get("/api/repos/{rid}/symbol")
def symbol(rid: str, name: str, path: str | None = None):
    """Who calls `name`, what it calls, and what could break if it changes."""
    idx = _index_for(rid)
    graph = callgraph.get_graph(idx)
    found = graph.find(name, path)
    if not found:
        raise HTTPException(404, f"No function or class named '{name}' found.")
    return {
        "matches": [{"name": n.name, "path": n.path, "kind": n.kind, "start": n.start} for n in found[:10]],
        "detail": callgraph.describe(graph, found[0], idx.meta, blob_url),
    }


@app.post("/api/search")
def search(body: SearchReq):
    idx = _index_for(body.repo)
    hits = idx.search(body.query, k=body.k, mode=body.mode)
    return {"repo": idx.meta, "results": llm.sources(hits, idx.meta)}


@app.post("/api/ask")
def ask(body: AskReq, request: Request):
    limit(request, "ask")
    idx = _index_for(body.repo)
    hits = idx.search(body.question, k=body.k)
    graph = callgraph.get_graph(idx)
    details = [callgraph.describe(graph, n, idx.meta, blob_url) for n in callgraph.symbols_in(graph, body.question)]
    out = {"repo": idx.meta, "sources": llm.sources(hits, idx.meta), "graph": details, "answer": None, "notice": None}
    try:
        facts = "\n\n".join(callgraph.facts_text(d) for d in details)
        out["answer"] = llm.answer(body.question, hits, idx.meta, body.history, graph_facts=facts)
    except llm.LLMUnavailable as e:
        out["notice"] = str(e)
    return out
