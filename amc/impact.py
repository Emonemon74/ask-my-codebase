"""Change impact: "what does this diff break, and which tests should I run?"

Facts come from the call graph, never from the AI:
1. parse the unified diff -> which lines changed in which files (new side)
2. map each changed line to the smallest function/method/class containing it
3. walk the call graph backwards (who calls the changed code, and who calls them...)
4. callers inside test files -> tests to run, written as runnable commands
5. per changed function: risk signals (callers, cross-folder use, tests, public API)
One LLM call then explains the facts in a short review (see `review`); without an AI you
still get every list.

Static, name-based analysis: calls through callbacks, dynamic dispatch or aliases can be
missed, and results reached only through low-confidence links are flagged `confident: false`.
"""

import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import PurePosixPath

import httpx

from . import callgraph, docsdrift, docsonly, llm, signatures
from .callgraph import SKIP_NAMES, CallGraph, Node
from .fetch import FetchError, _headers
from .index import RepoIndex
from .registry import blob_url

MAX_AFFECTED = 300
MAX_PR_FILES = 300
DIFF_CHARS_FOR_AI = 6000

# Lines that START a definition, per style. Each pattern captures the defined name.
DEF_PATTERNS = [
    # def f / class C / function f / fn f / func f / fun f / struct S / interface I (optionally export/async/pub)
    re.compile(
        r"^\s*(?:export\s+)?(?:default\s+)?(?:pub(?:\(\w+\))?\s+)?(?:async\s+)?"
        r"(?:def|class|function|fn|func|fun|struct|interface|trait|enum)\s+(\w+)"
    ),
    re.compile(r"^\s*func\s*\([^)]*\)\s*(\w+)\s*[\[(]"),  # Go method: func (r *T) Name(
    # const f = (...) => / const f = async x => / let f = function
    re.compile(
        r"^\s*(?:export\s+)?(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*=>|\w+\s*=>)"
    ),
    re.compile(r"^\s*((?:\w+\.)*\w+)\s*=\s*(?:async\s+)?function\b"),  # res.json = function / exports.x = function
    # Java / C# / Kotlin-style methods: modifiers, a return type, then name( ... with no ; at the end
    re.compile(
        r"^\s*(?:(?:public|private|protected|internal|static|final|abstract|override|virtual|async|synchronized)\s+)+"
        r"[\w<>\[\],.?\s]*?\b(\w+)\s*\([^;]*$"
    ),
]


# Keywords can't be definition names. `func if is_async(func) else ...` (a Python variable named `func`) matches the
# Go pattern `func <name>`; found on starlette's history, where `if` was reported as a deleted function.
KEYWORDS = set(
    "if elif else for while return yield in not and or is await async with try except finally raise pass break "
    "continue lambda import from as switch case default new delete typeof instanceof void var let const do go "
    "defer select chan range true false none null nil self this".split()
)


def defined_name(line: str) -> str | None:
    """The name a line defines, if it starts a function/class/method in any supported style."""
    for pat in DEF_PATTERNS:
        m = pat.match(line)
        if m:
            name = m.group(1)
            if name.lower() in KEYWORDS:
                continue
            for prefix in ("module.exports.", "exports."):
                if name.startswith(prefix):
                    name = name[len(prefix) :]
            return name
    return None


HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
PR_URL = re.compile(r"^(?:https?://)?(?:www\.)?github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")


# ------------------------------------------------------------------ 1. parse the diff
@dataclass
class DiffInfo:
    changed: dict[str, set[int]] = field(default_factory=dict)  # path -> changed line numbers (new side)
    deleted_files: list[str] = field(default_factory=list)
    removed_defs: list[str] = field(
        default_factory=list
    )  # names of functions/classes whose definition line was deleted
    removed_at: list[tuple[str, str]] = field(default_factory=list)  # (path, name) for each of them
    text: str = ""


