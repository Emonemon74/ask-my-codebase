"""Docs drift: a change deletes a function, but the docs still show it.

Only *code* mentions count — inline code (`name`, ``name``, :func:`name`), fenced code blocks and RST literal
blocks — because the same word in prose is usually just a word. Changelogs are skipped: they are supposed to
mention removed things. Which names are "gone" is decided by the caller (impact.analyse), with the same rule as
"removed but still called": a name still defined in any form, or imported from a library, is not gone.
"""

import re
from collections.abc import Set as AbstractSet
from pathlib import PurePosixPath

DOC_SUFFIXES = (".md", ".mdx", ".rst")
CHANGELOG = re.compile(r"(^|/)(changes|changelog|history|news|release[-_ ]?notes?|upgrading|migration)[^/]*$", re.I)
INLINE = re.compile(r"``([^`\n]+)``|`([^`\n]+)`")
FENCE = re.compile(r"^[ \t]*(```|~~~)")


def code_lines(text: str, rst: bool) -> list[tuple[int, str]]:
    """(line number, code text on that line): inline code spans, and whole lines inside code blocks."""
    out: list[tuple[int, str]] = []
    in_fence = False
    literal_indent: int | None = None  # RST: an indented block after a line ending in "::"
    for ln, line in enumerate(text.splitlines(), 1):
        if FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            out.append((ln, line))
            continue
        if rst:
            stripped = line.strip()
            indent = len(line) - len(line.lstrip())
            if literal_indent is not None:
                if not stripped:
                    continue
                if indent > literal_indent:
                    out.append((ln, line))
                    continue
                literal_indent = None
            if stripped.endswith("::"):
                literal_indent = indent
        spans = [a or b for a, b in INLINE.findall(line)]
        if spans:
            out.append((ln, " ".join(spans)))
    return out


def _reference(code: str, name: str, repo_modules: AbstractSet[str]) -> bool:
    """Does this code text refer to `name` as code (not as a word)? Measured: matching the bare word was wrong for
    all 11 alerts on starlette/click history (`<head>`, `**options`, `print("Run at startup!")`,
    `anyio.create_task_group()`, `exception_handler[500]`, an example's own `def get_commit_message():`)."""
    n = re.escape(name)
    if re.search(rf"^\s*(?:async\s+)?(?:def|class|function)\s+{n}\b", code):
        return False  # the doc defines its own `name`
    stripped = code.strip().rstrip(".,;:")
    if re.fullmatch(rf"(?:\w+\.)*{n}(?:\(\))?", stripped):
        mod = stripped.rsplit(".", 1)[0] if "." in stripped.removesuffix("()") else ""
        return not mod or mod.split(".")[-1] in repo_modules  # `name`, `name()`, `ourmodule.name`
    for m in re.finditer(rf"(?<![\w*<]){n}(?![\w>])", code):
        before, after = code[: m.start()], code[m.end() :]
        if before.count('"') % 2 or before.count("'") % 2:
            continue  # inside a string
        receiver = re.search(r"(\w+)\.$", before)
        if receiver and receiver.group(1) not in repo_modules:
            continue  # `anyio.x()`, `client.x()`: some other object's member
        if (
            after.lstrip().startswith("(")
            or before.rstrip().endswith(("@", "import"))
            or re.search(r"\bimport\b[^\n]*$", before)
        ):
            return True  # a call, a decorator, or an import
    return False


def stale_mentions(
    doc_texts: dict[str, str], gone: list[str], repo_modules: AbstractSet[str] = frozenset(), limit: int = 10
) -> list[dict]:
    """For each gone name: where the (non-changelog) docs still refer to it as code."""
    names = [n for n in dict.fromkeys(gone) if len(n) >= 4]
    if not names:
        return []
    out = []
    for name in names:
        word = re.compile(rf"(?<![\w]){re.escape(name)}(?![\w])")
        hits = []
        for path in sorted(doc_texts):
            if CHANGELOG.search(path):
                continue
            for ln, code in code_lines(doc_texts[path], rst=PurePosixPath(path).suffix == ".rst"):
                if word.search(code) and _reference(code, name, repo_modules):
                    hits.append({"path": path, "line": ln, "text": code.strip()[:160]})
                    if len(hits) >= limit:
                        break
            if len(hits) >= limit:
                break
        if hits:
            out.append({"name": name, "mentions": hits})
    return out
