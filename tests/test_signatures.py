"""Signature changes: a corpus of small repos, each a kind of change x a call style, analysed end to end.

Every case states what a careful reviewer would say: which calls break (and why), and which still work. False
alarms are counted as failures just like misses.
"""

import difflib

import numpy as np
import pytest

import amc.index as index_mod
from amc import impact, signatures
from amc.chunker import chunk_file
from amc.index import RepoIndex


def make_idx(tmp_path, monkeypatch, files: dict[str, str]) -> RepoIndex:
    monkeypatch.setattr(index_mod, "embed", lambda texts, query=False: np.ones((len(texts), 4), dtype="float32") / 2)
    folder = tmp_path / "o__demo__abc"
    for path, text in files.items():
        f = folder / "files" / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    chunks = [c for p, s in files.items() for c in chunk_file(p, s)]
    return RepoIndex.build(folder, chunks, {"id": "o__demo__abc", "slug": "o/demo", "sha": "abc"})


def diff_of(old: dict[str, str], new: dict[str, str]) -> str:
    out = []
    for path in sorted(set(old) | set(new)):
        a, b = old.get(path, ""), new.get(path, "")
        if a != b:
            body = difflib.unified_diff(a.splitlines(), b.splitlines(), f"a/{path}", f"b/{path}", lineterm="", n=2)
            out.append(f"diff --git a/{path} b/{path}\n" + "\n".join(body))
    return "\n".join(out) + "\n"


def analyse(tmp_path, monkeypatch, old: dict[str, str], new: dict[str, str]) -> dict:
    idx = make_idx(tmp_path, monkeypatch, new)
    return impact.analyse(idx, diff_of(old, new))


def broken(result: dict) -> list[tuple[str, int, str]]:
    return [(b["path"], b["line"], b["reason"]) for sc in result["signature_changes"] for b in sc["broken_calls"]]


KDF = "def derive_key(password, salt=None):\n    return (password, salt)\n"


def callers(*calls: str) -> str:
    """A module calling derive_key once per line, starting at line 5."""
    body = "".join(f"    {c}\n" for c in calls)
    return f"from app.kdf import derive_key\n\n\ndef use_it(pw, s):\n{body}"


# ---- each kind of change -------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "new_def, calls, expected",
    [
        # added required parameter: calls that don't pass it break, calls that do are fine
        (
            "def derive_key(password, salt=None, *, rounds):\n",
            ["derive_key(pw)", "derive_key(pw, rounds=3)"],
            [(5, "doesn't pass required `rounds`")],
        ),
        # added optional parameter: nothing breaks
        ("def derive_key(password, salt=None, rounds=10):\n", ["derive_key(pw)", "derive_key(pw, s, 5)"], []),
        # removed parameter: positional overflow and the old keyword both break
        (
            "def derive_key(password):\n",
            ["derive_key(pw, s)", "derive_key(pw, salt=s)", "derive_key(pw)"],
            [
                (5, "passes 2 positional arguments, takes at most 1"),
                (6, "passes keyword `salt`, which the function no longer accepts"),
            ],
        ),
        # renamed parameter: keyword callers break, positional callers still work
        (
            "def derive_key(password, nonce=None):\n",
            ["derive_key(pw, salt=s)", "derive_key(pw, s)"],
            [(5, "passes keyword `salt`, which the function no longer accepts")],
        ),
        # default removed: callers that relied on it break
        (
            "def derive_key(password, salt):\n",
            ["derive_key(pw)", "derive_key(pw, s)"],
            [(5, "doesn't pass required `salt`")],
        ),
        # became keyword-only: positional callers break
        (
            "def derive_key(password, *, salt=None):\n",
            ["derive_key(pw, s)", "derive_key(pw, salt=s)"],
            [(5, "passes 2 positional arguments, takes at most 1")],
        ),
        # *args added: extra positionals are accepted
        ("def derive_key(password, salt=None, *extra):\n", ["derive_key(pw, s, 1, 2)"], []),
        # **kwargs added: unknown keywords are accepted
        ("def derive_key(password, salt=None, **opts):\n", ["derive_key(pw, rounds=3)"], []),
    ],
    ids=[
        "added-required",
        "added-optional",
        "removed",
        "renamed",
        "default-removed",
        "keyword-only",
        "var-positional",
        "var-keyword",
    ],  # fmt: skip
)
def test_kinds_of_change(tmp_path, monkeypatch, new_def, calls, expected):
    old_calls = [c for c in calls if "rounds" not in c and "nonce" not in c] or ["derive_key(pw)"]
    old = {"app/kdf.py": KDF, "app/use.py": callers(*old_calls)}
    new = {"app/kdf.py": KDF.replace(KDF.splitlines()[0] + "\n", new_def), "app/use.py": callers(*calls)}
    result = analyse(tmp_path, monkeypatch, old, new)
    (sc,) = result["signature_changes"]
    assert sc["name"] == "derive_key" and sc["changes"]
    assert [(line, why) for _, line, why in broken(result)] == expected
    assert result["summary"]["broken_calls"] == len(expected) == impact.likely_broken(result)


