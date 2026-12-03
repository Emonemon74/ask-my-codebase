"""Who calls what: a call graph built from tree-sitter parse trees.

Each function/method/class is a node. For every call in the code we find
the callee's name, then decide which definition it most likely means:

  1. `self.x()` / `this.x()`  -> method `x` of the same class
  2. a definition in the same file
  3. a definition in a file this file imports from
  4. the only definition with that name in the repo
  5. 2-3 definitions share the name -> link all, marked "ambiguous"

Very common names (`get`, `run`, `print`...) and plain-word method calls on
other objects (`items.append`) are skipped: name matching can't tell which
`get` is meant, and a wrong edge is worse than a missing one. This is static,
name-based analysis, so dynamic dispatch and callbacks can be missed; every
edge carries how it was resolved so callers can judge it.
"""

import json
import re
import threading
from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from pathlib import PurePosixPath

from .chunker import LANGS, _body, _definition, _name, _parser
from .index import TEST_PATH, RepoIndex

CALL_TYPES = {
    "call",
    "call_expression",
    "method_invocation",
    "new_expression",
    "object_creation_expression",
    "jsx_self_closing_element",
    "jsx_opening_element",
    "function_call_expression",
    "member_call_expression",
    "scoped_call_expression",
}
CALLEE_FIELDS = ("function", "constructor", "name", "method", "type")
MEMBER_TYPES = {
    "attribute",
    "member_expression",
    "selector_expression",
    "field_expression",
    "scoped_identifier",
    "navigation_expression",
}
SELF_NAMES = {"self", "this", "cls", "Self"}
SUPER_NAMES = {"super()", "super"}  # python super().x(), java/ts super.x()
SKIP_NAMES = set(
    """print len str int float bool dict list set tuple range super isinstance issubclass type
map filter zip open sorted reversed enumerate min max sum any all abs round repr hash iter next getattr setattr
hasattr callable format append extend insert remove pop get put post patch delete update keys values items copy
clear join split strip replace lower upper encode decode read write close send run start stop main init setup
then catch finally log error warn info debug push slice splice concat forEach map reduce find some every
toString parseInt parseFloat require console assert Error Exception ValueError TypeError KeyError
useState useEffect useRef useMemo useCallback useContext Object Array String Number Promise JSON Math Date
fmt make new len cap panic recover printf sprintf""".split()
)
DISTINCT = re.compile(r"_[A-Za-z0-9]|[a-z][A-Z]|^[A-Z][a-z]+[A-Z]|^[A-Z][a-z]{3,}")
# For obj.method() the bar is higher: Go/Java/C# capitalise every public method (Reset, Value, Close), so a
# capitalised word says nothing; require an underscore or a camelCase hump (load_payload, sendFile, routeHTTP).
MEMBER_DISTINCT = re.compile(r"_[A-Za-z0-9]|[a-z][A-Z]")
IMPORT_LINE = re.compile(r"^\s*(from\s+\S+\s+import|import\s|use\s|#include|.*\brequire\(|export\s+.*\bfrom\b)")
MAX_IMPACT = 200
# Calls only cross between files of the same language family.
FAMILY = {"javascript": "js", "typescript": "js", "tsx": "js", "c": "c", "cpp": "c"}


def _family(path: str) -> str:
    lang = LANGS.get(PurePosixPath(path).suffix.lower(), "")
    return FAMILY.get(lang, lang)


_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
VERSION = 6  # bump when resolution rules change, so cached graphs are rebuilt


@dataclass
class Node:
    id: int
    path: str
    name: str
    kind: str
    start: int
    end: int
    is_test: bool


@dataclass
class Edge:
    src: int
    dst: int
    line: int
    how: str  # self | same-file | import | unique-name | ambiguous; "reference/..." = passed, not called


def _text(node) -> str:
    """A tree-sitter node's source text ('' when the parser has none)."""
    return node.text.decode("utf-8", "replace") if node is not None and node.text else ""


def _ident(node) -> tuple[str, bool, str]:
    """(callee name, is it a member call like a.b(), receiver text)."""
    if node is None:
        return "", False, ""
    if node.type in MEMBER_TYPES:
        kids = node.named_children
        receiver = _text(kids[0]) if kids else ""
        name, _, _ = _ident(kids[-1]) if kids else ("", False, "")
        return name, True, receiver
    if node.type.endswith("identifier") or node.type in ("constant", "name"):
        return _text(node), False, ""
    for child in reversed(node.named_children):  # e.g. generic_type -> type_identifier
        name, member, recv = _ident(child)
        if name:
            return name, member, recv
    return "", False, ""


