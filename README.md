# Ask My Codebase

[![CI](https://github.com/Emonemon74/ask-my-codebase/actions/workflows/ci.yml/badge.svg)](https://github.com/Emonemon74/ask-my-codebase/actions/workflows/ci.yml)

Paste a public GitHub repo, ask questions about its code in plain English, and get answers that link to the exact file and lines. The same search is available to Claude Code, Cursor and other AI assistants as an **MCP server**.

> *"Where is the logged-in user checked for API requests?"*
> → `backend/app/api/deps.py` → `get_current_user` (lines 30–46), with the code and a GitHub link.

## Repo tour ("Explain this repo")

Pick a repo and it first shows a one-page tour: what the project does, its stack, main parts, how it works end to end, **the 5 files to read first**, and suggested questions you can click.

- **Facts first, without AI (~0.05 s):** README, folder layout, dependency manifests, entry points, and a ranking of files by how many *other source files* use the functions/classes they define. Docs and tests don't count as users, plain-word names like `encrypt` are ignored (they match ordinary words), and UI-kit folders are down-weighted.
- **One AI call (~3 s)** turns the facts into the tour (JSON mode).
- **Every path the AI names is checked against the real repo; invented ones are dropped** (e.g. it dropped 1 made-up path on `pallets/itsdangerous`). Tours are cached per commit; if the AI is down you get a basic map from the facts and it retries next time.
- Also exposed to Claude Code/Cursor as the MCP tool `repo_overview`.

## Call graph ("who calls this? what breaks if I change it?")

Every function, method and class is a node; every call is an edge with the file and line it happens on. Click **Who calls this?** on any source, or ask *"What would break if I change `derive_master_key`?"*. The AI then gets the call-graph facts with the code, and the answer shows a diagram: callers → function → what it calls, plus how many definitions (and files) could be affected up to 3 call levels away, with tests counted separately.

Built from tree-sitter parse trees (~0.03–0.2 s per repo, cached per commit). A call's name is matched to a definition in this order: `self.x()` → same class; same file; a file this file **imports** (incl. multi-line imports and `dropdown-menu`-style file names); the only definition with that name; else up to 3 marked *ambiguous*. Functions passed as arguments count as uses (`Depends(get_current_user)`, `onClick={handleDone}`, base classes).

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

## Change impact ("what will this PR break? which tests should I run?")

Paste a GitHub pull request (or send a `git diff` to the API / MCP tool `change_impact`) and get, from the call graph:

1. **Changed functions**: diff lines mapped to the *smallest* function/method that contains them, each with a risk level and the reasons (callers, used from other folders, no test reaches it, public entry point such as a route or `export`).
2. **Could be affected**: callers up to 3 levels away, nearest first, with the path that reaches them. Links that are guesses (ambiguous names, possible overrides) are marked *uncertain*.
3. **Tests to run** as commands (`pytest path::Class::test`; the file for jest/vitest).
4. A short **AI review** (what changed / what could break / what to test) written *from those facts*; the lists never come from the AI. Without an AI key you still get everything else.

Diff reading details that mattered: deleting a whole function marks nothing (it's gone) and is reported under "removed"; deleting lines *inside* a function marks that function; a replaced line isn't counted twice. A PR whose commit isn't indexed yet starts indexing (poll `/api/repos/{id}/status`, then call again); re-checking doesn't use up the index quota.

### Hand-checked on real merged PRs

[`pallets/itsdangerous`](https://github.com/pallets/itsdangerous) PRs #406, #378, #377, #373, #371, each indexed at the PR's head commit. For every changed function I compared the files the tool says call it with a plain `git grep -w` of the code at that commit (imports, comments and the definition line excluded; generic names like `loads`/`sign` left out because text search can't tell them apart):

| | recall | precision |
|---|---|---|
| first version | 83% (34/41) | 100% (34/34) |
| + inheritance (`self.x()` in a subclass, `super().x()`, overrides) | **90%** (37/41) | **100%** (37/37) |

All 7 original misses were inheritance: `serializer.py` calls `self.iter_unsigners()`, but `TimedSerializer` overrides it. The 4 that remain are mixins calling `super().load_payload()`, where the target depends on Python's runtime method resolution order, which name-based analysis can't see. 22 changed functions over 5 PRs is a small sample, so read these as directional. The *tests to run* lists were spot-checked (e.g. #378 returns the 12 signer/serializer tests that exercise `Signer`) but I did not enumerate a ground truth for them.

## Streaming answers

Answers stream word by word over Server-Sent Events (`POST /api/ask/stream`). Sources and the call graph are sent **first**, before the AI starts writing, so there's something useful on screen within about half a second. Measured on THEncrypterX through Groq: sources at ~0.55 s, first words at ~1.5–1.6 s, full answer at ~2.9–3.3 s (vs. a blank wait for the whole answer before). When the free tier is slow (I've seen 14–18 s full answers), the gap is much bigger.

- If the AI fails before the first word you get the sources plus a notice; if the connection drops mid-answer, the partial answer is kept and marked as cut off.
- The upstream stream is closed if the browser goes away, so no tokens are wasted.
- The page repaints at most once per animation frame and temporarily closes an unfinished ```` ``` ```` block so half-written code renders cleanly.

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
# open http://localhost:8020
```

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
- Download capped at 40 MB; files over 200 KB, binaries, symlinks, `..` paths, `node_modules`/`vendor`/build output are skipped.
- Downloaded code is stored as text and never executed (pytest is pinned to `tests/` so it can't collect the downloaded repo's tests).
- `get_file` refuses paths outside the repo.
- Per-IP limits: 5 index jobs/hour, 30 questions/10 min. Behind a proxy (`TRUSTED_PROXIES=1`, set in the Dockerfile) the IP is read from the **right** end of `X-Forwarded-For`, the hop the platform's proxy added, so a visitor can't dodge the limit by sending a fake header.
- One repo is indexed at a time (`MAX_PARALLEL_JOBS`); others show as *queued*. Indexing peaks at ~820 MB RAM in Docker, so give the server at least 1 GB.
- At most `MAX_REPOS` (40) indexes are kept; the oldest are deleted first.
- Cached call graphs and tours carry a logic version, so they're rebuilt automatically after an upgrade.

## Deploy

The Docker image is self-contained (embedding model and parsers are baked in at build time). Needs **at least
1 GB RAM**: indexing peaks around 820 MB. Set `LLM_API_KEY` as a secret; `TRUSTED_PROXIES=1` is already set in
the Dockerfile for one platform proxy in front.

**Railway** (`railway.json` is included):
```bash
railway init                               # or `railway link` to an existing project
railway variable set LLM_API_KEY --stdin   # paste your Groq key (stays out of shell history)
railway volume add -m /app/data            # keep indexes across deploys
railway up                                 # build the Dockerfile and deploy
railway domain                             # get a public URL
```
**Render:** `render.yaml` is a blueprint (standard plan, 5 GB disk at `/app/data`).

**AI budget:** Groq's free tier gives the main model about 200k tokens/day (~30 answers). When it runs out, answers
automatically come from `LLM_FALLBACK_MODELS` (default `qwen/qwen3.8-27b`, then `openai/gpt-oss-20b`), each with its
own budget. For real traffic, use a paid key.

Optional settings: `GITHUB_TOKEN` (GitHub API limit 60 -> 5000/hour), `MAX_REPOS`, `MAX_LOADED_INDEXES`,
`MAX_PARALLEL_JOBS`, `REWRITE_QUERIES`, `RERANK_MODEL` (see `amc/config.py`).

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
uv run pytest -q
```

Covers streaming (event order, AI down before the first word, cut off mid-answer keeps the partial text, rate limit), the call graph (every resolution rule and each wrong-edge case above), the repo tour (file ranking, made-up-path filtering, caching, AI-down fallback), URL validation, file filtering, tarball safety (links, traversal, binaries), tree-sitter splitting (incl. new syntax, decorators, comments, big classes), BM25, and index build/load/search with a fake embedder (offline).

## Stack

Python 3.13 · FastAPI · FAISS · fastembed (`BAAI/bge-small-en-v1.5`, ONNX, CPU) · tree-sitter · BM25 · MCP Python SDK · any OpenAI-compatible LLM (Groq by default) · Docker
