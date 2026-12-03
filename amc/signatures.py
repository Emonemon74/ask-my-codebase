"""Signature changes: which calls no longer fit a function whose parameters changed? (Python)

For each function a diff changes, the old definition is rebuilt from the diff (as in `docsonly`) and both
versions' parameters are read with tree-sitter. When they differ, every *direct, confidently resolved* call to the
function in the new code is checked against the new parameters: too many positional arguments, a required
parameter left unfilled, or a keyword the function no longer accepts -> a likely broken call.

Precision comes first (a false alarm costs trust), so anything that can't be judged statically is skipped:
calls with `*args` / `**kwargs` splats, ambiguous or passed-as-reference edges, functions with decorators that
may change the signature, and non-Python code.
"""

import textwrap
from dataclasses import dataclass, field

from .callgraph import CallGraph, Node, _ident, _text
from .chunker import _parser
from .docsonly import Hunk, _old_range, old_version

# Decorators that keep the call signature as written. Anything else (functools.wraps wrappers, click options,
# pytest fixtures, framework routes) may change how the function is called, so such functions are skipped.
SAFE_DECORATORS = {"staticmethod", "classmethod", "property", "cached_property", "functools.cache", "cache",
                   "functools.lru_cache", "lru_cache", "override", "typing.override", "abstractmethod",
                   "abc.abstractmethod", "final", "typing.final"}  # fmt: skip


@dataclass(frozen=True)
class Param:
    name: str
    kind: str  # pos_only | pos_or_kw | kw_only | var_pos | var_kw
    has_default: bool


@dataclass
class Signature:
    params: list[Param]
    decorators: list[str] = field(default_factory=list)

    def shown(self) -> str:
        out, kw_marked = [], False
        for i, p in enumerate(self.params):
            if p.kind == "kw_only" and not kw_marked and not any(q.kind == "var_pos" for q in self.params):
                out.append("*")
                kw_marked = True
            out.append({"var_pos": "*", "var_kw": "**"}.get(p.kind, "") + p.name + ("=…" if p.has_default else ""))
            nxt = self.params[i + 1] if i + 1 < len(self.params) else None
            if p.kind == "pos_only" and (nxt is None or nxt.kind != "pos_only"):
                out.append("/")
        return "(" + ", ".join(out) + ")"

    def same_shape(self, other: "Signature") -> bool:
        return self.params == other.params


def call_name(qualified: str) -> str:
    """How the function is called: `Vault.seal` -> `seal`, but `Vault.__init__` -> `Vault` (a constructor)."""
    parts = qualified.split(".")
    return parts[-2] if parts[-1] == "__init__" and len(parts) > 1 else parts[-1]


def parse_signature(def_src: str) -> Signature | None:
    """Parameters of the first function definition in `def_src` (decorators included), or None."""
    tree = _parser("python").parse(textwrap.dedent(def_src).encode("utf-8"))
    node = tree.root_node.named_children[0] if tree.root_node.named_children else None
    decorators: list[str] = []
    if node is not None and node.type == "decorated_definition":
        for d in node.named_children:
            if d.type == "decorator":
                decorators.append(_text(d).lstrip("@").split("(")[0].strip())
        node = node.child_by_field_name("definition")
    if node is None or node.type != "function_definition":
        return None
    params_node = node.child_by_field_name("parameters")
    if params_node is None:
        return None
    params: list[Param] = []
    kind = "pos_or_kw"
    for p in params_node.named_children:
        t = p.type
        if t == "positional_separator":  # "/": everything before it is positional-only
            params = [Param(q.name, "pos_only", q.has_default) for q in params]
            continue
        if t == "keyword_separator":  # bare "*"
            kind = "kw_only"
            continue
        if (
            t == "typed_parameter"
            and p.named_children
            and p.named_children[0].type
            in (
                "list_splat_pattern",
                "dictionary_splat_pattern",
            )
        ):
            p, t = p.named_children[0], p.named_children[0].type  # *args: int / **kw: str
        if t == "list_splat_pattern":
            params.append(Param(_text(p).lstrip("*"), "var_pos", False))
            kind = "kw_only"
        elif t == "dictionary_splat_pattern":
            params.append(Param(_text(p).lstrip("*"), "var_kw", False))
        elif t == "identifier":
            params.append(Param(_text(p), kind, False))
        elif t == "typed_parameter":
            params.append(Param(_text(p.named_children[0]), kind, False))
        elif t in ("default_parameter", "typed_default_parameter"):
            params.append(Param(_text(p.child_by_field_name("name")), kind, True))
        else:
            return None  # something we don't model (e.g. a tuple parameter): don't guess
    return Signature(params, decorators)


