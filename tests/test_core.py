import numpy as np
import pytest

from amc.chunker import chunk_file
from amc.fetch import FetchError, parse_github_url, wanted
from amc.index import BM25, CODE_TOKEN, TEST_PATH, tokenize


# ---- GitHub URL parsing (only github.com is allowed) ---------------------
@pytest.mark.parametrize(
    "url,slug,ref",
    [
        ("https://github.com/fastapi/fastapi", "fastapi/fastapi", None),
        ("github.com/fastapi/fastapi.git", "fastapi/fastapi", None),
        ("https://github.com/a-b/c.d/tree/dev", "a-b/c.d", "dev"),
        ("https://www.github.com/owner/repo/", "owner/repo", None),
    ],
)
def test_parse_github_url(url, slug, ref):
    r = parse_github_url(url)
    assert r.slug == slug and r.ref == ref


@pytest.mark.parametrize(
    "url",
    [
        "https://gitlab.com/a/b",
        "http://169.254.169.254/latest",
        "https://github.com.evil.com/a/b",
        "https://github.com/onlyowner",
        "file:///etc/passwd",
    ],
)
def test_parse_rejects_non_github(url):
    with pytest.raises(FetchError):
        parse_github_url(url)


# ---- which files get indexed -------------------------------------------
def test_wanted_filters():
    assert wanted("src/app.py", 100)
    assert wanted("Dockerfile", 100)
    assert wanted(".github/workflows/ci.yml", 100)
    assert not wanted("node_modules/x/index.js", 100)
    assert not wanted(".venv/lib/a.py", 100)
    assert not wanted("static/app.min.js", 100)
    assert not wanted("img/logo.png", 100)
    assert not wanted("src/huge.py", 10_000_000)
    assert not wanted("src/empty.py", 0)


# ---- splitting code into pieces ----------------------------------------
PY = '''import os

API = "x"


class Store:
    """Keeps things."""

    def get(self, k):
        return k


@decorator
def handler(req):
    try:
        pass
    except A, B:   # Python 3.14 syntax; the ast module in 3.13 can't parse this
        pass
    return req
'''


def test_python_chunks_by_function_even_with_new_syntax():
    chunks = chunk_file("app/x.py", PY)
    names = {(c.kind, c.name) for c in chunks}
    assert ("class", "Store") in names
    assert ("function", "handler") in names
    h = next(c for c in chunks if c.name == "handler")
    assert h.text.startswith("@decorator") and h.start == 13  # decorator line included


TS = """import x from "y";

// Checks the session.
export function isLoggedIn(): boolean {
  return true;
}

export const useAuth = () => {
  return 1;
};

interface Props { a: string }
"""


def test_typescript_chunks():
    chunks = chunk_file("src/auth.ts", TS)
    by_name = {c.name: c for c in chunks}
    assert by_name["isLoggedIn"].kind == "function"
    assert by_name["isLoggedIn"].start == 3  # leading comment included
    assert "useAuth" in by_name and "Props" in by_name


def test_big_class_is_split_into_methods():
    methods = "\n".join(f"    def m{i}(self):\n" + "        x = 1\n" * 10 for i in range(10))
    chunks = chunk_file("big.py", f"class Big:\n    '''doc'''\n\n{methods}\n")
    names = [c.name for c in chunks]
    assert "Big" in names and "Big.m0" in names and "Big.m9" in names


def test_markdown_by_heading_and_fallback():
    md = chunk_file("README.md", "# Title\nintro\n## Setup\nrun it\n")
    assert [c.name for c in md] == ["Title", "Setup"]
    other = chunk_file("data.yaml", "\n".join(f"k{i}: v" for i in range(200)))
    assert other[0].kind == "lines" and len(other) > 1
    assert other[0].end - other[0].start + 1 == 60


def test_line_numbers_match_source():
    for c in chunk_file("app/x.py", PY):
        assert c.text == "\n".join(PY.splitlines()[c.start - 1 : c.end])


# ---- keyword search ------------------------------------------------------
def test_tokenize_splits_identifiers():
    t = tokenize("get_current_user useAuth")
    assert {"get_current_user", "get", "current", "user", "useauth", "use", "auth"} <= set(t)


def test_bm25_ranks_exact_identifier_first():
    docs = [tokenize(d) for d in ["def get_current_user(): pass", "def list_items(): pass", "user user user"]]
    s = BM25(docs).scores(tokenize("get_current_user"))
    assert int(np.argmax(s)) == 0


def test_code_token_and_test_path_detection():
    assert CODE_TOKEN.search("where is get_user_by_email")
    assert CODE_TOKEN.search("useAuth hook")
    assert CODE_TOKEN.search("SECRET_KEY usage")
    assert not CODE_TOKEN.search("how are passwords hashed")
    assert TEST_PATH.search("backend/tests/api/test_users.py")
    assert TEST_PATH.search("src/auth.test.ts")
    assert not TEST_PATH.search("src/contest/app.py")


JS_ASSIGN = """\
var res = Object.create(http.ServerResponse.prototype)

res.json = function json(obj) {
  var body = stringify(obj)
  return this.send(body)
}

app.use = function use(fn) {
  return this
}

exports.parse = (s) => s.trim()
module.exports.shout = function (s) { return s.toUpperCase() }
module.exports = function createApplication() { return {} }
const notAFunction = 42
res.header = 'x'
"""


def test_javascript_assigned_functions_are_named_definitions():
    chunks = chunk_file("lib/response.js", JS_ASSIGN)
    named = {c.name: c for c in chunks if c.name}
    assert set(named) == {"res.json", "app.use", "parse", "shout", "module.exports"}
    assert named["res.json"].kind == "function" and named["res.json"].start == 3 and named["res.json"].end == 6
    assert "return this.send(body)" in named["res.json"].text


def test_assigned_functions_become_call_graph_nodes():
    from amc.callgraph import CallGraph

    files = {"lib/response.js": JS_ASSIGN, "lib/app.js": "function boot() {\n  return app.use(1)\n}\n"}
    g = CallGraph.build(files)
    names = {n.name for n in g.nodes if n.kind != "module"}
    assert {"res.json", "app.use", "boot"} <= names