def parse_diff(text: str) -> DiffInfo:
    """Read a unified diff (`git diff` / GitHub patch). Added lines are changed lines. Code deleted from
    inside a function marks the line just before it (that function lost code); deleting a whole definition
    marks nothing (it's gone) and is reported in `removed_defs` instead."""
    info = DiffInfo(text=text)
    path: str | None = None
    new_line = 0
    in_hunk = False
    removed: list[str] = []  # the current run of "-" lines

    def end_removal(replaced: bool = False) -> None:
        if not removed:
            return
        names = [n for line in removed if (n := defined_name(line))]
        if names:
            info.removed_defs.extend(names)
            info.removed_at.extend((path or "", n) for n in names)
        elif path and not replaced:  # when "+" lines follow, they mark the change themselves
            info.changed[path].add(max(1, new_line - 1))
        removed.clear()

    for raw in text.splitlines():
        if not raw.startswith("-"):
            end_removal(replaced=raw.startswith("+"))
        if raw.startswith("diff --git "):
            path, in_hunk = None, False
            m = re.match(r"diff --git a/(.*?) b/(.*)$", raw)
            if m:
                path = m.group(2)
        elif raw.startswith("--- ") and not in_hunk:
            continue
        elif raw.startswith("+++ ") and not in_hunk:
            target = raw[4:].strip()
            if target == "/dev/null":
                if path:
                    info.deleted_files.append(path)
                path = None
            elif target.startswith("b/"):
                path = target[2:]
        elif (m := HUNK.match(raw)) and path:
            new_line, in_hunk = int(m.group(3)), True
            info.changed.setdefault(path, set())
        elif in_hunk and path:
            if raw.startswith("+"):
                info.changed[path].add(new_line)
                new_line += 1
            elif raw.startswith("-"):
                removed.append(raw[1:])
            elif raw.startswith("\\"):
                continue
            else:  # context line
                new_line += 1
    end_removal()
    return info


# ------------------------------------------------------------------ 2. lines -> symbols
def innermost(graph: CallGraph, by_path: dict[str, list[Node]], path: str, line: int) -> Node | None:
    best = None
    for n in by_path.get(path, []):
        if n.start <= line <= n.end and (best is None or n.end - n.start < best.end - best.start):
            best = n
    return best


def changed_symbols(graph: CallGraph, info: DiffInfo) -> tuple[list[Node], list[str], list[str]]:
    """(changed definitions, files with only module-level changes, changed files we can't analyse)."""
    by_path: dict[str, list[Node]] = {}
    for n in graph.nodes:
        by_path.setdefault(n.path, []).append(n)
    found: dict[int, Node] = {}
    module_only: list[str] = []
    unanalysed: list[str] = []
    for path, lines in info.changed.items():
        if path not in by_path:
            unanalysed.append(path)
            continue
        hit_def = False
        for ln in sorted(lines):
            node = innermost(graph, by_path, path, ln)
            if node is None:
                continue
            if node.kind == "module":
                continue
            found[node.id] = node
            hit_def = True
        if not hit_def:
            module_only.append(path)
    return sorted(found.values(), key=lambda n: (n.path, n.start)), module_only, unanalysed


# ------------------------------------------------------------------ 3. who is affected
@dataclass
class Affected:
    node: Node
    depth: int
    via: list[str]  # names from the changed symbol outwards
    confident: bool  # False when any link on the path is a guess ("ambiguous")


def _implicit_callers(graph: CallGraph, node: Node) -> list:
    """`__init__`, `__enter__`, `__call__`... run without being named: `Vault(...)`, `with Vault():`, `v()`. Their
    real callers are the users of the class, which the graph links to the class node, so those edges count too.
    (Measured: these methods were the largest group of fully missed tests in a library repo.)"""
    parts = node.name.split(".")
    if node.kind != "method" or len(parts) < 2 or not (parts[-1].startswith("__") and parts[-1].endswith("__")):
        return []
    cls = ".".join(parts[:-1])
    owners = [n for n in graph.nodes if n.kind == "class" and n.name == cls and n.path == node.path]
    return [e for o in owners for e in graph.callers_of.get(o.id, [])]


def affected_by(graph: CallGraph, changed: list[Node], depth: int = 3) -> list[Affected]:
    """Breadth-first over callers; each node is reported once, at its shortest distance."""
    seen = {n.id for n in changed}
    out: list[Affected] = []
    queue = deque((n.id, 0, [n.name], True) for n in changed)
    while queue and len(out) < MAX_AFFECTED:
        cur, d, via, ok = queue.popleft()
        if d >= depth:
            continue
        for e in graph.callers_of.get(cur, []) + _implicit_callers(graph, graph.nodes[cur]):
            if e.src in seen:
                continue
            seen.add(e.src)
            node = graph.nodes[e.src]
            if node.kind == "module":
                continue  # top-level code is reported through the functions it uses, not as a caller
            sure = ok and e.how not in ("ambiguous", "override")  # guesses and possible overrides are flagged
            out.append(Affected(node, d + 1, [*via, node.name], sure))
            queue.append((e.src, d + 1, [*via, node.name], sure))
    return out


