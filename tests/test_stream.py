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
    api._hits.clear()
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
    monkeypatch.setattr(llm, "stream_chat", lambda msgs: iter(["It uses ", "`f` 【1】", "."]))
    r = ask(client)
    assert r.headers["content-type"].startswith("text/event-stream")
    ev = events(r)
    assert [e for e, _ in ev] == ["meta", "token", "token", "token", "done"]
    assert ev[0][1]["graph"] == [{"symbol": "x"}] and ev[0][1]["sources"] == []
    done = ev[-1][1]
    assert done["answer"] == "It uses `f` [1]."  # citations normalised in the final answer
    assert done["first_token_ms"] is not None and done["total_ms"] >= done["first_token_ms"]


def test_ai_down_before_first_token(client, monkeypatch):
    def down(msgs):
        raise llm.LLMUnavailable("The AI is busy right now (RateLimitError); showing search results only.")
        yield  # pragma: no cover - makes this a generator

    monkeypatch.setattr(llm, "stream_chat", down)
    ev = events(ask(client))
    assert [e for e, _ in ev] == ["meta", "error"]
    assert "busy" in ev[1][1]["notice"] and "partial" not in ev[1][1]


def test_cut_off_mid_answer_keeps_partial(client, monkeypatch):
    def flaky(msgs):
        yield "Half an "
        raise llm.LLMInterrupted("The answer was cut off (ReadTimeout).")

    monkeypatch.setattr(llm, "stream_chat", flaky)
    ev = events(ask(client))
    assert [e for e, _ in ev] == ["meta", "token", "error", "done"]
    assert ev[2][1]["partial"] is True
    assert ev[3][1]["answer"] == "Half an "


def test_rate_limit_applies(client, monkeypatch):
    monkeypatch.setattr(llm, "stream_chat", lambda msgs: iter(["ok"]))
    monkeypatch.setitem(api.LIMITS, "ask", (2, 600))
    assert ask(client).status_code == 200
    assert ask(client).status_code == 200
    assert ask(client).status_code == 429
