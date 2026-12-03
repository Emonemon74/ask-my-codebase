"""The PR bot: on every pull request push, comment what it could break and which tests to run.

Webhook (api.py) -> handle_event(): verify it's a PR event worth analysing, record a BotRun (unique per repo + PR +
commit, so redeliveries never analyse or comment twice) and start process_run() in the background (an RQ worker
with REDIS_URL, a thread otherwise). process_run(): post an "Analysing…" comment (or reuse the PR's existing one),
index the PR's head commit, run the change-impact analysis, and edit the comment with the result. Later pushes
edit the same comment.

Only public repositories are analysed: indexed code is visible on the site (repo list, search, Q&A), so a private
repo's code must never be indexed until access control exists (roadmap Phase C).

The AI review is written from facts, but it also reads the diff, which the PR author controls (prompt injection).
So its text is sanitised before posting (no @mentions, links, images or HTML) and labelled as AI-written.
"""

import contextlib
import re
import threading
import time
import traceback
from collections.abc import Callable
from urllib.parse import quote

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from . import githubapp, impact, metrics, signatures
from .config import settings
from .db import BotRun, now
from .fetch import token_override
from .history import session_scope
from .jobs import ACTIVE

MARKER = "<!-- ask-my-codebase:impact -->"
ACTIONS = {"opened", "synchronize", "reopened", "ready_for_review"}
MAX_CHANGED = 15
MAX_AFFECTED = 20
MAX_COMMENT = 60000  # GitHub's limit is 65,536 characters
JOB_TIMEOUT = 1800

_registry_provider: Callable | None = None


def set_registry_provider(fn: Callable) -> None:
    """The API process passes its own Registry so job status and loaded indexes are shared with its routes."""
    global _registry_provider
    _registry_provider = fn


def _registry():
    if _registry_provider is not None:
        return _registry_provider()
    from .worker import _registry as worker_registry

    return worker_registry()


# ---------------------------------------------------------------- webhook events
def handle_event(event: str, payload: dict) -> tuple[int, dict]:
    """Decide what to do with a (signature-verified) webhook. Returns (HTTP status, JSON body)."""
    if event == "ping":
        return 200, {"ok": True, "pong": True}
    if event != "pull_request":
        return 202, {"ignored": f"event {event}"}
    action = payload.get("action")
    pr, repo = payload.get("pull_request") or {}, payload.get("repository") or {}
    if action not in ACTIONS:
        return 202, {"ignored": f"action {action}"}
    if pr.get("state") != "open":
        return 202, {"ignored": "pull request is not open"}
    if pr.get("draft") and not settings.bot_review_drafts:
        return 202, {"ignored": "draft pull request"}
    installation = (payload.get("installation") or {}).get("id")
    head_sha = (pr.get("head") or {}).get("sha", "")
    if not installation or not re.fullmatch(r"[0-9a-f]{40}", head_sha):
        return 400, {"error": "missing installation or head commit"}

    repo_full, number = repo.get("full_name", ""), int(pr.get("number", 0))
    owner = repo_full.split("/", 1)[0].lower()
    with session_scope() as s:
        run = BotRun(installation_id=installation, repo_full=repo_full, pr_number=number, head_sha=head_sha)
        if repo.get("private"):
            run.status, run.detail = "skipped", "private repository (not supported yet)"
        elif not owner_allowed(owner):
            run.status, run.detail = "skipped", "owner not on the beta list"
        elif over_daily_limit(s, owner):
            run.status, run.detail = "skipped", "daily limit reached for this owner"
        s.add(run)
        try:
            s.commit()
        except IntegrityError:  # this exact commit was already handled (a redelivery, or "reopened")
            s.rollback()
            existing = s.scalar(
                select(BotRun).where(
                    BotRun.repo_full == repo_full, BotRun.pr_number == number, BotRun.head_sha == head_sha
                )
            )
            if existing is None or existing.status != "error":
                return 200, {"duplicate": True}
            existing.status, existing.detail, existing.updated_at = "queued", "retry", now()  # retry a failed run
            s.commit()
            run = existing
        if run.status == "skipped":
            return 202, {"ignored": run.detail}
        run_id = run.id
    _start(run_id)
    return 202, {"queued": run_id}


