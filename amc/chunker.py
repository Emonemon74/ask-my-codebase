"""Split source files into meaningful pieces ("chunks").

Code is parsed with tree-sitter (the same kind of parser code editors use), so
each function, method or class becomes its own chunk, including the comment
or decorators right above it. tree-sitter tolerates syntax it doesn't fully
know, so new language features don't break splitting.
Markdown is split by heading. Anything else uses overlapping line windows.
"""

import re
from dataclasses import asdict, dataclass
from functools import cache

WINDOW = 60
OVERLAP = 12
MAX_CHUNK_LINES = 150
MIN_CHUNK_LINES = 3
EMBED_CHARS = 700  # embedding cost grows with length; signature + docstring + first lines is enough


@dataclass
class Chunk:
    path: str
    start: int  # 1-based, inclusive
    end: int
    kind: str  # function | method | class | module | section | lines
    name: str
    text: str

    def to_dict(self) -> dict:
        return asdict(self)


# file extension -> tree-sitter language
LANGS = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".kt": "kotlin",
    ".rb": "ruby",
    ".php": "php",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".swift": "swift",
    ".scala": "scala",
}

# Node types that are a named definition worth its own chunk.
FUNCS = {
    "function_definition",
    "function_declaration",
    "generator_function_declaration",
    "method_definition",
    "method_declaration",
    "constructor_declaration",
    "function_item",
    "method",
    "singleton_method",
}
TYPES = {
    "class_definition",
    "class_declaration",
    "class_specifier",
    "struct_specifier",
    "interface_declaration",
    "enum_declaration",
    "type_alias_declaration",
    "type_declaration",
    "impl_item",
    "struct_item",
    "enum_item",
    "trait_item",
    "mod_item",
    "class",
    "module",
    "object_declaration",
    "protocol_declaration",
    "namespace_definition",
    "abstract_class_declaration",
    "record_declaration",
}
WRAPPERS = {"decorated_definition", "export_statement"}  # decorators / `export` around a definition
COMMENTS = {"comment", "line_comment", "block_comment"}
BODY_TYPES = {
    "block",
    "class_body",
    "declaration_list",
    "body_statement",
    "field_declaration_list",
    "interface_body",
    "enum_body",
    "statement_block",
    "object_type",
}


@cache
def _configure_parsers() -> None:
    from .config import settings

    if settings.parsers_dir:  # e.g. parsers baked into the Docker image at build time
        from tree_sitter_language_pack import configure
        from tree_sitter_language_pack.options import PackConfig

        configure(PackConfig(cache_dir=settings.parsers_dir))


@cache
def _parser(lang: str):
    from tree_sitter_language_pack import get_parser

    _configure_parsers()
    return get_parser(lang)


def _windows(path: str, lines: list[str], start_line: int = 1, kind: str = "lines", name: str = "") -> list[Chunk]:
    out = []
    i = 0
    while i < len(lines):
        piece = lines[i : i + WINDOW]
        if any(ln.strip() for ln in piece):
            s = start_line + i
            out.append(Chunk(path, s, s + len(piece) - 1, kind, name, "\n".join(piece)))
        if i + WINDOW >= len(lines):
            break
        i += WINDOW - OVERLAP
    return out


def _span(path: str, lines: list[str], s: int, e: int, kind: str, name: str) -> list[Chunk]:
    """One chunk for lines s..e, or several windows if it's very long."""
    body = lines[s - 1 : e]
    if len(body) <= MAX_CHUNK_LINES:
        return [Chunk(path, s, e, kind, name, "\n".join(body))]
    return _windows(path, body, s, kind, name)


def _text(node) -> str:
    return node.text.decode("utf-8", "replace") if node is not None and node.text else ""


def _definition(node):
    """Return (inner definition node, is_type) if `node` is a definition, else None."""
    t = node.type
    if t in WRAPPERS:
        for child in node.named_children:
            found = _definition(child)
            if found:
                return found
        return None
    if t in FUNCS:
        return node, False
    if t in TYPES:
        return node, True
    if t == "expression_statement":  # res.json = function json(obj) {...};  exports.parse = (s) => {...}
        for child in node.named_children:
            if child.type != "assignment_expression":
                continue
            left, right = child.child_by_field_name("left"), child.child_by_field_name("right")
            if (
                left is not None
                and right is not None
                and left.type in ("member_expression", "identifier")
                and right.type in ("function_expression", "arrow_function", "function", "generator_function")
            ):
                return node, False
    if t in ("lexical_declaration", "variable_declaration"):  # const handler = () => {...}
        for d in node.named_children:
            v = d.child_by_field_name("value")
            if (
                d.type == "variable_declarator"
                and v is not None
                and v.type in ("arrow_function", "function_expression", "function")
            ):
                return node, False
    return None


