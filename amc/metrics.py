"""Prometheus metrics.

The API serves them at GET /metrics (not under /api, so the production proxy never exposes it publicly);
each `amc-worker` serves its own on WORKER_METRICS_PORT, because indexing happens in those processes.
Labels stay low-cardinality: route *templates* (not raw paths), a fixed set of outcomes, and model names
(only the few configured ones).
"""

import time
from collections.abc import Callable

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from starlette.requests import Request
from starlette.responses import Response

# Latency buckets in seconds: search is milliseconds, answers are seconds, indexing is minutes.
FAST = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)
ANSWER = (0.25, 0.5, 1, 1.5, 2, 3, 5, 8, 13, 20, 30)
JOB = (5, 15, 30, 60, 120, 240, 480, 900, 1800)

HTTP_REQUESTS = Counter("amc_http_requests_total", "HTTP requests", ["method", "route", "status"])
HTTP_LATENCY = Histogram("amc_http_request_seconds", "Time to response headers", ["route"], buckets=FAST)

ASK_FIRST_TOKEN = Histogram("amc_ask_first_token_seconds", "Question received -> first answer word", buckets=ANSWER)
ASK_TOTAL = Histogram("amc_ask_total_seconds", "Question received -> full answer", buckets=ANSWER)
ASK_OUTCOMES = Counter("amc_answers", "Questions answered, by outcome", ["outcome"])  # ok | ai_unavailable | cut_off

LLM_CALLS = Counter(
    "amc_llm_calls_total", "Calls to the LLM provider", ["model", "outcome"]
)  # ok | rate_limited | error

INDEX_JOBS = Counter("amc_index_jobs_total", "Indexing jobs finished, by result", ["status"])  # ready | error
INDEX_SECONDS = Histogram("amc_index_job_seconds", "Indexing job duration", buckets=JOB)
INDEX_PIECES = Histogram(
    "amc_index_pieces", "Code pieces per indexed repo", buckets=(100, 300, 1000, 3000, 10000, 20000)
)

REVIEWS = Counter("amc_impact_reviews_total", "Change-impact analyses", ["source"])  # pr | diff
BOT_RUNS = Counter("amc_bot_runs_total", "PR-bot analyses by result", ["result"])  # done | error | superseded
BOT_EVENTS = Counter("amc_bot_webhooks_total", "GitHub App webhooks by event and response", ["event", "status"])

REPOS_ON_DISK = Gauge("amc_repos_indexed", "Indexed repos on disk")
QUEUE_DEPTH = Gauge("amc_index_queue_depth", "Indexing jobs waiting in the Redis queue (-1 without Redis)")


def route_of(request: Request) -> str:
    """'/api/repos/{rid}/status' rather than the real path: one time series per endpoint, not per repo."""
    route = request.scope.get("route")
    return getattr(route, "path", None) or "unmatched"


async def middleware(request: Request, call_next: Callable):
    if request.url.path == "/metrics":
        return await call_next(request)
    start = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        route = route_of(request)
        HTTP_REQUESTS.labels(request.method, route, str(status)).inc()
        HTTP_LATENCY.labels(route).observe(time.perf_counter() - start)


def refresh_gauges(registry) -> None:
    """Values that are cheapest to read at scrape time."""
    from .config import settings

    REPOS_ON_DISK.set(len(registry.list()))
    if settings.redis_url:
        try:
            from .worker import queue

            QUEUE_DEPTH.set(queue().count)
        except Exception:
            QUEUE_DEPTH.set(-1)
    else:
        QUEUE_DEPTH.set(-1)


def metrics_response(registry) -> Response:
    refresh_gauges(registry)
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
