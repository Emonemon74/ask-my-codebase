"""Private code must never be indexed, whichever token is in use; the bot App's token is used for public reads."""

import httpx
import pytest

from amc import fetch, githubapp, impact
from amc.config import settings
from amc.fetch import FetchError, RepoRef


def client_for(routes: dict[str, httpx.Response], seen: list[str] | None = None) -> httpx.Client:
    def handler(req: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(f"{req.url.path} {req.headers.get('authorization', '-')}")
        for prefix, resp in routes.items():
            if req.url.path.startswith(prefix):
                return resp
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_without_a_token_nothing_is_checked_or_sent():
    seen: list[str] = []
    with client_for({}, seen) as c:
        fetch.ensure_public("o/r", c)
    assert seen == [] and "Authorization" not in fetch._headers()


@pytest.mark.parametrize("token_source", ["github_token", "app"])
def test_private_repo_is_refused_before_download(monkeypatch, token_source):
    if token_source == "github_token":
        monkeypatch.setattr(settings, "github_token", "pat")
    else:
        monkeypatch.setattr(githubapp, "public_read_token", lambda: "app-token")
    seen: list[str] = []
    routes = {"/repos/o/secret": httpx.Response(200, json={"private": True, "visibility": "private"})}
    with client_for(routes, seen) as c, pytest.raises(FetchError, match="Only public"):
        fetch.download_files(RepoRef("o", "secret", None), "a" * 40, c)  # a pinned commit skips resolve_commit
    assert all("/tarball/" not in s for s in seen)  # refused before any code was requested


def test_public_repo_downloads_with_the_app_token_and_the_answer_is_cached(monkeypatch):
    monkeypatch.setattr(githubapp, "public_read_token", lambda: "app-token")
    seen: list[str] = []
    routes = {
        "/repos/o/pub/tarball": httpx.Response(
            500
        ),  # stop right after the check; the download itself is tested elsewhere
        "/repos/o/pub": httpx.Response(200, json={"private": False, "visibility": "public"}),
    }
    with client_for(routes, seen) as c:
        for _ in range(2):
            with pytest.raises(FetchError, match="Download failed"):
                fetch.download_files(RepoRef("o", "pub", None), "a" * 40, c)
    assert seen.count("/repos/o/pub Bearer app-token") == 1  # visibility looked up once, then cached
    assert seen.count("/repos/o/pub/tarball/" + "a" * 40 + " Bearer app-token") == 2


def test_private_pull_request_is_refused(monkeypatch):
    monkeypatch.setattr(githubapp, "public_read_token", lambda: "app-token")
    pr = {"base": {"repo": {"private": True}, "sha": "b" * 40}, "head": {"sha": "a" * 40}, "changed_files": 1}

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=pr)

    real = httpx.Client
    monkeypatch.setattr(impact.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler)))
    with pytest.raises(FetchError, match="Only public"):
        impact.fetch_pr("https://github.com/o/secret/pull/1", use_cache=False)


def test_token_order_bot_job_then_github_token_then_app(monkeypatch):
    monkeypatch.setattr(githubapp, "public_read_token", lambda: "app-token")
    assert fetch.current_token() == "app-token"
    monkeypatch.setattr(settings, "github_token", "pat")
    assert fetch.current_token() == "pat"
    t = fetch.token_override.set("installation")
    try:
        assert fetch.current_token() == "installation"
    finally:
        fetch.token_override.reset(t)


def test_app_read_token_falls_back_to_anonymous_when_github_fails(monkeypatch):
    monkeypatch.setattr(githubapp, "configured", lambda: True)
    monkeypatch.setattr(githubapp, "app_jwt", lambda: "jwt")
    calls = []

    def handler(req):
        calls.append(req.url.path)
        return httpx.Response(503)

    monkeypatch.setattr(githubapp, "_client", lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    assert githubapp.public_read_token() == "" and githubapp.public_read_token() == ""
    assert calls == ["/app/installations"]  # after a failure it waits a minute instead of retrying every request


def test_app_read_token_uses_the_first_installation(monkeypatch):
    monkeypatch.setattr(githubapp, "configured", lambda: True)
    monkeypatch.setattr(githubapp, "app_jwt", lambda: "jwt")
    monkeypatch.setattr(githubapp, "installation_token", lambda i: f"tok-{i}")

    def handler(req):
        return httpx.Response(200, json=[{"id": 42}, {"id": 7}])

    monkeypatch.setattr(githubapp, "_client", lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    assert githubapp.public_read_token() == "tok-42"
