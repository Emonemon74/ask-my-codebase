"""'Explain this repo': a guided tour generated once per indexed commit.

Two stages:
1. Facts, gathered without AI (free and instant): README, folder layout,
   dependencies, entry points, and which files matter most. A file "matters"
   when its functions/classes are referenced from many other files.
2. One LLM call turns those facts into a tour. Every file path the model
   mentions is checked against the real repo; made-up paths are dropped.
"""

import json
import re
import threading
from collections import Counter, defaultdict
from pathlib import PurePosixPath

from . import llm
from .index import TEST_PATH, RepoIndex
from .registry import blob_url

README_CHARS = 3500
MANIFEST_CHARS = 1200
TOP_FILES = 25

ENTRY_NAMES = {
    "main.py",
    "__main__.py",
    "app.py",
    "server.py",
    "cli.py",
    "manage.py",
    "wsgi.py",
    "asgi.py",
    "index.ts",
    "index.tsx",
    "index.js",
    "main.ts",
    "main.tsx",
    "main.js",
    "app.ts",
    "app.tsx",
    "server.ts",
    "server.js",
    "main.go",
    "main.rs",
    "lib.rs",
    "Main.java",
    "Application.java",
    "Program.cs",
}
MANIFESTS = [
    "pyproject.toml",
    "requirements.txt",
    "package.json",
    "go.mod",
    "Cargo.toml",
    "pom.xml",
    "build.gradle",
    "Gemfile",
    "composer.json",
    "setup.py",
    "setup.cfg",
]
DEPLOY_FILES = {
    "Dockerfile",
    "docker-compose.yml",
    "docker-compose.yaml",
    "compose.yaml",
    "Procfile",
    "vercel.json",
    "netlify.toml",
    "fly.toml",
    "render.yaml",
    "railway.json",
}
GENERATED = re.compile(r"(\.gen\.|generated|_pb2\.py$|\.d\.ts$|migrations?/|alembic/versions/)", re.I)
# Generic UI building blocks (shadcn/ui and similar) are used everywhere but say little about the app.
UI_KIT = re.compile(r"(^|/)(components/ui|ui/primitives|vendor)/", re.I)
UI_KIT_WEIGHT = 0.2
NOT_SOURCE = (".md", ".rst", ".txt", ".json", ".lock", ".yaml", ".yml", ".toml", ".ini", ".cfg")
DISTINCT = re.compile(r"_[A-Za-z0-9]|[a-z][A-Z]|^[A-Z][a-z]+[A-Z]|^[A-Z][a-z]{3,}")
WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{3,}")

_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
VERSION = 1  # bump when ranking or the prompt changes, so cached tours are regenerated


# ---------------------------------------------------------------- stage 1: facts
def _is_source(p: str) -> bool:
    return not (TEST_PATH.search(p) or GENERATED.search(p) or p.lower().endswith(NOT_SOURCE))


def _files(idx: RepoIndex) -> dict[str, str]:
    root = idx.folder / "files"
    return {str(p.relative_to(root)): p.read_text(errors="replace") for p in root.rglob("*") if p.is_file()}


def rank_files(idx: RepoIndex, files: dict[str, str]) -> list[tuple[str, float, list[str]]]:
    """Score each source file by how many *other* files use the names it defines."""
    defined: dict[str, set[str]] = defaultdict(set)  # name -> files defining it
    names_in: dict[str, list[str]] = defaultdict(list)  # file -> its top-level names
    for c in idx.chunks:
        if c.name and c.kind in ("function", "class", "method"):
            short = c.name.split(".")[-1]
            if len(short) >= 4 and not short.startswith("test"):
                defined[short].add(c.path)
                if c.kind != "method" and short not in names_in[c.path]:
                    names_in[c.path].append(short)
    # Names defined in many files (e.g. `main`, `render`) say nothing about importance.
    # Plain lowercase words (`encrypt`, `verify`) also appear as ordinary words; only count
    # distinctive identifiers like `derive_master_key` or `WrongPasswordError`.
    useful = {n for n, where in defined.items() if len(where) <= 3 and DISTINCT.search(n)}
    where_used: dict[str, set[str]] = defaultdict(set)  # word -> source files containing it
    for p, t in files.items():
        if not _is_source(p):  # docs and tests mention everything; only real code counts as "using" a name
            continue
        for w in set(WORD.findall(t)) & useful:
            where_used[w].add(p)
    used_by: Counter = Counter()
    for name in useful:
        users = len(where_used[name] - defined[name])
        for p in defined[name]:
            used_by[p] += users

    ranked = []
    for p in files:
        if not _is_source(p):
            continue
        score = used_by[p] * (UI_KIT_WEIGHT if UI_KIT.search(p) else 1.0)
        score += 8 if PurePosixPath(p).name in ENTRY_NAMES else 0
        if score > 0 or names_in.get(p):
            ranked.append((p, float(score), names_in.get(p, [])[:12]))
    ranked.sort(key=lambda x: (-x[1], x[0]))
    return ranked


