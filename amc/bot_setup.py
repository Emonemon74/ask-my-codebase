"""Create the PR bot's GitHub App in one click (GitHub's "app manifest" flow).

    uv run amc-bot-setup --webhook-url https://your-domain/api/github/webhook [--org my-org] [--write-env]

1. A tiny page on 127.0.0.1 opens in your browser and posts the App's settings (name, webhook, permissions) to GitHub.
2. You click "Create GitHub App" on github.com.
3. GitHub sends a one-time code back to the local page; it is exchanged for the App's id, private key and webhook
   secret, which are saved to data/github-app.pem and data/github-app.env (readable only by you).
Nothing is posted anywhere else, and the secrets are never printed.
"""

import argparse
import html
import io
import json
import os
import secrets
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx

PERMISSIONS = {
    "contents": "read",  # download the PR's code (tarball) and read commits
    "pull_requests": "write",  # read the PR's files/diff and post/edit the impact comment
    "metadata": "read",  # required by GitHub for every App
}


def manifest(name: str, webhook_url: str, homepage: str, redirect_url: str, public: bool = True) -> dict:
    return {
        "name": name,
        "url": homepage,
        "description": "Comments what a pull request could break and which tests to run (call-graph analysis).",
        "hook_attributes": {"url": webhook_url, "active": True},
        "redirect_url": redirect_url,
        # public = other people (beta users) can install it; who actually gets analyses is limited on the server
        # by BOT_ALLOWED_OWNERS and BOT_DAILY_RUNS_PER_OWNER
        "public": public,
        "default_events": ["pull_request"],
        "default_permissions": PERMISSIONS,
    }


