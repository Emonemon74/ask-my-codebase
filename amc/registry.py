"""Keeps track of indexed repos and background indexing jobs."""

import json
import shutil
import threading
import time
import traceback
from collections import OrderedDict
from pathlib import Path

import httpx

from . import metrics
from .chunker import chunk_file
from .config import settings
from .fetch import FetchError, RepoRef, download_files, parse_github_url, resolve_commit
from .index import RepoIndex
from .jobs import ACTIVE, Job, make_store

__all__ = ["Job", "Registry", "blob_url", "repo_id"]


def repo_id(repo: RepoRef, sha: str) -> str:
    return f"{repo.owner}__{repo.name}__{sha[:12]}".lower()


class Registry:
    def __init__(self, root: Path | None = None):
        self.root = Path(root or settings.data_dir) / "repos"
        self.root.mkdir(parents=True, exist_ok=True)
        self._indexes: OrderedDict[str, RepoIndex] = OrderedDict()  # least recently used first
        self.jobs = make_store()  # in memory, or in Redis when REDIS_URL is set (workers write progress there)
        self._lock = threading.Lock()
        self._slots = threading.Semaphore(max(1, settings.max_parallel_jobs))

    # ---- listing ----------------------------------------------------------
    def list(self) -> list[dict]:
        out = []
        for meta in sorted(self.root.glob("*/meta.json"), key=lambda p: -p.stat().st_mtime):
            if not meta.parent.name.startswith("."):  # skip half-built temp folders
                out.append(json.loads(meta.read_text()))
        return out

    def resolve(self, ref: str) -> str | None:
        """Accept a repo id, 'owner/name', or a GitHub URL; return the newest matching id."""
        ref = ref.strip()
        if (self.root / ref.lower() / "meta.json").exists():
            return ref.lower()
        try:
            slug = parse_github_url(ref).slug if "github.com" in ref else ref
        except FetchError:
            return None
        for m in self.list():
            if m["slug"].lower() == slug.lower():
                return m["id"]
        return None

    def get(self, rid: str) -> RepoIndex:
        with self._lock:
            if rid in self._indexes and not (self._indexes[rid].folder / "meta.json").exists():
                del self._indexes[rid]  # evicted from disk (possibly by a worker process): don't serve a stale copy
            if rid not in self._indexes:
                folder = self.root / rid
                if not (folder / "meta.json").exists():
                    raise KeyError(rid)
                idx = RepoIndex.load(folder)
                if idx.meta.get("embed_model") != settings.embed_model:
                    # Query and code vectors must come from the same model, or search is garbage.
                    raise KeyError(f"{rid} was indexed with {idx.meta.get('embed_model')}; re-index it")
                self._indexes[rid] = idx
                while len(self._indexes) > max(1, settings.max_loaded_indexes):
                    self._indexes.popitem(last=False)  # drop the least recently used (reloads from disk if asked again)
            self._indexes.move_to_end(rid)
            return self._indexes[rid]

    def job(self, rid: str) -> Job | None:
        return self.jobs.get(rid)

    # ---- indexing ---------------------------------------------------------
    def start(self, url: str, background: bool = True) -> Job:
        """Resolve the commit, then index it (unless that commit is already indexed)."""
        repo = parse_github_url(url)
        with httpx.Client(timeout=60, follow_redirects=True) as client:
            sha, ref = resolve_commit(repo, client)
        rid = repo_id(repo, sha)
        with self._lock:
            if (self.root / rid / "meta.json").exists():
                job = Job(rid, repo.slug, "ready", "Already indexed")
                self.jobs.save(job)
                return job
            existing = self.jobs.get(rid)
            if existing and existing.status in ACTIVE:
                return existing  # already queued or running (here or in a worker)
            job = Job(rid, repo.slug)
            self.jobs.save(job)
        if settings.redis_url and background:
            from .worker import JOB_TIMEOUT, index_job, queue

            queue().enqueue_call(
                func=index_job,
                args=(rid, repo.owner, repo.name, sha, ref),
                timeout=JOB_TIMEOUT,
                result_ttl=3600,
                failure_ttl=86400,
                description=f"index {repo.slug}@{sha[:7]}",
            )
        elif background:
            threading.Thread(target=self._run, args=(job, repo, sha, ref), daemon=True).start()
        else:
            self._run(job, repo, sha, ref)
        return job

    def _evict(self, keep: str) -> None:
        """Delete the least recently indexed repos beyond max_repos (never the one just built)."""
        metas = sorted(self.root.glob("[!.]*/meta.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for meta in metas[settings.max_repos :]:
            rid = meta.parent.name
            if rid == keep:
                continue
            with self._lock:
                self._indexes.pop(rid, None)
            self.jobs.delete(rid)
            shutil.rmtree(meta.parent, ignore_errors=True)

    def _run(self, job: Job, repo: RepoRef, sha: str, ref: str) -> None:
        with self._slots:  # wait for a free indexing slot ("queued" until then)
            self._run_job(job, repo, sha, ref)
        self._evict(keep=job.id)

    def _run_job(self, job: Job, repo: RepoRef, sha: str, ref: str) -> None:
        folder = self.root / job.id
        tmp = self.root / f".{job.id}.tmp"
        save = self.jobs.save  # every step is saved, so the API sees a worker's progress (and its heartbeat)
        try:
            job.status = "downloading"
            save(job)
            with httpx.Client(timeout=120, follow_redirects=True) as client:
                files = download_files(repo, sha, client)

            job.status, job.message = "chunking", f"{len(files)} files"
            save(job)
            chunks = []
            for path in sorted(files):
                chunks.extend(chunk_file(path, files[path]))
            if len(chunks) > settings.max_chunks:
                raise FetchError(f"Repo has {len(chunks)} code pieces; this demo allows {settings.max_chunks}.")

            shutil.rmtree(tmp, ignore_errors=True)
            for path, text in files.items():
                p = tmp / "files" / path
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text)

            job.status, job.total = "embedding", len(chunks)
            save(job)

            def progress(done, total):
                job.done = done
                save(job)

            meta = {
                "id": job.id,
                "slug": repo.slug,
                "sha": sha,
                "ref": ref,
                "files": len(files),
                "indexed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            RepoIndex.build(tmp, chunks, meta, progress)
            shutil.rmtree(folder, ignore_errors=True)
            tmp.rename(folder)  # appears all at once, never half-written
            job.seconds = round(time.time() - job.started, 1)
            job.status, job.message = "ready", f"{len(files)} files, {len(chunks)} pieces in {job.seconds}s"
        except FetchError as e:
            job.status, job.message = "error", str(e)
        except Exception as e:
            traceback.print_exc()
            job.status, job.message = "error", f"Indexing failed: {type(e).__name__}"
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            save(job)
            if job.status in ("ready", "error"):  # counted in whichever process ran it (API thread or worker)
                metrics.INDEX_JOBS.labels(job.status).inc()
                if job.status == "ready":
                    metrics.INDEX_SECONDS.observe(time.time() - job.started)
                    metrics.INDEX_PIECES.observe(job.total)


def blob_url(meta: dict, path: str, start: int, end: int) -> str:
    return f"https://github.com/{meta['slug']}/blob/{meta['sha']}/{path}#L{start}-L{end}"
