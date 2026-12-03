"""Code health: real dead code is found, and every kind of live-but-uncalled code is left out."""

from amc import health
from amc.callgraph import CallGraph

FILES = {
    "app/core.py": (
        "import textwrap\n"
        "\n"
        "\n"
        "def load_config(path):\n"  # used: called below
        "    return _parse_config(path)\n"
        "\n"
        "\n"
        "def _parse_config(text):\n"  # used
        "    return text\n"
        "\n"
        "\n"
        "def _old_parser(text):\n"  # DEAD: private, never called or mentioned
        "    return text.split()\n"
        "\n"
        "\n"
        "def export_report(data):\n"  # public, no caller in the repo: maybe API
        "    return data\n"
        "\n"
        "\n"
        "@app.get('/x')\n"  # decorated: a framework calls it
        "def _route_handler():\n"
        "    return 1\n"
        "\n"
        "\n"
        "def _stored_in_a_dict():\n"  # mentioned (stored), so not unused
        "    return 2\n"
        "\n"
        "\n"
        "HANDLERS = {'x': _stored_in_a_dict}\n"
        "\n"
        "\n"
        "def _named_in_config():\n"  # an entry point in pyproject.toml
        "    return 3\n"
        "\n"
        "\n"
        "class Wrapper(textwrap.TextWrapper):\n"
        "    def _handle_long_word(self, *a):\n"  # overrides an outside class: the stdlib calls it
        "        return None\n"
        "\n"
        "\n"
        "class Box:\n"
        "    def __enter__(self):\n"  # special method
        "        return self\n"
        "\n"
        "\n"
        "def test_benchmark_speed():\n"  # collected by pytest by name, even outside tests/
        "    load_config('x')\n"
    ),
    "app/use.py": "from app.core import load_config\n\n\ndef run_all():\n    return load_config('a')\n",
    "migrations/versions/0001_init.py": "def upgrade():\n    pass\n\n\ndef downgrade():\n    pass\n",
    "web/types.d.ts": "interface ImportMeta {\n  env: object\n}\n",
    "tests/test_core.py": "from app.core import load_config\n\n\ndef test_load():\n    load_config('x')\n",
}
CONFIG = '[project.scripts]\ntool = "app.core:_named_in_config"\n'


def report() -> dict:
    g = CallGraph.build(FILES)
    return health.health(g, FILES.get, CONFIG)


def names(items) -> set[str]:
    return {x["name"] for x in items}


def test_dead_private_code_is_found():
    r = report()
    assert names(r["unused"]) == {"_old_parser"}
    assert r["summary"]["unused_lines"] == 2


def test_public_code_without_callers_is_listed_separately():
    # in this tiny repo, these public definitions really have no caller: correct, and kept apart from `unused`
    assert names(report()["unused_public"]) == {"export_report", "run_all", "Box", "Wrapper"}


def test_live_code_that_nothing_calls_by_name_is_left_out():
    listed = names(report()["unused"]) | names(report()["unused_public"])
    for live in ("_route_handler", "_stored_in_a_dict", "_named_in_config", "Wrapper._handle_long_word",
                 "Box.__enter__", "test_benchmark_speed", "upgrade", "downgrade", "ImportMeta"):  # fmt: skip
        assert live not in listed, live


def test_hotspots_and_untested_from_coverage_only():
    r = report()
    assert r["hotspots"][0]["name"] == "load_config" and r["hotspots"][0]["callers"] >= 1
    # without coverage there is no "untested" list: the call graph alone was wrong 74% of the time (measured)
    assert r["untested"] == [] and r["summary"]["untested_public"] is None
    g = CallGraph.build(FILES)
    ran_nothing = health.health(g, FILES.get, CONFIG, executed={"app/core.py": set()})
    ran_load = health.health(g, FILES.get, CONFIG, executed={"app/core.py": {5}})  # line 5: load_config's body
    assert "load_config" in names(ran_nothing["untested"]) and "load_config" not in names(ran_load["untested"])
    assert ran_load["summary"]["untested_public"] == len(ran_load["untested"])


def test_text_report():
    text = health.format_text(report())
    assert "POSSIBLY UNUSED" in text and "_old_parser (app/core.py:12, 2 lines)" in text
    assert "pass --coverage" in text  # says how to get the untested list instead of guessing