ARG_TYPES = {"argument_list", "arguments", "jsx_expression"}


def _calls(src: str, lang: str):
    """Yield (line, name, is_member_call, receiver, kind) for every call, and for every bare
    function name passed as an argument (kind "reference"), e.g. Depends(get_current_user)."""
    tree = _parser(lang).parse(src.encode("utf-8"))
    stack = [tree.root_node]
    while stack:
        n = stack.pop()
        if n.type in ARG_TYPES:
            for a in n.named_children:
                if a.type == "keyword_argument":
                    a = a.child_by_field_name("value") or a
                if a.type == "identifier":
                    yield a.start_point[0] + 1, _text(a), False, "", "reference"
        if n.type in CALL_TYPES:
            target = None
            for field in CALLEE_FIELDS:
                target = n.child_by_field_name(field)
                if target is not None:
                    break
            receiver_node = n.child_by_field_name("object") if n.type == "method_invocation" else None
            if receiver_node is not None:
                yield n.start_point[0] + 1, _ident(target)[0], True, _text(receiver_node), "call"
            else:
                name, member, recv = _ident(target)
                if name:
                    yield n.start_point[0] + 1, name, member, recv, "call"
        stack.extend(n.children)


# Whole import statements, including multi-line ones: `from x import (\n a,\n b)` and `import {\n a } from "x"`.
IMPORT_BLOCK = re.compile(
    r"^[ \t]*from[ \t]+[\w.]+[ \t]+import[ \t]*\([^)]*\)"  # python, parenthesised
    r"|^[ \t]*import[ \t]*(?:type[ \t]*)?\{[^}]*\}[ \t]*from[^\n]*"  # js/ts named imports
    r"|^[^\n]*$",
    re.M,
)


def _import_text(src: str) -> str:
    head = "\n".join(src.splitlines()[:600])
    blocks = []
    for m in IMPORT_BLOCK.finditer(head):
        text = m.group(0)
        if text.lstrip().startswith(("from", "import")) and ("(" in text or "{" in text) or IMPORT_LINE.match(text):
            blocks.append(text)
    return "\n".join(blocks)


def _definitions(src: str, lang: str):
    """Every function/class/method in a file, however small: (name, kind, start, end)."""
    tree = _parser(lang).parse(src.encode("utf-8"))

    def walk(parent, prefix: str, in_type: bool):
        for node in parent.named_children:
            found = _definition(node)
            if not found:
                continue
            inner, is_type = found
            name = _name(inner)
            if not name:
                continue
            full = prefix + name
            kind = "class" if is_type else ("method" if in_type else "function")
            yield full, kind, node.start_point[0] + 1, node.end_point[0] + 1
            if is_type:
                body = _body(inner)
                if body is not None:
                    yield from walk(body, full + ".", True)

    yield from walk(tree.root_node, "", False)


def _resolve_inheritance(
    nodes: list[Node],
    edges: list[Edge],
    seen: set[tuple[int, int]],
    pending: list[tuple[int, str, str, str, int, bool]],
) -> None:
    """Use the class hierarchy to (1) resolve self.x() to a parent's method and super().x() to the parent's
    version, and (2) link calls to a method with its overrides in subclasses, which may run instead."""
    by_key = {(n.path, n.name): n.id for n in nodes}
    bases: dict[int, list[int]] = defaultdict(list)
    for e in edges:
        s, d = nodes[e.src], nodes[e.dst]
        # A reference from a class header line to another class is a base class: `class A(Base):`.
        if s.kind == "class" and d.kind == "class" and e.how.startswith("reference/") and e.line - s.start <= 3:
            bases[e.src].append(e.dst)
    children: dict[int, list[int]] = defaultdict(list)
    for c, bs in bases.items():
        for b in bs:
            children[b].append(c)

    def walk(start: int, graph: dict[int, list[int]], limit: int = 60) -> list[int]:
        out, seen_ids, queue = [], {start}, deque([start])
        while queue and len(out) < limit:
            for nxt in graph.get(queue.popleft(), []):
                if nxt not in seen_ids:
                    seen_ids.add(nxt)
                    out.append(nxt)
                    queue.append(nxt)
        return out

    def add(src: int, dst: int, line: int, how: str) -> None:
        if src != dst and (src, dst) not in seen:
            seen.add((src, dst))
            edges.append(Edge(src, dst, line, how))

    for caller, cls_name, path, name, line, is_super in pending:
        cid = by_key.get((path, cls_name))
        if cid is None:
            continue
        for anc in walk(cid, bases):
            target = by_key.get((nodes[anc].path, f"{nodes[anc].name}.{name}"))
            if target is not None:
                add(caller, target, line, "super" if is_super else "self")
                break

    # A call that reaches Base.m may really run Sub.m (or a mixin's m): link those too, as lower-confidence "override".
    for e in list(edges):
        target = nodes[e.dst]
        if target.kind != "method":
            continue
        cls_name, _, short = target.name.rpartition(".")
        cid = by_key.get((target.path, cls_name))
        if cid is None:
            continue
        own = {cid, *walk(cid, bases)}
        for sub in walk(cid, children):
            for k in (sub, *walk(sub, bases)):
                if k in own:
                    continue
                other = by_key.get((nodes[k].path, f"{nodes[k].name}.{short}"))
                if other is not None:
                    add(e.src, other, e.line, "override")


