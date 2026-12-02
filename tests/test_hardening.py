"""Protections for running as a public demo."""

import json
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

import amc.api as api
import amc.index as index_mod
from amc import callgraph, overview
from amc.chunker import chunk_file
from amc.config import settings
from amc.index import RepoIndex
from amc.registry import Job, Registry


def req(xff=None, host="10.0.0.9"):
    headers = {"x-forwarded-for": xff} if xff else {}
    return SimpleNamespace(headers=headers, client=SimpleNamespace(host=host))


# ---- rate limiting can't be dodged with a fake X-Forwarded-For -----------
def test_client_ip_ignores_header_without_trusted_proxy(monkeypatch):
    monkeypatch.setattr(settings, "trusted_proxies", 0)
    assert api.client_ip(req("1.2.3.4")) == "10.0.0.9"


def test_client_ip_takes_hop_added_by_our_proxy(monkeypatch):
    monkeypatch.setattr(settings, "trusted_proxies", 1)
    # The visitor sent "6.6.6.6" themselves; our proxy appended their real address 203.0.113.7.
    assert api.client_ip(req("6.6.6.6, 203.0.113.7")) == "203.0.113.7"
    assert api.client_ip(req("203.0.113.7")) == "203.0.113.7"
    assert api.client_ip(req(None)) == "10.0.0.9"


def test_spoofed_headers_share_one_limit(monkeypatch):
    monkeypatch.setattr(settings, "trusted_proxies", 1)
    monkeypatch.setitem(api.LIMITS, "ask", (3, 600))
    api.limiter.clear()
    for fake in ("1.1.1.1", "2.2.2.2", "3.3.3.3"):
        api.limit(req(f"{fake}, 203.0.113.7"), "ask")
    with pytest.raises(api.HTTPException) as e:
        api.limit(req("4.4.4.4, 203.0.113.7"), "ask")
    assert e.value.status_code == 429


# ---- disk stays bounded --------------------------------------------------
def fake_repo(root, rid, age):
    d = root / "repos" / rid
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({"id": rid, "slug": "o/" + rid, "sha": "x"}))
    t = time.time() - age
    import os

    os.utime(d / "meta.json", (t, t))


def test_oldest_repos_evicted_beyond_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "max_repos", 2)
    reg = Registry(tmp_path)
    for i, age in enumerate([300, 200, 100, 0]):
        fake_repo(tmp_path, f"r{i}", age)
    reg._evict(keep="r0")  # r0 is oldest but was just built: never delete it
    left = sorted(p.name for p in (tmp_path / "repos").iterdir())
    assert left == ["r0", "r2", "r3"]


# ---- only N indexing jobs at once -------------------------------------
def test_jobs_wait_for_a_free_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "max_parallel_jobs", 1)
    reg = Registry(tmp_path)
    running, peak, lock = 0, 0, threading.Lock()

    def slow_job(*a):
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.05)
        with lock:
            running -= 1

    monkeypatch.setattr(reg, "_run_job", slow_job)
    threads = [threading.Thread(target=reg._run, args=(Job(f"j{i}", "o/r"), None, "", "")) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak == 1


# ---- cached call graphs / tours are rebuilt when the logic version changes ----
@pytest.fixture
def idx(tmp_path, monkeypatch):
    monkeypatch.setattr(index_mod, "embed", lambda texts, query=False: np.ones((len(texts), 4), dtype="float32") / 2)
    src = {"a.py": "def helper_fn():\n    return 1\n\n\ndef main_fn():\n    return helper_fn()\n"}
    folder = tmp_path / "o__r__abc"
    (folder / "files").mkdir(parents=True)
    (folder / "files" / "a.py").write_text(src["a.py"])
    chunks = [c for p, s in src.items() for c in chunk_file(p, s)]
    return RepoIndex.build(folder, chunks, {"id": "o__r__abc", "slug": "o/r", "sha": "abc"})


def test_stale_callgraph_cache_is_rebuilt(idx):
    (idx.folder / "callgraph.json").write_text(json.dumps({"nodes": [], "edges": []}))  # old format, no version
    g = callgraph.get_graph(idx)
    assert any(g.nodes[e.dst].name == "helper_fn" for e in g.edges)
    assert json.loads((idx.folder / "callgraph.json").read_text())["version"] == callgraph.VERSION


def test_stale_tour_cache_is_regenerated(idx, monkeypatch):
    (idx.folder / "overview.json").write_text(json.dumps({"tour": {"summary": "OLD"}}))
    monkeypatch.setattr(overview.llm, "chat", lambda *a, **k: json.dumps({"summary": "NEW", "start_here": []}))
    assert overview.get_overview(idx)["tour"]["summary"] == "NEW"


# ---- only a few indexes stay in memory --------------------------------
def test_loaded_indexes_are_an_lru(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "max_loaded_indexes", 4)
    monkeypatch.setattr(index_mod, "embed", lambda texts, query=False: np.ones((len(texts), 4), dtype="float32") / 2)
    reg = Registry(tmp_path)
    for i in range(5):
        folder = tmp_path / "repos" / f"r{i}"
        chunks = chunk_file("a.py", "def fn_a():\n    return 1\n")
        RepoIndex.build(
            folder, chunks, {"id": f"r{i}", "slug": f"o/r{i}", "sha": "x", "embed_model": settings.embed_model}
        )
    for i in range(5):
        reg.get(f"r{i}")
    assert list(reg._indexes) == ["r1", "r2", "r3", "r4"]  # r0 was least recently used
    reg.get("r1")  # touching r1 makes r2 the next to go
    reg.get("r0")
    assert list(reg._indexes) == ["r3", "r4", "r1", "r0"]
    assert reg.get("r2").meta["id"] == "r2"  # evicted ones simply reload from disk