# ------------------------------------------------------------------ 4. tests to run
@dataclass
class TestRef:
    id: str  # what you'd run
    path: str
    name: str
    framework: str
    direct: bool  # the test itself was changed in this diff


def _framework(path: str) -> str:
    ext = PurePosixPath(path).suffix.lower()
    return {".py": "pytest", ".go": "go", ".java": "junit", ".kt": "junit", ".rs": "cargo"}.get(
        ext, "jest" if ext in (".ts", ".tsx", ".js", ".jsx", ".mjs") else "other"
    )


def test_id(node: Node) -> str:
    fw = _framework(node.path)
    if fw == "pytest":
        if node.kind == "module":
            return node.path
        return node.path + "::" + node.name.replace(".", "::")
    if fw == "go":
        return f"go test ./{PurePosixPath(node.path).parent} -run '^{node.name.split('.')[-1]}$'"
    return node.path  # jest/vitest/junit: running the file is the reliable unit


def runnable_id(node: Node) -> str:
    """What to run for a node in a test file. A test runs by itself; a helper or fixture (`_encrypt`,
    `signer`) isn't a test (pytest rejects `file::_encrypt`), so its class or whole file runs instead: the
    tests that use it are in there, including fixture users the call graph can't see."""
    fw = _framework(node.path)
    parts = node.name.split(".")
    if PurePosixPath(node.path).name == "conftest.py":  # its fixtures/hooks apply to every test in that folder
        folder = str(PurePosixPath(node.path).parent)
        return "." if folder == "." else folder + "/"
    if fw == "pytest" and node.kind != "module":
        if parts[-1].startswith("test"):
            return test_id(node)
        if len(parts) > 1 and parts[0].startswith("Test"):
            return f"{node.path}::{parts[0]}"
        return node.path
    if fw == "go" and not parts[-1].startswith(("Test", "Benchmark", "Fuzz", "Example")):
        return f"go test ./{PurePosixPath(node.path).parent}"
    return test_id(node)


def _covered(test: str, ids: set[str]) -> bool:
    """A test already included through its folder, file or class (`tests/` covers `tests/a.py`, `a.py` covers
    `a.py::T::test_x`)."""
    parts = test.split("::")
    if any("::".join(parts[:k]) in ids for k in range(1, len(parts))):
        return True
    path = parts[0]
    return any(d != path and (d == "." or (d.endswith("/") and path.startswith(d))) for d in ids)


def tests_to_run(affected: list[Affected], changed: list[Node]) -> list[TestRef]:
    refs: dict[str, TestRef] = {}
    for n in changed:
        if n.is_test and n.kind != "class":
            rid = runnable_id(n)
            refs[rid] = TestRef(rid, n.path, n.name, _framework(n.path), True)
    for a in affected:
        n = a.node
        if n.is_test and n.kind != "class":
            rid = runnable_id(n)
            refs.setdefault(rid, TestRef(rid, n.path, n.name, _framework(n.path), False))
    ids = set(refs)
    kept = [t for t in refs.values() if not _covered(t.id, ids)]
    return sorted(kept, key=lambda t: (not t.direct, t.path, t.name))


# ------------------------------------------------------------------ 5. risk signals
PUBLIC_MARKERS = re.compile(
    r"@\w+\.(get|post|put|patch|delete|route|websocket|command)\b|@click\.|@app\.|@router\.|^\s*export\s|^\s*pub\s|"
    r"@(Get|Post|Put|Delete|Request)Mapping|@(Query|Mutation)\b",
    re.M,
)


def _head_lines(idx: RepoIndex, node: Node) -> str:
    """The lines around a definition's start (decorators, `export`), to spot public entry points."""
    f = idx.folder / "files" / node.path
    try:
        lines = f.read_text(errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[max(0, node.start - 3) : node.start + 1])


