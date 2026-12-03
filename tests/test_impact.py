import json

import numpy as np
import pytest

import amc.index as index_mod
from amc import impact, llm
from amc.callgraph import CallGraph
from amc.chunker import chunk_file
from amc.index import RepoIndex

FILES = {
    "app/security.py": (
        "def get_password_hash(p):\n"  # 1
        "    return hasher(p)\n"  # 2
        "\n"  # 3
        "\n"  # 4
        "def verify_password(p, h):\n"  # 5
        "    return get_password_hash(p) == h\n"  # 6
    ),
    "app/crud.py": (
        "from app.security import get_password_hash\n"  # 1
        "\n"  # 2
        "\n"  # 3
        "def create_user(data):\n"  # 4
        "    return get_password_hash(data)\n"  # 5
        "\n"  # 6
        "\n"  # 7
        "class Repo:\n"  # 8
        "    def save(self, x):\n"  # 9
        "        return self.check(x)\n"  # 10
        "\n"  # 11
        "    def check(self, x):\n"  # 12
        "        return create_user(x)\n"  # 13
    ),
    "app/routes.py": (
        "from app.crud import create_user\n"  # 1
        "\n"  # 2
        "\n"  # 3
        '@router.post("/users")\n'  # 4
        "def signup(body):\n"  # 5
        "    return create_user(body)\n"  # 6
    ),
    "tests/test_crud.py": (
        "from app.crud import create_user\n"  # 1
        "\n"  # 2
        "\n"  # 3
        "def test_create():\n"  # 4
        "    create_user({})\n"  # 5
        "\n"  # 6
        "\n"  # 7
        "class TestRepo:\n"  # 8
        "    def test_save(self):\n"  # 9
        "        create_user(1)\n"  # 10
    ),
    "web/src/hash.ts": "export function hashIt(p: string) { return p }\n",
    "web/src/hash.test.ts": 'import { hashIt } from "./hash"\n\nfunction t1() { hashIt("a") }\n',
    "util/ghost.py": "def lonely_helper():\n    return 1\n",
}

# Changes get_password_hash (line 2 replaced) and adds a line to Repo.check (class method), plus a README.
DIFF = "\n".join(
    [
        "diff --git a/app/security.py b/app/security.py",
        "index 111..222 100644",
        "--- a/app/security.py",
        "+++ b/app/security.py",
        "@@ -1,3 +1,3 @@",
        " def get_password_hash(p):",
        "-    return hasher(p)",
        "+    return hasher(p, salt=True)",
        " ",  # context line that is blank in the file
        "diff --git a/app/crud.py b/app/crud.py",
        "--- a/app/crud.py",
        "+++ b/app/crud.py",
        "@@ -12,2 +12,3 @@",
        "     def check(self, x):",
        "+        x = x.strip()",
        "         return create_user(x)",
        "diff --git a/README.md b/README.md",
        "--- a/README.md",
        "+++ b/README.md",
        "@@ -1 +1,2 @@",
        " # Demo",
        "+More docs",
        "",
    ]
)


@pytest.fixture
def graph():
    return CallGraph.build(FILES)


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


# ---- 1. diff parsing --------------------------------------------------------
def test_parse_added_and_removed_lines():
    info = impact.parse_diff(DIFF)
    assert info.changed["app/security.py"] == {2}  # the replaced line
    assert info.changed["app/crud.py"] == {13}  # added line inside Repo.check()
    assert info.changed["README.md"] == {2}
    assert info.deleted_files == []


def test_parse_deletion_marks_line_before_it():
    diff = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -3,3 +3,2 @@\n keep\n-gone\n keep2\n"
    assert impact.parse_diff(diff).changed["a.py"] == {3}  # deleted between line 3 and 4 -> line 3


def test_deleting_a_whole_function_marks_nothing_but_is_reported():
    diff = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -3,5 +3,1 @@\n def keep():\n-    pass\n-\n-\n"
        "-def old_fn(x):\n-    return x\n"
    )
    info = impact.parse_diff(diff)
    assert info.removed_defs == ["old_fn"]
    assert info.changed["a.py"] == set()  # the function above (keep) did not change