def _module_stem(path: str) -> str:
    p = PurePosixPath(path)
    stem = p.name.split(".")[0]  # pathSerializer.gen.ts -> pathSerializer
    return p.parent.name if stem in ("__init__", "index", "mod", "lib") else stem


def _stem_in(path: str, words: set[str]) -> bool:
    """Does an import mention this file's module? Handles `dropdown-menu` -> words dropdown, menu."""
    stem = _module_stem(path)
    return stem in words or all(part in words for part in re.split(r"[-]", stem) if part)


class CallGraph:
    def __init__(self, nodes: list[Node], edges: list[Edge]):
        self.nodes, self.edges = nodes, edges
        self.callers_of: dict[int, list[Edge]] = defaultdict(list)
        self.callees_of: dict[int, list[Edge]] = defaultdict(list)
        for e in edges:
            self.callers_of[e.dst].append(e)
            self.callees_of[e.src].append(e)
        self.by_short: dict[str, list[int]] = defaultdict(list)
        for n in nodes:
            if n.kind != "module":
                self.by_short[n.name.split(".")[-1]].append(n.id)

    # ---- build ------------------------------------------------------------
    @classmethod
    def build(cls, files: dict[str, str]) -> "CallGraph":
        nodes: list[Node] = []
        seen_keys: dict[tuple[str, str], int] = {}  # (path, name) -> node id of its first definition
        repeats: list[tuple[int, int, int]] = []  # (first node id, later start, later end)
        spans: dict[str, list[tuple[int, int, int]]] = defaultdict(list)  # path -> (start, end, node id)
        for path in sorted(files):
            lang = LANGS.get(PurePosixPath(path).suffix.lower())
            if not lang:
                continue
            try:
                defs = list(_definitions(files[path], lang))
            except Exception:
                continue
            for name, kind, start, end in defs:
                if (path, name) in seen_keys:  # overloads / redefinitions: one node, the first definition
                    repeats.append((seen_keys[(path, name)], start, end))
                    continue
                seen_keys[(path, name)] = len(nodes)
                nodes.append(Node(len(nodes), path, name, kind, start, end, bool(TEST_PATH.search(path))))
        # `@overload` stubs followed by the implementation: stretch the node over all of them, so a change to the
        # implementation belongs to it. Only when nothing else is defined in between (a redefinition further down
        # must not swallow the code around it).
        starts: dict[str, list[int]] = defaultdict(list)
        for n in nodes:
            starts[n.path].append(n.start)
        for first, start, end in sorted(repeats, key=lambda r: r[1]):
            f = nodes[first]
            if start > f.end and not any(f.end < s < start for s in starts[f.path]):
                f.end = max(f.end, end)
        for n in nodes:
            spans[n.path].append((n.start, n.end, n.id))
        # Code outside any function (module level) gets one node per file, so its calls count too.
        module_node: dict[str, int] = {}
        for path, src in files.items():
            if PurePosixPath(path).suffix.lower() in LANGS:
                module_node[path] = len(nodes)
                nodes.append(
                    Node(
                        len(nodes),
                        path,
                        "(module level)",
                        "module",
                        1,
                        src.count("\n") + 1,
                        bool(TEST_PATH.search(path)),
                    )
                )

        by_short: dict[str, list[int]] = defaultdict(list)
        for n in nodes:
            if n.kind != "module":
                by_short[n.name.split(".")[-1]].append(n.id)

        class_names = {n.name for n in nodes if n.kind == "class"}  # "Vault", "Outer.Inner"
        edges: list[Edge] = []
        seen: set[tuple[int, int]] = set()
        # self.x() / super().x() that need the class hierarchy (known only once all edges exist):
        # (caller id, class name, path, method name, line, is_super)
        pending: list[tuple[int, str, str, str, int, bool]] = []
        for path, src in files.items():
            lang = LANGS.get(PurePosixPath(path).suffix.lower())
            if not lang:
                continue
            imports = _import_text(src)
            import_words = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", imports))
            try:
                calls = list(_calls(src, lang))
            except Exception:
                continue
            for line, name, member, recv, kind in calls:
                if not name or name in SKIP_NAMES or len(name) < 3:
                    continue
                if name.startswith("__") and name.endswith("__"):
                    continue  # __init__, __call__...: every class has one, the name can't say which
                # Innermost definition containing this line is the caller (else the module itself).
                inside = [s for s in spans.get(path, []) if s[0] <= line <= s[1]]
                caller = min(inside, key=lambda s: s[1] - s[0])[2] if inside else module_node[path]
                fam = _family(path)
                caller_is_test = nodes[caller].is_test
                cands = [
                    i
                    for i in by_short.get(name, [])
                    if i != caller
                    and _family(nodes[i].path) == fam
                    and (caller_is_test or not nodes[i].is_test)  # real code never calls into tests
                    and (kind != "reference" or nodes[i].kind != "method")  # a bare name passed along isn't a method
                ]
                if not cands:
                    continue
                if kind == "reference" and not DISTINCT.search(name):
                    continue  # a variable called `data` passed along is not a reference to def data()
                me = nodes[caller]
                targets, how = [], ""
                if member and (recv in SELF_NAMES or recv in SUPER_NAMES) and "." in me.name:
                    cls_name = me.name.rsplit(".", 1)[0]
                    is_super = recv in SUPER_NAMES
                    if not is_super:
                        cls_prefix = cls_name + "."
                        targets = [i for i in cands if nodes[i].path == path and nodes[i].name.startswith(cls_prefix)]
                        how = "self"
                    if not targets:
                        # Not in this class: it may be inherited (or, for super(), lives in a parent class).
                        pending.append((caller, cls_name, path, name, line, is_super))
                        continue
                if not targets and member and recv in class_names:
                    # `Vault.load()` / `Vault.make_nonce()`: the receiver names one of our classes, so only that
                    # class's method fits (static/class methods, or an unbound call passing self explicitly).
                    targets = [i for i in cands if nodes[i].name == f"{recv}.{name}"]
                    how = "class" if len(targets) == 1 else "ambiguous"
                root = recv.split(".")[0]
                if not targets and member and root in import_words and root not in SELF_NAMES:
                    # `security.verify_password()`: only a definition in a module named `security` fits;
                    # `emails.message.Message()` with no local `emails`/`message` module is an outside library.
                    parts = set(recv.split("."))
                    targets = [i for i in cands if _stem_in(nodes[i].path, parts)]
                    if not targets:
                        continue
                    how = "import"
                if not targets and member and not MEMBER_DISTINCT.search(name):
                    continue  # `obj.save()` / `w.Reset()` could be anything; don't guess
                if not targets:
                    targets, how = [i for i in cands if nodes[i].path == path], "same-file"
                if not targets and name in import_words:
                    # Imported by name: it must come from one of our own modules, else it's a library.
                    targets = [i for i in cands if _stem_in(nodes[i].path, import_words)]
                    if not targets:
                        continue
                    how = "import"
                if not targets and len(cands) == 1:
                    targets, how = cands, "unique-name"
                if not targets and len(cands) <= 3:
                    targets, how = cands, "ambiguous"
                if kind == "reference":
                    how = f"reference/{how}"
                for t in targets[:3]:
                    if (caller, t) not in seen:
                        seen.add((caller, t))
                        edges.append(Edge(caller, t, line, how))
        _resolve_inheritance(nodes, edges, seen, pending)
        for caller, handler, line in _route_edges(files, nodes, spans):
            if (caller, handler) not in seen:
                seen.add((caller, handler))
                edges.append(Edge(caller, handler, line, "route"))
        return cls(nodes, edges)

    def to_json(self) -> str:
        return json.dumps(
            {"version": VERSION, "nodes": [asdict(n) for n in self.nodes], "edges": [asdict(e) for e in self.edges]}
        )

    @classmethod
    def from_json(cls, text: str) -> "CallGraph":
        d = json.loads(text)
        return cls([Node(**n) for n in d["nodes"]], [Edge(**e) for e in d["edges"]])

    # ---- queries ------------------------------------------------------------
    def find(self, name: str, path: str | None = None) -> list[Node]:
        name = name.strip().strip("`").removesuffix("()")
        found = [
            self.nodes[i]
            for i in self.by_short.get(name.split(".")[-1], [])
            if self.nodes[i].name == name or self.nodes[i].name.endswith("." + name) or "." not in name
        ]
        if path:
            found = [n for n in found if n.path == path] or found
        return sorted(found, key=lambda n: (n.is_test, n.path))

    def search(self, text: str, limit: int = 20) -> list[Node]:
        """Definitions whose name contains `text` (case-insensitive): exact > prefix > substring, real code first."""
        q = text.strip().lower()
        if not q:
            return []
        scored = []
        for n in self.nodes:
            if n.kind == "module":
                continue
            name, short = n.name.lower(), n.name.split(".")[-1].lower()
            rank = (
                0
                if q in (name, short)
                else 1
                if short.startswith(q) or name.startswith(q)
                else 2
                if q in name
                else None
            )
            if rank is not None:
                scored.append((rank, n.is_test, len(n.name), n.path, n))
        scored.sort(key=lambda t: t[:4])
        return [t[4] for t in scored[:limit]]

    def impact(self, node_id: int, depth: int = 3) -> list[tuple[Node, int]]:
        """Everything that (transitively) calls this node: what might break if it changes."""
        out, seen, q = [], {node_id}, deque([(node_id, 0)])
        while q and len(out) < MAX_IMPACT:
            cur, d = q.popleft()
            if d >= depth:
                continue
            for e in self.callers_of.get(cur, []):
                if e.src not in seen:
                    seen.add(e.src)
                    out.append((self.nodes[e.src], d + 1))
                    q.append((e.src, d + 1))
        return out


