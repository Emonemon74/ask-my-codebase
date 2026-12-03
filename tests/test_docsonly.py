"""Docs-only detection and runnable test ids (both found by the first real PR-bot run)."""

import difflib

import numpy as np
import pytest

import amc.index as index_mod
from amc import docsonly, impact
from amc.chunker import chunk_file
from amc.index import RepoIndex


def diff(path: str, old: str, new: str) -> str:
    body = difflib.unified_diff(old.splitlines(), new.splitlines(), f"a/{path}", f"b/{path}", lineterm="", n=2)
    return f"diff --git a/{path} b/{path}\n" + "\n".join(body) + "\n"


def only_docs(path: str, old: str, new: str, name_line: int, end_line: int) -> bool:
    hunks = docsonly.file_hunks(diff(path, old, new))[path]
    return docsonly.docs_only(path, new, hunks, name_line, end_line)


PY_OLD = '''import os


def generate_salt():
    """Return a salt."""
    return os.urandom(16)


def other():
    return 1
'''


def test_rebuilds_the_old_file_from_new_file_and_hunks():
    new = PY_OLD.replace("return 1", "return 2\n    # trailing")
    hunks = docsonly.file_hunks(diff("k.py", PY_OLD, new))["k.py"]
    old, mapping = docsonly.old_version(new, hunks)
    assert "\n".join(old) + "\n" == PY_OLD
    assert mapping[1] == 1 and all(old[mapping[n] - 1] == new.splitlines()[n - 1] for n in mapping)


@pytest.mark.parametrize(
    "new_body",
    [
        '    """Return a fresh random salt.\n\n    A new salt per file means the same password never repeats a key.\n    """\n    return os.urandom(16)\n',
        '    """Return a salt."""\n    # 16 bytes is plenty\n    return os.urandom(16)  # from the OS CSPRNG\n',
        '    """Return a salt."""\n\n    return os.urandom(\n        16\n    )\n',  # layout only
        "    return os.urandom(16)\n",  # docstring removed
    ],
    ids=["docstring", "comments", "formatting", "docstring-removed"],
)
def test_python_docs_comments_and_layout_are_docs_only(new_body):
    new = PY_OLD.replace('    """Return a salt."""\n    return os.urandom(16)\n', new_body)
    end = 4 + new_body.count("\n")
    assert only_docs("k.py", PY_OLD, new, 4, end)


@pytest.mark.parametrize(
    "new_body",
    [
        '    """Return a salt."""\n    return os.urandom(32)\n',  # real change
        '    """Return a salt."""\n    return os.urandom(16) or b"x"\n',
        '    "Return a salt."\n    log("made")\n    return os.urandom(16)\n',
    ],
    ids=["number", "expression", "new-statement"],
)
def test_python_code_changes_are_not_docs_only(new_body):
    new = PY_OLD.replace('    """Return a salt."""\n    return os.urandom(16)\n', new_body)
    assert not only_docs("k.py", PY_OLD, new, 4, 4 + new_body.count("\n"))


def test_a_string_value_used_by_code_is_code():
    old = 'def greet():\n    msg = "hello"\n    return msg\n'
    new = 'def greet():\n    msg = "hello world"\n    return msg\n'
    assert not only_docs("g.py", old, new, 1, 3)


def test_per_definition_in_the_same_file():
    new = PY_OLD.replace('"""Return a salt."""', '"""Return 16 random bytes."""').replace("return 1", "return 2")
    hunks = docsonly.file_hunks(diff("k.py", PY_OLD, new))["k.py"]
    assert docsonly.docs_only("k.py", new, hunks, 4, 6)  # generate_salt: docstring only
    assert not docsonly.docs_only("k.py", new, hunks, 9, 10)  # other: real change


JS_OLD = 'export function link(id) {\n  // build it\n  return "https://x.example/" + id;\n}\n'


def test_c_like_comments_are_docs_only_but_strings_with_slashes_are_code():
    comment = JS_OLD.replace("// build it", "/* builds the public link */")
    assert only_docs("a.js", JS_OLD, comment, 1, 4)
    url = JS_OLD.replace("https://x.example/", "https://y.example/")  # "//" inside a string is not a comment
    assert not only_docs("a.js", JS_OLD, url, 1, 4)


def test_unknown_language_or_mismatched_hunks_count_as_code():
    assert not only_docs("a.rb", "def a\n  # x\n  1\nend\n", "def a\n  # y\n  1\nend\n", 1, 4)
    hunks = docsonly.file_hunks(diff("k.py", PY_OLD, PY_OLD.replace("Return a salt", "Salt")))["k.py"]
    assert not docsonly.docs_only("k.py", PY_OLD, hunks, 4, 6)  # index holds a different file than the diff


