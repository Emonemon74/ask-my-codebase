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
    "app/api.py": ("from app.crud import create_user\n\n\ndef signup_route(body):\n    return create_user(body)\n"),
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


INHERIT = {
    "lib/base.py": (
        "class Signer:\n"
        "    def get_signature(self, v):\n        return v\n\n"
        "    def sign(self, v):\n        return self.get_signature(v)\n\n"
        "    def run_all(self, v):\n        return self.iter_items(v)\n\n"
        "    def iter_items(self, v):\n        return [v]\n\n"
        "    def load_payload(self, v):\n        return v\n\n"
        "    def loads(self, v):\n        return self.load_payload(v)\n"
    ),
    "lib/timed.py": (
        "from lib.base import Signer\n\n\n"
        "class TimedSigner(Signer):\n"
        "    def sign(self, v):\n        return super().sign(v) + self.get_signature(v)\n\n"
        "    def iter_items(self, v):\n        return [v, v]\n"
    ),
    "lib/mixin.py": "class PayloadMixin:\n    def load_payload(self, v):\n        return v + 1\n",
    "lib/web.py": (
        "from lib.base import Signer\nfrom lib.mixin import PayloadMixin\n\n\n"
        "class WebSigner(PayloadMixin, Signer):\n    pass\n"
    ),
}


def inherit_edges():
    g = CallGraph.build(INHERIT)
    return {(g.nodes[e.src].name, g.nodes[e.dst].name): e.how for e in g.edges}


def test_self_call_resolves_to_parent_class_method():
    e = inherit_edges()
    # TimedSigner has no get_signature of its own: self.get_signature() means Signer's
    assert e[("TimedSigner.sign", "Signer.get_signature")] == "self"


def test_super_call_goes_to_the_parent_version():
    e = inherit_edges()
    assert e[("TimedSigner.sign", "Signer.sign")] == "super"
    assert ("TimedSigner.sign", "TimedSigner.sign") not in e


def test_calls_through_the_base_class_also_reach_overrides():
    e = inherit_edges()
    # Signer.run_all calls self.iter_items(); a TimedSigner would run its own version instead
    assert e[("Signer.run_all", "Signer.iter_items")] == "self"
    assert e[("Signer.run_all", "TimedSigner.iter_items")] == "override"
    # ... including a mixin's method in a class that combines both
    assert e[("Signer.loads", "PayloadMixin.load_payload")] == "override"


def test_overrides_are_not_counted_as_confident_in_impact():
    from amc import impact

    g = CallGraph.build(INHERIT)
    changed = [g.find("iter_items", "lib/timed.py")[0]]
    aff = {a.node.name: a for a in impact.affected_by(g, changed)}
    assert aff["Signer.run_all"].confident is False  # reached only through a possible override
    assert aff["Signer.run_all"].depth == 1


def test_self_call_to_unknown_parent_method_makes_no_guess():
    files = {
        "a.py": "class A(Exception):\n    def go(self):\n        return self.with_traceback_thing()\n\n\nclass B:\n    def with_traceback_thing(self):\n        return 1\n"
    }
    g = CallGraph.build(files)
    assert not [e for e in g.edges if g.nodes[e.src].name == "A.go"]


def test_go_capitalised_method_calls_are_not_guessed():
    files = {
        "context.go": "package chi\n\nfunc (x *Context) Reset() {\n}\n",
        "compress.go": "package middleware\n\nfunc selectEncoder(w Writer) {\n\tencoder.Reset(w)\n}\n\nfunc keepRouting(m *Mux) {\n\tm.routeHTTP(1)\n}\n",
        "mux.go": "package chi\n\nfunc (mx *Mux) routeHTTP(n int) {\n}\n",
    }
    e = edges(CallGraph.build(files))
    assert not any(k[0] == "selectEncoder" for k in e)  # encoder.Reset is a gzip writer, not chi's Context.Reset
    assert (
        "keepRouting",
        "routeHTTP",
        "mux.go",
    ) in e  # a camelCase method name is still linked (Go methods are named without the receiver)