def owner_allowed(owner: str) -> bool:
    allowed = {o.strip().lower() for o in settings.bot_allowed_owners.split(",") if o.strip()}
    return not allowed or owner.lower() in allowed


def over_daily_limit(s, owner: str) -> bool:
    """True when this owner's repos already used today's analyses (skipped runs don't count)."""
    if settings.bot_daily_runs_per_owner <= 0:
        return False
    start = now().replace(hour=0, minute=0, second=0, microsecond=0)
    used = s.scalar(
        select(func.count(BotRun.id)).where(
            func.lower(BotRun.repo_full).startswith(f"{owner}/", autoescape=True),
            BotRun.created_at >= start,
            BotRun.status != "skipped",
        )
    )
    return (used or 0) >= settings.bot_daily_runs_per_owner


def _start(run_id: int) -> None:
    if settings.redis_url:
        from .worker import queue

        queue().enqueue_call(func=process_run, args=(run_id,), timeout=JOB_TIMEOUT, description=f"pr-bot run {run_id}")
    else:
        threading.Thread(target=process_run, args=(run_id,), daemon=True, name=f"pr-bot-{run_id}").start()


# ---------------------------------------------------------------- the job
def _set(run_id: int, **fields) -> None:
    with session_scope() as s:
        run = s.get(BotRun, run_id)
        if run is not None:
            for k, v in fields.items():
                setattr(run, k, v)
            run.updated_at = now()
            s.commit()


def _comment_for_pr(repo_full: str, number: int) -> int | None:
    """The comment the bot already posted on this PR (any earlier commit), so new pushes edit it."""
    with session_scope() as s:
        return s.scalar(
            select(BotRun.comment_id)
            .where(BotRun.repo_full == repo_full, BotRun.pr_number == number, BotRun.comment_id.is_not(None))
            .order_by(BotRun.id.desc())
            .limit(1)
        )


def _wait_for_index(registry, job, deadline: float):
    while job is not None and job.status in ACTIVE and time.time() < deadline:
        time.sleep(3)  # the same commit is being indexed by another job: wait for it
        job = registry.job(job.id)
    return job


def process_run(run_id: int) -> str:
    result = _process(run_id)
    metrics.BOT_RUNS.labels(result).inc()
    return result


def _process(run_id: int) -> str:
    with session_scope() as s:
        run = s.get(BotRun, run_id)
        if run is None:
            return "missing"
        repo_full, number, head_sha, installation = run.repo_full, run.pr_number, run.head_sha, run.installation_id
    _set(run_id, status="running")
    pr_url = f"https://github.com/{repo_full}/pull/{number}"
    gh = None
    comment_id = _comment_for_pr(repo_full, number)
    reset = None
    try:
        token = githubapp.installation_token(installation)
        reset = token_override.set(token)  # every GitHub call in this job uses the App's token
        gh = githubapp.InstallationClient(token)
        analysing = render_status(head_sha, "Analysing the impact of this change… this takes about a minute.")
        if comment_id:
            gh.update_comment(repo_full, comment_id, analysing)
        else:
            comment_id = gh.create_comment(repo_full, number, analysing)
        _set(run_id, comment_id=comment_id)

        pr = impact.fetch_pr(pr_url, use_cache=False)
        if pr.head_sha != head_sha:  # pushed again meanwhile; the newer run will comment
            _set(run_id, status="skipped", detail="superseded by a newer commit")
            return "superseded"
        registry = _registry()
        job = _wait_for_index(
            registry, registry.start(pr.index_url, background=False), time.time() + settings.bot_index_wait_seconds
        )
        if job is None or job.status != "ready":
            raise RuntimeError(f"indexing failed: {job.message if job else 'unknown'}")
        idx = registry.get(job.id)

        result = impact.analyse(idx, pr.diff)
        result["no_patch"] = pr.no_patch
        if settings.bot_ai_review:
            impact.add_review(result, pr.diff)
        body = render_comment(result, pr_url, head_sha)
        gh.update_comment(repo_full, comment_id, body)
        s = result["summary"]
        _set(
            run_id,
            status="done",
            detail="",
            summary={**s, "likely_broken": impact.likely_broken(result)},
        )
        return "done"
    except Exception as e:
        traceback.print_exc()
        _set(run_id, status="error", detail=f"{type(e).__name__}: {str(e)[:300]}")
        if gh is not None and comment_id:
            with contextlib.suppress(Exception):  # say so on the PR instead of leaving "Analysing…" forever
                gh.update_comment(
                    repo_full,
                    comment_id,
                    render_status(head_sha, "The analysis failed for this commit. It will run again on the next push."),
                )
        return "error"
    finally:
        if reset is not None:
            token_override.reset(reset)