# ---- the whole analysis ---------------------------------------------------------------------------------
FILES = {
    "app/kdf.py": PY_OLD.replace('"""Return a salt."""', '"""Return a salt.\n\n    Fresh per file.\n    """'),
    "app/enc.py": "from app.kdf import generate_salt\n\n\ndef encrypt_file(p):\n    return generate_salt()\n",
    "tests/test_enc.py": (
        "from app.enc import encrypt_file\n\n\n"
        "def _encrypt():\n    return encrypt_file(1)\n\n\n"
        "def test_roundtrip():\n    assert _encrypt()\n\n\n"
        "class TestEnc:\n    def make(self):\n        return encrypt_file(2)\n\n    def test_it(self):\n        assert self.make()\n"
    ),
}


@pytest.fixture
def idx(tmp_path, monkeypatch):
    monkeypatch.setattr(index_mod, "embed", lambda texts, query=False: np.ones((len(texts), 4), dtype="float32") / 2)
    folder = tmp_path / "o__demo__abc"
    for path, text in FILES.items():
        f = folder / "files" / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    chunks = [c for p, s in FILES.items() for c in chunk_file(p, s)]
    return RepoIndex.build(folder, chunks, {"id": "o__demo__abc", "slug": "o/demo", "sha": "abc"})


def test_docstring_only_pr_lists_the_function_but_affects_nothing(idx):
    out = impact.analyse(idx, diff("app/kdf.py", PY_OLD, FILES["app/kdf.py"]))
    (c,) = out["changed"]
    assert c["name"] == "generate_salt" and c["docs_only"] is True and c["risk"]["level"] == "none"
    assert out["summary"]["docs_only"] == 1 and out["affected"] == [] and out["tests"] == []


def test_code_change_reaches_tests_through_helpers_as_runnable_ids(idx):
    new = FILES["app/kdf.py"].replace("urandom(16)", "urandom(32)")
    # the index holds the docstring version, so this diff doesn't match it: treated as a code change (safe side)
    out = impact.analyse(idx, diff("app/kdf.py", FILES["app/kdf.py"], new))
    ids = {t["id"] for t in out["tests"]}
    # `_encrypt` is a helper and `TestEnc.make` a method that isn't a test: pytest can't run them by name, so
    # their file / class runs instead; tests already inside those are not listed twice
    assert "tests/test_enc.py::_encrypt" not in ids and "tests/test_enc.py::TestEnc::make" not in ids
    assert ids == {"tests/test_enc.py"}


def test_runnable_ids_for_helpers_classes_and_go():
    from amc.callgraph import CallGraph

    g = CallGraph.build(
        {"pkg/a_test.go": "package pkg\n\nfunc helper() {}\n\nfunc TestA(t *testing.T) { helper() }\n", **FILES}
    )
    by = {n.name: n for n in g.nodes}
    assert impact.runnable_id(by["_encrypt"]) == "tests/test_enc.py"
    assert impact.runnable_id(by["TestEnc.make"]) == "tests/test_enc.py::TestEnc"
    assert impact.runnable_id(by["TestEnc.test_it"]) == "tests/test_enc.py::TestEnc::test_it"
    assert impact.runnable_id(by["helper"]) == "go test ./pkg"
    assert impact.runnable_id(by["TestA"]).endswith("-run '^TestA$'")


def test_conftest_runs_its_whole_folder_and_covers_the_tests_inside():
    from amc.callgraph import CallGraph

    files = {
        **FILES,
        "tests/conftest.py": "import pytest\n\n\n@pytest.fixture\ndef salt():\n    return encrypt_file(3)\n",
    }
    g = CallGraph.build(files)
    by = {n.name: n for n in g.nodes}
    assert impact.runnable_id(by["salt"]) == "tests/"
    changed = [n for n in g.nodes if n.name == "encrypt_file"]
    ids = {t.id for t in impact.tests_to_run(impact.affected_by(g, changed), changed)}
    assert ids == {"tests/"}  # tests/test_enc.py is inside tests/, so it isn't listed again


def test_adding_a_docstring_where_there_was_none_is_docs_only():
    old = "def add_one(x):\n    return x + 1\n"
    new = 'def add_one(x):\n    """Add one."""\n    return x + 1\n'
    assert only_docs("a.py", old, new, 1, 3)
    assert only_docs("a.py", new, old, 1, 2)  # and removing it
    assert not only_docs("a.py", old, 'def add_one(x):\n    """Add one."""\n    return x + 2\n', 1, 3)
