"""The one-click GitHub App setup (manifest flow), with GitHub's code exchange faked."""

import json
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from amc import bot_setup


def test_manifest_asks_only_for_what_the_bot_needs():
    m = bot_setup.manifest(
        "my-bot", "https://amc.example/api/github/webhook", "https://amc.example", "http://127.0.0.1:1/callback"
    )
    assert m["default_events"] == ["pull_request"]
    assert m["default_permissions"] == {"contents": "read", "pull_requests": "write", "metadata": "read"}
    assert m["public"] is True and m["hook_attributes"] == {
        "url": "https://amc.example/api/github/webhook",
        "active": True,
    }


@pytest.fixture
def server(tmp_path, monkeypatch):
    creds = {
        "id": 4242,
        "slug": "my-bot",
        "name": "my-bot",
        "html_url": "https://github.com/apps/my-bot",
        "pem": "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----\n",
        "webhook_secret": "s3cret",
    }
    seen = []
    monkeypatch.setattr(bot_setup, "convert", lambda code: seen.append(code) or creds)
    done: dict = {}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    m = json.dumps(bot_setup.manifest("my-bot", "https://x/api/github/webhook", "https://x", "http://127.0.0.1/cb"))
    srv.RequestHandlerClass = bot_setup.make_handler(
        "STATE123", "https://github.com/settings/apps/new", m, tmp_path, done
    )
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", tmp_path, done, seen
    srv.shutdown()


def test_start_page_posts_the_manifest_to_github(server):
    base, *_ = server
    page = httpx.get(base + "/").text
    assert "https://github.com/settings/apps/new?state=STATE123" in page
    assert "&quot;pull_requests&quot;: &quot;write&quot;" in page  # the manifest, HTML-escaped inside the form


def test_wrong_state_is_refused_and_nothing_is_saved(server):
    base, out, done, seen = server
    r = httpx.get(base + "/callback", params={"code": "c1", "state": "forged"})
    assert r.status_code == 400 and seen == [] and not (out / "github-app.pem").exists()


def test_callback_saves_private_credentials(server):
    base, out, done, seen = server
    r = httpx.get(base + "/callback", params={"code": "c1", "state": "STATE123"})
    assert r.status_code == 200 and "App created" in r.text and seen == ["c1"]
    pem, env = out / "github-app.pem", out / "github-app.env"
    for f in (pem, env):
        assert stat.S_IMODE(f.stat().st_mode) == 0o600  # only the owner can read the key and secret
    assert pem.read_text().startswith("-----BEGIN RSA PRIVATE KEY-----")
    lines = dict(line.split("=", 1) for line in env.read_text().splitlines())
    assert lines["GITHUB_APP_ID"] == "4242" and lines["GITHUB_WEBHOOK_SECRET"] == "s3cret"
    assert lines["GITHUB_APP_PRIVATE_KEY_PATH"] == str(pem.resolve())
    assert done["app"]["slug"] == "my-bot" and "s3cret" not in r.text  # the secret is never shown


def test_append_env_keeps_existing_values(tmp_path):
    env, new = tmp_path / ".env", tmp_path / "github-app.env"
    env.write_text("LLM_API_KEY=keep\nGITHUB_APP_ID=already-set")
    new.write_text("GITHUB_APP_ID=4242\nGITHUB_WEBHOOK_SECRET=s\n")
    assert bot_setup.append_env(env, new) == ["GITHUB_WEBHOOK_SECRET"]
    assert env.read_text() == "LLM_API_KEY=keep\nGITHUB_APP_ID=already-set\nGITHUB_WEBHOOK_SECRET=s\n"
    assert bot_setup.append_env(env, new) == []  # running it twice adds nothing


def test_private_app_option():
    assert bot_setup.manifest("b", "https://x/h", "https://x", "http://127.0.0.1/cb", public=False)["public"] is False
