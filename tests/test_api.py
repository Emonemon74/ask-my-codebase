"""REST API tests against a tiny real index (fake embedder, fake AI)."""

import json

import numpy as np
import pytest
from fastapi.testclient import TestClient

import amc.api as api
import amc.index as index_mod
from amc import impact, llm
from amc.chunker import chunk_file
from amc.config import settings
from amc.index import RepoIndex
from amc.registry import Registry

SRC = {
    "app/security.py": "def get_password_hash(p):\n    return p\n\n\ndef verify_password(p, h):\n    return get_password_hash(p) == h\n",
    "app/crud.py": "from app.security import get_password_hash\n\n\ndef create_user(data):\n    return get_password_hash(data)\n",
    "README.md": "# Demo\nA tiny app.\n",
}
RID = "o__demo__abc123"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(index_mod, "embed", lambda texts, query=False: np.ones((len(texts), 4), dtype="float32") / 2)
    reg = Registry(tmp_path)
    folder = tmp_path / "repos" / RID
    for path, text in SRC.items():
        f = folder / "files" / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    chunks = [c for p, s in SRC.items() for c in chunk_file(p, s)]
    RepoIndex.build(
        folder,
        chunks,
        {"id": RID, "slug": "o/demo", "sha": "abc123", "ref": "main", "files": 3, "embed_model": settings.embed_model},
    )
    monkeypatch.setattr(api, "registry", reg)
    api.limiter.clear()
    return TestClient(api.app)


def test_health_and_home(client):
    assert client.get("/api/healthz").json()["ok"] is True
    home = client.get("/")
    assert home.status_code == 200 and "Ask My Codebase" in home.text


def test_list_repos(client):
    repos = client.get("/api/repos").json()
    assert [r["id"] for r in repos] == [RID]


def test_search_returns_ranked_pieces_with_links(client):
    r = client.post("/api/search", json={"repo": "o/demo", "query": "get_password_hash", "k": 3})
    assert r.status_code == 200
    top = r.json()["results"][0]
    assert top["name"] == "get_password_hash" and top["path"] == "app/security.py"
    assert top["url"] == "https://github.com/o/demo/blob/abc123/app/security.py#L1-L2"


def test_search_validation_and_unknown_repo(client):
    assert client.post("/api/search", json={"repo": "o/demo", "query": ""}).status_code == 422
    assert client.post("/api/search", json={"repo": "o/demo", "query": "x", "mode": "magic"}).status_code == 422
    r = client.post("/api/search", json={"repo": "nobody/nothing", "query": "x"})
    assert r.status_code == 404 and "isn't indexed" in r.json()["detail"]


def test_symbol_callers_and_missing(client):
    r = client.get(f"/api/repos/{RID}/symbol", params={"name": "get_password_hash"})
    assert r.status_code == 200
    detail = r.json()["detail"]
    assert {c["name"] for c in detail["callers"]} == {"verify_password", "create_user"}
    assert client.get(f"/api/repos/{RID}/symbol", params={"name": "nope_fn"}).status_code == 404
    assert client.get(f"/api/repos/{RID}/symbol", params={"name": ""}).status_code == 422
    assert client.get(f"/api/repos/{RID}/symbol", params={"name": "x" * 300}).status_code == 422


def test_overview_uses_ai_and_validates_paths(client, monkeypatch):
    tour = {
        "summary": "A demo.",
        "stack": ["Python"],
        "parts": [{"path": "app/", "purpose": "code"}, {"path": "ghost/", "purpose": "invented"}],
        "flow": ["a"],
        "start_here": [{"path": "app/security.py", "why": "hashing"}],
        "questions": ["q?"],
    }
    monkeypatch.setattr(llm, "chat", lambda *a, **k: json.dumps(tour))
    o = client.get(f"/api/repos/{RID}/overview").json()
    assert o["dropped_paths"] == 1 and [p["path"] for p in o["tour"]["parts"]] == ["app/"]
    assert client.get("/api/repos/missing__repo__000/overview").status_code == 404


def test_ask_without_stream_returns_answer_and_graph(client, monkeypatch):
    monkeypatch.setattr(llm, "chat", lambda *a, **k: "It hashes 【1】.")
    r = client.post("/api/ask", json={"repo": "o/demo", "question": "What breaks if I change get_password_hash?"})
    body = r.json()
    assert body["answer"] == "It hashes [1]." and body["notice"] is None
    assert body["graph"] and body["graph"][0]["symbol"]["name"] == "get_password_hash"