def implementation_source(src: str, start_line: int) -> str | None:
    """For a definition (starting at `start_line`, 1-based) that is one of several `@overload`ed versions: the
    source of the real implementation, i.e. the last same-named sibling definition without `@overload`. That is the
    one Python calls at runtime, so it's the signature calls must fit."""
    root = _parser("python").parse(src.encode("utf-8")).root_node
    target, stack = None, [root]
    while stack and target is None:
        n = stack.pop()
        if n.type in ("decorated_definition", "function_definition") and n.start_point[0] + 1 == start_line:
            target = n
        stack.extend(n.children)
    if target is None or target.parent is None:
        return None

    def name_and_overload(n) -> tuple[str, bool]:
        fn = n.child_by_field_name("definition") if n.type == "decorated_definition" else n
        if fn is None or fn.type != "function_definition":
            return "", False
        decos = [_text(d).lstrip("@").split("(")[0].strip() for d in n.named_children if d.type == "decorator"]
        return _text(fn.child_by_field_name("name")), any(d in ("overload", "typing.overload") for d in decos)

    name, _ = name_and_overload(target)
    impls = [n for n in target.parent.named_children if name_and_overload(n) == (name, False)]
    return _text(impls[-1]) if impls else None


def describe_changes(old: Signature, new: Signature) -> list[str]:
    """Human-readable differences, most important first."""
    olds = {p.name: p for p in old.params}
    news = {p.name: p for p in new.params}
    out = []
    extra = {"var_pos": "any extra positional arguments", "var_kw": "any extra keyword arguments"}
    old_kinds, new_kinds = {p.kind for p in old.params}, {p.kind for p in new.params}
    for p in new.params:
        if p.kind in extra:
            if p.kind not in old_kinds:
                out.append(f"now accepts {extra[p.kind]} (`{'*' if p.kind == 'var_pos' else '**'}{p.name}`)")
        elif p.name not in olds:
            out.append(f"added {'optional' if p.has_default else 'required'} parameter `{p.name}`")
    for p in old.params:
        if p.kind in extra:
            if p.kind not in new_kinds:
                out.append(f"no longer accepts {extra[p.kind]}")
        elif p.name not in news:
            out.append(f"removed parameter `{p.name}`")
    for name in olds.keys() & news.keys():
        o, n = olds[name], news[name]
        if o.has_default and not n.has_default:
            out.append(f"`{name}` no longer has a default")
        if o.kind != n.kind:
            out.append(f"`{name}` became {n.kind.replace('_', '-').replace('pos-or-kw', 'positional-or-keyword')}")
    old_pos = [p.name for p in old.params if p.kind in ("pos_only", "pos_or_kw") and p.name in news]
    new_pos = [p.name for p in new.params if p.kind in ("pos_only", "pos_or_kw") and p.name in olds]
    if old_pos != new_pos and sorted(old_pos) == sorted(new_pos):
        out.append(f"positional order changed: {', '.join(old_pos)} → {', '.join(new_pos)}")
    return out


@dataclass
class CallArgs:
    positional: int
    keywords: list[str]
    splat: bool  # *x or **x: can't be checked statically


def call_args(call_node) -> CallArgs | None:
    args = call_node.child_by_field_name("arguments")
    if args is None:
        return None
    if args.type == "generator_expression":  # f(x for x in y)
        return CallArgs(1, [], False)
    pos, kws, splat = 0, [], False
    for a in args.named_children:
        if a.type in ("list_splat", "dictionary_splat"):
            splat = True
        elif a.type == "keyword_argument":
            kws.append(_text(a.child_by_field_name("name")))
        elif a.type != "comment":
            pos += 1
    return CallArgs(pos, kws, splat)


def check_call(sig: Signature, args: CallArgs, bound: bool) -> str | None:
    """Why this call can't work with `sig`, or None. `bound`: the first parameter (self/cls) is filled already."""
    if args.splat:
        return None
    params = sig.params[1:] if bound and sig.params and sig.params[0].kind in ("pos_only", "pos_or_kw") else sig.params
    positional = [p for p in params if p.kind in ("pos_only", "pos_or_kw")]
    var_pos = any(p.kind == "var_pos" for p in params)
    var_kw = any(p.kind == "var_kw" for p in params)
    if args.positional > len(positional) and not var_pos:
        return f"passes {args.positional} positional argument{'s' * (args.positional != 1)}, takes at most {len(positional)}"
    by_keyword = {p.name for p in params if p.kind in ("pos_or_kw", "kw_only")}
    for k in args.keywords:
        if k not in by_keyword and not var_kw:
            return f"passes keyword `{k}`, which the function no longer accepts"
    filled = {p.name for p in positional[: args.positional]} | set(args.keywords)
    missing = [
        p.name for p in params if not p.has_default and p.kind not in ("var_pos", "var_kw") and p.name not in filled
    ]
    if missing:
        return f"doesn't pass required `{missing[0]}`" + (f" (and {len(missing) - 1} more)" if len(missing) > 1 else "")
    return None