# ---- HTTP routes: tests call handlers by URL, not by name ------------------------------------------------------
ROUTE_DECO = re.compile(
    r"^[ \t]*@(\w+)\.(get|post|put|patch|delete|head|options|websocket|route|api_route)\(\s*[\"']([^\"']+)[\"']",
    re.M,
)
ROUTER_PREFIX = re.compile(r"^[ \t]*(\w+)\s*=\s*\w*Router\([^)]*?prefix\s*=\s*[\"']([^\"']+)[\"']", re.M)
URL_CALL = re.compile(r"\.(get|post|put|patch|delete|head|options|websocket_connect)\(\s*f?[\"'](/[^\"']*)[\"']")
ANY_METHOD = {"route", "api_route"}


def _route_pattern(template: str) -> re.Pattern:
    """`/api/repos/{rid}/status` -> a regex where each {param} is one path segment."""
    parts = re.split(r"(\{[^}]*\})", template.rstrip("/") or "/")
    return re.compile("^" + "".join("[^/]+" if p.startswith("{") else re.escape(p) for p in parts) + "/?$")


def _route_edges(files: dict[str, str], nodes: list[Node], spans: dict) -> list[tuple[int, int, int]]:
    """(test caller, handler, line) for each test-side `client.get("/api/x")` whose URL and method match exactly one
    route declared as `@app.get("/api/x")` / `@router.post(...)` (with `APIRouter(prefix=...)`). Python only.
    An f-string's `{expr}` stands for one segment; a query string is ignored. No unique match -> no edge."""

    def innermost(path: str, line: int) -> int | None:
        inside = [s for s in spans.get(path, []) if s[0] <= line <= s[1]]
        return min(inside, key=lambda s: s[1] - s[0])[2] if inside else None

    routes: list[tuple[str, re.Pattern, int]] = []  # (method, pattern, handler id)
    for path, src in files.items():
        if not path.endswith(".py") or "route" not in src and "get(" not in src:
            continue
        prefixes = {m.group(1): m.group(2).rstrip("/") for m in ROUTER_PREFIX.finditer(src)}
        for m in ROUTE_DECO.finditer(src):
            line = src.count("\n", 0, m.start(1)) + 1  # from the name: `^\s*` may also have matched blank lines above
            handler = innermost(path, line)
            if handler is None or nodes[handler].kind not in ("function", "method"):
                continue
            method = "websocket_connect" if m.group(2) == "websocket" else m.group(2)
            routes.append((method, _route_pattern(prefixes.get(m.group(1), "") + m.group(3)), handler))
    if not routes:
        return []
    out = []
    for path, src in files.items():
        if not path.endswith(".py") or not TEST_PATH.search(path):
            continue
        for m in URL_CALL.finditer(src):
            url = re.sub(r"\{[^}]*\}", "x", m.group(2).split("?")[0])  # f"/api/repos/{rid}" -> /api/repos/x
            hits = {h for meth, pat, h in routes if (meth == m.group(1) or meth in ANY_METHOD) and pat.match(url)}
            line = src.count("\n", 0, m.start()) + 1
            caller = innermost(path, line)
            if len(hits) == 1 and caller is not None:
                out.append((caller, hits.pop(), line))
    return out


