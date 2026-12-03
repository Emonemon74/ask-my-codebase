# Ask My Codebase — Low-Level Design (LLD)

> Status: reflects `main` (Dec 2, 2026), after the fixes recorded in §16. Big picture: [`HLD.md`](HLD.md).
> Each section: responsibility → data structures → algorithm → limits / known issues.

## 0. Module map

| Module | Responsibility | Depends on |
|---|---|---|
| `config.py` | all settings from env / `.env` (`pydantic-settings`) | — |
| `fetch.py` | parse GitHub URLs, resolve commit, download + filter tarball | config |
| `chunker.py` | split files into pieces (tree-sitter / markdown / line windows) | — |
| `index.py` | embeddings, FAISS, BM25, hybrid search, save/load | chunker, config |
| `registry.py` | index jobs, queue, on-disk catalogue, LRU of loaded indexes, eviction | fetch, chunker, index |
| `retrieval.py` | one retrieval pipeline: search [+ rewrite] [+ rerank] [+ graph expansion] | index, rewrite, rerank |
| `rewrite.py` / `rerank.py` | optional query rewriting (LLM) / cross-encoder reranking | llm / fastembed |
| `llm.py` | prompts, chat + streaming, model fallback, token pacing, citations | config, index |
| `callgraph.py` | definitions + calls → graph; resolution rules; describe/impact | chunker (parsers) |
| `overview.py` | repo tour: facts, file ranking, one AI call, path validation | index, llm |
| `impact.py` | diff → changed symbols → affected → tests → risk → removed-but-still-called → AI review; GitHub PRs | callgraph, llm, fetch |
| `api.py` | FastAPI routes, rate limiting, SSE | everything above |
| `mcp_server.py` | MCP tools over stdio | registry, index, callgraph, impact, overview |

```mermaid
classDiagram
    class Registry {
      root: Path
      _indexes: OrderedDict~str, RepoIndex~
      _jobs: dict~str, Job~
      _lock: Lock
      _slots: Semaphore
      list() list~dict~
      resolve(ref) str?
      get(rid) RepoIndex
      start(url, background) Job
      _run_job(job, repo, sha, ref)
      _evict(keep)
    }
    class Job { id; slug; status; message; done; total; started; seconds }
    class RepoIndex {
      folder; chunks: list~Chunk~; index: faiss.Index; meta: dict
      bm25: BM25; is_test: ndarray
      build(folder, chunks, meta, progress)$
      load(folder)$
      search(query, k, mode, path_prefix, keyword_weight) list~Hit~
      file_text(path) str?
    }
    class BM25 { k1; b; tfs; lens; avg; idf; scores(query) ndarray }
    class Chunk { path; start; end; kind; name; text }
    class Hit { chunk; score; dense_rank; keyword_rank }
    class CallGraph {
      nodes: list~Node~; edges: list~Edge~
      callers_of; callees_of; by_short
      build(files)$
      find(name, path) list~Node~
      impact(node_id, depth)
    }
    class Node { id; path; name; kind; start; end; is_test }
    class Edge { src; dst; line; how }
    Registry "1" o-- "*" Job
    Registry "1" o-- "0..4" RepoIndex
    RepoIndex *-- BM25
    RepoIndex o-- "*" Chunk
    Hit --> Chunk
    CallGraph *-- "*" Node
    CallGraph *-- "*" Edge
```

---

## 1. Configuration (`config.py`)

One `Settings` object, read from env vars or `.env`. Groups:

| Group | Keys (default) |
|---|---|
| Storage | `data_dir` (`./data`) |
| Embeddings | `embed_model` (`BAAI/bge-small-en-v1.5`) |
| LLM | `llm_base_url` (Groq), `llm_api_key`, `llm_model` (`openai/gpt-oss-120b`), `llm_fallback_models` (`qwen/qwen3.8-27b,openai/gpt-oss-20b`), `llm_tokens_per_minute` (0 = no pacing) |
| GitHub | `github_token` |
| Limits | `max_download_mb` 40, `max_file_kb` 200, `max_files` 4000, `max_chunks` 20000, `max_repos` 40, `max_loaded_indexes` 4, `max_parallel_jobs` 1 |
| Retrieval options | `rewrite_queries` False, `rewrite_cache`, `rerank_model` "", `rerank_top` 15, `rerank_fuse` False |
| Network | `trusted_proxies` 0 (1 in Docker) |

---

## 2. Fetching (`fetch.py`)

**URL parsing:** regex `GITHUB_URL` → `RepoRef(owner, name, ref?)`. Accepts `github.com/o/r`, `.git`, `/tree/<ref>`. Anything else → `FetchError` (this is the SSRF guard).

**`resolve_commit(repo, client)`**
1. `GET /repos/{slug}` → 404 "not public", 403 "rate limit", else `default_branch`.
2. If `ref` is already a full 40-char SHA it is used as is; otherwise `GET /repos/{slug}/commits/{ref}` → SHA.

