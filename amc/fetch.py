"""Download a public GitHub repository as a tarball and extract only source files.

Only github.com URLs are accepted, so the server can't be used to fetch
arbitrary internal URLs. Extraction skips links, absolute paths and "..",
and enforces size limits.
"""

import io
import re
import tarfile
import time
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import PurePosixPath

import httpx

from .config import settings

GITHUB_URL = re.compile(
    r"^(?:https?://)?(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?(?:/tree/([^?#]+))?/?(?:[?#].*)?$"
)

SKIP_DIRS = {
    ".git",
    "node_modules",
    "vendor",
    "dist",
    "build",
    "out",
    ".next",
    "target",
    "__pycache__",
    ".venv",
    "venv",
    "env",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    "site-packages",
    "coverage",
    ".idea",
    ".vscode",
    "third_party",
    "bower_components",
}
SOURCE_EXT = {
    ".py",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".mjs",
    ".cjs",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".scala",
    ".rb",
    ".php",
    ".c",
    ".h",
    ".cc",
    ".cpp",
    ".hpp",
    ".cs",
    ".swift",
    ".m",
    ".sh",
    ".bash",
    ".sql",
    ".lua",
    ".dart",
    ".ex",
    ".exs",
    ".vue",
    ".svelte",
    ".md",
    ".rst",
    ".txt",
    ".toml",
    ".yaml",
    ".yml",
    ".json",
    ".ini",
    ".cfg",
}
SPECIAL_NAMES = {"Dockerfile", "Makefile", "Procfile", "Gemfile", "Rakefile"}
SKIP_SUFFIXES = (".min.js", ".min.css", ".lock", "-lock.json", ".map", ".snap")


class FetchError(Exception):
    pass


@dataclass
class RepoRef:
    owner: str
    name: str
    ref: str | None = None  # branch, tag or commit; None = default branch

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.name}"


def parse_github_url(url: str) -> RepoRef:
    m = GITHUB_URL.match(url.strip())
    if not m:
        raise FetchError("Please paste a public GitHub repo link, like https://github.com/owner/repo")
    return RepoRef(m.group(1), m.group(2), m.group(3))


# A GitHub token for the current job only (the PR bot sets its App installation token here); otherwise
# GITHUB_TOKEN from the settings, if any. A ContextVar so concurrent jobs never see each other's token.
token_override: ContextVar[str | None] = ContextVar("github_token_override", default=None)


def current_token() -> str:
    """The job's own token (the PR bot), else GITHUB_TOKEN, else the bot App's token for public reads."""
    if tok := token_override.get() or settings.github_token:
        return tok
    from . import githubapp  # late import: githubapp is only needed when no token is configured

    return githubapp.public_read_token()


_public: dict[str, tuple[bool, float]] = {}  # slug -> (is public, checked at)


def ensure_public(slug: str, client: httpx.Client) -> None:
    """Refuse private repos before any code is read. With a token, GitHub would serve private code the token can
    see (an installer's private repos, or a personal token's): it must never be indexed, because indexed code is
    visible to every visitor. Anonymous requests can't see private repos, so they need no check."""
    if not current_token():
        return
    hit = _public.get(slug.lower())
    if hit and time.time() - hit[1] < 600:
        is_public = hit[0]
    else:
        r = client.get(f"https://api.github.com/repos/{slug}", headers=_headers())
        if r.status_code == 404:
            raise FetchError("Repo not found. Is it public?")
        if r.status_code == 403:
            raise FetchError("GitHub rate limit reached, try again later.")
        r.raise_for_status()
        is_public = not r.json().get("private", True) and r.json().get("visibility", "public") == "public"
        _public[slug.lower()] = (is_public, time.time())
    if not is_public:
        raise FetchError("Only public repositories are supported.")


def _headers() -> dict[str, str]:
    h = {"Accept": "application/vnd.github+json", "User-Agent": "ask-my-codebase"}
    if token := current_token():
        h["Authorization"] = f"Bearer {token}"
    return h


FULL_SHA = re.compile(r"^[0-9a-f]{40}$")


def resolve_commit(repo: RepoRef, client: httpx.Client) -> tuple[str, str]:
    """Return (commit_sha, branch_or_ref) for the repo's requested or default ref.
    A full 40-character commit hash needs no lookup, so pinned links work offline and cost no API quota."""
    if repo.ref and FULL_SHA.match(repo.ref):
        return repo.ref, repo.ref
    r = client.get(f"https://api.github.com/repos/{repo.slug}", headers=_headers())
    if r.status_code == 404:
        raise FetchError("Repo not found. Is it public?")
    if r.status_code == 403:
        raise FetchError("GitHub rate limit reached, try again later.")
    r.raise_for_status()
    ref = repo.ref or r.json()["default_branch"]
    c = client.get(f"https://api.github.com/repos/{repo.slug}/commits/{ref}", headers=_headers())
    if c.status_code in (404, 422):
        raise FetchError(f"Branch or commit '{ref}' not found.")
    c.raise_for_status()
    return c.json()["sha"], ref


def wanted(path: str, size: int) -> bool:
    p = PurePosixPath(path)
    if any(part in SKIP_DIRS or part.startswith(".") and part not in {".github"} for part in p.parts[:-1]):
        return False
    if size > settings.max_file_kb * 1024 or size == 0:
        return False
    if p.name.endswith(SKIP_SUFFIXES):
        return False
    return p.suffix.lower() in SOURCE_EXT or p.name in SPECIAL_NAMES


def download_files(repo: RepoRef, sha: str, client: httpx.Client) -> dict[str, str]:
    """Stream the tarball (size-capped) and return {relative_path: text}."""
    limit = settings.max_download_mb * 1024 * 1024
    buf = io.BytesIO()
    ensure_public(repo.slug, client)
    if current_token():
        # Authenticated: the API's tarball endpoint redirects to a short-lived signed codeload URL.
        # (httpx drops the Authorization header when a redirect goes to another host.)
        url, headers = f"https://api.github.com/repos/{repo.slug}/tarball/{sha}", _headers()
    else:
        url, headers = f"https://codeload.github.com/{repo.slug}/tar.gz/{sha}", {"User-Agent": "ask-my-codebase"}
    with client.stream("GET", url, headers=headers) as r:
        if r.status_code != 200:
            raise FetchError(f"Download failed (HTTP {r.status_code}).")
        for block in r.iter_bytes():
            buf.write(block)
            if buf.tell() > limit:
                raise FetchError(f"Repo is larger than {settings.max_download_mb} MB, too big for this demo.")
    buf.seek(0)

    files: dict[str, str] = {}
    with tarfile.open(fileobj=buf, mode="r:gz") as tar:
        for member in tar:
            if not member.isfile():  # skips symlinks, hardlinks, devices
                continue
            parts = PurePosixPath(member.name).parts
            if len(parts) < 2 or member.name.startswith("/") or ".." in parts:
                continue
            rel = "/".join(parts[1:])  # drop the "<repo>-<sha>/" prefix
            if not wanted(rel, member.size):
                continue
            fh = tar.extractfile(member)
            if fh is None:
                continue
            raw = fh.read()
            if b"\x00" in raw[:8000]:
                continue  # binary
            try:
                files[rel] = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if len(files) >= settings.max_files:
                break
    if not files:
        raise FetchError("No source files found in this repo.")
    return files
