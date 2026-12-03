"""Sign in with GitHub (OAuth web flow) and signed session cookies.

Flow: /api/auth/github/login sets a short-lived signed `state` cookie and redirects to GitHub. GitHub redirects back
to /api/auth/github/callback with ?code&state; the state must match the cookie (blocks login CSRF), the code is
exchanged for a token, the GitHub profile is read, the user is created/updated, and a signed session cookie is set.
The GitHub token is not stored: login only needs the profile (`read:user`).
"""

import hmac
import secrets
from datetime import timedelta
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .db import User, get_db, now

router = APIRouter(prefix="/api/auth")

SESSION_COOKIE = "amc_session"
STATE_COOKIE = "amc_oauth_state"
STATE_SECONDS = 600


def login_enabled() -> bool:
    return bool(settings.github_client_id and settings.github_client_secret)


def secret_key() -> str:
    """SECRET_KEY, or (local use) a random key created once in data/secret.key."""
    if settings.secret_key:
        if len(settings.secret_key) < 32 or settings.secret_key.lstrip().startswith("#"):
            # e.g. a comment that an env file turned into the value: anyone could guess it and forge logins
            raise RuntimeError("SECRET_KEY is too weak: use at least 32 random characters (openssl rand -base64 32).")
        return settings.secret_key
    path = settings.data_dir / "secret.key"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_urlsafe(48))
        path.chmod(0o600)
    return path.read_text().strip()


def _signer(purpose: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(secret_key(), salt=f"amc-{purpose}")  # a different salt per purpose


def callback_url() -> str:
    return settings.public_url.rstrip("/") + "/api/auth/github/callback"


def safe_next(path: str | None) -> str:
    """Only same-site paths: blocks open redirects such as ?next=https://evil.example or //evil.example."""
    if not path or not path.startswith("/") or path.startswith("//") or "\\" in path or "\n" in path:
        return "/"
    return path


def _cookie_args(max_age: int, path: str = "/") -> dict:
    return {"max_age": max_age, "httponly": True, "samesite": "lax", "secure": settings.cookie_secure, "path": path}


# ---------------------------------------------------------------- GitHub calls (patched in tests)
def exchange_code(code: str) -> str:
    r = httpx.post(
        "https://github.com/login/oauth/access_token",
        data={
            "client_id": settings.github_client_id,
            "client_secret": settings.github_client_secret,
            "code": code,
            "redirect_uri": callback_url(),
        },
        headers={"Accept": "application/json"},
        timeout=20,
    )
    r.raise_for_status()
    token = r.json().get("access_token")
    if not token:
        raise ValueError("GitHub did not return a token")
    return token


def fetch_profile(token: str) -> dict:
    r = httpx.get(
        "https://api.github.com/user",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        timeout=20,
    )
    r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------- who is signed in
def current_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    raw = request.cookies.get(SESSION_COOKIE)
    if not raw:
        return None
    try:
        data = _signer("session").loads(raw, max_age=int(timedelta(days=settings.session_days).total_seconds()))
    except BadSignature:  # also covers expired cookies
        return None
    return db.get(User, data.get("uid")) if isinstance(data, dict) else None


def require_user(user: User | None = Depends(current_user)) -> User:
    if user is None:
        raise HTTPException(401, "Sign in with GitHub to use this.")
    return user


# ---------------------------------------------------------------- routes
@router.get("/me")
def me(user: User | None = Depends(current_user)):
    return {"user": user.public() if user else None, "login_enabled": login_enabled()}


@router.get("/github/login")
def github_login(next: str = "/"):
    if not login_enabled():
        raise HTTPException(503, "GitHub sign-in isn't configured on this server.")
    state = secrets.token_urlsafe(24)
    query = urlencode(
        {
            "client_id": settings.github_client_id,
            "redirect_uri": callback_url(),
            "scope": "read:user",
            "state": state,
            "allow_signup": "true",
        }
    )
    resp = RedirectResponse(f"https://github.com/login/oauth/authorize?{query}", status_code=302)
    signed = _signer("oauth-state").dumps({"state": state, "next": safe_next(next)})
    resp.set_cookie(STATE_COOKIE, signed, **_cookie_args(STATE_SECONDS, path="/api/auth"))
    return resp


@router.get("/github/callback")
def github_callback(request: Request, code: str = "", state: str = "", error: str = "", db: Session = Depends(get_db)):
    def fail(reason: str) -> RedirectResponse:
        resp = RedirectResponse(f"/?login=failed&reason={reason}", status_code=303)
        resp.delete_cookie(STATE_COOKIE, path="/api/auth")
        return resp

    if error or not code:
        return fail("cancelled")
    try:
        saved = _signer("oauth-state").loads(request.cookies.get(STATE_COOKIE, ""), max_age=STATE_SECONDS)
    except BadSignature:
        return fail("expired")
    if not state or not hmac.compare_digest(str(saved.get("state", "")), state):
        return fail("state")  # not the login this browser started (login CSRF)
    try:
        profile = fetch_profile(exchange_code(code))
        github_id, login = int(profile["id"]), str(profile["login"])
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return fail("github")

    user = db.scalar(select(User).where(User.github_id == github_id))
    if user is None:
        user = User(github_id=github_id, login=login)
        db.add(user)
    user.login = login
    user.name = profile.get("name")
    user.avatar_url = profile.get("avatar_url")
    user.last_login_at = now()
    db.commit()

    resp = RedirectResponse(safe_next(saved.get("next")), status_code=303)
    resp.delete_cookie(STATE_COOKIE, path="/api/auth")
    resp.set_cookie(
        SESSION_COOKIE,
        _signer("session").dumps({"uid": user.id}),
        **_cookie_args(int(timedelta(days=settings.session_days).total_seconds())),
    )
    return resp


@router.post("/logout")
def logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp
