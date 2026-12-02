"""Redis mode: shared job status, shared rate limits, and indexing through an RQ queue and worker (fakeredis)."""

import time

import fakeredis
import numpy as np
import pytest
from rq import SimpleWorker

import amc.index as index_mod
import amc.registry as registry_mod
from amc import jobs, ratelimit, worker
from amc.config import settings
from amc.jobs import Job, RedisJobStore
from amc.registry import Registry

SHA = "a" * 40
URL = f"https://github.com/o/demo/tree/{SHA}"  # a full commit hash: no GitHub lookup needed
RID = f"o__demo__{SHA[:12]}"


@pytest.fixture
def redis(monkeypatch):
    conn = fakeredis.FakeRedis()
    monkeypatch.setattr(settings, "redis_url", "redis://fake")
    monkeypatch.setattr(jobs, "redis_conn", lambda: conn)
    monkeypatch.setattr(ratelimit, "redis_conn", lambda: conn)
    return conn


@pytest.fixture
def fake_repo(monkeypatch):
    monkeypatch.setattr(index_mod, "embed", lambda texts, query=False: np.ones((len(texts), 4), dtype="float32") / 2)
    downloads = []

    def download(repo, sha, client):
        downloads.append(sha)
        return {"app/x.py": "def helper_fn():\n    return 1\n\n\ndef main_fn():\n    return helper_fn()\n"}

    monkeypatch.setattr(registry_mod, "download_files", download)
    return downloads


# ---- job status shared between processes ------------------------------------------------
def test_redis_job_store_roundtrip_and_delete(redis):
    store = RedisJobStore(redis)
    store.save(Job(RID, "o/demo", "embedding", done=3, total=9))
    other_process = RedisJobStore(redis)
    got = other_process.get(RID)
    assert got is not None and (got.status, got.done, got.total) == ("embedding", 3, 9)
    store.delete(RID)
    assert other_process.get(RID) is None


def test_a_job_whose_worker_died_becomes_restartable(redis, monkeypatch):
    store = RedisJobStore(redis)
    store.save(Job(RID, "o/demo", "embedding"))
    later = time.time() + jobs.STALE_SECONDS + 5
    monkeypatch.setattr(jobs.time, "time", lambda: later)  # no progress saved for > STALE_SECONDS
    job = store.get(RID)
    assert job is not None and job.status == "error" and "stopped unexpectedly" in job.message


# ---- rate limits shared between API processes -------------------------------------------
def test_redis_rate_limit_is_shared_and_refusals_are_not_counted(redis):
    api_1, api_2 = ratelimit.RedisLimiter(redis), ratelimit.RedisLimiter(redis)
    assert api_1.allow("ask", "1.2.3.4", 3, 60)
    assert api_2.allow("ask", "1.2.3.4", 3, 60)
    assert api_1.allow("ask", "1.2.3.4", 3, 60)
    assert not api_2.allow("ask", "1.2.3.4", 3, 60)  # the 4th request, on the other process
    assert not api_1.allow("ask", "1.2.3.4", 3, 60)
    assert redis.zcard("amc:rl:ask:1.2.3.4") == 3  # refused requests didn't use up more of the window
    assert api_1.allow("ask", "5.6.7.8", 3, 60)  # other visitors are separate


def test_make_limiter_and_store_follow_the_setting(redis, monkeypatch):
    assert isinstance(ratelimit.make_limiter(), ratelimit.RedisLimiter)
    assert isinstance(jobs.make_store(), RedisJobStore)
    monkeypatch.setattr(settings, "redis_url", "")
    assert isinstance(ratelimit.make_limiter(), ratelimit.MemoryLimiter)
    assert isinstance(jobs.make_store(), jobs.MemoryJobStore)


# ---- queue -> worker -> index --------------------------------------------------------------
def test_api_enqueues_and_a_worker_indexes(redis, fake_repo, tmp_path, monkeypatch):
    api_side = Registry(tmp_path)  # the API process
    worker_side = Registry(tmp_path)  # a worker process sharing the data folder
    monkeypatch.setattr(worker, "_registry", lambda: worker_side)

    job = api_side.start(URL)
    assert job.status == "queued" and worker.queue().count == 1
    assert api_side.start(URL).status == "queued" and worker.queue().count == 1  # no duplicate job

    SimpleWorker([worker.queue()], connection=redis).work(burst=True)  # run what's queued, then stop

    done = api_side.job(RID)
    assert done is not None and done.status == "ready" and done.total > 0, done
    assert api_side.get(RID).meta["slug"] == "o/demo"  # the API reads the index the worker wrote
    assert fake_repo == [SHA]
    assert api_side.start(URL).message == "Already indexed"


def test_a_failed_job_can_be_queued_again(redis, fake_repo, tmp_path, monkeypatch):
    reg = Registry(tmp_path)
    reg.jobs.save(Job(RID, "o/demo", "error", "boom"))
    assert reg.start(URL).status == "queued" and worker.queue().count == 1


def test_without_redis_jobs_still_run_in_threads(fake_repo, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "redis_url", "")
    reg = Registry(tmp_path)
    job = reg.start(URL, background=False)
    assert job.status == "ready" and isinstance(reg.jobs, jobs.MemoryJobStore)


def test_api_drops_a_cached_index_that_was_evicted_on_disk(fake_repo, tmp_path, monkeypatch):
    import shutil

    monkeypatch.setattr(settings, "redis_url", "")
    reg = Registry(tmp_path)
    reg.start(URL, background=False)
    assert reg.get(RID)  # now cached in memory
    shutil.rmtree(tmp_path / "repos" / RID)  # e.g. a worker evicted it to stay under MAX_REPOS
    with pytest.raises(KeyError):
        reg.get(RID)
