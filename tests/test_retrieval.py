import make_questions
import numpy as np
import pytest
import run_eval

from amc import llm, rerank, retrieval, rewrite
from amc.chunker import Chunk
from amc.config import settings
from amc.index import Hit


def hit(name, rank=0):
    return Hit(Chunk("a.py", 1, 5, "function", name, f"def {name}(): pass"), 1.0 - rank / 100, None, None)


class FakeIndex:
    """search() returns canned rankings by query text."""

    def __init__(self, table):
        self.table, self.calls = table, []

    def search(self, q, k=8, **kw):
        self.calls.append(q)
        return self.table[q][:k]


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "rewrite_cache", str(tmp_path / "rw.json"))
    rewrite._loaded_from = None
    rewrite._mem.clear()


# ---- rewrite ----------------------------------------------------------------
def test_rewrite_skips_questions_that_name_code(cache, monkeypatch):
    monkeypatch.setattr(llm, "chat", lambda *a, **k: pytest.fail("AI must not be called"))
    assert rewrite.rewrite("where is get_current_user used") == ("", 0.0)


def test_rewrite_calls_ai_once_then_uses_the_cache(cache, monkeypatch):
    calls = []
    monkeypatch.setattr(llm, "chat", lambda msgs, **k: calls.append(1) or "settings, BaseSettings `env_file` config")
    text, ms = rewrite.rewrite("where are env settings loaded")
    assert text == "settings BaseSettings env_file config" and ms >= 0
    rewrite._mem.clear()  # simulate a new process: must come back from the JSON file
    rewrite._loaded_from = None
    again, ms2 = rewrite.rewrite("where are env settings loaded")
    assert again == text and len(calls) == 1 and ms2 == round(ms)  # recorded latency is replayed


def test_rewrite_offline_and_ai_down(cache, monkeypatch):
    assert rewrite.rewrite("how are users stored", allow_llm=False) == ("", 0.0)

    def down(*a, **k):
        raise llm.LLMUnavailable("busy")

    monkeypatch.setattr(llm, "chat", down)
    assert rewrite.rewrite("how are users stored") == ("", 0.0)


# ---- retrieve: fusion and reranking ----------------------------------------------------
def test_baseline_is_a_plain_search():
    idx = FakeIndex({"q": [hit("a"), hit("b"), hit("c")]})
    r = retrieval.retrieve(idx, "q", k=2, rewrite=False, rerank_model="")  # type: ignore[arg-type]
    assert [h.chunk.name for h in r.hits] == ["a", "b"] and idx.calls == ["q"]


def test_rewrite_adds_a_second_search_and_fuses(cache, monkeypatch):
    monkeypatch.setattr(llm, "chat", lambda *a, **k: "settings env")
    a, b, c, d = hit("a"), hit("b"), hit("c"), hit("d")
    idx = FakeIndex({"how are config values read": [a, b, c], "settings env": [d, c, b]})
    r = retrieval.retrieve(idx, "how are config values read", k=3, rewrite=True, rerank_model="")  # type: ignore[arg-type]
    names = [h.chunk.name for h in r.hits]
    assert idx.calls == ["how are config values read", "settings env"]
    assert names[0] in ("b", "c")  # found by both lists, so it outranks single-list hits
    assert set(names) <= {"a", "b", "c", "d"} and r.rewritten == "settings env" and "rewrite" in r.ms


def test_rerank_reorders_only_the_top_n(monkeypatch):
    hits = [hit(n) for n in "abcde"]

    class FakeModel:
        def rerank(self, q, docs):
            return [0.1, 0.9, 0.5][: len(docs)]  # prefers b, then c, then a

    monkeypatch.setattr(rerank, "get_model", lambda name: FakeModel())
    out = rerank.rerank("q", hits, "any-model", top_n=3)
    assert [h.chunk.name for h in out] == ["b", "c", "a", "d", "e"]  # d, e untouched and still last


def test_rerank_with_one_hit_is_a_noop():
    hits = [hit("a")]
    assert rerank.rerank("q", hits, "m", 5) is hits


