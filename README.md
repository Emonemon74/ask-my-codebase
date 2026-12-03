# Ask My Codebase

[![CI](https://github.com/Emonemon74/ask-my-codebase/actions/workflows/ci.yml/badge.svg)](https://github.com/Emonemon74/ask-my-codebase/actions/workflows/ci.yml)
![Python 3.13](https://img.shields.io/badge/python-3.13-blue)
![Next.js 16](https://img.shields.io/badge/Next.js-16-black)
![Tests: 296](https://img.shields.io/badge/tests-296-brightgreen)
[![License: MIT](https://img.shields.io/badge/license-MIT-lightgrey)](LICENSE)

**Understand any GitHub codebase in minutes, and know what a pull request will break before you merge it.**

Paste a public repo and get a guided tour, answers in plain English that cite the exact lines, an interactive call
graph, and a change-impact review for any pull request: which functions it changes, which callers could break, and
the exact tests to run. A GitHub App posts that review on every PR automatically, and an MCP server gives Claude Code
and Cursor the same search.

**The design rule: static analysis produces the facts, the LLM only explains them.** Callers, affected code and
tests come from a call graph built with tree-sitter, never from the model, so they can't be made up.

![Home page with indexed repos](docs/images/home.jpg)

## What it does

| Feature | What you get |
|---|---|
| **Repo tour** | What the project does, its main parts, how it works, the 5 files to read first ([details](#repo-tour-explain-this-repo)) |
| **Cited Q&A** | Hybrid search (FAISS + BM25) over code split by tree-sitter; the first words arrive in about 1.5 s and every claim links to the exact lines ([details](#streaming-answers)) |
| **Call graph** | Who calls any function and what it calls, as an interactive diagram; hand-checked 32/33 edges correct ([details](#call-graph-who-calls-this-what-breaks-if-i-change-it)) |
| **PR impact** | Changed functions with risk, calls broken by signature changes (precision 100% on real history), removed-but-still-called functions, docs that still show deleted functions, affected callers, runnable tests (measured against coverage), docs-only detection ([details](#change-impact-what-will-this-pr-break-which-tests-should-i-run)) |
| **PR bot** | GitHub App: one comment per PR, updated on every push; HMAC-verified webhooks, Redis workers ([details](#pr-bot-impact-comments-on-every-pull-request)) |
| **Code health** | Possibly unused code (every listed item hand-checked on 8 repos), hotspots, and with coverage the called functions no test runs; web page, CLI `amc health`, API ([details](eval/README.md#code-health-unused-checked-by-hand-dec-3-2026)) |
| **CLI** | `amc impact` before you push: affected code and tests for your local, uncommitted changes, offline ([details](#command-line-amc)) |
| **MCP server** | `search_code`, `who_calls`, `change_impact` and more for Claude Code / Cursor ([details](#use-it-from-claude-code-mcp)) |
| **Accounts** | Sign in with GitHub, saved conversations and reviews, share links ([details](#accounts-history-and-share-links)) |

## Engineering highlights

- **Measured, not assumed.** On 25 hand-written questions the first hybrid search scored *worse* than vector search
  alone (68% vs 88% R@5); fixing the weighting brought it to 84% while keeping keyword search's win on identifier
  questions. On 120 questions over 5 repos and 4 languages (85 of them LLM-drafted and reviewed by hand) with a
  held-out split, a reranker that looked better on the dev half added nothing on the held-out half, so it was left
  out. 96% of answer claims carry a citation and 91% of those are supported by the cited code ([eval](eval/README.md)).
- **Quality can't silently drop.** A retrieval gate runs a fixed slice of the eval in CI whenever search code
  changes; three deliberately broken one-line changes all fail it ([details](eval/README.md#retrieval-gate-in-ci-dec-3-2026)).
- **Precision rules from real mistakes.** Each call-graph rule came from finding a wrong edge in random samples; the
  PR analysis was hand-checked on 5 merged PRs (90% recall, 100% precision), and the first live bot run led to
  docs-only detection and runnable test ids.
- **Production setup.** FastAPI + Next.js, Postgres with Alembic migrations, Redis/RQ workers with heartbeats,
  GitHub OAuth, per-IP rate limits that can't be faked through `X-Forwarded-For`, Prometheus + Grafana (17 panels),
  Docker + Caddy, CI/CD to GHCR. **296 tests**, run on SQLite and Postgres.
- **Security reviewed.** Downloaded code is never executed, archive tricks are refused, webhook signatures are
  checked in constant time, AI text is stripped of links and @mentions before it's posted, and the server refuses to
  start with a weak secret key.

## How it works

```
GitHub URL ─► download tarball ─► split into functions/classes ─► embeddings ─► FAISS index
              (size-capped, no      (tree-sitter, 14 languages;     (bge-small,     + BM25 keyword
               links/binaries)       markdown by heading)            local ONNX)      index
                                                                          │
Question ─► embed ─► FAISS (meaning) + BM25 (exact names) ─► weighted rank fusion ─► top pieces
                                                                          │
                       Website: LLM writes a cited answer  ◄──────────────┤
                       MCP:     Claude Code / Cursor reads the pieces ◄───┘
```

- **Splitting by syntax, not by line count.** tree-sitter (the parser editors use) turns each function, method and class into its own piece, with its doc-comment or decorators. Big classes are split into methods. It tolerates new syntax: the repo I tested on uses Python 3.14's `except A, B:`, which Python 3.13's own `ast` module rejects.
- **Hybrid search, tuned by measurement** (see below). FAISS finds code by meaning; BM25 finds exact identifiers. When the question contains a code name (`get_user_by_email`, `useAuth`, `SECRET_KEY`), both get equal weight; for plain-English questions BM25 only breaks ties.
- **Tests rank below real code** unless the question mentions tests, because test files mention everything.
- **Indexes are per commit** (`owner__repo__<sha>`), so re-indexing the same commit is instant and results never mix versions.

## Measured search quality

Hand-written questions about [fastapi/full-stack-fastapi-template](https://github.com/fastapi/full-stack-fastapi-template) @ `f8c6c14` (1,040 pieces), each with the one function that answers it. *R@5* = the right function is in the top 5 results.

**25 plain-English questions** (`eval/fastapi_template.jsonl`)

| mode | R@1 | R@5 | R@10 | MRR |
|---|---|---|---|---|
| keyword (BM25) | 24% | 56% | 60% | 0.34 |
| dense (FAISS) | 56% | **88%** | 92% | **0.69** |
| hybrid | **60%** | 84% | 92% | 0.68 |

**10 questions that name a code identifier** (`eval/fastapi_template_identifiers.jsonl`)

| mode | R@1 | R@5 | R@10 | MRR |
|---|---|---|---|---|
| keyword (BM25) | 80% | **100%** | 100% | 0.88 |
| dense (FAISS) | 80% | 80% | 90% | 0.81 |
| hybrid | **90%** | 90% | 100% | **0.92** |

What the numbers changed:
- The first version fused BM25 and FAISS with equal weight. On plain-English questions that scored **68% R@5, worse than FAISS alone (88%)**, because words like "where"/"how" matched everywhere. Removing filler words and down-weighting BM25 to 0.2 for plain questions brought hybrid to 84%. It still keeps BM25's win on identifier questions (90% R@1 vs 80%).
- Splitting Python with `ast` silently failed on new syntax and fell back to 60-line slices; switching to tree-sitter moved `get_current_user` to FAISS rank 1 for the login question.
- Embedding only the first 700 characters of each piece (signature + docstring + start) roughly halved indexing time; BM25 still reads the full piece.

Small question sets, so treat these as directional. Reproduce: `uv run python eval/run_modes.py` (add `--gold eval/fastapi_template_identifiers.jsonl` for the second table).

## Does query rewriting or a reranker help? (measured: no)

120 questions over 5 repos in 4 languages (Python, TypeScript, JavaScript, Go), split into a dev half for every
choice and a held-out test half run once. On dev, the code-aware `jina-reranker-v2` looked significantly better
(+4.4% R@5), but on the held-out half it added nothing while costing ~2.2 s per question; query rewriting and a
small MiniLM reranker were within noise. **So the default stays the 6 ms FAISS + BM25 search**; both options remain
as settings. Building this eval also found and fixed three real bugs (JavaScript `res.json = function () {}`
functions were invisible, Go `x.Reset()` calls were linked to the wrong `Reset`, inflated latency numbers).
Answers cite well: on 14 held-out questions, 96% of claims carry a citation and 91% of cited claims are supported
by the excerpt they cite (judged by a different model, 10/10 spot-checked by hand).
Full tables, method and caveats: [`eval/README.md`](eval/README.md).

**Graph-RAG (measured: not proven).** Giving the answer's last 2 places to callers/callees of the top hits raised
dev multi-hop all@8 from 29% to 71%, but on the 7 held-out multi-hop questions it went from 71% to 43%: it pushed out
pieces that were already there. It stays an option (`GRAPH_EXPAND`), off by default, until a larger held-out set
says otherwise ([details](eval/README.md#graph-rag-expanding-results-along-the-call-graph-dec-3-2026)).

## Repo tour ("Explain this repo")

Pick a repo and it first shows a one-page tour: what the project does, its stack, main parts, how it works end to end, **the 5 files to read first**, and suggested questions you can click.

- **Facts first, without AI (~0.05 s):** README, folder layout, dependency manifests, entry points, and a ranking of files by how many *other source files* use the functions/classes they define. Docs and tests don't count as users, plain-word names like `encrypt` are ignored (they match ordinary words), and UI-kit folders are down-weighted.
- **One AI call (~3 s)** turns the facts into the tour (JSON mode).
- **Every path the AI names is checked against the real repo; invented ones are dropped** (e.g. it dropped 1 made-up path on `pallets/itsdangerous`). Tours are cached per commit; if the AI is down you get a basic map from the facts and it retries next time.
- Also exposed to Claude Code/Cursor as the MCP tool `repo_overview`.

![Repo tour of encode/starlette](docs/images/tour.jpg)

## Streaming answers

Answers stream word by word over Server-Sent Events (`POST /api/ask/stream`). Sources and the call graph are sent **first**, before the AI starts writing, so there's something useful on screen within about half a second. Measured on THEncrypterX through Groq: sources at ~0.55 s, first words at ~1.5–1.6 s, full answer at ~2.9–3.3 s (vs. a blank wait for the whole answer before). When the free tier is slow (I've seen 14–18 s full answers), the gap is much bigger.

![A streamed answer with a step table and numbered citations](docs/images/answer.jpg)
![Each citation links to the exact lines on GitHub; "Who calls this?" opens the call graph](docs/images/sources.jpg)

- If the AI fails before the first word you get the sources plus a notice; if the connection drops mid-answer, the partial answer is kept and marked as cut off.
- The upstream stream is closed if the browser goes away, so no tokens are wasted.
- The page repaints at most once per animation frame and temporarily closes an unfinished ```` ``` ```` block so half-written code renders cleanly.

## Call graph ("who calls this? what breaks if I change it?")

Every function, method and class is a node; every call is an edge with the file and line it happens on. Click **Who calls this?** on any source, or ask *"What would break if I change `derive_master_key`?"*. The AI then gets the call-graph facts with the code, and the answer shows a diagram: callers → function → what it calls, plus how many definitions (and files) could be affected up to 3 call levels away, with tests counted separately.

Built from tree-sitter parse trees (~0.03–0.2 s per repo, cached per commit). A call's name is matched to a definition in this order: `self.x()` → same class; same file; a file this file **imports** (incl. multi-line imports and `dropdown-menu`-style file names); the only definition with that name; else up to 3 marked *ambiguous*. Functions passed as arguments count as uses (`Depends(get_current_user)`, `onClick={handleDone}`, base classes).

![Call-graph explorer: callers of encrypt_file on the left, what it calls on the right](docs/images/callgraph.jpg)

**Precision first: a wrong edge is worse than a missing one.** Each rule below came from reading random samples of edges on 3 repos and finding a wrong one:

| Wrong edge seen | Rule added |
|---|---|
| Python `Field(...)` (from `sqlmodel`) linked to a TypeScript `Field` | calls never cross language families |
| `emails.message.Message()` linked to the project's own `Message` model | names imported from, or called on, a module that isn't in the repo are libraries, not ours |
| GUI code linked into a fake class in a test file | real code never resolves to test files |
| local variable `secret_key` passed as an argument linked to method `Signer.secret_key` | "passed as argument" edges only point at functions/classes |
| `super().__init__()` linked to an unrelated class's `__init__` | dunder methods are skipped |
| `items.append()`, `.get()`, `print()` | plain-word method calls on other objects and very common names are skipped |

After these, a hand check of 33 random edges (fastapi template, THEncrypterX, itsdangerous) found 32 correct and 1 uncertain (a variable sharing a function's name). It's static, name-based analysis: dynamic dispatch, callbacks stored in dicts, and calls through aliases (e.g. `CurrentUser = Annotated[User, Depends(get_current_user)]` used as a type) aren't followed.

## Change impact ("what will this PR break? which tests should I run?")

Paste a GitHub pull request (or send a `git diff` to the API / MCP tool `change_impact`) and get, from the call graph:

1. **Changed functions**: diff lines mapped to the *smallest* function/method that contains them, each with a risk level and the reasons (callers, used from other folders, no test reaches it, public entry point such as a route or `export`).
2. **Could be affected**: callers up to 3 levels away, nearest first, with the path that reaches them. Links that are guesses (ambiguous names, possible overrides) are marked *uncertain*.
3. **Tests to run** as commands (`pytest path::Class::test`; the file for jest/vitest). A helper or fixture in a test
   file (`_encrypt`, `signer`) isn't runnable by name, so its class or file is listed instead.
4. **Docs-only changes are recognised**: the old file is rebuilt from the diff, and if a function's code is identical
   once comments, docstrings and layout are removed, it's marked *docs only* and nothing spreads from it (no false
   "affected" callers, no tests). Anything uncertain counts as a real change, so tests are never hidden by mistake.
5. A short **AI review** (what changed / what could break / what to test) written *from those facts*; the lists never come from the AI. Without an AI key you still get everything else.

![PR review: summary and AI review](docs/images/review.jpg)
![PR review: changed functions with risk, affected callers, tests to run](docs/images/review-lists.jpg)

Diff reading details that mattered: deleting a whole function marks nothing (it's gone) and is reported under "removed"; deleting lines *inside* a function marks that function; a replaced line isn't counted twice. A PR whose commit isn't indexed yet starts indexing (poll `/api/repos/{id}/status`, then call again); re-checking doesn't use up the index quota.

### "Removed but still called", measured on real history

When a PR deletes a function that the new code still calls, the review says *likely broken*. On merged history of
5 projects this alert first fired 22 times, all wrong: the name was still defined as a nested function, inside an
`if`, as an import alias after a move, as a parameter, or by a library. Now those count as defined, and the alert
fired **once — on a real bug that shipped in click in 2015** (a commit importing from a module it forgot to add)
([details](eval/README.md#removed-but-still-called-on-real-history-dec-3-2026)).

### Docs drift

A PR that deletes a function the docs still show gets *"Docs still mention `name`"* with the file and line. Only
references in code form count (a call, an import, `@name`, an inline `name`): on merged history the word-level first
version raised 11 alerts, all wrong (`<head>`, `print("Run at startup!")`, library functions), and the final one
raises none ([details](eval/README.md#docs-drift-dec-3-2026)).

### "Tests to run", measured against coverage

The tests listed are compared with what really runs: the suite is run once with per-test coverage and, for every
function, the tests that executed its body are the truth. At the default depth (3): **recall 66%, precision 84%** on
THEncrypterX and **recall 58%, precision 52%** on this repo, selecting 10–12% of the suite. Measuring it found two
blind spots that are now fixed: special methods (`Vault(...)`, `with Vault():` run `__init__`/`__exit__` without
naming them) and HTTP routes (tests call `client.get("/api/...")`; URLs are now linked to `@app.get(...)` handlers),
which halved the functions whose tests were all missed on this repo (40% → 22%). What's still missed is dynamic
(runtime-swapped functions, CLI frameworks, Qt signals) ([details](eval/README.md#tests-to-run-against-coverage-ground-truth-dec-3-2026)).

### Signature changes ("this call no longer fits")

When a PR changes a Python function's parameters, every call to it is checked against the new ones: too many
positional arguments, a required parameter not passed, or a keyword the function no longer takes → **likely broken
call**, with file and line (and `amc impact` exits with code 3). Methods, `@staticmethod`, `@classmethod`,
constructors (`Class(...)` → `__init__`) and `@overload`ed functions (checked against the real implementation) are
handled; calls with `*args`/`**kwargs` splats and functions behind other decorators are skipped rather than guessed.

Measured on real history ([details](eval/README.md#signature-change-detection-dec-3-2026)): **0 alerts on 1,013 calls**
in merged commits of 6 projects; replaying the same commits as if the callers had been forgotten, **9 of 9 alerts
were real breaks (precision 100%) and 9 of 11 real breaks were caught (recall 82%)**.

### Hand-checked on real merged PRs

[`pallets/itsdangerous`](https://github.com/pallets/itsdangerous) PRs #406, #378, #377, #373, #371, each indexed at the PR's head commit. For every changed function I compared the files the tool says call it with a plain `git grep -w` of the code at that commit (imports, comments and the definition line excluded; generic names like `loads`/`sign` left out because text search can't tell them apart):

| | recall | precision |
|---|---|---|
| first version | 83% (34/41) | 100% (34/34) |
| + inheritance (`self.x()` in a subclass, `super().x()`, overrides) | **90%** (37/41) | **100%** (37/37) |

All 7 original misses were inheritance: `serializer.py` calls `self.iter_unsigners()`, but `TimedSerializer` overrides it. The 4 that remain are mixins calling `super().load_payload()`, where the target depends on Python's runtime method resolution order, which name-based analysis can't see. 22 changed functions over 5 PRs is a small sample, so read these as directional. The *tests to run* lists were spot-checked (e.g. #378 returns the signer/serializer tests that exercise `Signer`, grouped as 3 runnable ids) but I did not enumerate a ground truth for them.

## PR bot: impact comments on every pull request

Install the GitHub App and each PR gets one comment, edited on every push: changed functions with risk, **likely
broken calls** (deleted functions still called elsewhere), callers that could be affected, the exact test command,
and a sanitised AI review. Webhooks are HMAC-verified; each (repo, PR, commit) is analysed once; jobs run on the
Redis workers; private repos are skipped until access control exists. Create the App in one click with
`uv run amc-bot-setup --webhook-url https://<domain>/api/github/webhook` (GitHub's manifest flow). Design, security
notes and setup: [`docs/BOT.md`](docs/BOT.md). Tested live: a real GitHub App installed on [THEncrypterX](https://github.com/Emonemon74/THEncrypterX/pull/1)
commented within about a minute of each push and edited the same comment three times (docs-only change → *docs
only, nothing to test*; code change → 6 affected callers and 68 runnable tests).

![The bot's comment on a real pull request](docs/images/bot-comment.jpg)

## Web app

A Next.js 16 + TypeScript front end in [`web/`](web/): repo dashboard, tour + streaming chat with clickable
citations, an **interactive call-graph explorer** (React Flow; click a function to walk the graph, shareable URLs),
and a pull-request review page. The original single-file page served by FastAPI at `/` still works as a lite UI.

```bash
uv run uvicorn amc.api:app --port 8020     # API
cd web && npm install && npm run dev        # http://localhost:3010
```

## Accounts, history and share links

Optional **Sign in with GitHub** (OAuth, `read:user` only; the GitHub token isn't stored). Signed-in users get
their conversations and PR reviews saved (resume a conversation from its URL), a **My history** page, and
read-only **share links** that can be turned off again. Without login configured, everything else works the same.

- Data: SQLAlchemy 2 models + **Alembic migrations** (run automatically at API start), SQLite by default,
  **Postgres** via `docker compose up -d db`. The same tests run on both; CI runs them on Postgres.
- Security: OAuth `state` checked against a signed cookie (login CSRF), redirects after login only to same-site
  paths (no open redirect), signed httpOnly `SameSite=Lax` session cookies, every history query scoped to its
  owner (another user's id → 404), share links are 128-bit random tokens.

Set up: create an OAuth app at <https://github.com/settings/developers> with callback
`http://localhost:3010/api/auth/github/callback`, then put `GITHUB_CLIENT_ID` and `GITHUB_CLIENT_SECRET` in `.env`.

## Background workers (optional Redis)

Set `REDIS_URL` and indexing moves out of the API into **RQ workers** (`uv run amc-worker`, run as many as you
like); job status/progress and rate limits live in Redis so several API processes and workers share them.
Without `REDIS_URL` everything runs in the API process as before.

```bash
docker compose up -d db redis
export DATABASE_URL=postgresql+psycopg://amc:amc@127.0.0.1:5434/amc REDIS_URL=redis://127.0.0.1:6379/0
uv run uvicorn amc.api:app --port 8020 &   uv run amc-worker &   uv run amc-worker &
```

Measured with 2 workers on one laptop: `markupsafe` (139 pieces) and `starlette` (1,974 pieces) submitted together
ran at the same time on different workers; markupsafe was ready in **34 s instead of waiting ~205 s** behind
starlette. Total time improved less (172 s vs 204 s of work) because embedding already uses every CPU core, so the
win on one machine is that small jobs don't queue behind big ones; more machines add throughput. A job whose worker
dies stops sending heartbeats and becomes restartable after 10 minutes instead of looking "running" forever.

## Run it

```bash
uv sync
cp .env.example .env        # add a free Groq key for written answers (search works without it)
uv run uvicorn amc.api:app --port 8020
# open http://localhost:8020 (lite UI), or run the full web app:
cd web && npm install && npm run dev        # http://localhost:3010
```

### Command line (`amc`)

```bash
amc impact                     # in any git repo, before you push: what does my change break, which tests to run?
amc impact --base develop --json
amc ask pallets/click "How are options parsed?"     # indexes the repo the first time
amc index https://github.com/owner/repo
amc repos
amc health [--coverage .coverage]                # unused code, hotspots, called functions no test ran
```

`amc impact` compares your working tree (uncommitted and unpushed changes) with the upstream branch, using only the
code and the call graph: no network, no AI key, about 2 s on this repo. It exits with code **3** when the change
removes a function that is still called or changes one so an existing call no longer fits, so it can guard a pre-push hook:

```bash
printf '#!/bin/sh\namc impact || [ $? -ne 3 ]\n' > .git/hooks/pre-push && chmod +x .git/hooks/pre-push
```

(`uv run amc …` inside this repo, or `uv tool install .` to get `amc` everywhere.)

### Use it from Claude Code (MCP)

```bash
claude mcp add ask-my-codebase -- uv --directory /path/to/ask-my-codebase run amc-mcp
```

Tools: `index_repo(url)`, `list_repos()`, `repo_overview(repo)`, `who_calls(repo, symbol, path)`, `change_impact(repo, diff)`, `search_code(repo, query, k, path_prefix)`, `get_file(repo, path, start, end)`. The assistant's own model writes the answer; the tools find the code.

### API

| | |
|---|---|
| `POST /api/repos` `{url}` | start indexing → job id |
| `GET /api/repos/{id}/status` | `downloading` / `chunking` / `embedding` (done/total) / `ready` / `error` |
| `GET /api/repos` | indexed repos |
| `GET /api/repos/{id}/overview` | the repo tour (generated once per commit, then cached) |
| `GET /api/repos/{id}/symbol?name=` | call graph for a function/class: callers (file + line), callees, tests, impact |
| `POST /api/impact` `{pr_url}` or `{repo, diff}` | change impact; answers `202` while a PR's commit is being indexed |
| `POST /api/search` `{repo, query, k, mode}` | ranked pieces with GitHub links |
| `POST /api/ask/stream` (same body) | Server-Sent Events: `meta` (sources + call graph) → `token`… → `done` (answer + `first_token_ms`, `total_ms`); `error` on failure |
| `POST /api/ask` `{repo, question, history}` | cited answer + sources + call graph for any function named in the question (falls back to sources only if the LLM is unavailable) |

## Safety limits (public demo)

- Only `github.com` URLs are accepted (no fetching arbitrary/internal URLs).
- **Only public repos are ever downloaded**, whichever token is in use: with `GITHUB_TOKEN` or the bot App's token, the
  repo's visibility is checked right before its code or a PR diff is fetched (a pinned commit link can't skip it),
  because a token could otherwise read private repos it has access to and indexed code is visible to everyone.
- Download capped at 40 MB; files over 200 KB, binaries, symlinks, `..` paths, `node_modules`/`vendor`/build output are skipped.
- Downloaded code is stored as text and never executed (pytest is pinned to `tests/` so it can't collect the downloaded repo's tests).
- `get_file` refuses paths outside the repo.
- Per-IP limits: 5 index jobs/hour, 30 questions/10 min. Behind a proxy (`TRUSTED_PROXIES=1`, set in the Dockerfile) the IP is read from the **right** end of `X-Forwarded-For`, the hop the platform's proxy added, so a visitor can't dodge the limit by sending a fake header.
- One repo is indexed at a time (`MAX_PARALLEL_JOBS`); others show as *queued*. Indexing peaks at ~820 MB RAM in Docker, so give the server at least 1 GB.
- At most `MAX_REPOS` (40) indexes are kept; the oldest are deleted first.
- Cached call graphs and tours carry a logic version, so they're rebuilt automatically after an upgrade.

## Free beta from your own machine

No server or card needed: `scripts/beta.sh start` builds the production web app, starts the API and a worker, and
opens a free Cloudflare quick tunnel; it prints a public `https://….trycloudflare.com` link to share. The link changes
on each `start` (the PR bot's webhook is updated automatically), works while the machine is awake, and
`scripts/beta.sh restart` reloads `.env` without changing it. Rate limits use the visitor's real IP
(`TRUSTED_PROXIES=1`: Cloudflare appends it as the last `X-Forwarded-For` entry; a faked header is ignored), and
`/metrics` and the API docs aren't reachable through the link. `scripts/beta.sh stop` takes it down.

## Deploy

### Full stack on one server (recommended)

`docker-compose.prod.yml` runs everything behind **Caddy** with automatic HTTPS:

```
Internet ─▶ Caddy :443 ─┬─ /api/* ─▶ api (FastAPI)  ─┬─▶ Postgres (users, history)
   (HTTP → HTTPS)        └─ /*     ─▶ web (Next.js)   ├─▶ Redis (queue, job status, rate limits)
                                                       └─▶ data volume (indexes) ◀── worker × N (RQ)
Prometheus ── scrapes api /metrics + every worker ──▶ Grafana dashboard   (both on 127.0.0.1 only)
```

```bash
git clone https://github.com/Emonemon74/ask-my-codebase && cd ask-my-codebase
cp deploy/.env.prod.example deploy/.env.prod     # set DOMAIN, passwords, SECRET_KEY, LLM_API_KEY …
docker compose -f docker-compose.prod.yml --env-file deploy/.env.prod up -d --build
ssh -L 3001:localhost:3001 you@server            # then open http://localhost:3001 for Grafana
```

- Needs **≥ 4 GB RAM** for 2 workers (each indexing job peaks ~800 MB); `WORKER_REPLICAS=1` on 2 GB.
- Missing secrets stop `docker compose` with a clear message instead of starting with empty passwords.
- Images run as non-root; the embedding model and all parsers are baked in at build time.
- `/api/readyz` checks the database and Redis; `/metrics` is never routed by Caddy.
- **CD:** `.github/workflows/deploy.yml` builds both images on every push to `main` and pushes them to
  `ghcr.io/<owner>/ask-my-codebase-{api,web}`; if `DEPLOY_HOST`, `DEPLOY_USER` and `DEPLOY_SSH_KEY` secrets are set it
  pulls and restarts them on the server over SSH (set `IMAGE_PREFIX` in `deploy/.env.prod` to use the registry images).

**Tested locally** (whole stack in Docker, `DOMAIN=localhost` on ports 8080/8443): HTTPS + HTTP→HTTPS redirect,
security headers, `/metrics` 404 from outside, a repo indexed by the worker container, answers streamed through Caddy
(sources in 0.14–0.19 s, first word 0.8–1.3 s warm), Prometheus scraping the API and the worker (found through Docker
DNS), Grafana provisioned with the dashboard, and every dashboard query checked against live Prometheus. Loading the
embedding model at startup cut the first question after a restart from 6.5 s to 2.6 s.

### Single container (Railway / Render)

The API image alone (`Dockerfile`, `railway.json`, `render.yaml`) still works: without `REDIS_URL` it indexes in-process,
and without `DATABASE_URL` it uses SQLite in the data volume. The image runs as a non-root user, and these platforms
mount volumes as root: on Railway set `RAILWAY_RUN_UID=0`. Railway CLI: `railway init`, `railway variable set
LLM_API_KEY --stdin`, `railway volume add -m /app/data`, `railway up`, `railway domain`.

**AI budget:** Groq's free tier gives the main model about 200k tokens/day (~30 answers). When it runs out, answers
automatically come from `LLM_FALLBACK_MODELS` (default `qwen/qwen3.8-27b`, then `openai/gpt-oss-20b`), each with its
own budget. For real traffic, use a paid key.

Optional settings: `GITHUB_TOKEN` (GitHub API limit 60 → 5,000/hour; when the PR bot is set up its App token is used
automatically, so this is rarely needed), `MAX_REPOS`, `MAX_LOADED_INDEXES`,
`MAX_PARALLEL_JOBS`, `REWRITE_QUERIES`, `RERANK_MODEL`, `METRICS_ENABLED`, `PRELOAD_MODEL` (see `amc/config.py`).

## Observability

Prometheus metrics (`amc/metrics.py`): requests and latency per route *template* (not per repo, so label counts stay
bounded), time to first word and full answer, answers by outcome, LLM calls by model and outcome (rate limits show
which fallback model answered), index jobs, duration and size, queue depth, impact reviews. The provisioned Grafana
dashboard (`deploy/grafana/dashboards/ask-my-codebase.json`) has 17 panels: overview stats, traffic, answers and AI,
indexing, and the PR bot (analyses by result, webhooks by event and response).

## Design docs

- [`docs/HLD.md`](docs/HLD.md): problem, architecture, main flows, design decisions and trade-offs, security, scaling path
- [`docs/LLD.md`](docs/LLD.md): every module's data structures and algorithms, API table, concurrency, known issues and their status
- [`docs/ROADMAP.md`](docs/ROADMAP.md): what's done and what's next, each step with a measurable "done when"

## Development

```bash
uv sync
uv run pre-commit install      # once: lint + format + types + tests run before every commit
uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q
```

## Tests

```bash
uv run pytest -q        # 296 tests, ~7 s, offline (GitHub, the LLM and the embedder are faked)
```

CI runs them on Postgres as well. Covers the PR bot (signatures, redeliveries, one comment per PR, superseded
commits, failures and retries, AI-text sanitising, the Redis-worker path), docs-only detection, accounts and
history, workers and rate limits, plus streaming (event order, AI down before the first word, cut off mid-answer keeps the partial text, rate limit), the call graph (every resolution rule and each wrong-edge case above), the repo tour (file ranking, made-up-path filtering, caching, AI-down fallback), URL validation, file filtering, tarball safety (links, traversal, binaries), tree-sitter splitting (incl. new syntax, decorators, comments, big classes), BM25, and index build/load/search with a fake embedder (offline).

## Stack

**Backend:** Python 3.13 · FastAPI · SQLAlchemy 2 + Alembic · Postgres / SQLite · Redis + RQ workers · FAISS ·
fastembed (`BAAI/bge-small-en-v1.5`, ONNX, CPU) · tree-sitter · BM25 · MCP Python SDK · any OpenAI-compatible LLM
(Groq by default, with fallback models) · Prometheus client

**Frontend:** Next.js 16 (App Router) · React 19 · TypeScript · Tailwind 4 · React Flow

**Ops:** Docker (non-root images) · Docker Compose · Caddy (automatic HTTPS) · Prometheus · Grafana ·
GitHub Actions (lint, types, tests on Postgres, web build, image publishing to GHCR, SSH deploy)
