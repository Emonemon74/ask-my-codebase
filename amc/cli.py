"""`amc`: the same analysis from a terminal.

    amc impact [--base main] [--json] [--review] [PATH]   what does my local change break? which tests to run?
    amc index https://github.com/owner/repo               index a public repo
    amc ask owner/repo "How is the login checked?"        a cited answer, streamed
    amc repos                                             indexed repos

`amc impact` reads your working tree (uncommitted changes included) and needs no network, no AI key and no
embeddings: only the code and the call graph. Its exit code is 0 normally, and 3 when it finds a "likely
broken" call (a removed function that is still called), so it can guard a pre-push hook or a CI step.
"""

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

from .config import settings

EXIT_LIKELY_BROKEN = 3


class CLIError(Exception):
    pass


# ---------------------------------------------------------------- local working tree (for `amc impact`)
class LocalRepo:
    """The parts of a RepoIndex that the impact analysis uses, built from files on disk (no embeddings)."""

    def __init__(self, folder: Path, meta: dict):
        self.folder, self.meta = folder, meta

    def file_text(self, path: str) -> str | None:
        f = self.folder / "files" / path
        if f.resolve().is_relative_to((self.folder / "files").resolve()) and f.is_file():
            return f.read_text(errors="replace")
        return None


def _git(root: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise CLIError(r.stderr.strip() or f"git {' '.join(args)} failed")
    return r.stdout


def default_base(root: Path) -> str:
    """What "before I push" means: the branch's upstream (e.g. origin/main), else origin's default branch, else a
    local main/master. A local main is only right on a feature branch: on main itself it would equal HEAD and
    hide every commit not pushed yet."""
    candidates = ["@{upstream}", "origin/HEAD", "origin/main", "origin/master"]
    current = _git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    candidates += [b for b in ("main", "master") if b != current]
    for ref in candidates:
        try:
            name = _git(root, "rev-parse", "--abbrev-ref", "--verify", "--quiet", ref).strip()
        except CLIError:
            continue
        if name:
            return name
    raise CLIError("Couldn't find a base to compare with: pass --base <branch or commit>.")


def snapshot(root: Path, cache_root: Path) -> LocalRepo:
    """Copy the tracked source files (as they are on disk now) into a cache folder named by their content, so an
    unchanged tree reuses its call graph."""
    from .fetch import wanted

    files: dict[str, str] = {}
    for rel in _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0"):
        p = root / rel
        if rel and p.is_file() and not p.is_symlink() and wanted(rel, p.stat().st_size):
            try:
                files[rel] = p.read_text()
            except UnicodeDecodeError:
                continue
    h = hashlib.sha256()
    for rel in sorted(files):
        h.update(rel.encode() + b"\0" + files[rel].encode() + b"\0")
    digest = h.hexdigest()[:16]
    folder = cache_root / f"{root.name}-{digest}"
    if not (folder / "meta.json").exists():
        tmp = cache_root / f".{folder.name}.tmp"
        shutil.rmtree(tmp, ignore_errors=True)  # left over from an interrupted run
        for rel, text in files.items():
            dest = tmp / "files" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text)
        meta = {"id": f"local__{root.name}__{digest}", "slug": f"local/{root.name}", "sha": digest, "files": len(files)}
        (tmp / "meta.json").write_text(json.dumps(meta))
        tmp.rename(folder)
    return LocalRepo(folder, json.loads((folder / "meta.json").read_text()))


def local_diff(root: Path, base: str) -> str:
    """Everything that differs from where this branch left `base`: commits not yet pushed plus uncommitted and
    staged edits. Brand-new files are included once git knows them (`git add -N file`)."""
    merge_base = _git(root, "merge-base", base, "HEAD").strip()
    return _git(root, "diff", "--no-color", "--no-ext-diff", "--find-renames", merge_base)


def cmd_impact(args) -> int:
    from . import impact

    root = Path(_git(Path(args.path), "rev-parse", "--show-toplevel").strip())
    base = args.base or default_base(root)
    diff = local_diff(root, base)
    if not diff.strip():
        print(f"No changes compared with {base}.")
        return 0
    repo = snapshot(root, Path(settings.data_dir) / "local")
    result = impact.analyse(repo, diff, depth=args.depth)  # type: ignore[arg-type]  # LocalRepo has what it uses
    for key in ("changed", "affected"):  # no GitHub page for local code: point at the file and line instead
        for r in result[key]:
            r["url"] = f"{r['path']}:{r['start']}"
    if args.review:
        impact.add_review(result, diff)
    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        print(f"Compared with {base} in {root}\n")
        print(impact.format_text(result))
        tests = [t["id"] for t in result["tests"]]
        if tests and all(_framework_is_pytest(t) for t in tests):
            print("\nRun them:\n  pytest " + " ".join(tests))
    return EXIT_LIKELY_BROKEN if impact.likely_broken(result) else 0


def _framework_is_pytest(test_id: str) -> bool:
    path = test_id.split("::")[0]
    return path.endswith((".py", "/")) or path == "."