**`download_files(repo, sha, client)`**
- Stream `codeload.github.com/{slug}/tar.gz/{sha}` into memory; abort once more than `max_download_mb` has arrived.
- For every tar member: only regular files (no links/devices); no absolute paths or `..`; strip the `<repo>-<sha>/` prefix.
- `wanted(path, size)`: no part of the path in `SKIP_DIRS` (`node_modules`, `vendor`, `dist`, `.venv`, …) or a dot-folder (except `.github`); size between 1 byte and `max_file_kb`; not `*.min.js`, `*.lock`, `*.map`, …; extension in `SOURCE_EXT` or a special name (`Dockerfile`, `Makefile`, …).
- Skip binaries (NUL byte in the first 8 KB) and non-UTF-8 files. Stop at `max_files`.
- Returns `dict[path, text]`. Empty → `FetchError("No source files")`.

---

## 3. Chunking (`chunker.py`)

`Chunk(path, start, end, kind, name, text)`; lines are 1-based and inclusive. `kind ∈ {function, method, class, module, section, lines}`.

**`chunk_file(path, src)`**
1. `.md`/`.rst` → `_chunk_markdown`: one piece per heading (levels 1–4).
2. Known extension (`LANGS`, 14 languages) → `_chunk_tree` with a cached tree-sitter parser.
3. Parse failure or unknown type → `_windows`: 60-line windows with 12 lines of overlap.

**`_chunk_tree` algorithm**
- Walk top-level nodes. A definition (`FUNCS` / `TYPES` per language) becomes a piece. Wrappers (`decorated_definition`, `export_statement`) and directly preceding comments are included, so decorators and doc-comments stay with the code.
- Classes/types longer than `MAX_CHUNK_LINES` (150) are split: each method becomes its own piece named `Class.method`.
- Code between definitions (imports, constants, top-level calls) is gathered into `module` pieces; runs shorter than `MIN_CHUNK_LINES` (3) are dropped.
- Over-long single definitions fall back to windows inside their span.

**`embed_text(c)`** = `"File: <path>\n<Kind>: <name>\n\n" + text[:700]`. Embedding only the first 700 characters (signature + docstring + start) roughly halved indexing time; BM25 still reads the full text.

---

## 4. Index and search (`index.py`)

