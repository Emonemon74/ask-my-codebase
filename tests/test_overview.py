import json

import numpy as np
import pytest

import amc.index as index_mod
from amc import llm, overview
from amc.chunker import chunk_file
from amc.index import RepoIndex

SRC = {
    "README.md": "# Shop\nA tiny shop API.\n",
    "pyproject.toml": '[project]\nname = "shop"\ndependencies = ["fastapi"]\n',
    "shop/main.py": "from shop.auth import check_token\nfrom shop.db import get_session\n\ndef main():\n    check_token()\n    get_session()\n",
    "shop/auth.py": "from shop.db import get_session\n\ndef check_token(t):\n    '''validate'''\n    return get_session()\n",
    "shop/db.py": "def get_session():\n    '''db'''\n    return 1\n",
    "shop/items.py": "from shop.db import get_session\n\ndef list_items():\n    return get_session()\n",
    "tests/test_db.py": "from shop.db import get_session\n\ndef test_it():\n    get_session()\n",
    "docs/guide.md": "check_token get_session list_items everywhere\n",
    "shop/components/ui/button.tsx": "export function FancyButton() { return 1 }\n",
}


@pytest.fixture
def idx(tmp_path, monkeypatch):
    monkeypatch.setattr(index_mod, "embed", lambda texts, query=False: np.ones((len(texts), 4), dtype="float32") / 2)
    folder = tmp_path / "o__shop__abc"
    for p, t in SRC.items():
        f = folder / "files" / p
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(t)
    chunks = [c for p, t in SRC.items() for c in chunk_file(p, t)]
    return RepoIndex.build(folder, chunks, {"id": "o__shop__abc", "slug": "o/shop", "sha": "abc123"})


def test_ranking_counts_only_real_code_users(idx):
    ranked = {p: s for p, s, _ in overview.rank_files(idx, overview._files(idx))}
    # get_session is used by main, auth, items (3 source files); the test file and the doc don't count.
    assert ranked["shop/db.py"] == 3
    assert ranked["shop/auth.py"] == 1  # check_token used by main.py only
    assert "tests/test_db.py" not in ranked and "docs/guide.md" not in ranked
    order = [p for p, _, _ in overview.rank_files(idx, overview._files(idx))]
    assert order[0] in ("shop/main.py", "shop/db.py")  # entry-point bonus vs most-used


def test_facts(idx):
    f = overview.gather_facts(idx)
    assert f["readme"].startswith("# Shop")
    assert "shop/main.py" in f["entry_points"]
    assert "pyproject.toml" in f["manifests"]
    assert "shop/  (" in f["tree"]


def test_validate_drops_made_up_paths(idx):
    paths = set(overview._files(idx))
    tour = {
        "summary": "A shop.",
        "stack": ["Python"],
        "flow": ["a"],
        "questions": ["q"],
        "parts": [{"path": "shop/", "purpose": "code"}, {"path": "src/fake/", "purpose": "nope"}],
        "start_here": [
            {"path": "shop/db.py", "why": "db"},
            {"path": "./shop/auth.py", "why": "auth"},
            {"path": "shop/payments.py", "why": "invented"},
            "not a dict",
        ],
    }
    clean, dropped = overview.validate(tour, paths)
    assert [p["path"] for p in clean["start_here"]] == ["shop/db.py", "shop/auth.py"]
    assert [p["path"] for p in clean["parts"]] == ["shop/"]
    assert dropped == 2


def test_get_overview_caches_and_links(idx, monkeypatch):
    calls = []

    def fake_chat(msgs, max_tokens=0, json_mode=False):
        calls.append(msgs)
        return json.dumps(
            {
                "summary": "A tiny shop API.",
                "stack": ["FastAPI"],
                "parts": [{"path": "shop/", "purpose": "app"}],
                "flow": ["request comes in"],
                "start_here": [{"path": "shop/main.py", "why": "entry"}],
                "questions": ["How are tokens checked?"],
            }
        )

    monkeypatch.setattr(llm, "chat", fake_chat)
    o = overview.get_overview(idx)
    assert o["notice"] is None and o["dropped_paths"] == 0
    assert o["tour"]["start_here"][0]["url"] == "https://github.com/o/shop/blob/abc123/shop/main.py"
    assert o["tour"]["parts"][0]["url"] == "https://github.com/o/shop/tree/abc123/shop"
    assert "## Key files" in calls[0][1]["content"]
    overview.get_overview(idx)
    assert len(calls) == 1  # second call served from cache


def test_fallback_when_ai_unavailable_is_not_cached(idx, monkeypatch):
    def down(*a, **k):
        raise llm.LLMUnavailable("The AI is busy right now (RateLimitError); showing search results only.")

    monkeypatch.setattr(llm, "chat", down)
    o = overview.get_overview(idx)
    assert "basic map" in o["notice"]
    assert o["tour"]["start_here"] and o["tour"]["start_here"][0]["path"].startswith("shop/")
    assert not (idx.folder / "overview.json").exists()