def tree_summary(paths: list[str], depth: int = 2) -> str:
    """Folders up to `depth` levels with how many files each holds."""
    counts: Counter = Counter()
    for p in paths:
        parts = PurePosixPath(p).parts[:-1]
        for d in range(1, min(depth, len(parts)) + 1):
            counts["/".join(parts[:d]) + "/"] += 1
    top_level = sorted(p for p in paths if "/" not in p)
    lines = [f"{d}  ({n} files)" for d, n in sorted(counts.items())]
    return "\n".join(lines[:60] + [f"(root files) {', '.join(top_level[:30])}"])


def gather_facts(idx: RepoIndex) -> dict:
    files = _files(idx)
    paths = sorted(files)
    readme = next((p for p in paths if p.lower() in ("readme.md", "readme.rst", "readme.txt", "readme")), None)
    manifests = {
        p: files[p][:MANIFEST_CHARS] for p in paths if PurePosixPath(p).name in MANIFESTS and p.count("/") <= 2
    }
    ranked = rank_files(idx, files)
    return {
        "slug": idx.meta["slug"],
        "readme": files[readme][:README_CHARS] if readme else "",
        "tree": tree_summary(paths),
        "manifests": dict(list(manifests.items())[:5]),
        "entry_points": [p for p in paths if PurePosixPath(p).name in ENTRY_NAMES and not TEST_PATH.search(p)][:12],
        "deploy_files": [p for p in paths if PurePosixPath(p).name in DEPLOY_FILES][:8],
        "key_files": [{"path": p, "used_by_score": s, "defines": names} for p, s, names in ranked[:TOP_FILES]],
        "languages": Counter(PurePosixPath(p).suffix for p in paths if PurePosixPath(p).suffix).most_common(6),
        "file_count": len(paths),
    }


# ---------------------------------------------------------------- stage 2: the tour
SYSTEM = """You write a short guided tour of a code repository for a developer seeing it for the first time.
Use ONLY the facts given. Never invent files, features or technologies. Plain, friendly English.
Return a JSON object with exactly these keys:
{
 "summary": "2-3 sentences: what the project is and who it is for",
 "stack": ["main languages/frameworks/libraries, max 8"],
 "parts": [{"path": "folder/ or file", "purpose": "one sentence"}],          // 3-7 main areas
 "flow": ["step 1 ...", "step 2 ..."],                                       // 3-6 steps: how it works end to end
 "start_here": [{"path": "exact file path from the facts", "why": "one sentence"}],  // exactly 5 files, most useful first
 "questions": ["good questions a newcomer could ask about this code"]       // 4 questions
}
Every "path" must be copied exactly from the facts (tree, entry points or key files)."""


def _facts_text(f: dict) -> str:
    key = "\n".join(
        f"- {k['path']}  (used by others: {int(k['used_by_score'])})  defines: {', '.join(k['defines']) or '-'}"
        for k in f["key_files"]
    )
    manifests = "\n\n".join(f"### {p}\n{t}" for p, t in f["manifests"].items())
    return (
        f"Repository: {f['slug']} ({f['file_count']} files)\n"
        f"Languages by file extension: {f['languages']}\n\n"
        f"## README (start)\n{f['readme'] or '(no README)'}\n\n"
        f"## Folder layout\n{f['tree']}\n\n"
        f"## Entry points\n{chr(10).join(f['entry_points']) or '-'}\n\n"
        f"## Deploy/config files\n{', '.join(f['deploy_files']) or '-'}\n\n"
        f"## Key files (ranked by how many other files use what they define)\n{key}\n\n"
        f"## Dependency manifests\n{manifests or '-'}"
    )