def test_ask_when_ai_down_still_returns_sources(client, monkeypatch):
    def down(*a, **k):
        raise llm.LLMUnavailable("The AI is busy right now (RateLimitError); showing search results only.")

    monkeypatch.setattr(llm, "chat", down)
    body = client.post("/api/ask", json={"repo": "o/demo", "question": "how are passwords hashed?"}).json()
    assert body["answer"] is None and "busy" in body["notice"] and body["sources"]


def test_index_rejects_non_github_and_rate_limits(client, monkeypatch):
    r = client.post("/api/repos", json={"url": "https://gitlab.com/a/b"})
    assert r.status_code == 400 and "GitHub" in r.json()["detail"]
    monkeypatch.setitem(api.LIMITS, "index", (2, 3600))
    api.limiter.clear()
    codes = [client.post("/api/repos", json={"url": "https://gitlab.com/a/b"}).status_code for _ in range(3)]
    assert codes == [400, 400, 429]


def test_old_model_index_gives_409(client, monkeypatch):
    monkeypatch.setattr(settings, "embed_model", "some/other-model")
    r = client.post("/api/search", json={"repo": "o/demo", "query": "x"})
    assert r.status_code == 409 and "index it again" in r.json()["detail"]


def test_status_unknown_is_404(client):
    assert client.get("/api/repos/unknown__x__1/status").status_code == 404
    assert client.get(f"/api/repos/{RID}/status").json()["status"] == "ready"


# ---- /api/impact ------------------------------------------------------------
IMPACT_DIFF = "\n".join(
    [
        "diff --git a/app/security.py b/app/security.py",
        "--- a/app/security.py",
        "+++ b/app/security.py",
        "@@ -1,2 +1,2 @@",
        " def get_password_hash(p):",
        "-    return p",
        "+    return p + 'x'",
        "",
    ]
)


def test_impact_from_a_diff(client, monkeypatch):
    monkeypatch.setattr(llm, "chat", lambda *a, **k: "**What changed** hashing")
    r = client.post("/api/impact", json={"repo": "o/demo", "diff": IMPACT_DIFF})
    assert r.status_code == 200
    body = r.json()
    assert [c["name"] for c in body["changed"]] == ["get_password_hash"]
    assert {a["name"] for a in body["affected"]} == {"verify_password", "create_user"}
    assert body["review"].startswith("**What changed**") and body["repo"]["slug"] == "o/demo"


def test_impact_without_ai_still_returns_the_lists(client, monkeypatch):
    def down(*a, **k):
        raise llm.LLMUnavailable("The AI is busy right now (RateLimitError); showing search results only.")

    monkeypatch.setattr(llm, "chat", down)
    body = client.post("/api/impact", json={"repo": "o/demo", "diff": IMPACT_DIFF}).json()
    assert body["review"] is None and body["notice"] and body["changed"]


def test_impact_validation(client):
    assert client.post("/api/impact", json={"diff": IMPACT_DIFF}).status_code == 422  # diff needs a repo
    assert client.post("/api/impact", json={"repo": "o/demo"}).status_code == 422  # nothing to analyse
    assert client.post("/api/impact", json={"repo": "o/demo", "diff": "x", "depth": 9}).status_code == 422
    assert client.post("/api/impact", json={"repo": "nobody/x", "diff": IMPACT_DIFF}).status_code == 404
    bad = client.post("/api/impact", json={"pr_url": "https://github.com/o/r/issues/1"})
    assert bad.status_code == 400 and "pull request" in bad.json()["detail"]


def test_impact_for_a_pr_starts_indexing_then_answers(client, monkeypatch):
    pr = impact.PullRequest("o", "demo", 5, "Fix hash", "abc123", "open", IMPACT_DIFF)
    monkeypatch.setattr(impact, "fetch_pr", lambda url: pr)
    started = []

    class FakeJob:
        status = "embedding"

        def to_dict(self):
            return {"id": "o__demo__abc123", "status": "embedding", "done": 3, "total": 9}

    # 1st call: the PR's commit isn't indexed -> 202 and indexing starts
    monkeypatch.setattr(api.registry, "resolve", lambda ref: None)
    monkeypatch.setattr(api.registry, "start", lambda url: started.append(url) or FakeJob())
    r = client.post("/api/impact", json={"pr_url": "https://github.com/o/demo/pull/5", "review": False})
    assert r.status_code == 202 and r.json()["job"]["status"] == "embedding"
    assert started == ["https://github.com/o/demo/tree/abc123"]

    # re-checking while it indexes must not start another job or use up the index quota
    monkeypatch.setattr(api.registry, "job", lambda rid: FakeJob())
    monkeypatch.setitem(api.LIMITS, "index", (1, 3600))
    api.limiter.clear()
    for _ in range(4):
        assert client.post("/api/impact", json={"pr_url": "https://github.com/o/demo/pull/5"}).status_code == 202
    assert len(started) == 1

    # 2nd call: indexed now -> analysis (with the PR's title)
    real_resolve = Registry.resolve.__get__(api.registry)
    monkeypatch.setattr(api.registry, "resolve", real_resolve)
    r = client.post("/api/impact", json={"pr_url": "https://github.com/o/demo/pull/5", "review": False})
    assert r.status_code == 200 and r.json()["pr"]["title"] == "Fix hash"
    assert [c["name"] for c in r.json()["changed"]] == ["get_password_hash"]