### 4.1 Embeddings
- `get_model()`: lazy, thread-safe singleton `fastembed.TextEmbedding`, model files under `data/models`.
- `embed(texts, query)`: uses `query_embed` for questions (bge's query instruction), `embed` with batch 64 for code; L2-normalised so inner product = cosine.

### 4.2 Tokenisation (shared by BM25)
`tokenize(text)`: identifiers + numbers; each identifier is kept whole **and** split on `_` and camelCase (`get_current_user` → `get_current_user, get, current, user`).

### 4.3 BM25
- Build: `Counter` of terms per piece, lengths, average length, `idf = ln(1 + (N − df + 0.5)/(df + 0.5))`; `k1 = 1.2`, `b = 0.75`.
- Score: for each unique query term, loop over all pieces and add `idf · f·(k1+1) / (f + k1·(1 − b + b·len/avg))`.
- Indexed text = `path + name + full text`.
- **Measured:** the scoring is a Python loop over every piece for every term, O(terms × N). At the 20k-piece limit it takes 7–12 ms per query (3–5 terms), about the same as the dense side and small next to ~1.5 s to first words, so the inverted-index rewrite (roadmap 0.1) is deferred.

### 4.4 Build / load
- `build`: embed in steps of 256 (reports progress) → `IndexFlatIP(dim)` → write `index.faiss`, `chunks.json`, `meta.json` (adds `chunks`, `embed_model`, `dim`).
- `load`: read the three files; BM25 and the `is_test` mask are rebuilt in memory (not stored).

### 4.5 `search(query, k=8, mode="hybrid", path_prefix=None, keyword_weight=None)`
1. `pool = max(50, 6k)` (or all pieces when `path_prefix` filters).
2. Dense: FAISS top `pool` for the query vector.
3. Keyword: BM25 on query tokens minus `STOPWORDS` (filler words like "where", "how", "handled"); keep scores > 0.
4. Optional path filter on both lists.
5. **Weighted reciprocal rank fusion**: `score(i) = Σ w / (60 + rank + 1)`. Dense weight 1.0. Keyword weight 1.0 if the query matches `CODE_TOKEN` (snake_case, camelCase, `CONST_NAME`, `x.y(`, `f()`), else `KEYWORD_WEIGHT = 0.2`. In `dense` or `keyword` mode only that list counts.
6. Unless the query mentions "test": pieces whose path matches `TEST_PATH` are multiplied by `TEST_PENALTY = 0.6`.
7. Return top-k `Hit(chunk, score, dense_rank, keyword_rank)`.

`file_text(path)`: resolves under `<folder>/files` and refuses anything outside it.

---

## 5. Registry and jobs (`registry.py`)

**IDs:** `repo_id = f"{owner}__{name}__{sha[:12]}".lower()`.

**`Job`**: `status ∈ queued → downloading → chunking → embedding → ready | error`, plus `done/total` (embedding progress), `message`, `seconds`.

```mermaid
stateDiagram-v2
    [*] --> queued: start(url)
    queued --> downloading: got a slot (Semaphore)
    downloading --> chunking
    chunking --> embedding
    embedding --> ready: temp folder renamed
    downloading --> error: FetchError / HTTP
    chunking --> error: too many pieces
    embedding --> error: any exception
    error --> queued: start(url) again
```

**`start(url, background=True)`**: parse → resolve SHA (network, outside the lock) → under `_lock`: return the existing job unless it errored; if `meta.json` exists, return a `ready` job; else create a job and start a daemon thread running `_run`.

**`_run`**: acquire `_slots` (`Semaphore(max_parallel_jobs)`) → `_run_job` → `_evict(keep=id)`.

**`_run_job`**: download → chunk every file in sorted order → fail if more than `max_chunks` → write files and index into `.<id>.tmp` → `rename` to the final folder (readers never see a half-written index) → `finally` removes the temp folder. `FetchError` messages go to the user; other exceptions are logged and reported by type only.

**`get(rid)`**: under `_lock`: load from disk if not in memory; refuse (`KeyError` → API 409) if `meta.embed_model` differs from the current setting; insert and pop the oldest while over `max_loaded_indexes`; `move_to_end` (LRU).

**`_evict`**: sort `meta.json` files by mtime, delete folders beyond `max_repos` (never the one just built), and drop their in-memory index and job.

**`resolve(ref)`**: accepts an id, `owner/name` or a GitHub URL → newest matching id.

---

## 6. Retrieval pipeline (`retrieval.py`, `rewrite.py`, `rerank.py`)

`retrieve(idx, question, k, *, rewrite?, rerank_model?, rerank_top?, rerank_fuse?, allow_llm)` → `Retrieval(hits, ms per stage, rewritten)`:
1. `idx.search(question, k = pool)`, where `pool = 30` if a later stage will reorder, else `k`.
2. **Rewrite** (if on and the question has no code-like token): an LLM turns the question into likely code words (≤ 80 tokens, cached in JSON by question hash together with the original call's latency). Search again with it and fuse both lists with RRF.
3. **Rerank** (if a model is set): a fastembed `TextCrossEncoder` scores `(question, embed_text(piece))` for the top N. Either replace the order, or with `fuse` blend `1/(60+old) + 1/(60+new)`.
4. Return top-k and timings.

**Callers:** `/api/ask`, `/api/ask/stream`, `/api/search` (hybrid mode) and MCP `search_code` all call `retrieve()`, so `REWRITE_QUERIES` / `RERANK_MODEL` apply everywhere (`retrieve` also takes `path_prefix`). `/api/search` with `mode=dense|keyword` queries one side of the index directly, as a diagnostic.

---

- **Graph expansion** (`expand_with_graph`, off by default: `GRAPH_EXPAND` seeds, `GRAPH_SLOTS` places,
  `GRAPH_DECAY`): the top seeds' direct callers/callees over confident edges (not ambiguous/override; tests only when
  the question mentions tests) become candidates at `decay` x the seed's score. Slot mode keeps the top k - slots
  hits; the reserved places go first to remaining hits the graph also points to, then to the best expansions, then
  to the remaining hits. Score mode merges by score. Measured as not proven on held-out data (eval/README.md).

## 7. LLM layer (`llm.py`)

**Answer prompt** (`build_messages`): system rules (answer only from excerpts, cite `[n]`, name file + function, use call-graph facts, say so if the answer isn't there) → the last 6 history turns (each ≤ 4,000 chars) → user message with `Repository`, the excerpts `[n] path lines a-b (kind name)` in code fences (≤ 24,000 chars in total), optional call-graph facts, and the question.

**`chat(msgs, max_tokens, json_mode, model, info)`**
- No key → `LLMUnavailable`.
- Models = `[model]` if given explicitly (eval judge), else `[llm_model, *fallbacks]`.
- For each model: `_pace` (optional rolling-minute token budget, per model) → call. **Only rate-limit errors** move on to the next model; any other error → `LLMUnavailable` with a message fit for users (key rejected / busy).
- Records the model used and the API call's duration (excluding pacing waits) in the caller's `info` dict, so concurrent requests never share these values. One `OpenAI` client is reused per endpoint/key.

**`stream_chat`**: same fallback for *opening* the stream. An error before the first piece → `LLMUnavailable`; after it → `LLMInterrupted` (the caller keeps the partial text). `finally: stream.close()` stops generation when the client disconnects.

**`fix_citations`**: `【3】` / `【3†L1-L4】` → `[3]`.



---

## 8. Call graph (`callgraph.py`)

**Data:** `Node(id, path, name, kind, start, end, is_test)` (names are qualified, e.g. `Signer.sign`; one `module` node per file for top-level code). `Edge(src, dst, line, how)`, where `how ∈ self | super | same-file | import | unique-name | ambiguous | override`, prefixed `reference/` when a function is *passed* rather than called (`Depends(get_current_user)`, `onClick={handleDone}`).
Indexes: `callers_of[dst]`, `callees_of[src]`, `by_short[last name part] → ids`.

**Build (`CallGraph.build(files)`)**
1. Per file with a known grammar: `_definitions` (functions, methods, classes and their line ranges) and `_calls`, which yields `(line, name, is_member, receiver, kind)` for every call node and every bare identifier passed as an argument.
2. Each call is attached to the innermost definition containing its line (else the file's module node).
3. **Resolution order** for a callee name:
   1. `self.x()` / `this.x()` → same class (and through inheritance: subclass overrides, `super().x()` → parent class), using `_resolve_inheritance` (walks bases up to 60 steps).
   2. same file;
   3. a file this file **imports** (import blocks parsed with `IMPORT_BLOCK`, including multi-line imports; file-stem matching like `dropdown-menu`);
   4. the only definition with that name in the repo;
   5. otherwise up to 3 candidates marked `ambiguous`.
4. **Precision rules** (each added after a wrong edge was found by hand): never cross language families (`FAMILY`); names imported from, or called on, a module outside the repo are libraries; real code never resolves into test files; `reference/` edges only point at functions/classes; dunder methods skipped; plain-word member calls (`.get`, `.append`) and very common names (`SKIP_NAMES`) skipped unless distinctive (`DISTINCT` / `MEMBER_DISTINCT` regexes); Go method calls need a distinctive name.
5. `VERSION = 4` is stored in `callgraph.json`; on a mismatch the graph is rebuilt.

**Queries:**
- `find(name, path?)`: exact qualified name, then short name; filter by path.
- `impact(node_id, depth=3)`: BFS over `callers_of`, at most `MAX_IMPACT` = 200.
- `describe(graph, node, meta, link)`: callers (file + line + how), callees, tests reaching it, impact counts (definitions/files, tests counted separately). Used by the API, MCP and the UI diagram.
- `symbols_in(graph, text, limit=2)`: finds function names mentioned in a question, so `/api/ask` can attach graph facts.

**Concurrency:** `get_graph(idx)` holds a per-repo lock (`_locks[id]`) so the graph is built once.

---

## 9. Repo tour (`overview.py`)

1. `gather_facts`: README (≤ 3,500 chars), folder tree (depth 2), manifests (`pyproject.toml`, `package.json`, `go.mod`, …, ≤ 1,200 chars each), entry points (`ENTRY_NAMES`), deploy files, languages, file count.
2. `rank_files`: for each distinctive name (`DISTINCT`, length ≥ 4) defined in a source file, count the *other source files* that mention it (docs/tests don't count); `components/ui` / `vendor` are weighted 0.2; generated files (`_pb2.py`, `migrations/`, `.d.ts`) are excluded → top 25.
3. One `llm.chat(json_mode=True, max_tokens=1800)` with the facts.
4. `validate(tour, paths)`: every `path` in `start_here` / `parts` must exist (or exist as a folder); invented ones are dropped and counted.
5. Add GitHub URLs; cache to `overview.json` with `VERSION = 1` only when the AI succeeded; otherwise return `fallback_tour(facts)` with a notice.

---

## 10. Change impact (`impact.py`)

**`parse_diff(text) → DiffInfo{changed: path→set[line], deleted_files, removed_defs, text}`**
- Tracks `diff --git`, `+++` (`/dev/null` = deleted file), `@@ -a,b +c,d @@` (sets the new-side line counter).
- `+` line → mark it, counter + 1. Context line → counter + 1. `-` lines are collected into a run.
- At the end of a `-` run: if it contains definition lines (`DEF_LINE` regex) → `removed_defs`; else if no `+` lines follow (pure deletion) → mark the line just before (that function lost code); a replacement is marked by its `+` lines only (never counted twice).

**`changed_symbols`**: for each changed line, the **innermost** non-module node containing it (smallest `end − start`). Files with no graph → `not_analysed`; files where only top-level code changed → `module_level_only`.

**`affected_by(graph, changed, depth=3)`**: BFS over `callers_of`, each node once at its shortest distance, module nodes skipped, `via` path kept, `confident = False` once any link on the path is `ambiguous` or `override`. At most `MAX_AFFECTED` = 300.

**`tests_to_run`**: test nodes among changed + affected (not classes) → `TestRef(id, path, name, framework, direct)`:
`pytest` → `path::Class::test`; `go` → `go test ./dir -run '^Name$'`; jest/vitest/junit/cargo → the file.

**`risk_for(node)`**
- Signals: real (non-test, non-module) callers; callers' top-level folders different from the node's; whether a test reaches it (checked per changed symbol with its own BFS); public (`PUBLIC_MARKERS` regex on the 3 lines above the definition: route/CLI decorators, `export`, `pub`, Spring mappings — or a non-underscore Python function/class).
- `score = 3·[callers≥8] + [callers≥3] + [other folders] + [untested ∧ (has callers ∨ public)] + [public]` → `high ≥ 4`, `medium ≥ 2`, else `low`.

**`analyse(idx, diff, depth)`** → JSON: `summary`, `changed` (+risk), `affected`, `tests`, `module_level_only`, `not_analysed`, `deleted_files`, `removed_definitions`, `removed_still_called`, `review`, `notice` (+ `no_patch`, `pr` for PR input).

**`add_review`**: if nothing changed → notice; else one `llm.chat` with `REVIEW_SYSTEM` (three sections, use only the facts, mention `confident: false`), facts text and the first 6,000 chars of the diff.

**`fetch_pr(url)`**: `PR_URL` regex → `GET /pulls/{n}` (404/403 handled; more than 300 changed files refused) → page through `/pulls/{n}/files` (100 per page), rebuilding a unified diff from each file's `patch` (removed files become `+++ /dev/null`). Cached 10 min in `_pr_cache`.

**Removed definitions (roadmap 7.1):** `defined_name(line)` tries `DEF_PATTERNS` — `def/class/function/fn/func/fun/struct/interface/trait/enum` (with `export`/`async`/`pub`), Go methods `func (r *T) Name(`, `const f = (...) =>` / `= function`, assigned functions `res.json = function`, and Java/C#-style modified methods. `still_called(idx, graph, removed)`: for each removed name that no longer exists anywhere in the new code (a moved function is fine), text-search the indexed new code for calls (`name(` or `.name(`, skipping definition lines and comments) → `removed_still_called: [{name, uses: [{path, line, url}]}]`, shown as **Likely broken**. Generic names (`SKIP_NAMES`, < 4 chars) are skipped.

`fetch_pr` keeps an LRU of at most 64 PRs; files GitHub sends without a `patch` (binary or too large) are returned as `no_patch` and shown, not skipped silently.

⚠️ **Remaining limits:** definition patterns read one line, so multi-line signatures can be missed (next step: tree-sitter on the old side); parameter/signature changes are not checked yet (roadmap 7.2).

---

## 10b. PR bot (`bot.py`, `githubapp.py`, `bot_setup.py`)

- **Webhook** `POST /api/github/webhook`: 503 if the App isn't configured; 401 unless `X-Hub-Signature-256` is the
  HMAC-SHA256 of the raw body (constant-time compare). `handle_event`: `ping` → pong; only `pull_request` with
  action `opened|synchronize|reopened|ready_for_review`, open, not draft (unless `BOT_REVIEW_DRAFTS`); private repos
  recorded as `skipped`. A `BotRun` row is unique per (repo, PR, head commit); an `IntegrityError` means a redelivery
  → 200 `duplicate` (a previously `error` run is reset and retried). Then `_start` enqueues `process_run` on RQ
  (`REDIS_URL`) or starts a thread.
- **Auth**: `app_jwt` (RS256, `iat` −60 s, 10 min); `installation_token` caches per installation until 5 min before
  `expires_at` (parsed as UTC). The token goes into `fetch.token_override` (a `ContextVar`) for the job, so
  `resolve_commit`, `fetch_pr` and the authenticated tarball download use it, and it's reset in `finally`.
- **Job** `process_run`: create or edit the PR's comment ("Analysing…", reusing the latest stored `comment_id`) →
  `fetch_pr(use_cache=False)`; stop as `superseded` if the head moved → `registry.start(index_url, background=False)`,
  waiting up to `BOT_INDEX_WAIT_SECONDS` if another job is indexing the same commit → `impact.analyse` →
  `add_review` (if `BOT_AI_REVIEW`) → `render_comment` → edit the comment. Errors set `status=error` and replace
  "Analysing…" with a failure note. Outcomes counted in `amc_bot_runs_total{result}`.
- **Comment**: marker `<!-- ask-my-codebase:impact -->`; risk table (tests listed separately), likely broken,
  affected/tests/AI review in `<details>`, link to the full report; shortened above 60,000 characters (GitHub's
  limit is 65,536). Untrusted text: paths/names go through `_code()` (no backticks, no newlines); AI text through
  `sanitize_ai()` (HTML escaped, images/links/URLs removed, `@` followed by a zero-width space).
- **Setup** `amc-bot-setup`: binds 127.0.0.1, serves a form that posts the manifest (contents read, pull requests
  write, metadata read; event `pull_request`) to GitHub with a random `state`; the callback checks `state`, converts
  the one-time code (`POST /app-manifests/{code}/conversions`) and writes `github-app.pem` / `github-app.env` with
  mode 0600 (created private via `os.open`), optionally appending missing keys to `.env`.
- **Data**: `bot_runs` (migration `da6daceed346`): installation, repo, PR, head commit, status, detail, comment id,
  summary; `GET /api/github/runs` lists non-skipped runs.

## 10a2. Implicit callers and HTTP routes (`impact._implicit_callers`, `callgraph._route_edges`)

- `affected_by` also follows, for a special method (`X.__init__`, `__enter__`, `__exit__`, `__call__`...), the
  callers of its class `X` (same file): those methods run without being named.
- Route edges (`how="route"`, graph `VERSION` 6): route declarations `@<obj>.<get|post|...|route|api_route>("/path")`
  in Python files, with `<obj> = ...Router(prefix="...")` prefixes; each `{param}` matches one segment. In test files,
  `.get/.post/...("/url")` (f-string `{expr}` -> one segment, query string dropped) links the innermost enclosing
  definition to the handler when method and URL match exactly one route.
- Measured with `eval/impact_coverage.py` (per-test coverage as ground truth); see eval/README.md.

## 10a3. Removed but still called (`impact.still_called`)

- For each deleted definition name (keywords like `if` are never names): skip generic/special names and names the
  graph still has; then skip if the new code still defines it in any form (`_definition_patterns`: nested or
  conditional `def`/`class`, JS `function/const/let/var/class`, Go `func`, assignment, `as name` alias, parameter,
  `for`/`lambda` variable) or imports it from a library (`from <module not in the repo> import name`, JS non-relative
  `import`). Uses: `name(` not preceded by `.`/word, or `self.name(` / `cls.name(` / `this.name(`; not comments or
  definitions. Measured on merged history: 22 alerts → 1 (a real shipped bug); see eval/README.md.

## 10a4. Docs drift (`docsdrift.py`, `impact.docs_drift`)

- Names: deleted definitions that `impact.gone_names` says are gone (shared with `still_called`).
- Docs: `.md`/`.mdx`/`.rst`, not changelogs (`CHANGES`, `HISTORY`, `NEWS`, release notes...). Code text per line:
  inline spans (`` `x` ``, ``` ``x`` ```), fenced blocks, RST literal blocks (indented after `::`).
- A mention counts if it is a reference (`_reference`): the whole span is `name`/`name()`/`<repo module>.name`, or
  a `name(` call / `@name` / import that is not inside a string, not `<name>`/`*name`, not another object's member
  (`anyio.name()`), and the line doesn't define `name` itself. Result `docs_drift[]`, summary `docs_drift`; shown in
  the text report, AI facts, bot comment and web report.

## 10b2. Signature changes (`signatures.py`)

- For each code-changed Python function/method (not tests: pytest fills their parameters): the old definition is
  rebuilt from the diff (`docsonly.old_version` + `_old_range`); both are parsed with tree-sitter into `Param(name,
  kind=pos_only|pos_or_kw|kw_only|var_pos|var_kw, has_default)`. `@overload` stubs are replaced by the last
  same-named sibling without `@overload` (the runtime implementation); the call graph stretches the first
  definition's node over directly following redefinitions so the implementation's lines belong to it.
- Unchanged parameter lists stop here. Otherwise every non-reference, non-ambiguous caller edge is followed (for
  `X.__init__` also the class `X`, whose calls are constructor calls); because the graph keeps one edge per pair,
  the caller's whole body is scanned for calls to the name (module-level callers: just the edge's line), each call
  checked once by (path, line, column).
- `check_call`: splats -> skip; `self`/`cls` is bound unless `Class.method(obj, ...)` (receiver = the class name;
  classmethods always bound; staticmethods never); errors: positional overflow (no `*args`), a keyword the new
  parameters don't take (no `**kwargs`; positional-only names count as unknown), a required parameter left unfilled.
- Decorators other than `staticmethod`, `classmethod`, `property`, caches, `override`, `abstractmethod`, `final` and
  `overload` may change the signature: the change is reported, calls are not checked (`skipped`).
- Output: `signature_changes[]` (old/new shown, human-readable changes, `broken_calls`, `checked_calls`, `skipped`);
  `impact.likely_broken()` = removed-still-called + broken calls (CLI exit 3, bot summary, saved reviews).
- Call-graph rule added with it: `ClassName.method()` where `ClassName` is one of the repo's classes links to that
  class's method (`how="class"`; several matches -> ambiguous). Graph `VERSION` 5.

## 10b3. Code health (`health.py`)

- Unused = a function/method/class (not test code) with no incoming edge, not an entry point (decorated; special
  method; `test*`/`Benchmark*`/`Example*`/`Fuzz*`; `.d.ts`; under `migrations/` or `alembic/`; `main` or named in
  `pyproject.toml`/`setup.cfg`/`package.json`/...; `export`; a method of a class with a base outside the repo, dotted
  bases included), linkable by the call graph (not in `SKIP_NAMES`, 3+ chars, defined at most 3 times; methods and Go
  receiver functions need a `_` or camelCase name), and whose name appears nowhere else in the repo's source.
  `_name` -> `unused`, else `unused_public` ("no caller in the repo": may be API).
- Hotspots: distinct non-test callers (and their files), most first.
- Untested (only with coverage: `executed_lines(file)`): called public Python functions none of whose body lines ran.
  Without coverage it is omitted: from the call graph it was wrong for 74% of flagged functions (eval/README.md).
- `GET /api/repos/{rid}/health`, web `/repos/[id]/health`, `amc health [PATH|owner/repo] [--coverage F] [--json]`.

## 10c. CLI (`cli.py`)

- `amc impact [PATH] [--base REF] [--depth N] [--json] [--review]`: the repo root comes from `git rev-parse
  --show-toplevel`. Base: `@{upstream}`, else `origin/HEAD`, `origin/main`, `origin/master`, else a local
  `main`/`master` that isn't the current branch (on `main`, comparing with `main` would hide unpushed commits).
  Diff: `git diff <merge-base(base, HEAD)>`, so committed-but-unpushed and uncommitted edits both count.
- `snapshot()`: tracked + untracked-not-ignored files (`git ls-files -co --exclude-standard`) passing `fetch.wanted`,
  read as UTF-8 (others skipped), copied to `data/local/<name>-<sha256 of paths+contents>`; an unchanged tree reuses
  its folder and cached call graph. `LocalRepo` offers only what `impact.analyse` uses (`folder`, `meta`,
  `file_text`), so no embeddings are built. URLs in the result become `path:line`.
- Exit codes: 0 ok, 2 usage/git error, 3 when `removed_still_called` is non-empty (for pre-push hooks / CI).
- `amc index URL`, `amc ask REPO "q" [-k] [--no-ai]` (same retrieval, call-graph facts and prompt as
  `/api/ask/stream`; printed a line at a time so citations are normalised), `amc repos`.

## 11. HTTP API (`api.py`)

| Method & path | Body / params | Rate limit | Returns |
|---|---|---|---|
| `GET /` | — | — | `web/index.html` |
| `GET /api/healthz` | — | — | `{ok, llm, embed_model}` |
| `GET /api/repos` | — | — | list of `meta.json` |
| `POST /api/repos` | `{url ≤ 300}` | index | `Job` (400 on `FetchError`) |
| `GET /api/repos/{id}/status` | — | — | `Job` or `{status: ready}`; 404 |
| `GET /api/repos/{id}/overview` | `refresh` | ask (only when it must generate) | tour |
| `GET /api/repos/{id}/symbol` | `name ≤ 200`, `path?` | — | `{matches ≤ 10, detail}`; 404 |
| `POST /api/impact` | `{pr_url}` or `{repo, diff}`, `depth`, `review` | index (only when it starts a job), ask (review) | result (incl. `removed_still_called`, `no_patch`); **202** `{status: indexing, job}` while indexing |
| `POST /api/search` | `{repo, query ≤ 500, k ≤ 30, mode}` | — | `{repo, results}` |
| `POST /api/ask` | `{repo, question 2–1000, k ≤ 20, history ≤ 12}` | ask | `{answer, sources, graph, notice, model}` |
| `POST /api/ask/stream` | same | ask | SSE `meta` → `token`* → `done` \| `error{notice, partial?}` |

**Errors:** 404 repo not indexed; 409 indexed with a different embedding model; 422 validation; 429 rate limit.

**Rate limiting (`limit`)**: sliding window per `(bucket, ip)` with `deque`s of timestamps; `index` = 5/3600 s, `ask` = 30/600 s. When the table exceeds 10,000 keys, entries idle for an hour are purged.
**`client_ip`**: with `trusted_proxies = n`, take the n-th entry from the **right** of `X-Forwarded-For`; else the socket address.

**SSE framing:** `event: <name>\ndata: <json>\n\n`; headers `Cache-Control: no-cache`, `X-Accel-Buffering: no`.

---

## 12. MCP server (`mcp_server.py`)

`MCPServer` over stdio (the MCP SDK v2 name for what v1 called FastMCP); it shares the `Registry` and core modules with the API.

| Tool | Purpose |
|---|---|
| `index_repo(url)` | index (waits) and return the id |
| `list_repos()` | indexed repos |
| `repo_overview(repo)` | the tour as text |
| `who_calls(repo, symbol, path?)` | callers / callees / impact as text |
| `change_impact(repo, diff, depth=3)` | `impact.format_text` output |
| `search_code(repo, query, k=8, path_prefix?)` | ranked pieces with code and links |
| `get_file(repo, path, start, end?)` | file lines (path-checked) |

The assistant's own model writes the answer; no LLM key is needed for MCP use.

---

## 13. Frontend (`web/index.html`)

A single file, no build step. Repo picker → indexing progress bar (polls status) → tour → chat. The answer streams via `fetch` + a `ReadableStream` SSE parser; it repaints at most once per animation frame and temporarily closes an unfinished code fence while streaming. A small Markdown renderer escapes everything first and then adds a few tags (XSS-safe). `[n]` citations scroll to the source. A "Who calls this?" button draws an SVG diagram (callers → function → callees). There is a PR impact panel too. Light/dark via `prefers-color-scheme`.

---

## 13b. Workers and shared state (`jobs.py`, `worker.py`, `ratelimit.py`)

With `REDIS_URL` set:
- `Registry.start()` saves a `queued` `Job` in Redis (`amc:job:<id>`, JSON, 7-day TTL) and enqueues
  `worker.index_job(rid, owner, name, sha, ref)` on the RQ queue `amc-index` (timeout 30 min). A job already
  queued/running is returned instead of enqueuing a duplicate.
- `amc-worker` runs an RQ `SimpleWorker` (jobs run in the worker process: the embedding model stays loaded, and no
  `fork()` of a process with native libraries loaded, which is unsafe on macOS). `_run_job` saves the job at every
  step and on every embedding batch; each save refreshes `updated`, the heartbeat.
- `RedisJobStore.get` reports an active job with no save for `STALE_SECONDS` (600) as `error`, so a crashed worker's
  job can be started again.
- Rate limits: `RedisLimiter` keeps a sorted set of request timestamps per `(bucket, ip)`; trim, count and add run
  in one `MULTI/EXEC`; a refused request is removed again so it doesn't use up the window.
- Workers and API share the data folder (same machine or a shared volume). The API drops a cached index whose
  folder a worker evicted.

Without `REDIS_URL`: `MemoryJobStore` + `MemoryLimiter` + threads in the API process (unchanged behaviour).

## 14. Concurrency model

- uvicorn, **one process**. Sync FastAPI routes run in a thread pool.
- Index jobs: daemon threads; `Semaphore(max_parallel_jobs)` queues them.
- Locks: `Registry._lock` (jobs + LRU), `index._model_lock` (embedder singleton), `rerank._lock`, `rewrite._lock` (cache file), `callgraph._locks[id]` and `overview._locks[id]` (build once per repo).
- Without Redis, jobs and rate limits live in the API process (one API process). With `REDIS_URL` they are shared, so several API processes and any number of workers can run. Still per process: the PR cache and the LRU of loaded indexes (both safe to duplicate).

---

## 15. Testing

`pytest` (offline: fake embedder, mocked LLM/GitHub), 167 tests (history tests also on Postgres):

| File | Covers |
|---|---|
| `test_core.py` | URL parsing, file filters, tarball safety (links, traversal, binaries), chunking (new syntax, decorators, comments, big classes) |
| `test_index.py` | build/load/search round trip, test penalty, path prefix, `file_text` traversal block, tarball skipping |
| `test_retrieval.py` | rewrite (cache, skip on code tokens), rerank replace/fuse, RRF |
| `test_callgraph.py` | every resolution rule + each wrong-edge case |
| `test_impact.py` | diff parsing edge cases, innermost symbol, BFS/confidence, test ids, risk, PR assembly |
| `test_overview.py` | file ranking, invented-path filtering, caching, AI-down fallback |
| `test_stream.py` | SSE order, AI down before the first word, cut-off partial, model fallback |
| `test_api.py` | routes, 404/409/422/429 |
| `test_hardening.py` | X-Forwarded-For handling, queue, eviction, cache versions, LRU |
| `test_auth_history.py` | GitHub login (faked), forged state, open redirects, forged cookies, saved conversations and reviews, cross-user isolation, share/revoke, no empty conversations; runs on Postgres with `AMC_TEST_DATABASE_URL` (must name a `*_test` database) |
| `test_workers.py` | Redis job store, crashed-worker recovery, shared rate limits, queue → RQ worker → index (fakeredis) |

Quality gates: `ruff check`, `ruff format --check`, `pyright`, `pytest`, run by pre-commit locally and by GitHub Actions on every push and pull request (`.github/workflows/ci.yml`).

Evaluation (`eval/`) is separate from the tests: `run_eval.py` (R@k, MRR, multi-hop all@8/cover@8, latency, paired bootstrap Δ), `run_modes.py` (keyword vs dense vs hybrid), `run_faithfulness.py` (claim-level citation support, judged by a different model), `make_questions.py` (drafts questions, then hand review).

---

## 16. Known issues (summary)

| # | Where | Issue | Status |
|---|---|---|---|
| 1 | `api.py`, `mcp_server.py` | didn't use `retrieval.retrieve()` → rewrite/rerank settings ignored outside the eval | ✅ fixed: all search paths call `retrieve()` (test proves a rerank setting changes live results) |
| 2 | `index.BM25.scores` | O(terms × N) Python loop | ⏸ measured 7–12 ms at 20k pieces; rewrite deferred (roadmap 0.1) |
| 3 | `llm.last_call_ms/last_model` | globals shared by concurrent requests | ✅ fixed: per-call `info` dict (concurrency test) |
| 4 | `impact._pr_cache` | no size limit | ✅ fixed: LRU, 64 entries |
| 5 | `impact.fetch_pr` | files without `patch` silently skipped | ✅ fixed: reported as `no_patch` |
| 6 | `impact.DEF_LINE` | regex missed several definition styles | ✅ fixed: `DEF_PATTERNS` for 8 languages (21 cases); multi-line signatures remain (tree-sitter on the old side) |
| 7 | process state | jobs/rate limits lost on restart; single worker only | ✅ fixed when `REDIS_URL` is set: Redis job store + RQ workers + shared rate limits (in-process mode unchanged) |
| 8 | `llm.chat/stream_chat` | new `OpenAI` client per call | ✅ fixed: one client per endpoint/key |
