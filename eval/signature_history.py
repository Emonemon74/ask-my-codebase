"""Replay real git history: run signature-change detection on every commit that changed a Python `def` line.

    uv run python eval/signature_history.py https://github.com/pallets/click [--commits 400] [--out results/x.json]

For each commit (parent -> commit) the repo's Python files at that commit are analysed exactly like `amc impact`
does (call graph + diff, no embeddings). Merged commits on the main branch almost always work, so an alert here is
usually a false alarm: every alert is printed with its code line so it can be judged by hand, and the totals give
an upper bound on the false-alarm rate. Read-only: the repo is cloned into a temporary folder and nothing is run.
"""

import argparse
import contextlib
import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from amc import impact
from amc.cli import LocalRepo
from amc.fetch import wanted


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True).stdout.decode(
        "utf-8", "replace"
    )


def git_bytes(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True).stdout


def python_files_at(repo: Path, commit: str) -> dict[str, str]:
    """{path: text} for the commit's Python files (read from `git archive`, never checked out or run)."""
    data = git_bytes(repo, "archive", "--format=tar", commit)
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for m in tar.getmembers():
            if m.isfile() and m.name.endswith((".py", ".md", ".rst", ".mdx")) and wanted(m.name, m.size):
                fh = tar.extractfile(m)
                if fh:
                    with contextlib.suppress(UnicodeDecodeError):  # not UTF-8: skipped, like the indexer does
                        files[m.name] = fh.read().decode("utf-8")
    return files


def write_tree(folder: Path, files: dict[str, str], meta: dict) -> LocalRepo:
    for path, text in files.items():
        f = folder / "files" / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    (folder / "meta.json").write_text(json.dumps(meta))
    return LocalRepo(folder, meta)


BREAKING = ("added required", "removed parameter", "no longer has a default", "no longer accepts", "`")
HUNK_OLD = re.compile(r"^@@ -(\d+)")


def removed_call_lines(diff: str, name: str) -> set[tuple[str, int]]:
    """(path, line in the parent) of removed lines that call `name(`: the call sites the developer edited."""
    out, path, old = set(), None, 0
    call = re.compile(rf"(?<![\w.]){re.escape(name)}\s*\(|\.{re.escape(name)}\s*\(")
    for line in diff.splitlines():
        if line.startswith("--- a/"):
            path = line[6:]
        elif line.startswith("--- "):
            path = None
        elif m := HUNK_OLD.match(line):
            old = int(m.group(1))
        elif line.startswith("-") and not line.startswith("---"):
            if path and call.search(line):
                out.add((path, old))
            old += 1
        elif line.startswith(" "):
            old += 1
    return out


def forgot_callers(repo: Path, commit: str, changes: list[dict], work: Path) -> list[dict]:
    """What if the author had changed the function but forgotten the callers? Tree = the parent commit with only
    the changed definitions' files taken from `commit`. The truth = call sites of each function that the real
    commit edited in other files; alerts there are hits, alerts elsewhere are false alarms (or missed updates)."""
    def_files = sorted({sc["path"] for sc in changes})
    files = python_files_at(repo, f"{commit}^")
    after = python_files_at(repo, commit)
    for f in def_files:
        if f in after:
            files[f] = after[f]
    diff = git(repo, "diff", "--no-color", "--no-ext-diff", f"{commit}^", commit, "--", *def_files)
    meta = {"id": f"forgot__{commit[:12]}", "slug": "history/repo", "sha": commit}
    result = impact.analyse(write_tree(work / f"forgot-{commit[:12]}", files, meta), diff)  # type: ignore[arg-type]
    full = git(repo, "diff", "--no-color", "--no-ext-diff", "-U0", f"{commit}^", commit, "--", "*.py")
    out = []
    for sc in result["signature_changes"]:
        parts = sc["name"].split(".")
        short = parts[-2] if parts[-1] == "__init__" and len(parts) > 1 else parts[-1]  # Class(...) calls __init__
        # Only changes that can break an existing call make its edited call sites "must flag"; after e.g. an
        # added optional parameter, edited calls are the author adopting it, not fixing a break.
        breaking = any(c.startswith(BREAKING) for c in sc["changes"])
        truth = {(p, ln) for p, ln in removed_call_lines(full, short) if p not in def_files} if breaking else set()
        alerts = {(b["path"], b["line"]) for b in sc["broken_calls"]}
        out.append({"name": sc["name"], "breaking": breaking, "old": sc["old"], "new": sc["new"], "changes": sc["changes"],
                    "skipped": sc["skipped"], "checked": sc["checked_calls"], "truth": sorted(truth),
                    "alerts": sorted(alerts), "reasons": {f"{b['path']}:{b['line']}": b["reason"]
                                                          for b in sc["broken_calls"]}})  # fmt: skip
    return out