def risk_for(graph: CallGraph, idx: RepoIndex, node: Node, tests_reaching: set[int]) -> dict:
    callers = [graph.nodes[e.src] for e in graph.callers_of.get(node.id, [])]
    real = [c for c in callers if not c.is_test and c.kind != "module"]
    top = node.path.split("/")[0] if "/" in node.path else ""
    other_dirs = sorted({c.path.split("/")[0] for c in real if "/" in c.path and c.path.split("/")[0] != top})
    public = not node.is_test and (
        bool(PUBLIC_MARKERS.search(_head_lines(idx, node)))
        or (node.path.endswith(".py") and not node.name.split(".")[-1].startswith("_") and node.kind != "method")
    )
    untested = node.id not in tests_reaching and not node.is_test
    reasons = []
    if len(real) >= 3:
        reasons.append(f"{len(real)} callers")
    if other_dirs:
        reasons.append("used from other folders: " + ", ".join(other_dirs[:3]))
    if untested:
        reasons.append("no test reaches it")
    if public:
        reasons.append("public entry point or exported")
    score = (
        (len(real) >= 8) * 3
        + (len(real) >= 3) * 1
        + bool(other_dirs)
        + untested * (1 if (real or public) else 0)
        + public
    )
    level = "high" if score >= 4 else "medium" if score >= 2 else "low"
    return {"level": level, "reasons": reasons, "callers": len(real), "tested": not untested}


DOCS_RISK = {
    "level": "none",
    "reasons": ["comments/docstrings/formatting only: same code"],
    "callers": 0,
    "tested": True,
}


# ------------------------------------------------------------------ removed but still called
SOURCE_SUFFIXES = (".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".go", ".rs", ".java", ".kt", ".rb", ".php", ".cs",
                   ".swift", ".c", ".cc", ".cpp", ".h")  # fmt: skip


def _definition_patterns(name: str) -> re.Pattern:
    """Every way the new code can still define `name` without the call graph seeing a node for it: a nested or
    conditional `def`/`class`, an assignment (`get_buffer = None`, `__unicode__ = __str__`), an import or alias
    (`from ._io import read_exact as _read_exact`: moved, kept under the old name), a parameter or loop variable
    (`def run(callback): callback()`), and the JS/Go forms. Found on merged history: each of these made a
    "removed but still called" alarm that was wrong."""
    n = re.escape(name)
    return re.compile(
        "|".join(
            [
                rf"^[ \t]*(?:async[ \t]+)?(?:def|class)[ \t]+{n}\b",
                rf"^[ \t]*(?:export[ \t]+)?(?:async[ \t]+)?(?:function|class|const|let|var)[ \t*]+{n}\b",
                rf"^[ \t]*func[ \t]+(?:\([^)]*\)[ \t]*)?{n}\b",
                rf"^[ \t]*{n}[ \t]*(?::[^=\n]*)?=(?!=)",  # name = ... / name: T = ...
                rf"\bas[ \t]+{n}\b",  # import ... as name: an alias defines it
                rf"\b(?:def|function|func)[ \t]+\w*[ \t]*\([^)]*\b{n}\b",  # a parameter of some function
                rf"\bfor[ \t]+[^\n:]*\b{n}\b[^\n:]*\bin\b|\blambda\b[^:\n]*\b{n}\b",
            ]
        ),
        re.M,
    )


PY_FROM_IMPORT = re.compile(r"^[ \t]*from[ \t]+([\w.]+)[ \t]+import[ \t]+(\([^)]*\)|[^\n]*)", re.M)
JS_IMPORT = re.compile(r"\bimport\b([^;]*?)\bfrom[ \t]*[\"']([^\"']+)[\"']", re.S)


def _imported_from_outside(name: str, texts: dict[str, str]) -> bool:
    """`from anyio import open_file` / `import { x } from "lib"`: the name now comes from a library. An import
    from one of the repo's own modules proves nothing (that module may be exactly where it was deleted)."""
    stems = {PurePosixPath(p).stem for p in texts} | {PurePosixPath(p).parent.name for p in texts}
    word = re.compile(rf"\b{re.escape(name)}\b")
    for text in texts.values():
        for m in PY_FROM_IMPORT.finditer(text):
            module = m.group(1).lstrip(".")
            if (
                word.search(m.group(2))
                and module
                and module.split(".")[-1] not in stems
                and not m.group(1).startswith(".")
            ):
                return True
        for m in JS_IMPORT.finditer(text):
            if word.search(m.group(1)) and not m.group(2).startswith("."):
                return True
    return False


