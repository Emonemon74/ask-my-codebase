"""HTTP API + the one-page website."""

import json
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import auth, callgraph, db, history, impact, llm, overview
from .auth import current_user
from .config import settings
from .db import User
from .fetch import FetchError, RepoRef
from .registry import Registry, blob_url, repo_id
from .retrieval import retrieve


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if settings.auto_migrate:
        db.migrate()  # create/upgrade the history tables (SQLite by default, Postgres with DATABASE_URL)
    yield


app = FastAPI(title="Ask My Codebase", lifespan=lifespan)
app.include_router(auth.router)
app.include_router(history.router)
registry = Registry()
WEB = Path(__file__).parent / "web"

# Small per-visitor limits so a public demo can't burn the free AI quota or the CPU.
_hits: dict[tuple[str, str], deque] = defaultdict(deque)
LIMITS = {"index": (5, 3600), "ask": (30, 600)}


def client_ip(request: Request) -> str:
    """The visitor's IP. X-Forwarded-For is only trusted for the hops our own proxies added:
    a visitor can put anything at the LEFT of that header, but not at the right."""
    direct = request.client.host if request.client else "?"
    if settings.trusted_proxies <= 0:
        return direct
    hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
    return hops[-settings.trusted_proxies] if len(hops) >= settings.trusted_proxies else direct


def limit(request: Request, bucket: str) -> None:
    n, window = LIMITS[bucket]
    now = time.time()
    if len(_hits) > 10_000:  # forget idle visitors so the table can't grow forever
        for key in [k for k, q in _hits.items() if not q or q[-1] < now - 3600]:
            del _hits[key]
    q = _hits[(bucket, client_ip(request))]
    while q and q[0] < now - window:
        q.popleft()
    if len(q) >= n:
        raise HTTPException(429, "Too many requests, please wait a few minutes.")
    q.append(now)


class IndexReq(BaseModel):
    url: str = Field(max_length=300)


class AskReq(BaseModel):
    repo: str = Field(max_length=300)
    question: str = Field(min_length=2, max_length=1000)
    k: int = Field(8, ge=1, le=20)
    history: list[dict] = Field(default_factory=list, max_length=12)
    conversation_id: str | None = Field(None, max_length=40)  # signed-in users: append to this saved conversation


class ImpactReq(BaseModel):
    repo: str | None = Field(None, max_length=300)  # needed with `diff`; not with `pr_url`
    diff: str | None = Field(None, max_length=400_000)
    pr_url: str | None = Field(None, max_length=300)
    depth: int = Field(3, ge=1, le=5)
    review: bool = True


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
        raise HTTPException(409, "This repo was indexed with an older model. Please index it again.") from None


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
        raise HTTPException(400, str(e)) from None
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
    cache = idx.folder / "overview.json"
    if refresh or not cache.exists() or json.loads(cache.read_text()).get("version") != overview.VERSION:
        limit(request, "ask")  # only generating a tour costs an AI call; cached reads are free
    return overview.get_overview(idx, refresh=refresh)


@app.get("/api/repos/{rid}/symbols")
def symbols(rid: str, q: str = Query(min_length=1, max_length=100), limit: int = Query(20, ge=1, le=50)):
    """Find functions/classes by (part of) their name, for autocomplete in the call-graph explorer."""
    graph = callgraph.get_graph(_index_for(rid))
    return [
        {"name": n.name, "kind": n.kind, "path": n.path, "start": n.start, "is_test": n.is_test}
        for n in graph.search(q, limit)
    ]


@app.get("/api/repos/{rid}/symbol")
def symbol(rid: str, name: str = Query(min_length=1, max_length=200), path: str | None = Query(None, max_length=500)):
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