# ---- evaluation helpers ------------------------------------------------------
def test_gold_rank_matches_methods_by_short_name_and_path():
    hits = [Hit(Chunk("x/y.py", 1, 2, "method", "Cls.run", ""), 0, None, None)]
    assert run_eval.gold_rank(hits, {"path": "x/y.py", "symbol": "run"}) == 1
    assert run_eval.gold_rank(hits, {"path": "x/y.py", "symbol": "Cls.run"}) == 1
    assert run_eval.gold_rank(hits, {"path": "other.py", "symbol": "run"}) is None


def test_score_single_and_multi():
    hits = [hit("a"), hit("b"), hit("c")]
    single = {"type": "single", "gold": [{"path": "a.py", "symbol": "b"}]}
    assert run_eval.score(single, hits) == {"r1": 0.0, "r5": 1.0, "mrr": 0.5}
    multi = {"type": "multi", "gold": [{"path": "a.py", "symbol": "a"}, {"path": "a.py", "symbol": "zzz"}]}
    assert run_eval.score(multi, hits) == {"all8": 0.0, "cover8": 0.5}


def test_bootstrap_says_noise_for_equal_and_better_for_a_clear_gain():
    rng = np.random.default_rng(0)
    base = (rng.random(80) < 0.6).astype(float)
    d, lo, hi = run_eval.bootstrap_diff(base, base.copy())
    assert d == 0 and lo <= 0 <= hi
    better = np.maximum(base, (rng.random(80) < 0.5).astype(float))  # fixes about half the misses
    d, lo, hi = run_eval.bootstrap_diff(base, better)
    assert d > 0.1 and lo > 0


def test_parse_config():
    assert run_eval.parse_config("baseline")["rerank_model"] == ""
    c = run_eval.parse_config("both=jina-tiny:10")
    assert c["rewrite"] and c["rerank_model"].endswith("tiny-en") and c["rerank_top"] == 10
    with pytest.raises(SystemExit):
        run_eval.parse_config("nonsense")


# ---- question generator helpers ---------------------------------------------------
def test_leak_detection_rejects_questions_that_contain_the_name():
    assert make_questions.leaks_name("what does get_password_hash do", "get_password_hash")
    assert make_questions.leaks_name("how do I hash a password with a salt", "salted_password_hash") is False
    assert make_questions.leaks_name("create access token for password", "create_access_token_password")
    assert not make_questions.leaks_name(
        "how are passwords stored safely", "get_password_hash"
    )  # natural wording is fine


def test_split_is_deterministic_and_balanced():
    qs = [f"question number {i}" for i in range(400)]
    assert [make_questions.split_of(q) for q in qs] == [make_questions.split_of(q) for q in qs]
    dev = sum(make_questions.split_of(q) == "dev" for q in qs)
    assert 150 < dev < 250


def test_token_pacer_waits_when_the_minute_budget_is_used(monkeypatch):
    clock = {"t": 1000.0}
    slept = []
    monkeypatch.setattr(llm.time, "monotonic", lambda: clock["t"])

    def fake_sleep(s):
        slept.append(s)
        clock["t"] += s

    monkeypatch.setattr(llm.time, "sleep", fake_sleep)
    p = llm.TokenPacer()
    assert p.wait(5000, 7000) == 0  # fits
    clock["t"] += 10
    assert p.wait(1500, 7000) == 0  # 6500 used, still fits
    waited = p.wait(1000, 7000)  # 7500 > 7000: must wait until the first call leaves the window
    assert slept and 49 < waited < 51
    assert p.wait(9000, 7000) >= 0  # a single call bigger than the budget still goes (alone)


def test_estimate_tokens():
    assert llm.estimate_tokens([{"role": "user", "content": "x" * 350}], 100) == 200


def test_rerank_fuse_blends_with_the_original_order(monkeypatch):
    hits = [hit(n) for n in "abcd"]

    class Reverse:
        def rerank(self, q, docs):
            return [0.1, 0.2, 0.3, 0.4][: len(docs)]  # reranker alone would give d, c, b, a

    monkeypatch.setattr(rerank, "get_model", lambda name: Reverse())
    replaced = [h.chunk.name for h in rerank.rerank("q", hits, "m", 4)]
    fused = [h.chunk.name for h in rerank.rerank("q", hits, "m", 4, fuse=True)]
    assert replaced == ["d", "c", "b", "a"]
    assert fused != replaced and set(fused) == set("abcd")  # a full disagreement ties into a blend, not a flip
