"""Indexing workers (used when REDIS_URL is set).

The API puts an indexing job on the Redis queue; any number of `amc-worker` processes take jobs and index.
Status/progress goes to Redis (amc.jobs), so the API's /status shows it. Workers share the data folder with the API
(same machine or a shared volume).

    REDIS_URL=redis://127.0.0.1:6379/0 uv run amc-worker

SimpleWorker runs each job in the worker process instead of forking a child per job: the embedding model stays
loaded between jobs, and forking a process that has native libraries loaded is unsafe on macOS.
"""

from functools import cache

from .fetch import RepoRef

QUEUE = "amc-index"
JOB_TIMEOUT = 1800  # seconds; the largest allowed repo indexes in a few minutes


@cache
def _registry():
    from .registry import Registry

    return Registry()


def index_job(rid: str, owner: str, name: str, sha: str, ref: str) -> str:
    """Runs inside a worker: index one commit, reporting progress through the shared job store."""
    reg = _registry()
    job = reg.jobs.get(rid)
    if job is None or job.status == "ready":
        from .jobs import Job

        job = Job(rid, f"{owner}/{name}")
    reg._run(job, RepoRef(owner, name, ref), sha, ref)
    return job.status


def queue():
    from rq import Queue

    from .jobs import redis_conn

    return Queue(QUEUE, connection=redis_conn())


def main() -> None:
    from rq import SimpleWorker

    from .config import settings
    from .jobs import redis_conn

    if not settings.redis_url:
        raise SystemExit("Set REDIS_URL (e.g. redis://127.0.0.1:6379/0) to run a worker.")
    if settings.worker_metrics_port:
        from prometheus_client import start_http_server

        start_http_server(settings.worker_metrics_port)  # indexing metrics for Prometheus
    SimpleWorker([queue()], connection=redis_conn()).work(with_scheduler=False)


if __name__ == "__main__":
    main()