def get_graph(idx: RepoIndex) -> CallGraph:
    """Build once per indexed commit and cache next to the index."""
    cache = idx.folder / "callgraph.json"
    with _locks[idx.meta["id"]]:
        if cache.exists():
            data = cache.read_text()
            if json.loads(data).get("version") == VERSION:
                return CallGraph.from_json(data)
        root = idx.folder / "files"
        files = {str(p.relative_to(root)): p.read_text(errors="replace") for p in root.rglob("*") if p.is_file()}
        graph = CallGraph.build(files)
        cache.write_text(graph.to_json())
        return graph


def describe(graph: CallGraph, node: Node, meta: dict, link) -> dict:
    """Everything the API / MCP / AI needs about one symbol."""

    def ref(n: Node, line: int | None = None, how: str | None = None) -> dict:
        r = {
            "name": n.name,
            "kind": n.kind,
            "path": n.path,
            "start": n.start,
            "end": n.end,
            "is_test": n.is_test,
            "url": link(meta, n.path, line or n.start, line or n.end),
        }
        if line:
            r["line"] = line
        if how:
            r["how"] = how
        return r

    callers = [ref(graph.nodes[e.src], e.line, e.how) for e in graph.callers_of.get(node.id, [])]
    callees = [ref(graph.nodes[e.dst], e.line, e.how) for e in graph.callees_of.get(node.id, [])]
    impact = graph.impact(node.id)
    return {
        "symbol": ref(node),
        "callers": [c for c in callers if not c["is_test"]],
        "tested_by": [c for c in callers if c["is_test"]],
        "calls": callees,
        "impact": {
            "count": len(impact),
            "files": len({n.path for n, _ in impact if not n.is_test}),  # same scope as non_test
            "non_test": sum(1 for n, _ in impact if not n.is_test),
            "items": [ref(n) | {"depth": d} for n, d in impact[:40]],
        },
    }


