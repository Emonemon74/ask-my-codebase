"""Two ways tests reach code without naming it: special methods (Vault(...), `with`) and HTTP routes."""

from amc import impact
from amc.callgraph import CallGraph

APP = (
    "from fastapi import APIRouter, FastAPI\n"
    "\n"
    "app = FastAPI()\n"
    "router = APIRouter(prefix='/api/auth')\n"
    "\n"
    "\n"
    "@app.get('/api/repos/{rid}/status')\n"
    "def status(rid: str):\n"
    "    return {'rid': rid}\n"
    "\n"
    "\n"
    "@app.post('/api/repos/{rid}/status')\n"
    "def set_status(rid: str):\n"
    "    return {}\n"
    "\n"
    "\n"
    "@router.get('/me')\n"
    "def me():\n"
    "    return {}\n"
)
TESTS = (
    "def test_status(client):\n"
    "    client.get(f'/api/repos/{RID}/status?x=1')\n"
    "\n"
    "\n"
    "def test_me(client):\n"
    "    client.get('/api/auth/me')\n"
    "\n"
    "\n"
    "def test_unknown(client):\n"
    "    client.get('/nowhere')\n"
)


def callers(g: CallGraph, name: str) -> set[str]:
    n = next(x for x in g.nodes if x.name == name)
    return {g.nodes[e.src].name for e in g.callers_of[n.id]}


def test_urls_in_tests_link_to_route_handlers_by_method_and_template():
    g = CallGraph.build({"app/api.py": APP, "tests/test_api.py": TESTS})
    assert callers(g, "status") == {"test_status"}  # {rid} matches the f-string; the query string is ignored
    assert callers(g, "set_status") == set()  # GET doesn't reach the POST handler
    assert callers(g, "me") == {"test_me"}  # APIRouter(prefix=...) applied
    assert all(e.how == "route" for e in g.edges if g.nodes[e.dst].name in ("status", "me"))


def test_urls_outside_tests_are_not_linked():
    g = CallGraph.build({"app/api.py": APP, "app/client.py": "def ping(c):\n    c.get('/api/auth/me')\n"})
    assert callers(g, "me") == set()


VAULT = (
    "class Vault:\n"
    "    def __init__(self, key):\n"
    "        self.key = key\n"
    "\n"
    "    def __enter__(self):\n"
    "        return self\n"
    "\n"
    "    def __exit__(self, *exc):\n"
    "        return False\n"
)
USE = "from app.vault import Vault\n\n\ndef open_box():\n    with Vault('k') as v:\n        return v\n"
TEST_USE = "from app.use import open_box\n\n\ndef test_open_box():\n    assert open_box()\n"


def test_special_methods_reach_the_users_of_their_class():
    g = CallGraph.build({"app/vault.py": VAULT, "app/use.py": USE, "tests/test_use.py": TEST_USE})
    for method in ("Vault.__init__", "Vault.__exit__"):
        node = next(n for n in g.nodes if n.name == method)
        affected = impact.affected_by(g, [node])
        assert {a.node.name for a in affected} >= {"open_box", "test_open_box"}
        assert [t.id for t in impact.tests_to_run(affected, [node])] == ["tests/test_use.py::test_open_box"]
    plain = next(n for n in g.nodes if n.name == "open_box")
    assert impact._implicit_callers(g, plain) == []  # only special methods borrow their class's callers