def test_parse_new_file_deleted_file_and_no_newline_marker():
    diff = (
        "diff --git a/new.py b/new.py\n--- /dev/null\n+++ b/new.py\n@@ -0,0 +1,2 @@\n+a = 1\n+b = 2\n"
        "\\ No newline at end of file\n"
        "diff --git a/old.py b/old.py\n--- a/old.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-x\n-y\n"
    )
    info = impact.parse_diff(diff)
    assert info.changed["new.py"] == {1, 2}
    assert info.deleted_files == ["old.py"]
    assert "old.py" not in info.changed


def test_parse_diff_text_that_looks_like_headers_inside_a_hunk():
    # a changed line whose *content* starts with "-- " or "++ " must not be read as a file header
    diff = (
        "diff --git a/s.sql b/s.sql\n--- a/s.sql\n+++ b/s.sql\n@@ -1,2 +1,2 @@\n--- comment\n+++ new comment\n keep\n"
    )
    assert impact.parse_diff(diff).changed["s.sql"] == {1}


# ---- 2. lines -> symbols ----------------------------------------------------
def test_changed_symbols_picks_innermost_and_ignores_docs(graph):
    info = impact.parse_diff(DIFF)
    changed, module_only, unanalysed = impact.changed_symbols(graph, info)
    assert [n.name for n in changed] == ["Repo.check", "get_password_hash"]  # method, not the whole class
    assert unanalysed == ["README.md"]
    assert module_only == []


def test_module_level_change_is_reported_separately(graph):
    diff = "diff --git a/app/crud.py b/app/crud.py\n--- a/app/crud.py\n+++ b/app/crud.py\n@@ -1 +1,2 @@\n+import os\n from app.security import get_password_hash\n"
    changed, module_only, _ = impact.changed_symbols(graph, impact.parse_diff(diff))
    assert changed == [] and module_only == ["app/crud.py"]


# ---- 3. who is affected -----------------------------------------------------
def test_affected_walks_callers_with_depth_and_path(graph):
    h = graph.find("get_password_hash")[0]
    aff = {a.node.name: a for a in impact.affected_by(graph, [h], depth=3)}
    assert aff["verify_password"].depth == 1 and aff["create_user"].depth == 1
    assert aff["signup"].depth == 2 and aff["signup"].via == ["get_password_hash", "create_user", "signup"]
    assert aff["Repo.check"].depth == 2 and aff["Repo.save"].depth == 3
    assert all(a.confident for a in aff.values())


def test_depth_limit_and_no_self_in_results(graph):
    h = graph.find("get_password_hash")[0]
    shallow = impact.affected_by(graph, [h], depth=1)
    assert {a.node.name for a in shallow} == {"verify_password", "create_user"}
    assert h.name not in {a.node.name for a in impact.affected_by(graph, [h], depth=5)}


def test_ambiguous_links_make_results_unconfident():
    files = {
        "a/x.py": "def util_thing():\n    return 1\n",
        "b/x.py": "def util_thing():\n    return 2\n",
        "c/use.py": "def caller_fn():\n    return util_thing()\n",
    }
    g = CallGraph.build(files)
    assert any(e.how == "ambiguous" for e in g.edges)
    aff = impact.affected_by(g, [g.find("util_thing", "a/x.py")[0]])
    assert [(a.node.name, a.confident) for a in aff] == [("caller_fn", False)]


# ---- 4. tests to run --------------------------------------------------------
def test_tests_to_run_as_runnable_ids(graph):
    c = graph.find("create_user")[0]
    tests = impact.tests_to_run(impact.affected_by(graph, [c]), [c])
    assert {t.id for t in tests} == {"tests/test_crud.py::test_create", "tests/test_crud.py::TestRepo::test_save"}
    assert all(t.framework == "pytest" and not t.direct for t in tests)


def test_other_frameworks_and_changed_tests_are_direct(graph):
    h = graph.find("hashIt")[0]
    tests = impact.tests_to_run(impact.affected_by(graph, [h]), [h])
    assert [t.id for t in tests] == ["web/src/hash.test.ts"]  # jest: run the file
    t = graph.find("test_create")[0]
    direct = impact.tests_to_run([], [t])
    assert direct[0].direct is True


# ---- 5. whole analysis ------------------------------------------------------
def test_analyse_end_to_end(idx):
    out = impact.analyse(idx, DIFF)
    assert out["summary"]["changed_symbols"] == 2 and out["summary"]["tests"] == 2
    names = {c["name"]: c for c in out["changed"]}
    assert names["get_password_hash"]["risk"]["tested"] is True  # test_create reaches it through create_user
    assert names["get_password_hash"]["risk"]["callers"] == 2
    assert {a["name"] for a in out["affected"]} >= {"verify_password", "create_user", "signup", "Repo.save"}
    assert all(not a["is_test"] for a in out["affected"])
    assert out["not_analysed"] == ["README.md"]