def forgot_removed(repo: Path, commit: str, names: list[str], work: Path) -> dict:
    """The same experiment for deletions: the files where functions were deleted come from `commit`, every other
    file from its parent (callers not updated). Truth = call sites of a deleted name that the real commit edited in
    other files; the "removed but still called" alerts should land there."""
    full = git(repo, "diff", "--no-color", "--no-ext-diff", "-U0", f"{commit}^", commit, "--", "*.py")
    def_files, path = set(), None
    pattern = re.compile(r"^-[ \t]*(?:async[ \t]+)?def[ \t]+(" + "|".join(map(re.escape, names)) + r")\b")
    for line in full.splitlines():
        if line.startswith("--- a/"):
            path = line[6:]
        elif path and pattern.match(line):
            def_files.add(path)
    files = python_files_at(repo, f"{commit}^")
    after = python_files_at(repo, commit)
    for f in def_files:
        if f in after:
            files[f] = after[f]
        else:
            files.pop(f, None)
    diff = git(repo, "diff", "--no-color", "--no-ext-diff", f"{commit}^", commit, "--", *sorted(def_files))
    meta = {"id": f"forgotrm__{commit[:12]}", "slug": "history/repo", "sha": commit}
    result = impact.analyse(write_tree(work / f"forgotrm-{commit[:12]}", files, meta), diff)  # type: ignore[arg-type]
    truth = {(p, ln) for n in names for p, ln in removed_call_lines(full, n.split(".")[-1]) if p not in def_files}
    alerts = {(u["path"], u["line"]) for x in result["removed_still_called"] for u in x["uses"]}
    # Per file: a moved function is fixed by editing the import line, not the call lines, so line-level truth
    # misses those fixes. A file counts as "had to be fixed" if the commit edited a line mentioning a deleted name.
    mention = re.compile(r"\b(" + "|".join(re.escape(n.split(".")[-1]) for n in names) + r")\b")
    edited_files, path = set(), None
    for line in full.splitlines():
        if line.startswith("--- a/"):
            path = line[6:]
        elif (
            path
            and path not in def_files
            and line.startswith("-")
            and not line.startswith("---")
            and mention.search(line)
        ):
            edited_files.add(path)
    # docs: files whose code mentions of a deleted name the real commit edited, vs where the docs-drift alert fires
    docs_diff = git(repo, "diff", "--no-color", "--no-ext-diff", "-U0", f"{commit}^", commit, "--", "*.md", "*.rst")
    edited_docs, path = set(), None
    for line in docs_diff.splitlines():
        if line.startswith("--- a/"):
            path = line[6:]
        elif path and line.startswith("-") and not line.startswith("---") and mention.search(line):
            edited_docs.add(path)
    drift_docs = sorted({m["path"] for d in result["docs_drift"] for m in d["mentions"]})
    return {"names": names, "truth": sorted(truth), "alerts": sorted(alerts), "edited_files": sorted(edited_files),
            "edited_docs": sorted(edited_docs), "drift_docs": drift_docs,
            "alert_files": sorted({p for p, _ in alerts}),
            "alert_names": {f"{u['path']}:{u['line']}": x["name"] for x in result["removed_still_called"]
                            for u in x["uses"]}}  # fmt: skip


