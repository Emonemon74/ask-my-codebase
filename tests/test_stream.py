"""The streaming endpoint, with search and the AI replaced by fakes."""

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import amc.api as api
from amc import llm

META = {"id": "o__r__abc", "slug": "o/r", "sha": "abc"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(api, "_prepare", lambda body: (SimpleNamespace(meta=META), [], [{"symbol": "x"}], []))
    api.limiter.clear()
    return TestClient(api.app)


def events(resp):
    out = []
    for block in resp.text.strip().split("\n\n"):
        lines = dict(ln.split(": ", 1) for ln in block.split("\n"))
        out.append((lines["event"], json.loads(lines["data"])))
    return out


def ask(client):
    return client.post("/api/ask/stream", json={"repo": "o/r", "question": "how?"})


def test_streams_meta_then_tokens_then_done(client, monkeypatch):
    monkeypatch.setattr(llm, "stream_chat", lambda msgs, **kw: iter(["It uses ", "`f` 【1】", "."]))
    r = ask(client)
    assert r.headers["content-type"].startswith("text/event-stream")
    ev = events(r)
    assert [e for e, _ in ev] == ["meta", "token", "token", "token", "done"]
    assert ev[0][1]["graph"] == [{"symbol": "x"}] and ev[0][1]["sources"] == []
    done = ev[-1][1]
    assert done["answer"] == "It uses `f` [1]."  # citations normalised in the final answer
    assert done["first_token_ms"] is not None and done["total_ms"] >= done["first_token_ms"]


def test_ai_down_before_first_token(client, monkeypatch):
    def down(msgs, **kw):
        raise llm.LLMUnavailable("The AI is busy right now (RateLimitError); showing search results only.")
        yield  # pragma: no cover - makes this a generator

    monkeypatch.setattr(llm, "stream_chat", down)
    ev = events(ask(client))
    assert [e for e, _ in ev] == ["meta", "error"]
    assert "busy" in ev[1][1]["notice"] and "partial" not in ev[1][1]


def test_cut_off_mid_answer_keeps_partial(client, monkeypatch):
    def flaky(msgs, **kw):
        yield "Half an "
        raise llm.LLMInterrupted("The answer was cut off (ReadTimeout).")

    monkeypatch.setattr(llm, "stream_chat", flaky)
    ev = events(ask(client))
    assert [e for e, _ in ev] == ["meta", "token", "error", "done"]
    assert ev[2][1]["partial"] is True
    assert ev[3][1]["answer"] == "Half an "


def test_rate_limit_applies(client, monkeypatch):
    monkeypatch.setattr(llm, "stream_chat", lambda msgs, **kw: iter(["ok"]))
    monkeypatch.setitem(api.LIMITS, "ask", (2, 600))
    assert ask(client).status_code == 200
    assert ask(client).status_code == 200
    assert ask(client).status_code == 429


# ---- model fallback on rate limits -------------------------------------------
class RateLimitError(Exception):  # same class name the OpenAI SDK raises
    pass


class BadRequestError(Exception):
    pass


class FakeStream(list):
    def close(self):
        pass


def fake_openai(behaviour):
    """behaviour: model name -> exception to raise, or text to return."""
    calls = []

    class Completions:
        def create(self, model, **kw):
            calls.append(model)
            outcome = behaviour[model]
            if isinstance(outcome, Exception):
                raise outcome
            if kw.get("stream"):
                return FakeStream([SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=outcome))])])
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=outcome))])

    class Client:
        def __init__(self, **kw):
            self.chat = SimpleNamespace(completions=Completions())

    return Client, calls


@pytest.fixture
def models(monkeypatch):
    from amc.config import settings

    monkeypatch.setattr(settings, "llm_api_key", "k")
    monkeypatch.setattr(settings, "llm_model", "big")
    monkeypatch.setattr(settings, "llm_fallback_models", "mid, small")
    monkeypatch.setattr(settings, "llm_tokens_per_minute", 0)
    return settings


def test_chat_falls_back_when_the_main_model_is_rate_limited(models, monkeypatch):
    client, calls = fake_openai({"big": RateLimitError("daily limit"), "mid": "answer from mid", "small": "x"})
    monkeypatch.setattr(llm, "OpenAI", client)
    info = {}
    assert llm.chat([{"role": "user", "content": "q"}], info=info) == "answer from mid"
    assert calls == ["big", "mid"] and info["model"] == "mid"


def test_other_errors_do_not_fall_back(models, monkeypatch):
    client, calls = fake_openai({"big": BadRequestError("bad json"), "mid": "never", "small": "never"})
    monkeypatch.setattr(llm, "OpenAI", client)
    with pytest.raises(llm.LLMUnavailable, match="BadRequestError"):
        llm.chat([{"role": "user", "content": "q"}])
    assert calls == ["big"]


def test_all_rate_limited_is_a_clear_busy_message(models, monkeypatch):
    client, calls = fake_openai({m: RateLimitError("limit") for m in ("big", "mid", "small")})
    monkeypatch.setattr(llm, "OpenAI", client)
    with pytest.raises(llm.LLMUnavailable, match="busy"):
        llm.chat([{"role": "user", "content": "q"}])
    assert calls == ["big", "mid", "small"]


def test_an_explicit_model_is_used_alone(models, monkeypatch):
    client, calls = fake_openai({"judge": RateLimitError("limit"), "big": "x", "mid": "x", "small": "x"})
    monkeypatch.setattr(llm, "OpenAI", client)
    with pytest.raises(llm.LLMUnavailable):
        llm.chat([{"role": "user", "content": "q"}], model="judge")
    assert calls == ["judge"]


def test_streaming_falls_back_and_reports_the_model(models, monkeypatch):
    client, calls = fake_openai({"big": RateLimitError("limit"), "mid": RateLimitError("limit"), "small": "hi"})
    monkeypatch.setattr(llm, "OpenAI", client)
    info = {}
    assert "".join(llm.stream_chat([{"role": "user", "content": "q"}], info=info)) == "hi"
    assert info["model"] == "small" and calls == ["big", "mid", "small"]


def test_info_is_per_call_and_the_client_is_reused(models, monkeypatch):
    import threading

    made = []

    class SlowFirst:
        def __init__(self, **kw):
            made.append(1)
            self.chat = SimpleNamespace(completions=self)

        def create(self, model, messages, **kw):
            if messages[0]["content"] == "slow":
                threading.Event().wait(0.05)
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=messages[0]["content"]))])

    monkeypatch.setattr(llm, "OpenAI", SlowFirst)
    infos = [{}, {}]
    t = threading.Thread(target=lambda: llm.chat([{"role": "user", "content": "slow"}], info=infos[0]))
    t.start()
    llm.chat([{"role": "user", "content": "fast"}], info=infos[1])
    t.join()
    assert infos[0]["ms"] >= 50 > infos[1]["ms"]  # each caller sees its own timing, not the other's
    assert len(made) == 1  # one client for both calls


def test_citations_in_the_models_own_format_are_normalised_without_doubling():
    from amc.llm import fix_citations

    assert fix_citations("Commands are objects [8]【8†L39-L52】 and groups 【7】.") == (
        "Commands are objects [8] and groups [7]."
    )
    assert fix_citations("both [2]【3†L1】") == "both [2][3]"  # different numbers are both kept