def convert(code: str) -> dict:
    """Exchange the one-time code for the App's credentials (valid for one hour, usable once)."""
    r = httpx.post(
        f"https://api.github.com/app-manifests/{code}/conversions",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "ask-my-codebase-setup"},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def save(creds: dict, out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    pem, env = out_dir / "github-app.pem", out_dir / "github-app.env"
    for path, text in (
        (pem, creds["pem"]),
        (
            env,
            f"GITHUB_APP_ID={creds['id']}\n"
            f"GITHUB_APP_PRIVATE_KEY_PATH={pem.resolve()}\n"
            f"GITHUB_WEBHOOK_SECRET={creds['webhook_secret']}\n",
        ),
    ):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # created private, never world-readable
        with os.fdopen(fd, "w") as f:
            f.write(text)
    return pem, env


def append_env(env_file: Path, settings_file: Path) -> list[str]:
    """Add the App's settings to .env, skipping keys already there. Returns the keys added."""
    existing = env_file.read_text() if env_file.exists() else ""
    have = {line.split("=", 1)[0].strip() for line in existing.splitlines() if "=" in line}
    new = [line for line in settings_file.read_text().splitlines() if line.split("=", 1)[0] not in have]
    if new:
        with env_file.open("a") as f:
            f.write(("" if existing.endswith("\n") or not existing else "\n") + "\n".join(new) + "\n")
    return [line.split("=", 1)[0] for line in new]


def make_handler(state: str, form_action: str, manifest_json: str, out_dir: Path, done: dict):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep the terminal quiet
            pass

        def _page(self, body: str, status: int = 200) -> None:
            data = f"<!doctype html><meta charset=utf-8><title>Ask My Codebase bot setup</title><body style='font-family:system-ui;max-width:40rem;margin:3rem auto'>{body}</body>".encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            url = urlparse(self.path)
            if url.path == "/":
                self._page(
                    "<p>Sending the App settings to GitHub…</p>"
                    f"<form id=f method=post action='{html.escape(form_action)}?state={state}'>"
                    f"<input type=hidden name=manifest value='{html.escape(manifest_json, quote=True)}'>"
                    "<button>Continue to GitHub</button></form><script>document.getElementById('f').submit()</script>"
                )
            elif url.path == "/callback":
                q = parse_qs(url.query)
                if q.get("state", [""])[0] != state or "code" not in q:
                    self._page("<p>This doesn't match the setup that was started here. Run the command again.</p>", 400)
                    return
                try:
                    creds = convert(q["code"][0])
                    save(creds, out_dir)
                except Exception as e:
                    done["error"] = f"{type(e).__name__}"
                    self._page(
                        f"<p>GitHub didn't confirm the App ({html.escape(done['error'])}). Run the command again.</p>",
                        500,
                    )
                else:
                    done["app"] = {
                        "id": creds["id"],
                        "slug": creds.get("slug", ""),
                        "html_url": creds.get("html_url", ""),
                    }
                    install = f"{creds.get('html_url', '')}/installations/new"
                    self._page(
                        f"<h2>✅ App created: {html.escape(creds.get('name', creds.get('slug', '')))}</h2>"
                        f"<p>Credentials saved to <code>{html.escape(str(out_dir))}</code>.</p>"
                        f"<p><a href='{html.escape(install)}'>Install it on a repository →</a></p>"
                        "<p>You can close this tab.</p>"
                    )
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            else:
                self._page("Not found", 404)

    return Handler


def main() -> None:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(line_buffering=True)  # show each step at once, even when output goes to a file
    ap = argparse.ArgumentParser(description="Create the Ask My Codebase PR bot as a GitHub App.")
    ap.add_argument("--webhook-url", required=True, help="public URL of /api/github/webhook")
    ap.add_argument(
        "--update-webhook",
        action="store_true",
        help="don't create an App: point the existing one (from .env) at --webhook-url",
    )
    ap.add_argument("--name", default="ask-my-codebase-bot", help="App name (must be unique on GitHub)")
    ap.add_argument("--org", default="", help="create it under this organisation instead of your account")
    ap.add_argument("--homepage", default="https://github.com/Emonemon74/ask-my-codebase")
    ap.add_argument("--out", default="data", help="where to save github-app.pem and github-app.env")
    ap.add_argument("--write-env", action="store_true", help="also append the settings to ./.env")
    ap.add_argument("--private", action="store_true", help="only your own account can install the App")
    ap.add_argument("--port", type=int, default=0, help="local port for the redirect (default: any free one)")
    args = ap.parse_args()
    if not args.webhook_url.startswith("https://"):
        raise SystemExit("--webhook-url must be https:// (GitHub only delivers webhooks to public HTTPS URLs).")
    if args.update_webhook:
        from . import githubapp

        if not githubapp.configured():
            raise SystemExit("No GitHub App in .env yet: run amc-bot-setup without --update-webhook first.")
        githubapp.set_webhook_url(args.webhook_url)
        print(f"Webhook now points at {args.webhook_url}")
        return

    state = secrets.token_urlsafe(16)
    done: dict = {}
    # Bind first to learn the port (the redirect URL needs it), then install the real handler.
    server = ThreadingHTTPServer(("127.0.0.1", args.port), BaseHTTPRequestHandler)
    port = server.server_address[1]
    redirect = f"http://127.0.0.1:{port}/callback"
    action = (
        f"https://github.com/organizations/{args.org}/settings/apps/new"
        if args.org
        else "https://github.com/settings/apps/new"
    )
    m = json.dumps(manifest(args.name, args.webhook_url, args.homepage, redirect, public=not args.private))
    server.RequestHandlerClass = make_handler(state, action, m, Path(args.out), done)
    print(f"Opening http://127.0.0.1:{port}/ … click 'Create GitHub App' on GitHub, then come back here.")
    webbrowser.open(f"http://127.0.0.1:{port}/")
    server.serve_forever()
    if "app" not in done:
        raise SystemExit(f"Setup didn't finish ({done.get('error', 'no callback')}).")
    print(
        f"App {done['app']['slug']} (id {done['app']['id']}) created. Saved {args.out}/github-app.pem and github-app.env."
    )
    if args.write_env:
        added = append_env(Path(".env"), Path(args.out) / "github-app.env")
        print(f"Added to .env: {', '.join(added) or 'nothing (already there)'}. Restart the API.")
    else:
        print(f"Add the lines from {args.out}/github-app.env to your .env, then restart the API.")
    print(f"Install it: {done['app']['html_url']}/installations/new")
    if not args.private:
        print("Beta users install it from that same link. Limit who it works for with BOT_ALLOWED_OWNERS in .env.")


if __name__ == "__main__":
    main()
