"""The GitHub PR bot, with GitHub faked: webhooks, comments, duplicates, private repos, failures, sanitising."""

import hashlib
import hmac
import json
import time

import httpx
import jwt
import numpy as np
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

import amc.api as api
import amc.index as index_mod
from amc import bot, db, githubapp, impact, llm
from amc.chunker import chunk_file
from amc.config import settings
from amc.fetch import _headers, token_override
from amc.index import RepoIndex
from amc.registry import Registry

REAL_START = bot._start  # captured before any fixture replaces it
SECRET = "webhook-secret"
SHA1, SHA2 = "a" * 40, "b" * 40
SRC = {
    "app/security.py": "def get_password_hash(p):\n    return p\n\n\ndef verify_password(p, h):\n    return get_password_hash(p) == h\n",
    "tests/test_security.py": "from app.security import verify_password\n\n\ndef test_verify():\n    assert verify_password('a', 'a')\n",
}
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


def sign(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def pr_event(sha=SHA1, action="opened", private=False, draft=False, state="open", number=7):
    return {
        "action": action,
        "installation": {"id": 99},
        "repository": {"full_name": "o/demo", "private": private},
        "pull_request": {"number": number, "state": state, "draft": draft, "head": {"sha": sha}},
    }


class FakeGitHub:
    """Stands in for InstallationClient: records every comment write."""

    def __init__(self):
        self.created, self.updated = [], []
        self.next_id = 1000

    def create_comment(self, repo, number, body):
        self.next_id += 1
        self.created.append((repo, number, body))
        return self.next_id

    def update_comment(self, repo, comment_id, body):
        self.updated.append((repo, comment_id, body))


@pytest.fixture
def env(tmp_path, monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    monkeypatch.setattr(settings, "github_app_id", "12345")
    monkeypatch.setattr(settings, "github_app_private_key", pem.decode())
    monkeypatch.setattr(settings, "github_webhook_secret", SECRET)
    monkeypatch.setattr(settings, "public_url", "https://amc.example")
    monkeypatch.setattr(settings, "redis_url", "")
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path / 'app.db'}")
    # the developer's .env may limit the bot (beta allowlist, daily cap); tests start from the defaults
    monkeypatch.setattr(settings, "bot_allowed_owners", "")
    monkeypatch.setattr(settings, "bot_daily_runs_per_owner", 30)
    db.engine.cache_clear()
    db._sessions.cache_clear()
    db.migrate()

    monkeypatch.setattr(index_mod, "embed", lambda texts, query=False: np.ones((len(texts), 4), dtype="float32") / 2)
    reg = Registry(tmp_path)
    for sha in (SHA1, SHA2):  # both commits already indexed: the bot's registry.start() finds them "ready"
        folder = tmp_path / "repos" / f"o__demo__{sha[:12]}"
        for path, text in SRC.items():
            (folder / "files" / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / "files" / path).write_text(text)
        RepoIndex.build(
            folder,
            [c for p, s in SRC.items() for c in chunk_file(p, s)],
            {"id": f"o__demo__{sha[:12]}", "slug": "o/demo", "sha": sha, "embed_model": settings.embed_model},
        )
    bot.set_registry_provider(lambda: reg)
    monkeypatch.setattr(api, "registry", reg)

    gh = FakeGitHub()
    monkeypatch.setattr(githubapp, "installation_token", lambda inst: f"token-for-{inst}")
    monkeypatch.setattr(githubapp, "InstallationClient", lambda token: gh)
    head = {"sha": SHA1}
    seen_tokens = []

    def fake_fetch_pr(url, use_cache=True):
        seen_tokens.append(_headers().get("Authorization"))  # the job's token is in effect while fetching
        return impact.PullRequest("o", "demo", 7, "Hash with salt", head["sha"], "open", DIFF)

    monkeypatch.setattr(impact, "fetch_pr", fake_fetch_pr)
    monkeypatch.setattr(
        llm,
        "chat",
        lambda *a, **k: "Looks fine. cc @octocat see [this](https://evil.example) ![x](https://e/x.png) <script>",
    )
    monkeypatch.setattr(bot, "_start", bot.process_run)  # run the job inline instead of in a thread
    api.limiter.clear()
    yield {"client": TestClient(api.app), "gh": gh, "head": head, "tokens": seen_tokens}
    bot.set_registry_provider(None)  # type: ignore[arg-type]
    db.engine().dispose()
    db.engine.cache_clear()
    db._sessions.cache_clear()


def deliver(client, payload, event="pull_request", secret=SECRET):
    body = json.dumps(payload).encode()
    return client.post(
        "/api/github/webhook",
        content=body,
        headers={
            "X-GitHub-Event": event,
            "X-Hub-Signature-256": sign(body, secret),
            "Content-Type": "application/json",
        },
    )


# ---------------------------------------------------------------- webhook security
def test_only_correctly_signed_webhooks_are_accepted(env):
    c = env["client"]
    body = json.dumps(pr_event()).encode()
    assert c.post("/api/github/webhook", content=body, headers={"X-GitHub-Event": "pull_request"}).status_code == 401
    assert deliver(c, pr_event(), secret="wrong-secret").status_code == 401
    tampered = c.post(
        "/api/github/webhook",
        content=body.replace(b'"opened"', b'"closed"'),
        headers={"X-GitHub-Event": "pull_request", "X-Hub-Signature-256": sign(body)},
    )
    assert tampered.status_code == 401  # signature of a different body
    assert env["gh"].created == []


def test_webhook_unconfigured_is_503(env, monkeypatch):
    monkeypatch.setattr(settings, "github_webhook_secret", "")
    assert deliver(env["client"], pr_event()).status_code == 503


def test_ping_and_ignored_events(env):
    c = env["client"]
    assert deliver(c, {"zen": "hi"}, event="ping").json() == {"ok": True, "pong": True}
    assert "ignored" in deliver(c, {}, event="issues").json()
    assert "ignored" in deliver(c, pr_event(action="closed")).json()
    assert "ignored" in deliver(c, pr_event(state="closed", action="reopened")).json()
    assert deliver(c, pr_event(draft=True)).json() == {"ignored": "draft pull request"}
    assert env["gh"].created == []


def test_private_repos_are_never_indexed_or_commented(env):
    r = deliver(env["client"], pr_event(private=True))
    assert r.status_code == 202 and "private" in r.json()["ignored"]
    assert env["gh"].created == [] and env["tokens"] == []
    assert env["client"].get("/api/github/runs").json()["runs"] == []  # skipped runs aren't listed publicly


# ---------------------------------------------------------------- the analysis and the comment
def test_pr_gets_an_analysing_comment_then_the_result(env):
    r = deliver(env["client"], pr_event())
    assert r.status_code == 202 and "queued" in r.json()
    gh = env["gh"]
    assert len(gh.created) == 1 and "Analysing" in gh.created[0][2]
    final = gh.updated[-1][2]
    assert final.startswith(bot.MARKER)
    assert "get_password_hash" in final
    assert any(level in final for level in ("🔴 high", "🟠 medium", "🟢 low"))
    assert "| Risk | Changed | Why |" in final
    assert "pytest tests/test_security.py::test_verify" in final
    assert "https://amc.example/review?pr=https%3A%2F%2Fgithub.com%2Fo%2Fdemo%2Fpull%2F7" in final
    assert env["tokens"] == ["Bearer token-for-99"]  # the installation token was used for GitHub calls
    assert token_override.get() is None  # and reset after the job
    runs = env["client"].get("/api/github/runs").json()["runs"]
    assert runs[0]["status"] == "done" and runs[0]["summary"]["changed_symbols"] == 1


def test_ai_text_is_sanitised_before_posting(env):
    deliver(env["client"], pr_event())
    final = env["gh"].updated[-1][2]
    review = final.split("AI review")[1]
    assert "@​octocat" in review  # no notification to a real user
    assert "evil.example" not in review and "e/x.png" not in review and "<script>" not in review
    assert "&lt;script&gt;" in review


def test_redelivery_of_the_same_commit_does_nothing(env):
    deliver(env["client"], pr_event())
    again = deliver(env["client"], pr_event(action="reopened"))
    assert again.json() == {"duplicate": True}
    assert len(env["gh"].created) == 1


def test_a_new_push_edits_the_same_comment(env):
    deliver(env["client"], pr_event(SHA1))
    env["head"]["sha"] = SHA2
    deliver(env["client"], pr_event(SHA2, action="synchronize"))
    gh = env["gh"]
    assert len(gh.created) == 1  # one comment per PR
    assert {cid for _, cid, _ in gh.updated} == {1001}
    assert SHA2[:7] in gh.updated[-1][2]


def test_a_commit_superseded_meanwhile_is_skipped(env):
    from sqlalchemy import select

    env["head"]["sha"] = SHA2  # GitHub already has a newer head than the event's commit
    deliver(env["client"], pr_event(SHA1))
    with db._sessions()() as s:
        run = s.scalar(select(db.BotRun).where(db.BotRun.head_sha == SHA1))
        assert run is not None and run.status == "skipped" and "superseded" in run.detail
    assert not any("| Risk |" in body for _, _, body in env["gh"].updated)  # no stale result posted


def test_failure_is_reported_on_the_pr_and_a_redelivery_retries(env, monkeypatch):
    real_analyse = impact.analyse
    broken = {"on": True}

    def maybe_boom(idx, diff, depth=3):
        if broken["on"]:
            raise RuntimeError("analysis exploded")
        return real_analyse(idx, diff, depth)

    monkeypatch.setattr(impact, "analyse", maybe_boom)
    deliver(env["client"], pr_event())
    assert "failed" in env["gh"].updated[-1][2]  # the PR isn't left saying "Analysing…"
    run = env["client"].get("/api/github/runs").json()["runs"][0]
    assert run["status"] == "error" and "exploded" in run["detail"]
    broken["on"] = False
    retry = deliver(env["client"], pr_event(action="reopened"))  # same commit again: a failed run is retried
    assert "queued" in retry.json()
    assert env["client"].get("/api/github/runs").json()["runs"][0]["status"] == "done"
    assert "get_password_hash" in env["gh"].updated[-1][2]


# ---------------------------------------------------------------- helpers
def test_sanitize_ai_cases():
    s = bot.sanitize_ai(
        "Ping @alice and @bob-1, not email a@b.com or `@decorator`. [docs](http://x.y) http://bad.example/p <b>hi</b>"
    )
    assert "@​alice" in s and "@​bob-1" in s
    assert "a@b.com" in s and "`@decorator`" in s  # emails and code aren't mentions
    assert "docs" in s and "http://x.y" not in s and "bad.example" not in s and "<b>" not in s


def test_untrusted_paths_cannot_break_out_of_code_spans():
    assert bot._code("evil`](https://x)`.py") == "`evil'](https://x)'.py`"


def test_app_jwt_is_signed_and_short_lived(env):
    token = githubapp.app_jwt(now=1_000_000)
    public = serialization.load_pem_private_key(githubapp.private_key().encode(), None).public_key()
    claims = jwt.decode(token, public, algorithms=["RS256"], options={"verify_exp": False})
    assert claims["iss"] == "12345" and claims["exp"] - claims["iat"] == 600 and claims["iat"] == 1_000_000 - 60


def test_installation_tokens_are_cached_until_near_expiry(monkeypatch):
    githubapp._tokens.clear()
    monkeypatch.setattr(githubapp, "app_jwt", lambda now=None: "app-jwt")
    calls = []
    expiry = {"at": time.time() + 3600}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.headers["Authorization"] == "Bearer app-jwt"
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expiry["at"]))
        return httpx.Response(201, json={"token": f"t{len(calls)}", "expires_at": stamp})

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(githubapp, "_client", lambda: httpx.Client(transport=transport))
    assert githubapp.installation_token(5) == "t1"
    assert githubapp.installation_token(5) == "t1" and len(calls) == 1  # cached
    expiry["at"] = time.time() + 60
    githubapp._tokens[5] = ("t1", time.time() + 60)  # about to expire
    assert githubapp.installation_token(5) == "t2" and len(calls) == 2  # refreshed


def test_verify_signature_rejects_bad_headers(env):
    body = b'{"a":1}'
    assert githubapp.verify_signature(body, sign(body))
    for header in (None, "", "sha1=abc", "sha256=", sign(body, "other")):
        assert not githubapp.verify_signature(body, header)


def test_changed_tests_are_listed_separately_from_risks():
    result = {
        "summary": {"changed_symbols": 2, "affected": 0, "affected_confident": 0, "tests": 0},
        "changed": [
            {
                "name": "load",
                "path": "app/x.py",
                "start": 1,
                "url": "u1",
                "is_test": False,
                "risk": {"level": "low", "reasons": []},
            },
            {
                "name": "test_load",
                "path": "tests/test_x.py",
                "start": 1,
                "url": "u2",
                "is_test": True,
                "risk": {"level": "low", "reasons": []},
            },
        ],
        "affected": [],
        "tests": [],
        "removed_still_called": [],
    }
    body = bot.render_comment(result, "https://github.com/o/r/pull/1", SHA1)
    table = body.split("| Risk | Changed | Why |")[1].split("\n\n")[0]
    assert "`load`" in table and "test_load" not in table
    assert "Tests changed in this PR: `test_load`" in body


def test_in_redis_mode_the_job_runs_on_a_worker(env, monkeypatch):
    import fakeredis
    from rq import SimpleWorker

    from amc import jobs, ratelimit, worker

    conn = fakeredis.FakeRedis()
    monkeypatch.setattr(settings, "redis_url", "redis://fake")
    monkeypatch.setattr(jobs, "redis_conn", lambda: conn)
    monkeypatch.setattr(ratelimit, "redis_conn", lambda: conn)
    monkeypatch.setattr(bot, "_start", REAL_START)  # enqueue for real (the fixture runs jobs inline)
    r = bot.handle_event("pull_request", pr_event())
    assert r[0] == 202 and worker.queue().count == 1 and env["gh"].created == []  # queued, nothing done yet
    SimpleWorker([worker.queue()], connection=conn).work(burst=True)
    assert len(env["gh"].created) == 1 and "| Risk |" in env["gh"].updated[-1][2]


