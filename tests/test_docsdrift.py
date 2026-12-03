"""Docs drift: references in code form are found; words, strings, HTML, libraries and changelogs are not."""

import pytest

from amc import docsdrift

MODULES = {"signer", "itsdangerous"}


def found(doc: str, path: str = "docs/usage.md", name: str = "load_payload") -> list[int]:
    out = docsdrift.stale_mentions({path: doc}, [name], MODULES)
    return [m["line"] for d in out for m in d["mentions"]]


@pytest.mark.parametrize(
    "doc",
    [
        "Call `load_payload(data)` to read it.\n",  # inline call
        "Use `load_payload` for that.\n",  # the whole span is the name
        "See `signer.load_payload()`.\n",  # one of the repo's own modules
        "```python\nfrom itsdangerous import load_payload\n```\n",  # an import in a code block
        "```python\n@load_payload\ndef f(): ...\n```\n",  # a decorator
    ],
    ids=["call", "bare-span", "own-module", "import", "decorator"],
)
def test_code_references_are_found(doc):
    assert found(doc)


@pytest.mark.parametrize(
    "doc, name",
    [
        ("The `<head>` tag.\n", "head"),  # HTML (and a plain word)
        ("```python\nprint('Run load_payload at startup!')\n```\n", "load_payload"),  # inside a string
        ("```python\ndef send(**load_payload): ...\n```\n", "load_payload"),  # a parameter
        ("```python\ndef load_payload():\n    return 1\n```\n", "load_payload"),  # the doc defines its own
        ("Use `anyio.load_payload()`.\n", "load_payload"),  # some library's function
        ("`load_payload[500]` is the default.\n", "load_payload"),  # a key, not a call
        ("load_payload is mentioned in prose only.\n", "load_payload"),  # not in code at all
    ],
    ids=["html", "string", "parameter", "own-definition", "library", "subscript", "prose"],
)
def test_words_and_other_things_are_not(doc, name):
    assert found(doc, name=name) == []


def test_changelogs_are_skipped_and_rst_literal_blocks_are_read():
    assert found("Removed `load_payload()`.\n", path="CHANGES.rst") == []
    rst = "Example::\n\n    value = load_payload(raw)\n\nBack to prose.\n"
    assert found(rst, path="docs/api.rst") == [3]


def test_end_to_end_in_the_impact_report_and_bot_comment(tmp_path, monkeypatch):
    from test_signatures import analyse

    from amc import bot, impact

    readme = "# Demo\n\nUse `derive_key_v1(password)` to get a key.\n"
    old = {"app/kdf.py": "def derive_key_v1(password):\n    return password\n\n\ndef keep():\n    return 1\n",
           "README.md": readme}  # fmt: skip
    new = {"app/kdf.py": "def keep():\n    return 1\n", "README.md": readme}
    result = analyse(tmp_path, monkeypatch, old, new)
    assert [(d["name"], [m["line"] for m in d["mentions"]]) for d in result["docs_drift"]] == [("derive_key_v1", [3])]
    assert result["summary"]["docs_drift"] == 1
    assert "DOCS STILL MENTION `derive_key_v1`" in impact.format_text(result)
    assert "📄 **Docs still mention**" in bot.render_comment(result, "https://github.com/o/demo/pull/1", "a" * 40)