def analyse_commit(repo: Path, commit: str, work: Path) -> dict | None:
    diff = git(repo, "diff", "--no-color", "--no-ext-diff", "-M", f"{commit}^", commit, "--", "*.py")
    if not any(line[:1] in "+-" and line[1:].lstrip().startswith("def ") for line in diff.splitlines()):
        return None
    folder = work / commit[:12]
    for path, text in python_files_at(repo, commit).items():
        f = folder / "files" / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    meta = {"id": f"hist__{commit[:12]}", "slug": "history/repo", "sha": commit}
    (folder / "meta.json").write_text(json.dumps(meta))
    result = impact.analyse(LocalRepo(folder, meta), diff)  # type: ignore[arg-type]
    return {"commit": commit, "subject": git(repo, "log", "-1", "--format=%s", commit).strip(),
            "signature_changes": result["signature_changes"],
            "removed": result["removed_definitions"], "removed_still_called": result["removed_still_called"],
            "docs_drift": result["docs_drift"]}  # fmt: skip


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("--commits", type=int, default=400, help="how many first-parent commits of the default branch")
    ap.add_argument("--out", help="write the full results as JSON")
    ap.add_argument("--forgot-callers", action="store_true", help="also replay each change with callers not updated")
    args = ap.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "repo"
        subprocess.run(["git", "clone", "-q", args.url, str(repo)], check=True)
        commits = git(repo, "rev-list", "--first-parent", "--no-merges", f"--max-count={args.commits}", "HEAD").split()
        rows, removed_rows, drift_rows, t0 = [], [], [], time.time()
        for c in commits:
            try:
                row = analyse_commit(repo, c, Path(tmp) / "work")
            except subprocess.CalledProcessError:
                continue  # e.g. the root commit has no parent
            if row and row["docs_drift"]:
                drift_rows.append(row)
            if row and (row["removed_still_called"] or row["removed"]):
                if args.forgot_callers and row["removed"]:
                    row["forgot_removed"] = forgot_removed(repo, c, row["removed"], Path(tmp) / "work")
                removed_rows.append(row)
            if row and row["signature_changes"]:
                if args.forgot_callers:
                    row["forgot"] = forgot_callers(repo, c, row["signature_changes"], Path(tmp) / "work")
                rows.append(row)
        # Docs drift: was each mention later removed from that doc by the project itself? (needs the clone)
        drift = [
            (
                r,
                d,
                m,
                git(repo, "log", "--format=%h %s", "-S", d["name"], f"{r['commit']}..HEAD", "--", m["path"]).strip(),
            )
            for r in drift_rows
            for d in r["docs_drift"]
            for m in d["mentions"]
        ]
    changes = [sc for r in rows for sc in r["signature_changes"]]
    checked = sum(sc["checked_calls"] for sc in changes)
    alerts = [(r, sc, b) for r in rows for sc in r["signature_changes"] for b in sc["broken_calls"]]
    print(f"{args.url}: {len(commits)} commits replayed in {time.time() - t0:.0f}s")
    print(f"  signature changes: {len(changes)} in {len(rows)} commits; calls checked: {checked}; "
          f"skipped (decorators): {sum(1 for sc in changes if sc['skipped'])}; alerts: {len(alerts)}")  # fmt: skip
    print(
        f"  docs drift alerts: {len(drift)} mentions of {sum(len(r['docs_drift']) for r in drift_rows)} deleted names"
    )
    for r, d, m, later in drift:
        print(f"  DRIFT {r['commit'][:9]} {d['name']} in {m['path']}:{m['line']}: {m['text'][:70]!r}")
        print(
            f"        later removed from that doc by: {later.splitlines()[-1][:80] if later else 'nobody (still there or file gone)'}"
        )
    still = [(r, x) for r in removed_rows for x in r["removed_still_called"]]
    print(f"  removed definitions: {sum(len(r['removed']) for r in removed_rows)}; "
          f"'removed but still called' alerts: {len(still)}")  # fmt: skip
    if args.forgot_callers:
        fr = [(r, r["forgot_removed"]) for r in removed_rows if "forgot_removed" in r]
        t = sum(len(x["truth"]) for _, x in fr)
        a = sum(len(x["alerts"]) for _, x in fr)
        h = sum(len(set(map(tuple, x["alerts"])) & set(map(tuple, x["truth"]))) for _, x in fr)
        print(f"  forgot-callers (deletions): {a} alerts, {h} at call sites the developer edited; {t} edited sites")
        dd = sum(len(x["drift_docs"]) for _, x in fr)
        dh = sum(len(set(x["drift_docs"]) & set(x["edited_docs"])) for _, x in fr)
        de = sum(len(x["edited_docs"]) for _, x in fr)
        print(
            f"  forgot-the-docs: {dd} doc files alerted, {dh} of them fixed by the developer; {de} doc files fixed in total"
        )
        for r, x in fr:
            for f in sorted(set(x["drift_docs"]) ^ set(x["edited_docs"])):
                tag = "alerted, not fixed" if f in x["drift_docs"] else "fixed, not alerted"
                print(f"     {r['commit'][:9]} DOC {tag}: {f} ({', '.join(x['names'])})")
        af = sum(len(x["alert_files"]) for _, x in fr)
        hf = sum(len(set(x["alert_files"]) & set(x["edited_files"])) for _, x in fr)
        ef = sum(len(x["edited_files"]) for _, x in fr)
        print(f"  per file: {af} files alerted, {hf} of them edited by the developer; {ef} files edited in total")
        for r, x in fr:
            for f in sorted(set(x["alert_files"]) - set(x["edited_files"])):
                print(f"     {r['commit'][:9]} FILE alerted but not edited: {f} ({', '.join(x['names'])})")
            for f in sorted(set(x["edited_files"]) - set(x["alert_files"])):
                print(f"     {r['commit'][:9]} FILE edited but not alerted: {f} ({', '.join(x['names'])})")
        for r, x in fr:
            for p, ln in sorted(set(map(tuple, x["alerts"])) - set(map(tuple, x["truth"]))):
                print(
                    f"     {r['commit'][:9]} alert not edited by the developer: {p}:{ln} ({x['alert_names'][f'{p}:{ln}']})"
                )
            for p, ln in sorted(set(map(tuple, x["truth"])) - set(map(tuple, x["alerts"]))):
                print(
                    f"     {r['commit'][:9]} edited call site not flagged: {p}:{ln} (deleted: {', '.join(x['names'])})"
                )
    for r, x in still:
        print(f"  REMOVED-ALERT {r['commit'][:9]} {r['subject'][:60]!r}: {x['name']} still called at "
              f"{', '.join(u['path'] + ':' + str(u['line']) for u in x['uses'][:3])}")  # fmt: skip
    for r, sc, b in alerts:
        print(f"  ALERT {r['commit'][:9]} {r['subject'][:60]!r}")
        print(f"        {sc['name']}{sc['old']} -> {sc['new']}  [{'; '.join(sc['changes'])}]")
        print(f"        {b['path']}:{b['line']} in {b['caller']}: {b['reason']}")
    if args.forgot_callers:
        f = [x for r in rows for x in r.get("forgot", [])]
        truth = sum(len(x["truth"]) for x in f)
        alerts = sum(len(x["alerts"]) for x in f)
        hits = sum(len(set(map(tuple, x["alerts"])) & set(map(tuple, x["truth"]))) for x in f)
        print(
            f"  forgot-callers replay: {alerts} alerts, {hits} at call sites the developer really edited; "
            f"{truth} edited call sites in total"
        )
        for r in rows:
            for x in r.get("forgot", []):
                extra = sorted(set(map(tuple, x["alerts"])) - set(map(tuple, x["truth"])))
                missed = sorted(set(map(tuple, x["truth"])) - set(map(tuple, x["alerts"])))
                if extra or missed:
                    print(
                        f"  {r['commit'][:9]} {x['name']}{x['old']} -> {x['new']} [{'; '.join(x['changes'])}]"
                        f"{' SKIPPED: ' + x['skipped'] if x['skipped'] else ''}"
                    )
                    for p, ln in extra:
                        print(f"     alert not edited by the developer: {p}:{ln} ({x['reasons'][f'{p}:{ln}']})")
                    for p, ln in missed:
                        print(f"     edited call site not flagged: {p}:{ln}")
    if args.out:
        Path(args.out).write_text(json.dumps({"url": args.url, "commits": len(commits), "rows": rows}, indent=1))


if __name__ == "__main__":
    main()
