from amc.callgraph import CallGraph, _import_text, describe, facts_text, symbols_in

FILES = {
    "app/security.py": (
        "def get_password_hash(p):\n    return hasher.hash(p)\n\n\n"
        "def verify_password(p, h):\n    return check_hash(p, h)\n\n\n"
        "def check_hash(p, h):\n    return True\n"
    ),
    "app/crud.py": (
        "from app.security import get_password_hash\n"
        "from app import security\n"
        "import emails\n\n\n"
        "def create_user(data):\n    h = get_password_hash(data)\n    emails.message.Message(h)\n    return h\n\n\n"
        "def authenticate(p, h):\n    return security.verify_password(p, h)\n"
    ),
    "app/models.py": "class Message:\n    pass\n",
    "app/deps.py": (
        "from fastapi import Depends\n\n\n"
        "def get_current_user(token):\n    return token\n\n\n"
        "CurrentUser = Depends(get_current_user)\n"
    ),
    "app/store.py": (
        "class Store:\n    def save_item(self, x):\n        return self.validate_item(x)\n\n"
        "    def validate_item(self, x):\n        return x\n\n\n"
        "def run_it(s, data):\n    s.get(1)\n    data.append(2)\n    print(3)\n    return s\n"
    ),
    "app/api.py": (
        "from app.crud import create_user\n\n\n"
        "def signup_route(body):\n    return create_user(body)\n"
    ),
    "web/src/hash.ts": "export function get_password_hash(p: string) { return p }\n",
    "web/src/App.tsx": (
        'import {\n  useAuth,\n} from "./hooks/use-auth"\n\n'
        "export function App() {\n  const a = useAuth()\n  return <LoginForm onDone={handleDone} />\n}\n\n"
        "function LoginForm() { return null }\n\nfunction handleDone() {}\n"
    ),
    "web/src/hooks/use-auth.ts": "export function useAuth() { return 1 }\n",
    "tests/test_crud.py": "from app.crud import create_user\n\n\ndef test_create():\n    create_user({})\n",
}


def graph():
    return CallGraph.build(FILES)


def edges(g):
    return {(g.nodes[e.src].name, g.nodes[e.dst].name, g.nodes[e.dst].path): e.how for e in g.edges}


def test_resolution_rules():
    e = edges(graph())
    assert e[("create_user", "get_password_hash", "app/security.py")] == "import"
    assert e[("authenticate", "verify_password", "app/security.py")] == "import"  # security.verify_password()
    assert e[("verify_password", "check_hash", "app/security.py")] == "same-file"
    assert e[("Store.save_item", "Store.validate_item", "app/store.py")] == "self"
    assert e[("signup_route", "create_user", "app/crud.py")] == "import"


def test_no_wrong_edges():
    e = edges(graph())
    # emails.message.Message() is an outside library, not our models.Message
    assert not any(k[1] == "Message" for k in e)
    # Python never links to the TypeScript get_password_hash
    assert not any(k[2] == "web/src/hash.ts" for k in e)
    # common names / plain method calls on other objects are skipped
    assert not any(k[0] == "run_it" for k in e)


def test_references_and_module_level():
    e = edges(graph())
    # Depends(get_current_user) at module level counts as a use
    assert e[("(module level)", "get_current_user", "app/deps.py")].startswith("reference")
    # JSX component usage and a handler passed as a prop
    assert ("App", "LoginForm", "web/src/App.tsx") in e
    assert ("App", "useAuth", "web/src/hooks/use-auth.ts") in e  # multi-line import + dashed file name


def test_describe_impact_and_tests():
    g = graph()
    node = g.find("get_password_hash", "app/security.py")[0]
    d = describe(g, node, {"slug": "o/r", "sha": "abc"}, lambda m, p, s, e: f"{p}#L{s}")
    assert [c["name"] for c in d["callers"]] == ["create_user"]
    assert d["impact"]["count"] == 3  # create_user <- signup_route, test_create
    assert d["impact"]["non_test"] == 2
    text = facts_text(d)
    assert "create_user" in text and "Changing it can affect 2 non-test" in text


def test_tests_are_separated_from_callers():
    g = graph()
    d = describe(g, g.find("create_user")[0], {"slug": "o/r", "sha": "abc"}, lambda *a: "")
    assert [c["name"] for c in d["callers"]] == ["signup_route"]
    assert [c["name"] for c in d["tested_by"]] == ["test_create"]


def test_symbols_in_question():
    g = graph()
    names = [n.name for n in symbols_in(g, "What breaks if I change get_password_hash or Store.save_item?")]
    assert names == ["get_password_hash", "Store.save_item"]
    assert symbols_in(g, "how are passwords stored?") == []


def test_json_roundtrip():
    g = graph()
    g2 = CallGraph.from_json(g.to_json())
    assert edges(g2) == edges(g)


def test_import_text_multiline():
    t = _import_text("from a.b import (\n    x,\n    y,\n)\nz = 1\n")
    assert "x" in t and "y" in t and "z = 1" not in t