# ---- call styles ---------------------------------------------------------------------------------------------
def test_unchanged_signature_is_not_reported(tmp_path, monkeypatch):
    new = {"app/kdf.py": KDF.replace("(password, salt)", "(salt, password)"), "app/use.py": callers("derive_key(pw)")}
    result = analyse(tmp_path, monkeypatch, {**new, "app/kdf.py": KDF}, new)
    assert result["signature_changes"] == []  # only the body changed


def test_callers_updated_in_the_same_pr_are_fine(tmp_path, monkeypatch):
    old = {"app/kdf.py": KDF, "app/use.py": callers("derive_key(pw)")}
    new = {"app/kdf.py": KDF.replace("salt=None", "salt"), "app/use.py": callers("derive_key(pw, s)")}
    result = analyse(tmp_path, monkeypatch, old, new)
    assert result["signature_changes"][0]["checked_calls"] == 1 and broken(result) == []


def test_splat_calls_are_not_judged(tmp_path, monkeypatch):
    old = {"app/kdf.py": KDF, "app/use.py": callers("derive_key(*args)", "derive_key(**kw)")}
    new = {"app/kdf.py": KDF.replace("salt=None", "salt, rounds"), "app/use.py": old["app/use.py"]}
    assert broken(analyse(tmp_path, monkeypatch, old, new)) == []


CLS = (
    "class Vault:\n"
    "    def __init__(self, key):\n"
    "        self.key = key\n"
    "\n"
    "    def seal_box(self, data):\n"
    "        return data\n"
    "\n"
    "    @staticmethod\n"
    "    def make_nonce(size):\n"
    "        return size\n"
    "\n"
    "    @classmethod\n"
    "    def load(cls, path):\n"
    "        return cls(path)\n"
)
CLS_USE = (
    "from app.vault import Vault\n"
    "\n"
    "\n"
    "def go(v, d):\n"
    "    v.seal_box(d)\n"  # 5: bound method call (a distinctive name, so the call graph can link it)
    "    Vault.seal_box(v, d)\n"  # 6: unbound: self passed explicitly
    "    Vault.make_nonce(12)\n"  # 7: staticmethod
    "    Vault.load('p')\n"  # 8: classmethod on the class
    "    Vault('k')\n"  # 9: constructor -> __init__
)


@pytest.mark.parametrize(
    "change, expected",
    [
        (
            ("def seal_box(self, data):", "def seal_box(self, data, tag):"),
            [(5, "doesn't pass required `tag`"), (6, "doesn't pass required `tag`")],
        ),
        (("def make_nonce(size):", "def make_nonce(size, rng):"), [(7, "doesn't pass required `rng`")]),
        (("def load(cls, path):", "def load(cls, path, mode):"), [(8, "doesn't pass required `mode`")]),
        (("def __init__(self, key):", "def __init__(self, key, algo):"), [(9, "doesn't pass required `algo`")]),
        (("def seal_box(self, data):", "def seal_box(self, data, tag=None):"), []),  # self handled: no false alarm
    ],
    ids=["method", "staticmethod", "classmethod", "constructor", "method-optional"],
)
def test_methods_static_class_and_constructors(tmp_path, monkeypatch, change, expected):
    old = {"app/vault.py": CLS, "app/use.py": CLS_USE}
    new = {"app/vault.py": CLS.replace(*change), "app/use.py": CLS_USE}
    result = analyse(tmp_path, monkeypatch, old, new)
    assert [(line, why) for _, line, why in broken(result)] == expected


def test_signature_changing_decorators_are_skipped(tmp_path, monkeypatch):
    deco = "import functools\n\n\n@my_retry(3)\n" + KDF
    old = {"app/kdf.py": deco, "app/use.py": callers("derive_key(pw)")}
    new = {"app/kdf.py": deco.replace("salt=None", "salt"), "app/use.py": old["app/use.py"]}
    (sc,) = analyse(tmp_path, monkeypatch, old, new)["signature_changes"]
    assert sc["broken_calls"] == [] and "@my_retry" in sc["skipped"]