def test_unsigned_webhooks_cannot_create_metric_labels(env):
    from amc import metrics

    for i in range(5):
        env["client"].post("/api/github/webhook", content=b"{}", headers={"X-GitHub-Event": f"attacker-{i}"})
    body = env["client"].get("/metrics").text
    assert "attacker-" not in body
    assert 'amc_bot_webhooks_total{event="unverified",status="401"}' in body
    assert metrics.BOT_EVENTS.labels("unverified", "401")._value.get() >= 5


def test_only_allowed_owners_are_analysed(env, monkeypatch):
    monkeypatch.setattr(settings, "bot_allowed_owners", "Someone-Else, another")
    assert bot.handle_event("pull_request", pr_event()) == (202, {"ignored": "owner not on the beta list"})
    assert env["gh"].created == []
    monkeypatch.setattr(settings, "bot_allowed_owners", "someone-else, O")  # case-insensitive
    assert bot.handle_event("pull_request", pr_event(number=8))[0] == 202 and len(env["gh"].created) == 1


def test_daily_limit_per_owner(env, monkeypatch):
    monkeypatch.setattr(settings, "bot_daily_runs_per_owner", 2)
    assert "queued" in bot.handle_event("pull_request", pr_event(number=1))[1]
    assert "queued" in bot.handle_event("pull_request", pr_event(number=2))[1]
    assert bot.handle_event("pull_request", pr_event(number=3)) == (
        202,
        {"ignored": "daily limit reached for this owner"},
    )
    # skipped runs don't use up the limit, and a raised limit lets the next PR through
    monkeypatch.setattr(settings, "bot_daily_runs_per_owner", 3)
    assert "queued" in bot.handle_event("pull_request", pr_event(number=4))[1]