# ---- every search path goes through retrieval.retrieve (so settings apply everywhere) ----
def test_ask_search_and_mcp_use_the_shared_pipeline(client, monkeypatch):
    import amc.mcp_server as mcp_server
    from amc import retrieval

    calls = []
    real = retrieval.retrieve

    def spy(idx, question, k=8, **kw):
        calls.append(question)
        return real(idx, question, k=k, **kw)

    monkeypatch.setattr(api, "retrieve", spy)
    monkeypatch.setattr(mcp_server, "retrieve", spy)
    monkeypatch.setattr(mcp_server, "registry", api.registry)
    monkeypatch.setattr(llm, "chat", lambda *a, **k: "ok")
    client.post("/api/ask", json={"repo": "o/demo", "question": "how are passwords hashed"})
    client.post("/api/search", json={"repo": "o/demo", "query": "hash"})
    client.post("/api/search", json={"repo": "o/demo", "query": "hash", "mode": "dense"})  # diagnostic: direct
    mcp_server.search_code("o/demo", "verify a password")
    assert calls == ["how are passwords hashed", "hash", "verify a password"]


def test_rerank_setting_now_changes_live_answers(client, monkeypatch):
    from amc import rerank
    from amc.config import settings

    class Reverse:
        def rerank(self, q, docs):
            return list(range(len(docs)))  # puts the last candidate first

    monkeypatch.setattr(rerank, "get_model", lambda name: Reverse())
    plain = client.post("/api/search", json={"repo": "o/demo", "query": "password", "k": 3}).json()["results"]
    monkeypatch.setattr(settings, "rerank_model", "fake-reranker")
    reranked = client.post("/api/search", json={"repo": "o/demo", "query": "password", "k": 3}).json()["results"]
    assert [r["name"] for r in plain] != [r["name"] for r in reranked]


def test_symbol_search_for_autocomplete(client):
    r = client.get(f"/api/repos/{RID}/symbols", params={"q": "pass"})
    assert r.status_code == 200
    names = [s["name"] for s in r.json()]
    assert names[:2] == ["get_password_hash", "verify_password"] or set(names) >= {
        "get_password_hash",
        "verify_password",
    }
    exact = client.get(f"/api/repos/{RID}/symbols", params={"q": "create_user"}).json()
    assert exact[0]["name"] == "create_user"  # exact match first
    assert client.get(f"/api/repos/{RID}/symbols", params={"q": ""}).status_code == 422


# ---- metrics and readiness ------------------------------------------------------------
def test_metrics_use_route_templates_not_raw_paths(client):
    client.get(f"/api/repos/{RID}/status")
    client.get("/api/repos/another__repo__000000000000/status")
    body = client.get("/metrics").text
    assert 'route="/api/repos/{rid}/status"' in body  # one series per endpoint
    assert RID not in body  # never the real id (unbounded label values)
    assert "amc_http_request_seconds_bucket" in body and "amc_repos_indexed 1.0" in body


def test_answer_and_llm_metrics(client, monkeypatch):
    from amc import metrics

    monkeypatch.setattr(llm, "stream_chat", lambda msgs, info=None, **kw: iter(["ok"]))
    before = metrics.ASK_OUTCOMES.labels("ok")._value.get()
    client.post("/api/ask/stream", json={"repo": "o/demo", "question": "how are passwords hashed"})
    assert metrics.ASK_OUTCOMES.labels("ok")._value.get() == before + 1
    assert metrics.ASK_FIRST_TOKEN._sum.get() > 0


def test_readyz_reports_the_database(client):
    r = client.get("/api/readyz")
    assert r.status_code == 200 and r.json()["database"] == "ok"


def test_health_route(client):
    r = client.get(f"/api/repos/{RID}/health")
    assert r.status_code == 200
    body = r.json()
    assert set(body["summary"]) >= {"definitions", "unused_private", "unused_public", "untested_public"}
    assert all(item["url"].startswith("https://github.com/") for item in body["hotspots"])