def test_output_everywhere(tmp_path, monkeypatch):
    from amc import bot

    old = {"app/kdf.py": KDF, "app/use.py": callers("derive_key(pw)")}
    new = {"app/kdf.py": KDF.replace("salt=None", "salt"), "app/use.py": old["app/use.py"]}
    result = analyse(tmp_path, monkeypatch, old, new)
    text = impact.format_text(result)
    assert (
        "SIGNATURE CHANGED: derive_key" in text and "derive_key(password, salt=…) -> derive_key(password, salt)" in text
    )
    assert "LIKELY BROKEN CALL in use_it (app/use.py:5): doesn't pass required `salt`" in text
    assert "LIKELY BROKEN CALL" in impact._facts_for_ai(result)  # the AI is told, so it can explain it
    comment = bot.render_comment(result, "https://github.com/o/demo/pull/1", "a" * 40)
    assert "⚠️ **Likely broken call:**" in comment and "doesn't pass required `salt`" in comment
    assert result["signature_changes"][0]["broken_calls"][0]["url"].endswith("app/use.py#L5-L5")


# ---- the pieces ----------------------------------------------------------------------------------------------
def test_parse_signature_reads_every_parameter_kind():
    sig = signatures.parse_signature("def f(a, b: int, /, c=1, *args, d, e: str = 'x', **kw):\n    pass\n")
    assert sig is not None
    assert [(p.name, p.kind, p.has_default) for p in sig.params] == [
        ("a", "pos_only", False), ("b", "pos_only", False), ("c", "pos_or_kw", True), ("args", "var_pos", False),
        ("d", "kw_only", False), ("e", "kw_only", True), ("kw", "var_kw", False),
    ]  # fmt: skip
    assert sig.shown() == "(a, b, /, c=…, *args, d, e=…, **kw)"
    assert signatures.parse_signature("def f(*, a): pass").shown() == "(*, a)"
    assert signatures.parse_signature("x = 1") is None


def test_positional_only_parameters_cant_be_passed_by_keyword():
    sig = signatures.parse_signature("def f(a, /, b): pass")
    assert signatures.check_call(sig, signatures.CallArgs(1, ["a", "b"], False), bound=False) == (
        "passes keyword `a`, which the function no longer accepts"
    )


def test_reordering_is_described():
    old = signatures.parse_signature("def f(a, b): pass")
    new = signatures.parse_signature("def f(b, a): pass")
    assert signatures.describe_changes(old, new) == ["positional order changed: a, b → b, a"]


OVERLOADED = (
    "from typing import overload\n"
    "\n"
    "\n"
    "class Templates:\n"
    "    @overload\n"
    "    def __init__(self, directory: str) -> None: ...\n"
    "\n"
    "    @overload\n"
    "    def __init__(self, *, env: object) -> None: ...\n"
    "\n"
    "    def __init__(self, directory=None, *, env=None, **options):\n"
    "        self.directory = directory\n"
)


def test_overloads_are_checked_against_the_implementation(tmp_path, monkeypatch):
    use = "from app.t import Templates\n\n\ndef build():\n    Templates('d', autoescape=False)\n    Templates(env=1)\n"
    old = {"app/t.py": OVERLOADED, "app/use.py": use}
    new = {"app/t.py": OVERLOADED.replace(", **options):", "):"), "app/use.py": use}
    result = analyse(tmp_path, monkeypatch, old, new)
    (sc,) = result["signature_changes"]
    assert sc["skipped"] is None and sc["new"] == "(self, directory=…, *, env=…)"
    assert [(line, why) for _, line, why in broken(result)] == [
        (5, "passes keyword `autoescape`, which the function no longer accepts")
    ]


def test_test_functions_are_not_checked(tmp_path, monkeypatch):
    t = "def test_it():\n    assert True\n"
    result = analyse(tmp_path, monkeypatch, {"tests/test_a.py": t}, {"tests/test_a.py": t.replace("()", "(tmp_path)")})
    assert result["signature_changes"] == []  # pytest fills fixtures; nothing calls a test


def test_an_edited_def_line_is_not_reported_as_removed(tmp_path, monkeypatch):
    old = {"app/kdf.py": KDF, "app/use.py": callers("derive_key(pw, s)")}
    new = {"app/kdf.py": KDF.replace("salt=None", "salt"), "app/use.py": old["app/use.py"]}
    result = analyse(tmp_path, monkeypatch, old, new)
    assert result["removed_definitions"] == [] and "REMOVED" not in impact.format_text(result)
    gone = analyse(tmp_path / "2", monkeypatch, old, {"app/kdf.py": "", "app/use.py": old["app/use.py"]})
    assert gone["removed_definitions"] == ["derive_key"]  # really deleted: still reported


def test_constructors_are_shown_by_class_name(tmp_path, monkeypatch):
    old = {"app/vault.py": CLS, "app/use.py": CLS_USE}
    new = {
        "app/vault.py": CLS.replace("def __init__(self, key):", "def __init__(self, key, algo):"),
        "app/use.py": CLS_USE,
    }
    text = impact.format_text(analyse(tmp_path, monkeypatch, old, new))
    assert "Vault(self, key) -> Vault(self, key, algo)" in text and "__init__(self" not in text
    assert signatures.call_name("Vault.seal") == "seal" and signatures.call_name("helper") == "helper"