def test_risk_flags_public_untested_code(idx):
    diff = "diff --git a/app/routes.py b/app/routes.py\n--- a/app/routes.py\n+++ b/app/routes.py\n@@ -5,2 +5,2 @@\n def signup(body):\n-    return create_user(body)\n+    return create_user(body + 1)\n"
    out = impact.analyse(idx, diff)
    risk = out["changed"][0]["risk"]
    assert out["changed"][0]["name"] == "signup"
    assert "public entry point or exported" in risk["reasons"] and "no test reaches it" in risk["reasons"]
    assert risk["level"] in ("medium", "high")


def test_review_uses_facts_and_degrades_without_ai(idx, monkeypatch):
    seen = {}

    def fake(msgs, max_tokens=0, json_mode=False, **kw):
        seen["facts"] = msgs[1]["content"]
        return "**What changed** ..."

    monkeypatch.setattr(llm, "chat", fake)
    out = impact.add_review(impact.analyse(idx, DIFF), DIFF)
    assert out["review"].startswith("**What changed**")
    assert "get_password_hash" in seen["facts"] and "tests/test_crud.py::test_create" in seen["facts"]

    def down(*a, **k):
        raise llm.LLMUnavailable("The AI is busy right now (RateLimitError); showing search results only.")

    monkeypatch.setattr(llm, "chat", down)
    out = impact.add_review(impact.analyse(idx, DIFF), DIFF)
    assert out["review"] is None and "the lists above" in out["notice"] and out["changed"]


def test_empty_change_gives_a_clear_notice(idx):
    diff = "diff --git a/README.md b/README.md\n--- a/README.md\n+++ b/README.md\n@@ -1 +1,2 @@\n # x\n+y\n"
    out = impact.add_review(impact.analyse(idx, diff), diff)
    assert out["review"] is None and "No functions or classes were changed" in out["notice"]


# ---- GitHub PR links --------------------------------------------------------
def test_pr_url_parsing_and_bad_links():
    assert impact.PR_URL.match("https://github.com/o/r/pull/12").groups() == ("o", "r", "12")
    for bad in ("https://github.com/o/r", "https://gitlab.com/o/r/pull/1", "https://github.com/o/r/issues/3"):
        with pytest.raises(impact.FetchError):
            impact.fetch_pr(bad)


def test_fetch_pr_builds_a_diff_from_github_files(monkeypatch):
    impact._pr_cache.clear()
    pr = {"title": "Fix hashing", "head": {"sha": "deadbeef"}, "state": "closed", "changed_files": 3}
    files = [
        {"filename": "app/security.py", "status": "modified", "patch": "@@ -1,2 +1,2 @@\n def f():\n-    a\n+    b"},
        {"filename": "gone.py", "status": "removed"},
        {"filename": "img.png", "status": "added"},  # binary: no patch
    ]

    class Resp:
        def __init__(self, data, code=200):
            self._d, self.status_code = data, code

        def json(self):
            return self._d

        def raise_for_status(self):
            pass

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def get(self, url, **k):
            return Resp(files if url.endswith("/files") else pr)

    monkeypatch.setattr(impact.httpx, "Client", FakeClient)
    got = impact.fetch_pr("https://github.com/o/r/pull/7")
    assert got.head_sha == "deadbeef" and got.index_url == "https://github.com/o/r/tree/deadbeef"
    parsed = impact.parse_diff(got.diff)
    assert parsed.changed == {"app/security.py": {2}} and parsed.deleted_files == ["gone.py"]
    assert got.no_patch == ["img.png"]  # reported, not silently skipped
    json.dumps(parsed.changed, default=list)  # serialisable for the API


