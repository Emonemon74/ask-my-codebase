"""Code health from the call graph: possibly unused code, hotspots, and public code no test reaches.

"Unused" is the risky claim (deleting live code is worse than keeping dead code), so a definition is only listed
when the call graph could have seen a call to it. Left out on purpose:
- entry points: anything decorated (routes, CLI commands, fixtures, properties...), `main`, special methods,
  names referenced from config files (`[project.scripts]`, `package.json`...), JS/TS `export`s;
- names the call graph never links (too common, too short, or plain-word methods called on unknown objects),
  and names defined more than 3 times (calls to them are left unresolved);
- methods of classes that extend something outside the repo (framework hooks such as Qt's `paintEvent` or
  `unittest`'s `setUp` are called by the framework);
- tests and module-level code.
Private names (`_helper`) are listed separately from public ones: a public function with no caller in the repo may
still be a library's API.
"""

import re
from collections import Counter

from .callgraph import DISTINCT, MEMBER_DISTINCT, SKIP_NAMES, CallGraph, Node

CONFIG_FILES = ("pyproject.toml", "setup.cfg", "setup.py", "package.json", "Procfile", "Makefile", "tox.ini")
CLASS_HEAD = re.compile(r"^\s*class\s+\w+\s*\(([^)]*)\)")
EXPORT = re.compile(r"^\s*export\s")


def _lines(file_text, node: Node) -> list[str]:
    text = str(file_text(node.path) or "")
    return [str(line) for line in text.splitlines()[node.start - 1 : node.end]]


def _short(node: Node) -> str:
    return node.name.split(".")[-1]


MIGRATIONS = re.compile(r"(^|/)(migrations|alembic)/")
GO_METHOD = re.compile(r"^\s*func\s*\(")  # `func (n nodes) Less(...)`: a method with a receiver


def _linkable(node: Node, name_counts: Counter, first_line: str = "") -> bool:
    """Could the call graph have linked a call to this definition at all?"""
    name = _short(node)
    if name in SKIP_NAMES or len(name) < 3 or name_counts[name] > 3:
        return False
    if node.kind == "method" or GO_METHOD.match(first_line):
        return bool(MEMBER_DISTINCT.search(name))  # `obj.save()` style calls are never linked
    return True if node.kind == "function" else bool(DISTINCT.search(name) or name[:1].isupper())


def _external_bases(graph: CallGraph, file_text) -> set[str]:
    """Classes (by name) that extend a class not defined in this repo."""
    ours = {n.name.split(".")[-1] for n in graph.nodes if n.kind == "class"}
    out = set()
    for n in graph.nodes:
        if n.kind != "class":
            continue
        head = _lines(file_text, n)
        m = next((CLASS_HEAD.match(line) for line in head if line.lstrip().startswith("class ")), None)
        if not m:
            continue
        bases = [b.strip().split("[")[0] for b in m.group(1).split(",") if b.strip()]
        bases = [b for b in bases if b and "=" not in b and b not in ("object", "ABC", "Protocol", "Generic")]
        # `textwrap.TextWrapper` is outside even when the repo has its own class of that name (it may be this one)
        if any("." in b or b not in ours for b in bases):
            out.add(n.name)
    return out


def body_lines(src: str) -> dict[int, tuple[int, int]]:
    """{first line of a Python definition (decorators included): (first body line, last line)}. The `def` line
    runs at import, so only body lines show whether a test ran the function."""
    from .chunker import _parser

    out: dict[int, tuple[int, int]] = {}
    stack = [_parser("python").parse(src.encode("utf-8")).root_node]
    while stack:
        n = stack.pop()
        if n.type == "function_definition" and (body := n.child_by_field_name("body")) is not None:
            outer = n.parent if n.parent is not None and n.parent.type == "decorated_definition" else n
            out[outer.start_point[0] + 1] = (body.start_point[0] + 1, n.end_point[0] + 1)
        stack.extend(n.children)
    return out


def executed_lines(coverage_file: str, root) -> dict[str, set[int]]:
    """{repo-relative path: lines some test executed} from a coverage.py data file (needs `coverage`)."""
    from pathlib import Path

    from coverage import CoverageData  # a dev dependency: only needed for --coverage

    data = CoverageData(coverage_file)
    data.read()
    root = Path(root).resolve()
    out = {}
    for f in data.measured_files():
        p = Path(f).resolve()
        if p.is_relative_to(root):
            out[str(p.relative_to(root))] = set(data.lines(f) or [])
    return out