def _source_texts(idx: RepoIndex, suffixes: tuple[str, ...] = SOURCE_SUFFIXES) -> dict[str, str]:
    root = idx.folder / "files"
    return {
        str(f.relative_to(root)): f.read_text(errors="replace")
        for f in sorted(root.rglob("*"))
        if f.is_file() and f.suffix.lower() in suffixes
    }


def gone_names(graph: CallGraph, texts: dict[str, str], removed: list[str]) -> list[str]:
    """Deleted names the new code no longer has in any form: not a graph node, not nested/conditional/assigned/
    aliased/a parameter, not imported from a library. Generic and special names are left out (can't be searched)."""
    defined = {n.name.split(".")[-1] for n in graph.nodes if n.kind != "module"}
    out = []
    for full in dict.fromkeys(removed):  # keep order, drop duplicates
        name = full.split(".")[-1]
        if len(name) < 4 or name in SKIP_NAMES or name in defined or (name.startswith("__") and name.endswith("__")):
            continue
        if any(_definition_patterns(name).search(t) for t in texts.values()) or _imported_from_outside(name, texts):
            continue
        out.append(full)
    return out


def still_called(idx: RepoIndex, graph: CallGraph, removed: list[str], limit: int = 10) -> list[dict]:
    """A function deleted in this change that the new code does NOT define in any form, yet still calls: a likely
    break. Text search of the indexed (post-change) files. Calls on another object (`client.options(...)`) are
    left out: they may well be a library's method of the same name; `self.x(...)` / `this.x(...)` count."""
    texts = _source_texts(idx)
    out = []
    for full in gone_names(graph, texts, removed):
        name = full.split(".")[-1]
        call = re.compile(rf"(?<![\w.]){re.escape(name)}\s*\(|\b(?:self|cls|this)\.{re.escape(name)}\s*\(")
        uses = []
        for rel, text in texts.items():
            for ln, line in enumerate(text.splitlines(), 1):
                if call.search(line) and not defined_name(line) and not line.lstrip().startswith(("#", "//", "*")):
                    uses.append({"path": rel, "line": ln, "url": blob_url(idx.meta, rel, ln, ln)})
                    if len(uses) >= limit:
                        break
            if len(uses) >= limit:
                break
        if uses:
            out.append({"name": full, "uses": uses})
    return out


# ------------------------------------------------------------------ the whole analysis
def analyse(idx: RepoIndex, diff_text: str, depth: int = 3) -> dict:
    graph = callgraph.get_graph(idx)
    info = parse_diff(diff_text)
    changed, module_only, unanalysed = changed_symbols(graph, info)
    # Definitions whose code is identical apart from comments/docstrings/layout can't change behaviour: they're
    # listed, but nothing spreads from them (no callers "affected", no tests to run).
    hunks = docsonly.file_hunks(diff_text)
    docs = {
        n.id
        for n in changed
        if n.path in hunks and docsonly.docs_only(n.path, idx.file_text(n.path), hunks[n.path], n.start, n.end)
    }
    code_changed = [n for n in changed if n.id not in docs]
    sig_changes = signatures.signature_changes(graph, idx.file_text, hunks, code_changed)
    for sc in sig_changes:
        for b in sc["broken_calls"]:
            b["url"] = blob_url(idx.meta, b["path"], b["line"], b["line"])
    affected = affected_by(graph, code_changed, depth)
    tests = tests_to_run(affected, code_changed)
    # Which changed symbols does at least one test reach? Checked per symbol, because the shared walk above
    # reports each caller only once, under whichever changed symbol found it first.
    reached: set[int] = set()
    for n in code_changed:
        if any(a.node.is_test for a in affected_by(graph, [n], depth)):
            reached.add(n.id)

    def ref(n: Node) -> dict:
        return {
            "name": n.name,
            "kind": n.kind,
            "path": n.path,
            "start": n.start,
            "end": n.end,
            "is_test": n.is_test,
            "url": blob_url(idx.meta, n.path, n.start, n.end),
        }

    still_defined = {(n.path, n.name.split(".")[-1]) for n in graph.nodes if n.kind != "module"}
    out = {
        "summary": {
            "files_changed": len(info.changed) + len(info.deleted_files),
            "changed_symbols": len(changed),
            "docs_only": len(docs),
            "signature_changes": len(sig_changes),
            "broken_calls": sum(len(sc["broken_calls"]) for sc in sig_changes),
            "docs_drift": 0,  # filled in below
            "affected": sum(1 for a in affected if not a.node.is_test),
            "affected_confident": sum(1 for a in affected if not a.node.is_test and a.confident),
            "tests": len(tests),
            "depth": depth,
        },
        "changed": [
            {
                **ref(n),
                "docs_only": n.id in docs,
                "risk": DOCS_RISK if n.id in docs else risk_for(graph, idx, n, reached),
            }
            for n in changed
        ],
        "affected": [
            {**ref(a.node), "depth": a.depth, "via": a.via, "confident": a.confident}
            for a in affected
            if not a.node.is_test
        ],
        "tests": [t.__dict__ for t in tests],
        "module_level_only": module_only,
        "not_analysed": unanalysed,
        "deleted_files": info.deleted_files,
        # A rewritten `def` line shows up as removed + added: a name still defined in the same file wasn't removed.
        # (Moved to another file still counts: imports from the old place break.)
        "removed_definitions": list(
            dict.fromkeys(n for path, n in info.removed_at if (path, n.split(".")[-1]) not in still_defined)
        ),
        "removed_still_called": still_called(idx, graph, info.removed_defs),
        "docs_drift": docs_drift(idx, graph, info.removed_defs),
        "signature_changes": sig_changes,
        "review": None,
        "notice": None,
    }
    out["summary"]["docs_drift"] = sum(len(d["mentions"]) for d in out["docs_drift"])
    return out