def _parse_json(text: str) -> dict:
    text = text.strip()
    m = re.search(r"\{.*\}", text, re.S)
    return json.loads(m.group(0) if m else text)


def _real_path(p: str, paths: set[str], dirs: set[str]) -> str | None:
    p = (p or "").strip().strip("`").lstrip("./")
    if p in paths:
        return p
    if p.rstrip("/") + "/" in dirs:
        return p.rstrip("/") + "/"
    return None


def validate(tour: dict, paths: set[str]) -> tuple[dict, int]:
    """Keep only file/folder paths that really exist. Returns (clean tour, number dropped)."""
    dirs = {"/".join(PurePosixPath(p).parts[:i]) + "/" for p in paths for i in range(1, len(PurePosixPath(p).parts))}
    dropped = 0
    clean = {
        "summary": str(tour.get("summary", ""))[:800],
        "stack": [str(s)[:40] for s in tour.get("stack", [])][:8],
        "flow": [str(s)[:300] for s in tour.get("flow", [])][:6],
        "questions": [str(s)[:200] for s in tour.get("questions", [])][:5],
        "parts": [],
        "start_here": [],
    }
    for key, text_key in (("parts", "purpose"), ("start_here", "why")):
        for item in tour.get(key, []) or []:
            if not isinstance(item, dict):
                continue
            real = _real_path(str(item.get("path", "")), paths, dirs)
            if real is None:
                dropped += 1
                continue
            clean[key].append({"path": real, text_key: str(item.get(text_key, ""))[:300]})
    clean["start_here"] = clean["start_here"][:5]
    clean["parts"] = clean["parts"][:7]
    return clean, dropped


def fallback_tour(f: dict) -> dict:
    """Used when the AI is unavailable: the facts alone are still a decent map."""
    return {
        "summary": "",
        "stack": [],
        "flow": [],
        "questions": [],
        "parts": [],
        "start_here": [
            {
                "path": k["path"],
                "why": f"Used by many other files; defines {', '.join(k['defines'][:4]) or 'core code'}.",
            }
            for k in f["key_files"][:5]
        ],
    }


def get_overview(idx: RepoIndex, refresh: bool = False) -> dict:
    """Return the cached tour for this commit, generating it on first request."""
    cache = idx.folder / "overview.json"
    with _locks[idx.meta["id"]]:
        if cache.exists() and not refresh:
            cached = json.loads(cache.read_text())
            if cached.get("version") == VERSION:
                return cached
        facts = gather_facts(idx)
        paths = set(_files(idx))
        notice, dropped = None, 0
        try:
            raw = llm.chat(
                [{"role": "system", "content": SYSTEM}, {"role": "user", "content": _facts_text(facts)}],
                max_tokens=1800,
                json_mode=True,
            )
            tour, dropped = validate(_parse_json(raw), paths)
        except llm.LLMUnavailable as e:
            tour, notice = fallback_tour(facts), str(e).replace("search results", "a basic map")
        except (json.JSONDecodeError, ValueError, AttributeError):
            tour, notice = fallback_tour(facts), "The AI's tour couldn't be read; showing a basic map."

        meta = idx.meta
        for item in tour["start_here"] + tour["parts"]:
            if not item["path"].endswith("/"):
                item["url"] = blob_url(meta, item["path"], 1, 1).rsplit("#", 1)[0]
            else:
                item["url"] = f"https://github.com/{meta['slug']}/tree/{meta['sha']}/{item['path'].rstrip('/')}"
        result = {
            "version": VERSION,
            "tour": tour,
            "facts": {k: facts[k] for k in ("entry_points", "deploy_files", "languages", "file_count")}
            | {"key_files": facts["key_files"][:10]},
            "dropped_paths": dropped,
            "notice": notice,
        }
        if notice is None:  # cache only real tours; retry the AI next time otherwise
            cache.write_text(json.dumps(result, indent=2))
        return result