def health(
    graph: CallGraph, file_text, config_text: str = "", limit: int = 50, executed: dict[str, set[int]] | None = None
) -> dict:
    """`executed` (from coverage) enables the "untested" list. Without it there is none: the call graph alone was
    wrong about "no test reaches it" for 74% of the functions it flagged (measured), because tests reach code
    through routes, CLIs and runtime wiring it can't follow."""
    code = [n for n in graph.nodes if n.kind in ("function", "method", "class") and not n.is_test]
    # Every word in the repo's source, counted once per occurrence: a definition whose name appears anywhere
    # besides its own definition (passed as `self._run`, stored in a dict, named in a string or a docstring) is
    # treated as used. Measured: those were the false "unused" items before this rule.
    words: Counter = Counter()
    for path in {n.path for n in graph.nodes}:
        words.update(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", file_text(path) or ""))
    name_counts = Counter(_short(n) for n in graph.nodes if n.kind != "module")
    external = _external_bases(graph, file_text)

    def entry_point(n: Node) -> str | None:
        name = _short(n)
        first = next((ln for ln in _lines(file_text, n) if ln.strip()), "")
        if first.lstrip().startswith("@"):
            return "decorated"
        if name.startswith("__") and name.endswith("__"):
            return "special method"
        if name.startswith(("test", "Test", "Benchmark", "Example", "Fuzz")):
            return "test runner"  # pytest / go test collect these by name, wherever they live
        if n.path.endswith(".d.ts"):
            return "type declaration"
        if MIGRATIONS.search(n.path):
            return "migration hook"  # alembic/django call upgrade()/downgrade()/Migration by name
        if name == "main" or (config_text and re.search(rf"\b{re.escape(name)}\b", config_text)):
            return "named in config"
        if EXPORT.match(first):
            return "exported"
        if n.kind == "method" and n.name.rsplit(".", 1)[0] in external:
            return "extends an outside class"
        return None

    unused, unused_public = [], []
    for n in code:
        first = next((ln for ln in _lines(file_text, n) if ln.strip()), "")
        if graph.callers_of.get(n.id) or entry_point(n) or not _linkable(n, name_counts, first):
            continue
        if words[_short(n)] > name_counts[_short(n)]:  # mentioned somewhere besides its definition(s)
            continue
        item = {"name": n.name, "kind": n.kind, "path": n.path, "start": n.start, "lines": n.end - n.start + 1}
        (unused if _short(n).startswith("_") else unused_public).append(item)

    fan_in = []
    for n in code:
        callers = {e.src for e in graph.callers_of.get(n.id, []) if not graph.nodes[e.src].is_test}
        files = {graph.nodes[c].path for c in callers}
        if callers:
            fan_in.append((len(callers), len(files), n))
    fan_in.sort(key=lambda t: (-t[0], -t[1], t[2].path))
    hotspots = [
        {"name": n.name, "kind": n.kind, "path": n.path, "start": n.start, "callers": c, "caller_files": f}
        for c, f, n in fan_in[:limit]
    ]

    untested = []
    if executed is not None:
        bodies: dict[str, dict[int, tuple[int, int]]] = {}
        for c, _files, n in fan_in:  # most-called first: the riskiest untested code leads the list
            if n.kind == "class" or not n.path.endswith(".py") or _short(n).startswith("_") or n.path not in executed:
                continue
            if entry_point(n) == "special method":
                continue
            if n.path not in bodies:
                bodies[n.path] = body_lines(file_text(n.path) or "")
            first, last = bodies[n.path].get(n.start, (n.start + 1, n.end))
            if not any(ln in executed[n.path] for ln in range(first, last + 1)):
                untested.append({"name": n.name, "kind": n.kind, "path": n.path, "start": n.start, "callers": c})
    by_size = sorted(unused, key=lambda x: -x["lines"])
    return {
        "summary": {
            "definitions": len(code),
            "unused_private": len(unused),
            "unused_public": len(unused_public),
            "unused_lines": sum(x["lines"] for x in unused),
            "untested_public": len(untested) if executed is not None else None,
            "files": len({n.path for n in code}),
        },
        "unused": by_size[:limit],
        "unused_public": sorted(unused_public, key=lambda x: -x["lines"])[:limit],
        "hotspots": hotspots,
        "untested": untested[:limit],
        "notes": "Static, name-based: code reached only dynamically (getattr, registries, plugins) can look unused.",
    }


def config_text_for(files_root) -> str:
    """Text of the repo's config files at the top level (entry points name functions there)."""
    out = []
    for name in CONFIG_FILES:
        p = files_root / name
        if p.is_file():
            out.append(p.read_text(errors="replace"))
    return "\n".join(out)


def format_text(report: dict) -> str:
    s = report["summary"]
    untested = "" if s["untested_public"] is None else f", {s['untested_public']} called public functions no test ran"
    out = [
        f"{s['definitions']} definitions in {s['files']} files: {s['unused_private']} private ones look unused "
        f"({s['unused_lines']} lines), {s['unused_public']} public ones have no caller in the repo{untested}.",
        "",
        "POSSIBLY UNUSED (private, biggest first)",
    ]
    out += [f"- {x['name']} ({x['path']}:{x['start']}, {x['lines']} lines)" for x in report["unused"][:25]] or [
        "- none"
    ]
    out += ["", "NO CALLER IN THE REPO (public: may be API used from outside)"]
    out += [f"- {x['name']} ({x['path']}:{x['start']})" for x in report["unused_public"][:25]] or ["- none"]
    out += ["", "HOTSPOTS (most callers; a change here spreads furthest)"]
    out += [
        f"- {x['name']} ({x['path']}:{x['start']}): {x['callers']} callers in {x['caller_files']} files"
        for x in report["hotspots"][:15]
    ]
    if s["untested_public"] is None:
        out += ["", "UNTESTED: pass --coverage <.coverage file> (pytest --cov) to list called functions no test ran."]
    else:
        out += ["", "CALLED, BUT NO TEST RAN IT (from coverage; most callers first)"]
        out += [f"- {x['name']} ({x['path']}:{x['start']}): {x['callers']} callers" for x in report["untested"][:20]]
        out += [] if report["untested"] else ["- none"]
    out += ["", report["notes"]]
    return "\n".join(out)