def docs_drift(idx: RepoIndex, graph: CallGraph, removed: list[str]) -> list[dict]:
    """Docs (not changelogs) that still show, in code, a function this change deleted for good."""
    if not removed:
        return []
    sources = _source_texts(idx)
    gone = [n.split(".")[-1] for n in gone_names(graph, sources, removed)]
    modules = {PurePosixPath(p).stem for p in sources} | {PurePosixPath(p).parent.name for p in sources}
    modules |= {n.name.split(".")[0] for n in graph.nodes if n.kind == "class"}  # `Router.add_route`
    out = docsdrift.stale_mentions(_source_texts(idx, docsdrift.DOC_SUFFIXES), gone, modules - {""})
    for item in out:
        for m in item["mentions"]:
            m["url"] = blob_url(idx.meta, m["path"], m["line"], m["line"])
    return out


def likely_broken(result: dict) -> int:
    """Findings that probably fail at runtime: removed functions still called + calls that no longer fit."""
    return len(result.get("removed_still_called", [])) + sum(
        len(sc["broken_calls"]) for sc in result.get("signature_changes", [])
    )


def _signature_lines(result: dict, prefix: str = "") -> list[str]:
    out = []
    for sc in result.get("signature_changes", []):
        short = signatures.call_name(sc["name"])
        out.append(
            f"{prefix}SIGNATURE CHANGED: {sc['name']} ({sc['path']}:{sc['start']}) "
            f"{short}{sc['old']} -> {short}{sc['new']}: {'; '.join(sc['changes']) or 'parameters changed'}"
        )
        for b in sc["broken_calls"]:
            out.append(f"{prefix}  LIKELY BROKEN CALL in {b['caller']} ({b['path']}:{b['line']}): {b['reason']}")
        if sc["skipped"]:
            out.append(f"{prefix}  ({sc['skipped']})")
        elif not sc["broken_calls"]:
            out.append(f"{prefix}  all {sc['checked_calls']} checked calls still fit")
    return out


# ------------------------------------------------------------------ AI review (explains, never decides)
REVIEW_SYSTEM = """You review a code change for a developer. Use ONLY the facts and diff given.
Never invent callers, files or tests. If the facts are empty, say the change touches no analysed functions.
Write Markdown with exactly three short sections, at most about 170 words in total:
**What changed** (2 sentences), **What could break** (at most 4 bullets naming the affected functions and why),
**What to test** (the test list is shown separately, so don't repeat it: name at most 2 checks the listed tests
probably don't cover, or say the listed tests cover it).
Mention uncertainty when a list says `confident: false`."""