# ---------------------------------------------------------------- the comment
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_URL = re.compile(r"https?://\S+")
_MENTION = re.compile(r"(?<![\w`/])@(?=[A-Za-z0-9])")


def sanitize_ai(text: str) -> str:
    """AI text goes on a public PR: no HTML, images, links or @mentions (they'd notify real people)."""
    text = text.replace("<", "&lt;").replace(">", "&gt;")
    text = _IMAGE.sub("", text)
    text = _LINK.sub(r"\1", text)
    text = _URL.sub("[link removed]", text)
    return _MENTION.sub("@​", text)  # a zero-width space after @ keeps the text but doesn't notify anyone


def _code(s: str) -> str:
    """Inline code that can't be broken out of (repo paths are untrusted text)."""
    s = s.replace("`", "'").replace("\n", " ")
    return f"`{s[:120]}`"


def render_status(head_sha: str, message: str) -> str:
    return f"{MARKER}\n### Ask My Codebase: change impact\n\n{message}\n\n<sub>Commit `{head_sha[:7]}`</sub>"


RISK = {"high": "🔴 high", "medium": "🟠 medium", "low": "🟢 low", "none": "📝 docs only"}


def _plural(n: int, word: str) -> str:
    return word if n == 1 else word + "s"


def render_comment(result: dict, pr_url: str, head_sha: str) -> str:
    s = result["summary"]
    out = [
        MARKER,
        "### Ask My Codebase: change impact",
        "",
        f"**{s['changed_symbols']}** {_plural(s['changed_symbols'], 'function')} changed"
        + (f" ({s['docs_only']} docs only)" if s.get("docs_only") else "")
        + f" · **{s['affected']}** could be affected ({s['affected_confident']} high-confidence)"
        f" · **{s['tests']}** {_plural(s['tests'], 'test')} to run · commit `{head_sha[:7]}`",
    ]
    for b in result.get("removed_still_called", []):
        where = ", ".join(f"[{_code(f'{u["path"]}:{u["line"]}')}]({u['url']})" for u in b["uses"][:5])
        out += ["", f"> ⚠️ **Likely broken:** {_code(b['name'])} was removed but is still called at {where}"]
    for sc in result.get("signature_changes", []):
        short = signatures.call_name(sc["name"])
        sig = f"{_code(short + sc['old'])} → {_code(short + sc['new'])}"
        for b in sc["broken_calls"][:10]:
            where = f"[{_code(f'{b["path"]}:{b["line"]}')}]({b['url']})"
            out += [
                "",
                # the reason is our text around Python identifiers, so it's safe as plain Markdown
                f"> ⚠️ **Likely broken call:** {where} in {_code(b['caller'])} {b['reason']}; signature {sig}",
            ]
        if not sc["broken_calls"]:
            note = sc["skipped"] or f"all {sc['checked_calls']} checked calls still fit"
            out += ["", f"Signature changed: {sig} ({_code(note)})"]

    for d in result.get("docs_drift", []):
        where = ", ".join(f"[{_code(f'{m["path"]}:{m["line"]}')}]({m['url']})" for m in d["mentions"][:5])
        out += ["", f"> 📄 **Docs still mention** {_code(d['name'])}, deleted in this change: {where}"]

    code = [c for c in result["changed"] if not c["is_test"]]
    tests_changed = [c for c in result["changed"] if c["is_test"]]
    if code:
        out += ["", "| Risk | Changed | Why |", "|---|---|---|"]
        for c in code[:MAX_CHANGED]:
            why = "; ".join(c["risk"]["reasons"]) or "-"
            out.append(
                f"| {RISK[c['risk']['level']]} | [{_code(c['name'])}]({c['url']}) {_code(f'{c["path"]}:{c["start"]}')} | {why} |"
            )
        if len(code) > MAX_CHANGED:
            out.append(f"| | … and {len(code) - MAX_CHANGED} more | |")
    else:
        out += ["", "No functions or classes changed outside tests."]
    if tests_changed:
        names = ", ".join(_code(c["name"]) for c in tests_changed[:10])
        more = f" and {len(tests_changed) - 10} more" if len(tests_changed) > 10 else ""
        out += ["", f"Tests changed in this PR: {names}{more}"]

    if result["affected"]:
        out += ["", f"<details><summary>Could be affected ({len(result['affected'])})</summary>", ""]
        for a in result["affected"][:MAX_AFFECTED]:
            via = " ← ".join(reversed(a["via"]))
            flag = "" if a["confident"] else " (uncertain link)"
            out.append(f"- [{_code(a['name'])}]({a['url']}): {a['depth']} level(s) away via {_code(via)}{flag}")
        if len(result["affected"]) > MAX_AFFECTED:
            out.append(f"- … and {len(result['affected']) - MAX_AFFECTED} more")
        out += ["", "</details>"]

    py = [t["id"] for t in result["tests"] if t["framework"] == "pytest"]
    other = [t["id"] for t in result["tests"] if t["framework"] != "pytest"]
    if py or other:
        cmd = "\n".join(([f"pytest {' '.join(py)}"] if py else []) + other)
        out += [
            "",
            f"<details><summary>Tests to run ({len(result['tests'])})</summary>",
            "",
            "```bash",
            cmd,
            "```",
            "",
            "</details>",
        ]
    elif result["changed"] and all(c.get("docs_only") for c in result["changed"]):
        out += [
            "",
            "Only comments, docstrings or formatting changed: the code is the same, so there's nothing to test.",
        ]
    else:
        out += ["", "No tests reach these changes through the call graph."]

    if result.get("review"):
        out += [
            "",
            "<details><summary>AI review (written by an AI from the lists above; may be wrong)</summary>",
            "",
            sanitize_ai(result["review"]),
            "",
            "</details>",
        ]

    notes = []
    if result.get("removed_definitions"):
        notes.append("Removed: " + ", ".join(_code(n) for n in result["removed_definitions"][:10]))
    if result.get("no_patch"):
        notes.append("No diff from GitHub for: " + ", ".join(_code(p) for p in result["no_patch"][:10]))
    if notes:
        out += ["", *[f"<sub>{n}</sub>" for n in notes]]
    report = f"{settings.public_url.rstrip('/')}/review?pr={quote(pr_url, safe='')}"
    out += [
        "",
        f"<sub>Static, name-based analysis: calls through callbacks or dynamic dispatch can be missing. "
        f"[Full report]({report}) · updated on every push</sub>",
    ]
    body = "\n".join(out)
    return body if len(body) <= MAX_COMMENT else body[: MAX_COMMENT - 40] + "\n\n… (shortened)"