def test_set_webhook_url_patches_the_app_hook_with_the_app_jwt(env, monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"url": "https://new.example/api/github/webhook"})

    monkeypatch.setattr(githubapp, "_client", lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    githubapp.set_webhook_url("https://new.example/api/github/webhook")
    (req,) = seen
    assert req.method == "PATCH" and str(req.url) == "https://api.github.com/app/hook/config"
    assert json.loads(req.content) == {"url": "https://new.example/api/github/webhook"}
    claims = jwt.decode(req.headers["Authorization"].removeprefix("Bearer "), options={"verify_signature": False})
    assert claims["iss"] == "12345"

    monkeypatch.setattr(
        githubapp, "_client", lambda: httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(401)))
    )
    with pytest.raises(githubapp.GitHubAppError):
        githubapp.set_webhook_url("https://x.example/api/github/webhook")


def test_docs_only_comment_says_nothing_to_test():
    result = {
        "summary": {"changed_symbols": 1, "docs_only": 1, "affected": 0, "affected_confident": 0, "tests": 0},
        "changed": [
            {
                "name": "generate_salt",
                "path": "app/kdf.py",
                "start": 84,
                "url": "u",
                "is_test": False,
                "docs_only": True,
                "risk": {"level": "none", "reasons": ["comments/docstrings/formatting only: same code"]},
            },
        ],
        "affected": [],
        "tests": [],
        "removed_still_called": [],
    }
    body = bot.render_comment(result, "https://github.com/o/r/pull/1", SHA1)
    assert "**1** function changed (1 docs only)" in body and "**0** tests to run" in body
    assert "📝 docs only" in body and "nothing to test" in body and "No tests reach" not in body
