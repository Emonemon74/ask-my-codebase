"""Graph-RAG expansion: who gets the reserved places, and what is never added."""

import numpy as np
import pytest

import amc.index as index_mod
from amc.chunker import chunk_file
from amc.index import Hit, RepoIndex
from amc.retrieval import expand_with_graph

FILES = {
    "app/core.py": (
        "def load_config(path):\n    return parse_config(path)\n\n\n"
        "def parse_config(text):\n    return validate_config(text)\n\n\n"
        "def validate_config(text):\n    return text\n\n\n"
        "def unrelated_helper():\n    return 0\n\n\n"
        "def other_thing():\n    return 1\n"
    ),
    "tests/test_core.py": "from app.core import load_config\n\n\ndef test_load():\n    load_config('x')\n",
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


def hits_for(idx, *names: str) -> list[Hit]:
    by = {c.name: c for c in idx.chunks}
    return [Hit(by[n], 1.0 - i / 10, i, None) for i, n in enumerate(names)]


def names(hits) -> list[str]:
    return [h.chunk.name for h in hits]


def test_reserved_places_go_to_the_seeds_neighbours(idx):
    first = hits_for(idx, "load_config", "unrelated_helper", "other_thing")
    out = expand_with_graph(idx, first, k=3, seeds=1, decay=0.9, slots=1)
    assert names(out)[:3] == ["load_config", "unrelated_helper", "parse_config"]  # the callee took the last place


def test_a_neighbour_already_found_is_never_pushed_out(idx):
    # parse_config is both a search hit (last place) and load_config's callee: it keeps its place
    first = hits_for(idx, "load_config", "unrelated_helper", "parse_config")
    out = expand_with_graph(idx, first, k=3, seeds=2, decay=0.9, slots=1)
    assert names(out)[:3] == ["load_config", "unrelated_helper", "parse_config"]


def test_tests_are_added_only_when_the_question_mentions_them(idx):
    first = hits_for(idx, "load_config", "other_thing")
    assert "test_load" not in names(expand_with_graph(idx, first, 2, 1, 0.9, "how is config loaded?", slots=1))
    assert "test_load" in names(expand_with_graph(idx, first, 3, 1, 0.9, "which tests cover loading?", slots=2))


def test_score_mode_keeps_k_and_off_by_default(idx):
    from amc.config import settings
    from amc.retrieval import retrieve

    first = hits_for(idx, "load_config", "unrelated_helper", "other_thing")
    assert len(expand_with_graph(idx, first, k=3, seeds=1, decay=0.95)) == 3  # competes on score, k stays k
    assert settings.graph_expand == 0  # measured as not proven on held-out questions: off unless enabled
    assert len(retrieve(idx, "config", k=3).hits) == 3