def cmd_health(args) -> int:
    from . import callgraph, health

    target = Path(args.target)
    root = target
    if target.exists():  # a local folder: the working tree, as `amc impact` reads it
        root = Path(_git(target, "rev-parse", "--show-toplevel").strip())
        repo = snapshot(root, Path(settings.data_dir) / "local")
        config = health.config_text_for(root)
    else:
        from .fetch import FetchError

        try:
            repo = _ready_index(_registry(), args.target)
        except FetchError as e:
            raise CLIError(str(e)) from e
        config = health.config_text_for(repo.folder / "files")
    executed = None
    if args.coverage:
        try:
            executed = health.executed_lines(args.coverage, root if target.exists() else repo.folder / "files")
        except ImportError as e:
            raise CLIError("--coverage needs the coverage package: pip install coverage") from e
    report = health.health(callgraph.get_graph(repo), repo.file_text, config, executed=executed)  # type: ignore[arg-type]
    print(json.dumps(report, indent=2) if args.json else health.format_text(report))
    return 0


# ---------------------------------------------------------------- GitHub repos (index / ask / repos)
def _registry():
    from .registry import Registry

    return Registry()


def _ready_index(reg, ref: str):
    rid = reg.resolve(ref)
    if rid is None:
        if "github.com" not in ref and ref.count("/") == 1:
            ref = f"https://github.com/{ref}"
        if "github.com" not in ref:
            raise CLIError(f"'{ref}' isn't indexed. Use owner/repo or a GitHub URL.")
        print(f"Indexing {ref} (first time only)…", file=sys.stderr)
        job = reg.start(ref, background=False)
        if job.status != "ready":
            raise CLIError(job.message or "Indexing failed.")
        rid = job.id
    return reg.get(rid)


def cmd_index(args) -> int:
    from .fetch import FetchError

    try:
        job = _registry().start(args.url, background=False)
    except FetchError as e:
        raise CLIError(str(e)) from e
    if job.status != "ready":
        raise CLIError(job.message or "Indexing failed.")
    print(f"{job.id}  {job.message}")
    return 0


def cmd_repos(args) -> int:
    rows = _registry().list()
    if not rows:
        print("Nothing indexed yet: amc index https://github.com/owner/repo")
    for m in rows:
        print(f"{m['slug']:40} {m['sha'][:7]}  {m.get('files', '?'):>5} files  {m['id']}")
    return 0


def cmd_ask(args) -> int:
    from . import callgraph, llm
    from .fetch import FetchError
    from .registry import blob_url
    from .retrieval import retrieve

    try:
        idx = _ready_index(_registry(), args.repo)
    except FetchError as e:
        raise CLIError(str(e)) from e
    hits = retrieve(idx, args.question, k=args.k).hits
    graph = callgraph.get_graph(idx)
    details = [callgraph.describe(graph, n, idx.meta, blob_url) for n in callgraph.symbols_in(graph, args.question)]
    facts = "\n\n".join(callgraph.facts_text(d) for d in details)
    msgs = llm.build_messages(args.question, hits, idx.meta, [], graph_facts=facts)
    print(f"{idx.meta['slug']} @ {idx.meta['sha'][:7]}\n")
    if not settings.llm_api_key or args.no_ai:
        print("(no AI answer: set LLM_API_KEY in .env; the most relevant code is listed below)\n")
    else:
        pending = ""  # printed a line at a time, so a citation split across pieces is still cleaned up
        try:
            for piece in llm.stream_chat(msgs):
                pending += piece
                *lines, pending = pending.split("\n")
                for line in lines:
                    print(llm.fix_citations(line), flush=True)
        except (llm.LLMUnavailable, llm.LLMInterrupted) as e:
            pending += f"\n[{e}]"
        print(llm.fix_citations(pending) + "\n")
    print("Sources")
    for s in llm.sources(hits, idx.meta):
        print(f"  [{s['n']}] {s['path']}:{s['start']}-{s['end']}  {s['name'] or ''}\n      {s['url']}")
    return 0


# ---------------------------------------------------------------- entry point
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="amc", description="Ask My Codebase from the terminal.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("impact", help="what does my local change break, and which tests should run?")
    p.add_argument("path", nargs="?", default=".", help="any folder inside the git repo (default: here)")
    p.add_argument("--base", help="branch or commit to compare with (default: the upstream, e.g. origin/main)")
    p.add_argument("--depth", type=int, default=3, help="call levels to follow (default 3)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("--review", action="store_true", help="add a short AI review (needs LLM_API_KEY)")
    p.set_defaults(func=cmd_impact)

    p = sub.add_parser("health", help="possibly unused code, hotspots, untested public functions")
    p.add_argument("target", nargs="?", default=".", help="a folder in a git repo (default: here), or owner/repo")
    p.add_argument("--coverage", help="a coverage.py data file (pytest --cov): adds called functions no test ran")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_health)

    p = sub.add_parser("index", help="index a public GitHub repo")
    p.add_argument("url")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("ask", help="ask a question about an indexed (or any public) GitHub repo")
    p.add_argument("repo", help="owner/repo, a GitHub URL, or an index id")
    p.add_argument("question")
    p.add_argument("-k", type=int, default=8, help="code pieces to retrieve (default 8)")
    p.add_argument("--no-ai", action="store_true", help="only list the most relevant code")
    p.set_defaults(func=cmd_ask)

    p = sub.add_parser("repos", help="list indexed repos")
    p.set_defaults(func=cmd_repos)

    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except CLIError as e:
        print(f"amc: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
