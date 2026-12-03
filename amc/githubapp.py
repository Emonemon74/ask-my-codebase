"""Talking to GitHub as a GitHub App.

Authentication has two steps: the App signs a short JWT with its private key (RS256) to prove "I am App N", then
exchanges it for an *installation* token scoped to the repos where the App is installed (valid ~1 h; cached and
refreshed 5 minutes before it expires). Webhook requests are verified with an HMAC of the raw body.
"""

import calendar
import hashlib
import hmac
import threading
import time
from functools import cache
from pathlib import Path

import httpx
import jwt

from .config import settings

API = "https://api.github.com"
_tokens: dict[int, tuple[str, float]] = {}  # installation id -> (token, expiry as unix time)
_tokens_lock = threading.Lock()


class GitHubAppError(Exception):
    pass


def configured() -> bool:
    return bool(settings.github_app_id and private_key() and settings.github_webhook_secret)


@cache
def _key_from_file(path: str) -> str:
    return Path(path).read_text()


def private_key() -> str:
    """The App's PEM key, from GITHUB_APP_PRIVATE_KEY (\\n escapes allowed) or the file in GITHUB_APP_PRIVATE_KEY_PATH."""
    if settings.github_app_private_key:
        return settings.github_app_private_key.replace("\\n", "\n")
    if settings.github_app_private_key_path:
        return _key_from_file(settings.github_app_private_key_path)
    return ""


def verify_signature(body: bytes, header: str | None) -> bool:
    """X-Hub-Signature-256 must be the HMAC-SHA256 of the exact raw body with the webhook secret."""
    if not settings.github_webhook_secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(settings.github_webhook_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


def app_jwt(now: float | None = None) -> str:
    """A JWT proving we are the App. Issued 60 s in the past (clock drift), valid 9 minutes (GitHub allows 10)."""
    t = int(now if now is not None else time.time())
    return jwt.encode(
        {"iat": t - 60, "exp": t + 540, "iss": str(settings.github_app_id)}, private_key(), algorithm="RS256"
    )


def _client() -> httpx.Client:
    return httpx.Client(
        timeout=30, headers={"Accept": "application/vnd.github+json", "User-Agent": "ask-my-codebase-bot"}
    )


def installation_token(installation_id: int) -> str:
    with _tokens_lock:
        cached = _tokens.get(installation_id)
        if cached and cached[1] - time.time() > 300:
            return cached[0]
    with _client() as c:
        r = c.post(
            f"{API}/app/installations/{installation_id}/access_tokens",
            headers={"Authorization": f"Bearer {app_jwt()}"},
        )
    if r.status_code >= 400:
        raise GitHubAppError(f"Could not get an installation token ({r.status_code})")
    data = r.json()
    expires = calendar.timegm(time.strptime(data["expires_at"], "%Y-%m-%dT%H:%M:%SZ"))  # UTC, no DST surprises
    with _tokens_lock:
        _tokens[installation_id] = (data["token"], expires)
    return data["token"]


def set_webhook_url(url: str) -> None:
    """Point the App's webhook at a new address (used when a free tunnel's link changes on restart)."""
    with _client() as c:
        r = c.patch(f"{API}/app/hook/config", headers={"Authorization": f"Bearer {app_jwt()}"}, json={"url": url})
    if r.status_code >= 400:
        raise GitHubAppError(f"Could not update the webhook URL ({r.status_code})")


_read_inst: dict[str, float] = {}  # {"id": installation id, "until": cache expiry, "retry": next try after a failure}
_read_lock = threading.Lock()


def public_read_token() -> str:
    """A token for reading PUBLIC GitHub data when no GITHUB_TOKEN is set: any installation of the bot App gives
    5,000 requests/hour instead of the 60/hour shared by every anonymous request. Callers must still refuse
    private repos (fetch.ensure_public): the token can also read the installer's private repos."""
    if not configured():
        return ""
    now = time.time()
    with _read_lock:
        if now < _read_inst.get("retry", 0):
            return ""
        inst = int(_read_inst["id"]) if now < _read_inst.get("until", 0) else 0
    try:
        if not inst:
            with _client() as c:
                r = c.get(f"{API}/app/installations", headers={"Authorization": f"Bearer {app_jwt()}"})
            if r.status_code >= 400 or not r.json():
                raise GitHubAppError(f"no installation ({r.status_code})")
            inst = int(r.json()[0]["id"])
            with _read_lock:
                _read_inst.update(id=inst, until=now + 600)
        return installation_token(inst)
    except (httpx.HTTPError, GitHubAppError, ValueError, KeyError):
        with _read_lock:  # fall back to anonymous requests for a minute instead of failing every request
            _read_inst.clear()
            _read_inst["retry"] = now + 60
        return ""


class InstallationClient:
    """The few REST calls the bot makes, authenticated with one installation's token."""

    def __init__(self, token: str):
        self.token = token

    def _req(self, method: str, path: str, **kw) -> httpx.Response:
        with _client() as c:
            r = c.request(method, f"{API}{path}", headers={"Authorization": f"Bearer {self.token}"}, **kw)
        if r.status_code >= 400:
            raise GitHubAppError(f"GitHub {method} {path} -> {r.status_code}")
        return r

    def create_comment(self, repo_full: str, number: int, body: str) -> int:
        return self._req("POST", f"/repos/{repo_full}/issues/{number}/comments", json={"body": body}).json()["id"]

    def update_comment(self, repo_full: str, comment_id: int, body: str) -> None:
        self._req("PATCH", f"/repos/{repo_full}/issues/comments/{comment_id}", json={"body": body})
