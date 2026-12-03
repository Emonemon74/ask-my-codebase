"""Sign in with GitHub (faked), saved conversations and reviews, share links, and access control."""

import json
import os
from urllib.parse import parse_qs, urlparse

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, make_url, text

import amc.api as api
import amc.index as index_mod
from amc import auth, db, llm
from amc.chunker import chunk_file
from amc.config import settings
from amc.index import RepoIndex
from amc.registry import Registry

SRC = {
    "app/security.py": "def get_password_hash(p):\n    return p\n\n\ndef verify_password(p, h):\n    return get_password_hash(p) == h\n",
}
RID = "o__demo__abc123"
DIFF = "\n".join(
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


@pytest.fixture
def client(tmp_path, monkeypatch):
    # A fresh database per test, built by the real migrations: SQLite by default, or the Postgres in
    # AMC_TEST_DATABASE_URL (CI and `docker compose up -d db` locally) to prove both work.
    url = os.environ.get("AMC_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'app.db'}"
    if url.startswith("postgresql"):
        # The schema is wiped before every test, so never point this at a real database.
        name = make_url(url).database or ""
        if not name.endswith("_test"):
            pytest.fail(
                f"AMC_TEST_DATABASE_URL must name a throwaway database ending in _test, not {name!r}", pytrace=False
            )
        reset = create_engine(url)
        with reset.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
        reset.dispose()
    monkeypatch.setattr(settings, "database_url", url)
    monkeypatch.setattr(settings, "secret_key", "test-secret-" + "x" * 32)
    monkeypatch.setattr(settings, "github_client_id", "cid")
    monkeypatch.setattr(settings, "github_client_secret", "csecret")
    monkeypatch.setattr(settings, "public_url", "http://testserver")
    db.engine.cache_clear()
    db._sessions.cache_clear()
    db.migrate()

    monkeypatch.setattr(index_mod, "embed", lambda texts, query=False: np.ones((len(texts), 4), dtype="float32") / 2)
    reg = Registry(tmp_path)
    folder = tmp_path / "repos" / RID
    for path, source in SRC.items():
        (folder / "files" / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / "files" / path).write_text(source)
    RepoIndex.build(
        folder,
        [c for p, s in SRC.items() for c in chunk_file(p, s)],
        {"id": RID, "slug": "o/demo", "sha": "abc123", "ref": "main", "files": 1, "embed_model": settings.embed_model},
    )
    monkeypatch.setattr(api, "registry", reg)
    monkeypatch.setattr(llm, "stream_chat", lambda msgs, **kw: iter(["It hashes ", "the password [1]."]))
    monkeypatch.setattr(llm, "chat", lambda *a, **k: "**What changed** ...")
    api.limiter.clear()
    yield TestClient(api.app)
    db.engine().dispose()  # release pooled connections (Postgres) before the next test resets the schema
    db.engine.cache_clear()
    db._sessions.cache_clear()


def sign_in(c: TestClient, monkeypatch, gid=42, login="octocat", next_path="/"):
    monkeypatch.setattr(auth, "exchange_code", lambda code: f"token-for-{code}")
    monkeypatch.setattr(
        auth,
        "fetch_profile",
        lambda token: {"id": gid, "login": login, "name": login.title(), "avatar_url": "https://x/a.png"},
    )
    r = c.get("/api/auth/github/login", params={"next": next_path}, follow_redirects=False)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    return c.get("/api/auth/github/callback", params={"code": "abc", "state": state}, follow_redirects=False)


def ask(c: TestClient, question="How are passwords hashed?", conversation_id=None):
    r = c.post("/api/ask/stream", json={"repo": "o/demo", "question": question, "conversation_id": conversation_id})
    events = []
    for block in r.text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.split("\n"))
        events.append((lines["event"], json.loads(lines["data"])))
    return dict(events)  # event name -> its data (last one wins)


# ---------------------------------------------------------------- login
def test_logged_out_and_login_redirect(client):
    assert client.get("/api/auth/me").json() == {"user": None, "login_enabled": True}
    r = client.get("/api/auth/github/login", params={"next": "/repos/x"}, follow_redirects=False)
    assert r.status_code == 302
    url = urlparse(r.headers["location"])
    q = parse_qs(url.query)
    assert url.netloc == "github.com" and q["client_id"] == ["cid"] and q["scope"] == ["read:user"]
    assert q["redirect_uri"] == ["http://testserver/api/auth/github/callback"]
    assert auth.STATE_COOKIE in r.cookies


def test_full_login_sets_a_session_and_returns_to_the_page(client, monkeypatch):
    r = sign_in(client, monkeypatch, next_path="/repos/o__demo__abc123")
    assert r.status_code == 303 and r.headers["location"] == "/repos/o__demo__abc123"
    me = client.get("/api/auth/me").json()["user"]
    assert me["login"] == "octocat" and me["name"] == "Octocat"
    # logging in again updates the same user instead of creating a second one
    sign_in(client, monkeypatch, login="octocat-renamed")
    assert client.get("/api/auth/me").json()["user"]["id"] == me["id"]


def test_wrong_state_is_rejected(client, monkeypatch):
    monkeypatch.setattr(auth, "exchange_code", lambda code: pytest.fail("must not exchange a code with a bad state"))
    client.get("/api/auth/github/login", follow_redirects=False)
    r = client.get("/api/auth/github/callback", params={"code": "abc", "state": "forged"}, follow_redirects=False)
    assert r.headers["location"].startswith("/?login=failed&reason=state")
    assert client.get("/api/auth/me").json()["user"] is None


def test_callback_without_a_started_login_is_rejected(client):
    r = client.get("/api/auth/github/callback", params={"code": "abc", "state": "x"}, follow_redirects=False)
    assert r.headers["location"].startswith("/?login=failed&reason=expired")


@pytest.mark.parametrize(
    "target", ["https://evil.example/", "//evil.example", "/\\evil.example", "javascript:alert(1)"]
)
def test_no_open_redirect_after_login(client, monkeypatch, target):
    r = sign_in(client, monkeypatch, next_path=target)
    assert r.headers["location"] == "/"


def test_tampered_or_forged_session_cookie_is_ignored(client, monkeypatch):
    from itsdangerous import URLSafeTimedSerializer

    sign_in(client, monkeypatch)
    good = client.cookies.get(auth.SESSION_COOKIE)
    assert client.get("/api/auth/me").json()["user"] is not None
    # 1) the payload edited (uid changed) but the old signature kept
    payload, rest = good.split(".", 1)
    forged_payload = URLSafeTimedSerializer("x").dumps({"uid": 999}).split(".", 1)[0]
    # 2) a cookie signed with a different key, claiming to be user 1
    wrong_key = URLSafeTimedSerializer("attacker-key", salt="amc-session").dumps({"uid": 1})
    for bad in (forged_payload + "." + rest, wrong_key, good[:-4] + "AAAA"):
        client.cookies.clear()
        client.cookies.set(auth.SESSION_COOKIE, bad)
        assert client.get("/api/auth/me").json()["user"] is None, bad
    client.cookies.clear()
    client.cookies.set(auth.SESSION_COOKIE, good)
    assert client.get("/api/auth/me").json()["user"]["login"] == "octocat"  # the real one still works


def test_logout(client, monkeypatch):
    sign_in(client, monkeypatch)
    assert client.post("/api/auth/logout").status_code == 200
    client.cookies.clear()  # the browser drops the cookie when told to
    assert client.get("/api/auth/me").json()["user"] is None


def test_login_disabled_without_credentials(client, monkeypatch):
    monkeypatch.setattr(settings, "github_client_id", "")
    assert client.get("/api/auth/me").json()["login_enabled"] is False
    assert client.get("/api/auth/github/login", follow_redirects=False).status_code == 503


# ---------------------------------------------------------------- conversations
def test_logged_out_questions_are_not_saved(client):
    ev = ask(client)
    assert ev["meta"]["conversation_id"] is None and ev["done"]["conversation_id"] is None
    assert client.get("/api/conversations").status_code == 401


def test_signed_in_questions_are_saved_and_continue_a_conversation(client, monkeypatch):
    sign_in(client, monkeypatch)
    first = ask(client)
    assert first["meta"]["conversation_id"] is None  # nothing exists until an answer is saved
    cid = first["done"]["conversation_id"]
    assert cid
    second = ask(client, "And how is it verified?", conversation_id=cid)
    assert second["meta"]["conversation_id"] == cid and second["done"]["conversation_id"] == cid
    listed = client.get("/api/conversations").json()
    assert [c["title"] for c in listed] == ["How are passwords hashed?"]
    full = client.get(f"/api/conversations/{cid}").json()
    assert [m["question"] for m in full["messages"]] == ["How are passwords hashed?", "And how is it verified?"]
    assert full["messages"][0]["answer"] == "It hashes the password [1]."
    assert full["messages"][0]["sources"][0]["path"] == "app/security.py"


def test_users_cannot_see_each_others_history(client, monkeypatch):
    sign_in(client, monkeypatch, gid=1, login="alice")
    cid = ask(client)["done"]["conversation_id"]
    sign_in(client, monkeypatch, gid=2, login="bob")
    assert client.get("/api/conversations").json() == []
    assert client.get(f"/api/conversations/{cid}").status_code == 404
    assert client.delete(f"/api/conversations/{cid}").status_code == 404
    assert client.post(f"/api/conversations/{cid}/share").status_code == 404
    # bob passing alice's conversation id starts his own conversation instead of writing into hers
    other = ask(client, conversation_id=cid)["done"]["conversation_id"]
    assert other != cid


def test_share_link_is_read_only_and_revocable(client, monkeypatch):
    sign_in(client, monkeypatch)
    cid = ask(client)["done"]["conversation_id"]
    token = client.post(f"/api/conversations/{cid}/share").json()["token"]
    assert len(token) >= 20
    client.cookies.clear()  # a visitor who isn't signed in
    shared = client.get(f"/api/shared/c/{token}").json()
    assert shared["owner"] == "octocat" and shared["messages"][0]["answer"].startswith("It hashes")
    sign_in(client, monkeypatch)
    client.delete(f"/api/conversations/{cid}/share")
    assert client.get(f"/api/shared/c/{token}").status_code == 404


def test_delete_conversation_removes_its_messages(client, monkeypatch):
    sign_in(client, monkeypatch)
    cid = ask(client)["done"]["conversation_id"]
    assert client.delete(f"/api/conversations/{cid}").json() == {"ok": True}
    assert client.get(f"/api/conversations/{cid}").status_code == 404
    with db._sessions()() as s:
        assert s.query(db.Message).count() == 0  # cascade


# ---------------------------------------------------------------- reviews
def test_reviews_are_saved_for_signed_in_users_and_shareable(client, monkeypatch):
    assert "review_id" not in client.post("/api/impact", json={"repo": "o/demo", "diff": DIFF}).json()  # logged out
    sign_in(client, monkeypatch)
    rid = client.post("/api/impact", json={"repo": "o/demo", "diff": DIFF}).json()["review_id"]
    listed = client.get("/api/reviews").json()
    assert listed[0]["id"] == rid and listed[0]["title"] == "Pasted diff" and listed[0]["changed"] == 1
    assert client.get(f"/api/reviews/{rid}").json()["result"]["changed"][0]["name"] == "get_password_hash"
    token = client.post(f"/api/reviews/{rid}/share").json()["token"]
    client.cookies.clear()
    assert client.get(f"/api/shared/r/{token}").json()["result"]["summary"]["changed_symbols"] == 1
    assert client.get("/api/reviews").status_code == 401


def test_failed_answers_leave_no_empty_conversation(client, monkeypatch):
    def down(msgs, **kw):
        raise llm.LLMUnavailable("The AI is busy right now (RateLimitError); showing search results only.")
        yield  # pragma: no cover

    sign_in(client, monkeypatch)
    monkeypatch.setattr(llm, "stream_chat", down)
    ev = ask(client)
    assert "error" in ev and "done" not in ev
    assert client.get("/api/conversations").json() == []


def test_github_profile_without_an_id_fails_cleanly(client, monkeypatch):
    monkeypatch.setattr(auth, "exchange_code", lambda code: "t")
    monkeypatch.setattr(auth, "fetch_profile", lambda token: {"login": "no-id"})
    r = client.get("/api/auth/github/login", follow_redirects=False)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    r = client.get("/api/auth/github/callback", params={"code": "abc", "state": state}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/?login=failed&reason=github")


@pytest.mark.parametrize("bad", ["short", "# signs session cookies, a comment that became the value"])
def test_weak_secret_key_is_refused(monkeypatch, bad):
    from amc import auth

    monkeypatch.setattr(settings, "secret_key", bad)
    with pytest.raises(RuntimeError, match="too weak"):
        auth.secret_key()


def test_server_refuses_to_start_with_a_weak_secret_key(monkeypatch):
    from fastapi.testclient import TestClient

    from amc.api import app

    monkeypatch.setattr(settings, "secret_key", "# signs session cookies")
    with pytest.raises(RuntimeError, match="too weak"), TestClient(app):
        pass