def test_pr_cache_is_bounded_and_keeps_recent_entries(monkeypatch):
    impact._pr_cache.clear()
    monkeypatch.setattr(impact, "PR_CACHE_MAX", 3)
    fetched = []

    class Resp:
        status_code = 200

        def __init__(self, data):
            self._d = data

        def json(self):
            return self._d

        def raise_for_status(self):
            pass

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def get(self, url, **k):
            if url.endswith("/files"):
                return Resp([])
            fetched.append(url)
            return Resp({"title": "t", "head": {"sha": "s"}, "state": "open", "changed_files": 0})

    monkeypatch.setattr(impact.httpx, "Client", FakeClient)
    for n in (1, 2, 3):
        impact.fetch_pr(f"https://github.com/o/r/pull/{n}")
    impact.fetch_pr("https://github.com/o/r/pull/1")  # cached: no new request, and now the most recent
    impact.fetch_pr("https://github.com/o/r/pull/4")  # over the limit: the least recently used (#2) goes
    assert len(fetched) == 4
    assert list(impact._pr_cache) == ["o/r#3", "o/r#1", "o/r#4"]


@pytest.mark.parametrize(
    "line,name",
    [
        ("def load(self, x):", "load"),
        ("async def fetch():", "fetch"),
        ("class Signer:", "Signer"),
        ("export default function App() {", "App"),
        ("export const useAuth = () => {", "useAuth"),
        ("const handler = async (req, res) => {", "handler"),
        ("let parse = s => s.trim()", "parse"),
        ("res.json = function json(obj) {", "res.json"),
        ("exports.render = function (view) {", "render"),
        ("func (mx *Mux) Handle(pattern string, h http.Handler) {", "Handle"),
        ("func NewMux() *Mux {", "NewMux"),
        ("pub fn decode(input: &str) -> Result<()> {", "decode"),
        ("fun greet(name: String): String {", "greet"),
        ("    public static String format(String s, int n) {", "format"),
        ("  private async Task<int> LoadAsync(", "LoadAsync"),
    ],
)
def test_defined_name_across_languages(line, name):
    assert impact.defined_name(line) == name


@pytest.mark.parametrize(
    "line",
    [
        "x = compute(1)",
        "return foo(bar)",
        "    public int count;",
        "const LIMIT = 5",
        "if (a) { run() }",
        "# def not_code():",
    ],
)
def test_defined_name_ignores_ordinary_lines(line):
    assert impact.defined_name(line) is None


def test_removed_function_still_called_is_flagged(tmp_path, monkeypatch):
    monkeypatch.setattr(index_mod, "embed", lambda texts, query=False: np.ones((len(texts), 4), dtype="float32") / 2)
    after = {  # the code AFTER the change: legacy_hash and moved_helper were deleted from app/old.py
        "app/old.py": "def keep_me():\n    return 1\n",
        "app/user.py": "from app.old import legacy_hash\n\n\ndef save(p):\n    return legacy_hash(p)  # still called!\n",
        "app/new.py": "def moved_helper():\n    return 2\n",  # moved here, so not broken
        "app/notes.py": "# legacy_hash( used to live in old.py\n",
    }
    folder = tmp_path / "o__r__abc"
    for p, text in after.items():
        (folder / "files" / p).parent.mkdir(parents=True, exist_ok=True)
        (folder / "files" / p).write_text(text)
    idx = RepoIndex.build(
        folder,
        [c for p, s in after.items() for c in chunk_file(p, s)],
        {"id": "o__r__abc", "slug": "o/r", "sha": "abc"},
    )
    diff = "\n".join(
        [
            "diff --git a/app/old.py b/app/old.py",
            "--- a/app/old.py",
            "+++ b/app/old.py",
            "@@ -1,8 +1,2 @@",
            " def keep_me():",
            "     return 1",
            "-",
            "-",
            "-def legacy_hash(p):",
            "-    return p",
            "-def moved_helper():",
            "-    return 2",
            "",
        ]
    )
    out = impact.analyse(idx, diff)
    assert out["removed_definitions"] == ["legacy_hash", "moved_helper"]
    broken = out["removed_still_called"]
    assert [b["name"] for b in broken] == ["legacy_hash"]  # moved_helper still exists, so it isn't flagged
    assert [(u["path"], u["line"]) for u in broken[0]["uses"]] == [
        ("app/user.py", 5)
    ]  # not the import, not the comment
    assert "LIKELY BROKEN: `legacy_hash`" in impact.format_text(out)


def test_keywords_are_never_definition_names():
    assert impact.defined_name("        func if is_async_callable(func) else partial(run, func)") is None
    assert impact.defined_name("func (s nodes) Less(i, j int) bool {") == "Less"  # real Go still works