def _facts_for_ai(result: dict) -> str:
    def line(r: dict) -> str:
        return f"{r['name']} ({r['path']}:{r['start']})"

    s = result["summary"]
    parts = [f"{s['files_changed']} files changed, {s['changed_symbols']} functions/classes changed."]
    parts.append(
        "CHANGED:\n"
        + "\n".join(
            f"- {line(c)}  risk={c['risk']['level']} ({'; '.join(c['risk']['reasons']) or 'no flags'})"
            for c in result["changed"][:20]
        )
    )
    parts.append(
        f"AFFECTED (callers up to {s['depth']} levels, {s['affected']} non-test):\n"
        + "\n".join(
            f"- {line(a)} depth {a['depth']} via {' <- '.join(reversed(a['via']))}"
            + ("" if a["confident"] else "  confident: false")
            for a in result["affected"][:25]
        )
    )
    if s.get("docs_only"):
        parts.append(
            f"{s['docs_only']} of the changed functions/classes have identical code: only comments, docstrings or "
            "formatting changed (risk=none). Their behaviour cannot change, so nothing is affected through them."
        )
    parts.append("TESTS TO RUN:\n" + ("\n".join(f"- {t['id']}" for t in result["tests"][:20]) or "- none found"))
    if result["deleted_files"]:
        parts.append("DELETED FILES: " + ", ".join(result["deleted_files"][:10]))
    for r in result.get("removed_still_called", []):
        where = ", ".join(f"{u['path']}:{u['line']}" for u in r["uses"][:5])
        parts.append(f"LIKELY BROKEN: `{r['name']}` was removed but is still called at {where}")
    if result.get("signature_changes"):
        parts.append("\n".join(_signature_lines(result)))
    for d in result.get("docs_drift", []):
        parts.append(
            f"DOCS DRIFT: `{d['name']}` was deleted but docs still show it at "
            + ", ".join(f"{m['path']}:{m['line']}" for m in d["mentions"][:5])
        )
    if result["removed_definitions"]:
        parts.append(
            "REMOVED FUNCTIONS/CLASSES (check nothing still uses them): "
            + ", ".join(result["removed_definitions"][:15])
        )
    return "\n\n".join(parts)


def add_review(result: dict, diff_text: str) -> dict:
    if not result["changed"] and not result["deleted_files"] and not result["removed_definitions"]:
        result["notice"] = "No functions or classes were changed in the files this index knows about."
        return result
    msgs = [
        {"role": "system", "content": REVIEW_SYSTEM},
        {
            "role": "user",
            "content": f"FACTS\n{_facts_for_ai(result)}\n\nDIFF (may be cut)\n{diff_text[:DIFF_CHARS_FOR_AI]}",
        },
    ]
    try:
        info: dict = {}
        review = llm.chat(msgs, max_tokens=1200, info=info)
        if info.get("finish_reason") == "length":  # hit the limit mid-sentence: say so instead of ending abruptly
            review = review.rstrip() + " …"
        result["review"] = review
    except llm.LLMUnavailable as e:
        result["notice"] = str(e).replace("search results", "the lists above")
    return result


# ------------------------------------------------------------------ GitHub pull requests
@dataclass
class PullRequest:
    owner: str
    repo: str
    number: int
    title: str
    head_sha: str
    state: str
    diff: str
    no_patch: list[str] = field(default_factory=list)  # files GitHub sent without a diff (binary or too large)

    @property
    def index_url(self) -> str:
        return f"https://github.com/{self.owner}/{self.repo}/tree/{self.head_sha}"


_pr_cache: OrderedDict[str, tuple[float, PullRequest]] = OrderedDict()  # least recently used first
PR_CACHE_SECONDS = 600
PR_CACHE_MAX = 64