def _calls_in(src: str, first: int, last: int, name: str):
    """Python call nodes starting on lines first..last (1-based) whose callee's last name is `name`, as
    (line, node, is_member_call, receiver). The call graph keeps one edge per caller/callee pair, so a caller that
    calls the function twice must be scanned over its whole body, not just at the edge's line."""
    root = _parser("python").parse(src.encode("utf-8")).root_node
    stack, found = [root], []
    while stack:
        n = stack.pop()
        if n.start_point[0] + 1 > last or n.end_point[0] + 1 < first:
            continue
        if n.type == "call" and first <= n.start_point[0] + 1 <= last:
            callee, member, receiver = _ident(n.child_by_field_name("function"))
            if callee == name:
                found.append((n.start_point[0] + 1, n, member, receiver))
        stack.extend(n.children)
    return sorted(found, key=lambda f: f[0])


def signature_changes(graph: CallGraph, file_text, hunks: dict[str, list[Hunk]], changed: list[Node]) -> list[dict]:
    """For each changed Python function whose parameters changed: the change and the calls it breaks."""
    out = []
    for node in changed:
        if not node.path.endswith(".py") or node.kind not in ("function", "method") or node.path not in hunks:
            continue
        if node.is_test and node.name.split(".")[-1].startswith("test"):
            continue  # pytest fills a test's parameters (fixtures); nothing calls it directly
        new_text = file_text(node.path)
        rebuilt = old_version(new_text, hunks[node.path]) if new_text else None
        if rebuilt is None:
            continue
        old_lines, mapping = rebuilt
        new_lines = new_text.splitlines()
        o_start, o_end = _old_range(mapping, node.start, node.end, len(old_lines))
        new_src = "\n".join(new_lines[node.start - 1 : node.end])
        old_src = "\n".join(old_lines[o_start - 1 : o_end])
        if "overload" in new_src.split("def ", 1)[0]:  # `@overload` stubs: check calls against the implementation
            new_src = implementation_source(new_text, node.start) or new_src
            old_src = implementation_source("\n".join(old_lines), o_start) or old_src
        new_sig = parse_signature(new_src)
        old_sig = parse_signature(old_src)
        if new_sig is None or old_sig is None or new_sig.same_shape(old_sig):
            continue
        changes = describe_changes(old_sig, new_sig)
        entry = {
            "name": node.name,
            "path": node.path,
            "start": node.start,
            "old": old_sig.shown(),
            "new": new_sig.shown(),
            "changes": changes,
            "broken_calls": [],
            "checked_calls": 0,
            "skipped": None,
        }
        out.append(entry)
        decorators = [d for d in new_sig.decorators if d not in SAFE_DECORATORS]
        if decorators:
            entry["skipped"] = f"calls not checked: decorated with @{decorators[0]}, which may change the signature"
            continue
        method_of = node.name.rsplit(".", 1)[0] if node.kind == "method" else None
        is_static = "staticmethod" in new_sig.decorators
        is_classmethod = "classmethod" in new_sig.decorators
        targets = [(node, "direct")]
        if method_of and node.name.endswith(".__init__"):  # `Class(...)` calls __init__ with self bound
            targets += [(n, "constructor") for n in graph.nodes if n.kind == "class" and n.name == method_of]
        sources: dict[str, str] = {}
        seen_calls: set[tuple[str, int, int]] = set()  # (path, line, column): each call is checked once
        for target, via in targets:
            for e in graph.callers_of.get(target.id, []):
                if e.how.startswith("reference") or e.how in ("ambiguous", "override"):
                    continue  # passed around, or not sure it's this function: don't judge
                caller = graph.nodes[e.src]
                if caller.path not in sources:
                    sources[caller.path] = file_text(caller.path) or ""
                callee_name = method_of if via == "constructor" else node.name.split(".")[-1]
                # module-level code spans the whole file (nested functions included): use just the edge's line there
                first, last = (e.line, e.line) if caller.kind == "module" else (caller.start, caller.end)
                for line, call, member, receiver in _calls_in(sources[caller.path], first, last, callee_name or ""):
                    if (caller.path, line, call.start_point[1]) in seen_calls:
                        continue
                    seen_calls.add((caller.path, line, call.start_point[1]))
                    args = call_args(call)
                    if args is None:
                        continue
                    if via == "constructor":
                        bound = True
                    elif method_of is None or is_static:
                        bound = False
                    elif is_classmethod:  # cls is filled whether called on the class or an instance
                        bound = True
                    else:  # Class.method(obj, ...) passes self explicitly; obj.method(...) / self.method(...) don't
                        bound = not (member and receiver == method_of.split(".")[-1])
                    why = check_call(new_sig, args, bound)
                    entry["checked_calls"] += 1
                    hit = {"caller": caller.name, "path": caller.path, "line": line, "reason": why}
                    if why:
                        entry["broken_calls"].append(hit)
    return out