def _name(node) -> str:
    if node.type == "expression_statement":  # the assigned-to name: res.json, app.use, exports.parse
        for child in node.named_children:
            if child.type == "assignment_expression":
                left = child.child_by_field_name("left")
                text = _text(left)
                for prefix in ("module.exports.", "exports."):
                    if text.startswith(prefix):
                        text = text[len(prefix) :]
                return text[:80]
    n = node.child_by_field_name("name")
    if n is None and node.type in ("lexical_declaration", "variable_declaration"):
        decl = next((d for d in node.named_children if d.type == "variable_declarator"), None)
        n = decl.child_by_field_name("name") if decl else None
    if n is None and node.type == "impl_item":
        n = node.child_by_field_name("type")
    if n is None and node.type in ("function_definition",):  # C/C++: name sits inside the declarator
        d = node.child_by_field_name("declarator")
        while d is not None and d.child_by_field_name("declarator") is not None:
            d = d.child_by_field_name("declarator")
        n = d
    return _text(n)[:80]


def _body(node):
    b = node.child_by_field_name("body")
    if b is not None:
        return b
    return next((c for c in node.named_children if c.type in BODY_TYPES), None)


def _chunk_tree(path: str, lang: str, src: str, lines: list[str]) -> list[Chunk]:
    tree = _parser(lang).parse(src.encode("utf-8"))
    chunks: list[Chunk] = []
    covered: set[int] = set()

    def walk(parent, prefix: str, in_type: bool):
        kids = parent.named_children
        for i, node in enumerate(kids):
            found = _definition(node)
            if not found:
                continue
            inner, is_type = found
            s, e = node.start_point[0] + 1, node.end_point[0] + 1
            # Pull in comments / doc-comments directly above (no blank line in between).
            j = i - 1
            while j >= 0 and kids[j].type in COMMENTS and kids[j].end_point[0] + 1 >= s - 1:
                s = kids[j].start_point[0] + 1
                j -= 1
            name = prefix + (_name(inner) or "")
            kind = "class" if is_type else ("method" if in_type else "function")
            body = _body(inner) if is_type else None
            inner_defs = [c for c in body.named_children if _definition(c)] if body is not None else []
            if is_type and inner_defs and e - s + 1 > MAX_CHUNK_LINES // 2:
                first = inner_defs[0].start_point[0] + 1
                if first - 1 >= s:
                    chunks.extend(_span(path, lines, s, first - 1, kind, name))  # class header
                covered.update(range(s, first))
                walk(body, name + ".", True)
            else:
                chunks.extend(_span(path, lines, s, e, kind, name))
                covered.update(range(s, e + 1))

    walk(tree.root_node, "", False)
    # Namespaces/modules may hold the definitions one level down (e.g. PHP, C++).
    if not chunks:
        for child in tree.root_node.named_children:
            if child.named_child_count:
                walk(child, "", False)

    # Whatever is left (imports, constants, top-level script code) becomes "module" chunks.
    block: list[tuple[int, str]] = []

    def flush():
        if sum(1 for _, ln in block if ln.strip()) >= MIN_CHUNK_LINES:
            chunks.extend(_windows(path, [ln for _, ln in block], block[0][0], "module", ""))
        block.clear()

    for n, line in enumerate(lines, 1):
        if n in covered:
            flush()
            continue
        block.append((n, line))
    flush()
    return sorted(chunks, key=lambda c: (c.start, c.end))


HEADING = re.compile(r"^#{1,4}\s+(.*)")


def _chunk_markdown(path: str, lines: list[str]) -> list[Chunk]:
    starts = [(i, m.group(1).strip()) for i, ln in enumerate(lines, 1) if (m := HEADING.match(ln))]
    if not starts or starts[0][0] != 1:
        starts.insert(0, (1, ""))
    chunks = []
    for (s, title), nxt in zip(starts, starts[1:] + [(len(lines) + 1, "")], strict=True):
        e = nxt[0] - 1
        if any(ln.strip() for ln in lines[s - 1 : e]):
            chunks += _span(path, lines, s, e, "section", title)
    return chunks


def chunk_file(path: str, src: str) -> list[Chunk]:
    lines = src.splitlines()
    if not lines:
        return []
    low = path.lower()
    if low.endswith((".md", ".rst")):
        return _chunk_markdown(path, lines)
    lang = LANGS.get("." + low.rsplit(".", 1)[-1]) if "." in low else None
    if lang:
        try:
            return _chunk_tree(path, lang, src, lines)
        except Exception:
            pass
    return _windows(path, lines)


def embed_text(c: Chunk) -> str:
    """What we embed: file path + symbol name + the start of the code."""
    head = f"File: {c.path}"
    if c.name:
        head += f"\n{c.kind.capitalize()}: {c.name}"
    return f"{head}\n\n{c.text[:EMBED_CHARS]}"