def fetch_pr(url: str, use_cache: bool = True) -> PullRequest:
    m = PR_URL.match(url.strip())
    if not m:
        raise FetchError("Please paste a pull request link, like https://github.com/owner/repo/pull/123")
    owner, repo, number = m.group(1), m.group(2), int(m.group(3))
    key = f"{owner}/{repo}#{number}".lower()
    if use_cache and key in _pr_cache and time.time() - _pr_cache[key][0] < PR_CACHE_SECONDS:
        _pr_cache.move_to_end(key)
        return _pr_cache[key][1]
    base = f"https://api.github.com/repos/{owner}/{repo}/pulls/{number}"
    with httpx.Client(timeout=60, follow_redirects=True) as client:
        r = client.get(base, headers=_headers())
        if r.status_code == 404:
            raise FetchError("Pull request not found. Is the repo public?")
        if r.status_code == 403:
            raise FetchError("GitHub rate limit reached, try again later.")
        r.raise_for_status()
        pr = r.json()
        if (pr.get("base") or {}).get("repo", {}).get("private", False):
            raise FetchError("Only public repositories are supported.")
        if pr.get("changed_files", 0) > MAX_PR_FILES:
            raise FetchError(f"This pull request changes {pr['changed_files']} files; the limit is {MAX_PR_FILES}.")
        chunks: list[str] = []
        no_patch: list[str] = []
        page = 1
        while True:
            fr = client.get(f"{base}/files", params={"per_page": 100, "page": page}, headers=_headers())
            fr.raise_for_status()
            files = fr.json()
            for f in files:
                name, old = f["filename"], f.get("previous_filename") or f["filename"]
                if f["status"] == "removed":
                    chunks.append(f"diff --git a/{old} b/{name}\n--- a/{old}\n+++ /dev/null\n")
                elif f.get("patch"):
                    chunks.append(f"diff --git a/{old} b/{name}\n--- a/{old}\n+++ b/{name}\n{f['patch']}\n")
                else:  # GitHub omits the patch for binary or very large files: say so instead of skipping silently
                    no_patch.append(name)
            if len(files) < 100:
                break
            page += 1
    result = PullRequest(owner, repo, number, pr["title"], pr["head"]["sha"], pr["state"], "".join(chunks), no_patch)
    _pr_cache[key] = (time.time(), result)
    _pr_cache.move_to_end(key)
    while len(_pr_cache) > PR_CACHE_MAX:
        _pr_cache.popitem(last=False)
    return result


def format_text(result: dict) -> str:
    """The analysis as plain text (MCP tool output, terminals, and the AI prompt's cousin)."""
    s = result["summary"]
    out = [
        f"{s['files_changed']} files changed, {s['changed_symbols']} functions/classes changed; "
        f"{s['affected']} other definitions could be affected within {s['depth']} call levels "
        f"({s['affected_confident']} high-confidence); {s['tests']} tests found."
    ]
    if result["changed"]:
        out.append("\nCHANGED")
        for c in result["changed"]:
            r = c["risk"]
            out.append(
                f"- {c['name']} ({c['path']}:{c['start']}) risk {r['level']}"
                + (f": {'; '.join(r['reasons'])}" if r["reasons"] else "")
            )
    if result["affected"]:
        out.append("\nPOSSIBLY AFFECTED (callers, nearest first)")
        for a in result["affected"][:40]:
            flag = "" if a["confident"] else "  [uncertain link]"
            out.append(
                f"- {a['name']} ({a['path']}:{a['start']}) level {a['depth']} via {' <- '.join(reversed(a['via']))}{flag}"
            )
        if len(result["affected"]) > 40:
            out.append(f"  ... and {len(result['affected']) - 40} more")
    out.append("\nTESTS TO RUN")
    out += [f"- {t['id']}" + ("  (changed in this diff)" if t["direct"] else "") for t in result["tests"][:30]] or [
        "- none found by the call graph"
    ]
    for r in result.get("removed_still_called", []):
        where = ", ".join(f"{u['path']}:{u['line']}" for u in r["uses"][:5])
        out.append(f"\nLIKELY BROKEN: `{r['name']}` was removed but is still called at {where}")
    if result.get("signature_changes"):
        out.append("")
        out += _signature_lines(result)
    for d in result.get("docs_drift", []):
        where = ", ".join(f"{m['path']}:{m['line']}" for m in d["mentions"][:5])
        out.append(f"\nDOCS STILL MENTION `{d['name']}` (deleted in this change) at {where}")
    if result["removed_definitions"]:
        out.append("\nREMOVED (check nothing still uses them): " + ", ".join(result["removed_definitions"][:15]))
    if result["deleted_files"]:
        out.append("DELETED FILES: " + ", ".join(result["deleted_files"][:10]))
    if result["module_level_only"]:
        out.append("Only top-level code changed in: " + ", ".join(result["module_level_only"][:10]))
    if result["not_analysed"]:
        out.append("Not analysed (no call graph for these): " + ", ".join(result["not_analysed"][:10]))
    if result.get("no_patch"):
        out.append("GitHub sent no diff for (binary or too large): " + ", ".join(result["no_patch"][:10]))
    out.append("\nStatic, name-based analysis: calls through callbacks or dynamic dispatch may be missing.")
    if result.get("review"):
        out.append("\nREVIEW\n" + result["review"])
    return "\n".join(out)
