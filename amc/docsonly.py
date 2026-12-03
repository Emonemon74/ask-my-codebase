"""Did a change only touch comments, docstrings or formatting?

The diff gives the new file (from the index) and the hunks; reversing the hunks rebuilds the old file. Each
changed definition's old and new text is reduced to its *code*: Python through `tokenize` (comments, docstrings
and layout dropped, indentation kept), C-like languages through a scanner that keeps string literals verbatim and
drops `//` and `/* */` comments and whitespace. Equal code = behaviour unchanged.

Anything uncertain (a language we don't know, text that doesn't tokenize, hunks that don't line up with the file)
answers "code changed": wrongly calling a real change "docs only" would hide the tests that must run, while the
opposite only costs a longer list.
"""

import io
import re
import textwrap
import tokenize
from dataclasses import dataclass
from pathlib import PurePosixPath

HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
C_LIKE = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".go", ".java", ".kt", ".rs", ".c", ".h", ".cpp", ".cc",
          ".hpp", ".cs", ".swift", ".scala", ".dart", ".php"}  # fmt: skip


@dataclass
class Hunk:
    new_start: int
    lines: list[str]  # raw diff lines: " ctx", "-old", "+new"


def file_hunks(diff_text: str) -> dict[str, list[Hunk]]:
    """Hunks per changed file (new path), from a unified diff."""
    out: dict[str, list[Hunk]] = {}
    path: str | None = None
    cur: Hunk | None = None
    for raw in diff_text.splitlines():
        if raw.startswith("diff --git "):
            path, cur = None, None
        elif raw.startswith("+++ ") and cur is None:
            target = raw[4:].strip()
            path = target[2:] if target.startswith("b/") else None
        elif raw.startswith("--- ") and cur is None:
            continue
        elif (m := HUNK.match(raw)) and path:
            cur = Hunk(int(m.group(3)), [])
            out.setdefault(path, []).append(cur)
        elif cur is not None and raw[:1] in (" ", "-", "+"):
            cur.lines.append(raw)
        elif cur is not None and raw == "":  # some tools drop the space of an empty context line
            cur.lines.append(" ")
    return out


def old_version(new_text: str, hunks: list[Hunk]) -> tuple[list[str], dict[int, int]] | None:
    """(old file lines, {new line number -> old line number} for unchanged lines), or None if they don't match."""
    new = new_text.splitlines()
    old: list[str] = []
    mapping: dict[int, int] = {}
    i = 0  # index into `new`
    for h in sorted(hunks, key=lambda h: h.new_start):
        start = h.new_start - 1 if h.new_start > 0 else 0
        if start < i:
            return None
        while i < start:
            old.append(new[i])
            mapping[i + 1] = len(old)
            i += 1
        for raw in h.lines:
            tag, body = raw[0], raw[1:]
            if tag == "-":
                old.append(body)
            elif i >= len(new) or new[i] != body:  # context or added line must be what the file says
                return None
            elif tag == " ":
                old.append(body)
                mapping[i + 1] = len(old)
                i += 1
            else:  # "+": only in the new file
                i += 1
    while i < len(new):
        old.append(new[i])
        mapping[i + 1] = len(old)
        i += 1
    return old, mapping


def _python_code(src: str) -> tuple | None:
    try:
        toks = list(tokenize.generate_tokens(io.StringIO(textwrap.dedent(src)).readline))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return None
    skip = {tokenize.COMMENT, tokenize.NL, tokenize.ENCODING, tokenize.ENDMARKER}
    out = []
    prev = tokenize.NEWLINE  # type of the previous significant token
    dropped_docstring = False
    for k, t in enumerate(toks):
        if t.type in skip:
            continue
        if t.type == tokenize.STRING and prev in (tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT):
            nxt = next((u for u in toks[k + 1 :] if u.type not in (tokenize.COMMENT, tokenize.NL)), None)
            if nxt is None or nxt.type in (tokenize.NEWLINE, tokenize.ENDMARKER):
                dropped_docstring = True  # a string on its own line is a docstring (or a no-op): no behaviour
                continue
        if t.type == tokenize.NEWLINE and (prev == tokenize.NEWLINE or dropped_docstring):
            dropped_docstring = False  # the docstring's own line end goes with it, so adding one changes nothing
            continue
        dropped_docstring = False
        out.append((t.type, t.string if t.type not in (tokenize.INDENT, tokenize.DEDENT) else ""))
        prev = t.type
    return tuple(out)


_C_TOKENS = re.compile(
    r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`'  # strings: kept exactly
    r"|//[^\n]*|/\*.*?\*/"  # comments: dropped
    r"|\s+",  # layout: dropped
    re.S,
)


def _c_like_code(src: str) -> str:
    def keep(m: re.Match) -> str:
        s = m.group(0)
        if s[0] in "\"'`":
            return "\0" + s + "\0"
        return " " if s[0].isspace() else ""

    return re.sub(r"\s+", " ", _C_TOKENS.sub(keep, src)).strip()


def code_of(path: str, src: str) -> object | None:
    ext = PurePosixPath(path).suffix.lower()
    if ext in (".py", ".pyi"):
        return _python_code(src)
    if ext in C_LIKE:
        return _c_like_code(src)
    return None


def _old_range(mapping: dict[int, int], start: int, end: int, old_len: int) -> tuple[int, int]:
    """Old line range covering a definition that spans new lines start..end (both 1-based, inclusive)."""
    before = [n for n in mapping if n <= start]
    after = [n for n in mapping if n > end]
    old_start = mapping[max(before)] + (start - max(before)) if before else 1
    old_end = mapping[min(after)] - 1 if after else old_len
    return old_start, old_end


def docs_only(path: str, new_text: str | None, hunks: list[Hunk], start: int, end: int) -> bool:
    """True only when the definition at new lines start..end changed nothing but comments/docstrings/layout."""
    if new_text is None or not hunks:
        return False
    rebuilt = old_version(new_text, hunks)
    if rebuilt is None:
        return False
    old, mapping = rebuilt
    new_lines = new_text.splitlines()
    o_start, o_end = _old_range(mapping, start, end, len(old))
    before = code_of(path, "\n".join(old[o_start - 1 : o_end]) + "\n")
    after = code_of(path, "\n".join(new_lines[start - 1 : end]) + "\n")
    return before is not None and after is not None and before == after