@app.post("/api/impact")
def change_impact(body: ImpactReq, request: Request, user: User | None = Depends(current_user)):
    """What does a change break, and which tests should run? Give a GitHub `pr_url`, or a unified `diff`
    plus the `repo` (indexed at the commit AFTER the change). A PR whose commit isn't indexed yet starts
    indexing and answers 202; poll /api/repos/{id}/status, then call again."""
    pr = None
    if body.pr_url:
        try:
            pr = impact.fetch_pr(body.pr_url)
            rid = repo_id(RepoRef(pr.owner, pr.repo), pr.head_sha)
            if not registry.resolve(rid):
                job = registry.job(rid)
                if job is None or job.status == "error":
                    limit(request, "index")  # only the call that STARTS indexing counts, not re-checks while it runs
                    job = registry.start(pr.index_url)
                if job.status != "ready":
                    return JSONResponse({"status": "indexing", "job": job.to_dict(), "repo_id": rid}, status_code=202)
        except FetchError as e:
            raise HTTPException(400, str(e)) from None
        idx, diff = _index_for(rid), pr.diff
    elif body.diff and body.repo:
        idx, diff = _index_for(body.repo), body.diff
    else:
        raise HTTPException(422, "Send a pr_url, or a diff together with the repo it applies to.")
    result = impact.analyse(idx, diff, depth=body.depth)
    if body.review:
        limit(request, "ask")
        impact.add_review(result, diff)
    result["repo"] = {"id": idx.meta["id"], "slug": idx.meta["slug"], "sha": idx.meta["sha"]}
    if pr:
        result["pr"] = {"title": pr.title, "number": pr.number, "state": pr.state, "head_sha": pr.head_sha}
        result["no_patch"] = pr.no_patch
    if user is not None:  # signed in: keep it in their history
        with history.session_scope() as s:
            title = pr.title if pr else "Pasted diff"
            result["review_id"] = history.save_review(s, user.id, body.pr_url or "", idx.meta["id"], title, result)
    return result


@app.post("/api/search")
def search(body: SearchReq):
    idx = _index_for(body.repo)
    # The default (hybrid) goes through the same pipeline as answers, so REWRITE_QUERIES / RERANK_MODEL apply;
    # `dense` and `keyword` are diagnostic modes that query one side of the index directly.
    hits = (
        retrieve(idx, body.query, k=body.k).hits
        if body.mode == "hybrid"
        else idx.search(body.query, k=body.k, mode=body.mode)
    )
    return {"repo": idx.meta, "results": llm.sources(hits, idx.meta)}


def _prepare(body: AskReq):
    """Search + call graph for a question: everything except the AI's written answer."""
    idx = _index_for(body.repo)
    hits = retrieve(idx, body.question, k=body.k).hits
    graph = callgraph.get_graph(idx)
    details = [callgraph.describe(graph, n, idx.meta, blob_url) for n in callgraph.symbols_in(graph, body.question)]
    facts = "\n\n".join(callgraph.facts_text(d) for d in details)
    msgs = llm.build_messages(body.question, hits, idx.meta, body.history, graph_facts=facts)
    return idx, hits, details, msgs


@app.post("/api/ask")
def ask(body: AskReq, request: Request):
    limit(request, "ask")
    idx, hits, details, msgs = _prepare(body)
    out = {"repo": idx.meta, "sources": llm.sources(hits, idx.meta), "graph": details, "answer": None, "notice": None}
    info: dict = {}
    try:
        out["answer"] = llm.fix_citations(llm.chat(msgs, info=info))
        out["model"] = info.get("model")
    except llm.LLMUnavailable as e:
        out["notice"] = str(e)
    return out


def _sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


@app.post("/api/ask/stream")
def ask_stream(body: AskReq, request: Request, user: User | None = Depends(current_user)):
    """Same as /api/ask, but as Server-Sent Events: `meta` (sources + call graph) right away,
    then `token` pieces as the AI writes, then `done` with the full answer and timings."""
    limit(request, "ask")
    t0 = time.perf_counter()
    idx, hits, details, msgs = _prepare(body)
    sources = llm.sources(hits, idx.meta)
    conversation_id = None
    if user is not None:  # signed in: the turn is saved to a conversation (created on the first question)
        with history.session_scope() as s:
            conversation_id = history.start_conversation(
                s, user.id, body.conversation_id, idx.meta["id"], idx.meta["slug"], body.question
            )

    def events():
        yield _sse(
            "meta",
            {
                "repo": idx.meta,
                "sources": sources,
                "graph": details,
                "search_ms": round((time.perf_counter() - t0) * 1000),
                "conversation_id": conversation_id,
            },
        )
        parts, first, info = [], None, {}
        try:
            for piece in llm.stream_chat(msgs, info=info):
                if first is None:
                    first = time.perf_counter()
                parts.append(piece)
                yield _sse("token", {"t": piece})
        except llm.LLMUnavailable as e:
            yield _sse("error", {"notice": str(e)})
            return
        except llm.LLMInterrupted as e:
            yield _sse("error", {"notice": str(e), "partial": True})
        end = time.perf_counter()
        answer = llm.fix_citations("".join(parts))
        timing = {
            "first_token_ms": round((first - t0) * 1000) if first else None,
            "total_ms": round((end - t0) * 1000),
            "model": info.get("model"),
        }
        if conversation_id and answer:
            with history.session_scope() as s:  # own session: the request's has closed by now
                history.save_turn(s, conversation_id, body.question, answer, sources, details, **timing)
        yield _sse("done", {"answer": answer, **timing, "conversation_id": conversation_id})

    return StreamingResponse(
        events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )
