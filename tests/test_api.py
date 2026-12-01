"""REST API tests against a tiny real index (fake embedder, fake AI)."""

import json

import numpy as np
import pytest
from fastapi.testclient import TestClient

import amc.api as api
import amc.index as index_mod
from amc import llm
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
    api._hits.clear()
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
    api._hits.clear()
    codes = [client.post("/api/repos", json={"url": "https://gitlab.com/a/b"}).status_code for _ in range(3)]
    assert codes == [400, 400, 429]


def test_old_model_index_gives_409(client, monkeypatch):
    monkeypatch.setattr(settings, "embed_model", "some/other-model")
    r = client.post("/api/search", json={"repo": "o/demo", "query": "x"})
    assert r.status_code == 409 and "index it again" in r.json()["detail"]


def test_status_unknown_is_404(client):
    assert client.get("/api/repos/unknown__x__1/status").status_code == 404
    assert client.get(f"/api/repos/{RID}/status").json()["status"] == "ready"