WORDS = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*")


def symbols_in(graph: CallGraph, text: str, limit: int = 2) -> list[Node]:
    """Definitions named in a question: `get_password_hash`, useAuth, Header.pack ..."""
    found: list[Node] = []
    for w in WORDS.findall(text):
        w = w.strip(".")
        short = w.split(".")[-1]
        if len(short) < 4 or not (DISTINCT.search(short) or "`" + w in text):
            continue
        nodes = [n for n in graph.find(w) if not n.is_test]
        if nodes and nodes[0] not in found:
            found.append(nodes[0])
        if len(found) >= limit:
            break
    return found


def facts_text(d: dict) -> str:
    """Call-graph facts about one symbol, worded for the LLM prompt and MCP output."""
    s = d["symbol"]

    def line(r):
        where = f"{r['path']}" + (f" line {r['line']}" if r.get("line") else "")
        return f"  - `{r['name']}` in {where}" + (
            " (passed as a reference)" if r.get("how", "").startswith("reference") else ""
        )

    out = [
        f"Call graph for `{s['name']}` ({s['kind']}, {s['path']} lines {s['start']}-{s['end']}), from static analysis:"
    ]
    out.append(
        f"Called/used by {len(d['callers'])} non-test definitions:" if d["callers"] else "No non-test callers found."
    )
    out += [line(r) for r in d["callers"][:15]]
    if d["tested_by"]:
        out.append(
            f"Used by {len(d['tested_by'])} tests, e.g. " + ", ".join(f"`{r['name']}`" for r in d["tested_by"][:5])
        )
    if d["calls"]:
        out.append(f"It calls {len(d['calls'])} project definitions:")
        out += [line(r) for r in d["calls"][:15]]
    imp = d["impact"]
    if imp["count"]:
        out.append(
            f"Changing it can affect {imp['non_test']} non-test definitions ({imp['count']} incl. tests) "
            f"in {imp['files']} files, up to 3 call levels away."
        )
    return "\n".join(out)
