# Ask My Codebase — Roadmap

What's next for the project: technical fixes and new features, in the order to build them.

> **Status (Dec 2, 2026):** Phases 0, 3 and 4 are done and Phase 7.1 is done; see the checklist at the end. Measured
> results are in [`../eval/README.md`](../eval/README.md); the current design is in [`HLD.md`](HLD.md) / [`LLD.md`](LLD.md).
Each phase lists **why**, **how** (files, approach), and **done when** (something you can measure or demo).

Deployment is out of scope here.

---

## Where the project is today

| Area | Status |
|---|---|
| Fetch | Public GitHub repos only (tarball, size-capped) — `amc/fetch.py` |
| Chunking | tree-sitter, 14 languages, markdown by heading — `amc/chunker.py` |
| Search | FAISS (bge-small, ONNX) + BM25, weighted RRF — `amc/index.py` |
| Answers | One search → one LLM call, cited, streamed over SSE — `amc/llm.py`, `amc/api.py` |
| Call graph | Name-based, precision-first rules, impact up to 3 levels — `amc/callgraph.py` |
| Repo tour | Facts first + one LLM call, paths validated — `amc/overview.py` |
| Interfaces | Web page, REST API, MCP server |
| Eval | 25 + 10 questions on one repo (R@k, MRR) — `eval/` |

**Main gaps:** only public GitHub repos; no CLI; every new commit means a full re-index; one-shot
retrieval can't follow multi-step questions; the call graph is only used for "who calls X", not for
reviewing changes; the eval set is small; BM25 scoring is slow on big repos.

---

## Target architecture

```
                ┌──────────── interfaces ────────────┐
                │  CLI (new)   Web/API   MCP server  │
                └───────┬───────────┬──────────┬─────┘
                        ▼           ▼          ▼
   sources:  GitHub tarball │ local folder (new) │ PR / git diff (new)
                        ▼
   core:     chunker → index (FAISS + fast BM25 + reranker) → callgraph
                        ▼
   features: ask (agentic, new) · tour · who_calls · impact (new) · health (new) · module map (new)
```

Rule: **every feature lives in `amc/` as a plain function**. CLI, API and MCP are thin wrappers that call it.

---

## Phase 0 — Foundations (do first, small)

### 0.1 Fast BM25
**Why:** `BM25.scores()` loops in Python over *every document* for *every query term*. At the
20,000-chunk limit that's slow on every question.

**How (`amc/index.py`):**
- Build an inverted index once at load time: `term → (doc_ids: np.ndarray, tfs: np.ndarray)`.
- Score with numpy: for each query term, compute the BM25 term score for just its postings, vectorised,
  then `np.add.at(scores, doc_ids, term_scores)`.
- Alternative: a `scipy.sparse` CSR doc-term matrix with precomputed BM25 weights, so a query is one sparse dot product.
- Keep the old class as `BM25Reference` in tests and assert the scores are the same.

**Done when:** same scores as before (test passes); a benchmark script shows query time on a
~10k-chunk repo before vs after (aim for 10×+).

### 0.2 Bounded memory for loaded indexes
**Why:** `Registry._indexes` keeps every loaded repo in RAM until it's evicted from disk.

**How (`amc/registry.py`):** an `OrderedDict` used as an LRU, plus a `max_loaded_indexes: int = 4` setting in `config.py`.
Call `move_to_end` on access and `popitem(last=False)` when over the limit.

**Done when:** a test loads 5 fake indexes and only 4 stay in memory.

### 0.3 Code quality tooling
- `ruff` (lint + format) and `pyright` or `mypy` in the dev dependencies; fix what they report.
- A `pre-commit` config.
- API tests with FastAPI `TestClient` for `/api/search`, `/api/repos/{id}/symbol`, and the 404/409/429 paths.

**Done when:** `uv run ruff check . && uv run pyright && uv run pytest` is clean.

---

## Phase 1 — Local folders + CLI

### 1.1 Index a local folder
**Why:** Private and work code can't be used today. It's also needed for the CLI and for diff review.

**How:**
- `amc/fetch.py`: add `read_local_files(root: Path) -> dict[str, str]`. Reuse `wanted()` and the same binary/UTF-8 checks.
  - Respect `.gitignore`: when the folder is a git repo, take the file list from `git ls-files -co --exclude-standard`;
    otherwise use the `pathspec` library.
  - Never follow symlinks out of `root`.
- Repo identity: `local__<folder-name>__<key>`, where `key` is the git `HEAD` sha (plus `-dirty` + a hash of
  `git diff` when there are uncommitted changes). For non-git folders, use a hash of (path, mtime, size) for all files.
- `registry.py`: add `start_local(path)`, which shares `_run_job` (split "get files" out of it).
- `blob_url()`: for local repos, return a relative path (`path#L10-L20`) instead of a GitHub link. Store
  `source: "github" | "local"` in `meta.json`.

**Done when:** `amc index .` on this repo works and search results point at local files.

### 1.2 CLI (`amc/cli.py`)

> **Partly done (Dec 3, 2026):** `amc impact` works on the local working tree (uncommitted and unpushed
> changes, compared with the upstream branch; only the code and the call graph, so no network, embeddings or AI
> key; exit code 3 on a likely-broken call), plus `amc index` / `amc ask` / `amc repos` for GitHub repos. Built with
> argparse rather than Typer/Rich. Not yet: Q&A over a local folder (needs 1.1), `search`, `who-calls`, `tour`, `rm`.

**Stack:** Typer (commands) + Rich (colours, trees, tables, live streaming).
Add `amc = "amc.cli:app"` to `[project.scripts]`.

| Command | Does | Reuses |
|---|---|---|
| `amc index [PATH\|URL]` | index a folder (default `.`) or a GitHub URL, with a progress bar | `registry.start*` + `Job.done/total` |
| `amc ask "question" [--k 8] [--no-ai]` | streams the answer, then a sources table | `index.search`, `llm.stream_chat` |
| `amc search "query" [--mode hybrid]` | ranked pieces, no AI | `index.search` |
| `amc who-calls NAME [--path P] [--depth 3]` | callers/callees as a Rich tree | `callgraph.describe` |
| `amc tour` | repo overview | `overview.get_overview` |
| `amc impact [--base main] [--pr URL]` | Phase 3 | |
| `amc health` | Phase 6 | |
| `amc repos` / `amc rm ID` | list / delete indexes | `registry` |

Details:
- Data dir: `~/.cache/ask-my-codebase` for CLI use (`platformdirs`), unless `DATA_DIR` is set.
- A repo is chosen by `--repo`, or found automatically by walking up from the current folder.
- `--json` flag on every command, so other scripts and editors can use the output.
- Tests: `typer.testing.CliRunner` with the fake embedder the tests already use.

**Done when:** `pipx install .` then `amc index . && amc ask "how is the call graph built?"` works end to end.

---

## Phase 2 — Incremental re-indexing

**Why:** One changed file in a new commit means re-embedding everything today. Re-indexing is the slowest step,
and it's what makes the CLI feel slow.

**How:**
- Save a content hash per file (`sha1` of the text) in `meta.json` → `files: {path: hash}`.
- Save the vectors in `vectors.npy`, in the same order as `chunks.json`.
- On re-index: work out which files are unchanged, changed, added or removed. Copy chunks and vectors for unchanged
  files; chunk and embed only changed and added ones; drop removed ones. Rebuild `IndexFlatIP` from the combined
  vectors (adding vectors is cheap; embedding is what's slow).
- The call graph and tour are cached per commit already; rebuild the call graph, but it's fast (~0.2 s).
- CLI: `amc index . --watch` uses `watchfiles` to re-index changed files on save.

**Done when:** after editing one file, re-indexing is seconds instead of a full build, and search results are
identical to a fresh full index (test).

---

## Phase 3 — Change impact / PR review ⭐ (main feature)

**Why:** "What will this change break, and which tests should I run?" is a real daily question, and the
call graph you already have is exactly the data needed to answer it.

**Inputs:**
- Local: `git diff --unified=0 <base>...HEAD` (plus uncommitted changes with `--working`).
- GitHub PR: `GET /repos/{o}/{r}/pulls/{n}/files` (each file has a `patch` with hunks) and the PR's head sha.

**How (`amc/impact.py`):**
1. Parse unified-diff hunks → `{path: [(start, end), ...]}` of changed lines on the **new** side.
   Deleted functions: also parse the old side and look them up in an index of the **base** commit.
2. Map changed lines to call-graph nodes whose line range overlaps → the *changed symbols*.
   (Make sure nodes keep both `start` and `end` lines.)
3. Reverse breadth-first search over callers, up to depth N, keeping the path → the *affected symbols*, grouped by distance.
4. Callers in test files → *tests to run*. Output them as runnable ids (`pytest tests/test_x.py::test_y`)
   where the framework is known.
5. Risk signals per changed symbol: number of callers (fan-in), callers in other folders, no tests reaching it,
   public API (exported, route handler, CLI command).
6. One LLM call turns these facts plus the diff hunks into a short review: what changed, what could break, what to test.
   The AI only explains; the lists come from the graph.

**Interfaces:** `amc impact`, `POST /api/impact {repo, pr_url | diff}`, and an MCP tool `impact(repo, diff)` so
Claude Code can check its own edits. Web: the existing graph diagram with changed nodes highlighted.

**Done when:** on 3–5 real merged PRs from a public repo, you hand-check whether the "affected" and
"tests to run" lists are right and write the result into the README (precision + misses), like you did for the call graph.

---

## Phase 4 — Better retrieval, measured

### 4.1 Bigger, broader eval
- 3–5 repos in different languages (keep the fastapi template; add one JS/TS app, one Go or Java project, one library).
- About 100 questions in total, each with the gold function(s); some multi-hop questions (answer needs 2+ pieces).
- `eval/run_eval.py`: loop over repos, add flags for each new feature (`--rewrite`, `--rerank`), print one combined table,
  and report latency (p50/p95).

### 4.2 Query rewriting
- Before searching, one small LLM call turns the question into likely code terms
  ("where are env settings loaded" → `settings BaseSettings env_file config .env`).
- Search with both the original and the rewritten query and fuse them (RRF, which already exists). Cache rewrites.
- Skip it when the question already contains a code name (reuse `CODE_TOKEN`).

### 4.3 Reranker
- A cross-encoder re-scores the top ~30 fused results. fastembed has a cross-encoder (`TextCrossEncoder`);
  check which reranker models it supports and start with the smallest.
- Input = question + (path, name, first ~700 chars of the piece).
- Measure what it adds in accuracy and in milliseconds per query; keep it switchable with a setting.

**Done when:** README tables show baseline vs `+rewrite` vs `+rerank` vs both, on all repos, with latency.
Keep whatever wins, and write up what didn't.

### 4.4 Answer-level eval (citation faithfulness)
- For each answer, split it into claims with their `[n]` citations.
- A judge LLM checks: "does excerpt n support this claim? yes/no".
- Report **citation precision** (cited claims that are supported) and **uncited claims**.

---

### 4.6 Retrieval gate in CI ✅
Done Dec 3, 2026: `eval/ci_gate.py` + `.github/workflows/eval.yml`; catches 3 of 3 deliberately broken changes.

### 4.5 Graph-RAG (measured: not proven)
Done Dec 3, 2026 as an option, off by default: dev multi-hop all@8 29% -> 71%, held-out test 71% -> 43% (57% after a
fix found on test). Needs a larger, new held-out multi-hop set before it can be the default. Details in
[`eval/README.md`](../eval/README.md#graph-rag-expanding-results-along-the-call-graph-dec-3-2026).

## Phase 5 — Agentic answering (multi-step)

**Why:** "How does a request go from login to the database?" needs: find the route → follow its calls → read
the dependency → find the DB session. One search can't do that.

**How (`amc/agent.py`):**
- Use the OpenAI-compatible `tools` parameter with the functions you already have:
  `search_code(query, path_prefix)`, `who_calls(symbol)`, `get_file(path, start, end)`, `list_files(prefix)`.
- Loop: model → tool calls → results → model, with hard limits (max 6 steps, max context chars,
  no repeated identical calls).
- Every chunk the agent reads goes into one numbered sources list, so the final answer still cites `[n]`.
- Route simple questions to the current fast path; use the agent for multi-hop or "trace the flow" questions
  (a small classifier prompt, or a `--deep` flag / UI toggle).
- SSE: add a `step` event ("searching 'session'…", "reading deps.py 30–46") so the UI and CLI show progress.
- Check that the chosen model supports tool calling on your provider; fall back to the one-shot path if not.

**Done when:** on the multi-hop questions from 4.1, the agent beats one-shot on answer correctness (judged as in 4.4),
and the README reports the extra latency and tokens it costs.

---

## Phase 6 — Smaller features (quick wins, reuse the call graph)

### 6.1 Code health report (`amc health`, `/api/repos/{id}/health`)
- **Possibly dead code:** definitions with zero callers, excluding entry points (`main`, `__init__` exports,
  decorated route/CLI/test functions, dunders, framework hooks). Label it "possibly unused" (the graph is static).
- **Hotspots:** highest fan-in symbols (changes here are risky).
- **Untested:** symbols that no test reaches within N levels.

### 6.2 Module dependency map
- Roll up function edges to file → file and folder → folder edges, weighted by call count.
- Find cycles with Tarjan's strongly-connected-components algorithm and show them as warnings.
- Show it in the repo tour (reuse the SVG renderer or a small force layout); export Mermaid with `amc map --mermaid`.

### 6.3 "Explain this" from a GitHub line link
- Accept `github.com/o/r/blob/<ref>/<path>#L30-L46`; index that repo/commit if needed.
- Explain the range together with its enclosing function and its callers/callees from the graph.
- Also available as `amc explain path.py:30-46`.

---

## Phase 7 — Change impact v2

Phase 3 answers "which callers and tests are affected". v2 targets the changes most likely to *break* callers.

### 7.0e Docs drift ✅
Done Dec 3, 2026 (`amc/docsdrift.py`): first version 11 alerts on merged history, all wrong; final version 0.
Real-world recall unmeasured (no real drift in the replayed history).

### 7.0d "Removed but still called" fixed on real history ✅
Done Dec 3, 2026: 22 false alarms on merged history → 1 alert, a real bug that shipped. Rename pairing (FEATURE_IDEAS
#3) not built: the measured false alarms didn't need it.

### 7.0c Code health ✅
Done Dec 3, 2026 (`amc/health.py`): unused code (every listed item hand-checked on 8 repos), hotspots, untested from
coverage only (the static guess was wrong 74% of the time).

### 7.0b "Tests to run" measured against coverage ✅
Done Dec 3, 2026 (`eval/impact_coverage.py`): depth-3 recall/precision 66%/84% (THEncrypterX), 58%/52% (this repo),
after two fixes the measurement found (special methods, HTTP routes). See eval/README.md.

### 7.0 Signature changes ✅
Done Dec 3, 2026 (`amc/signatures.py`): calls that no longer fit a changed Python signature, measured on real history
(0 alerts on 1,013 calls in merged commits; forgot-the-callers replay 9/9 precision, 9/11 recall). See
[`eval/README.md`](../eval/README.md#signature-change-detection-dec-3-2026).

### 7.1 Removed and renamed definitions ✅
- Detect deleted definitions in every supported style, not just `def`/`function`: Go methods `func (r *T) Name(`,
  JS arrow and assigned functions (`const f = () =>`, `res.json = function`), Rust `pub fn`, Kotlin `fun`, Java/C# methods.
- For a removed function that is **not defined anywhere in the new code**, search the new code for calls to it and
  report them as *likely broken* with file and line (a moved function is not flagged).
- Next step (not done): parse the old side with tree-sitter instead of patterns, to catch multi-line signatures.

### 7.2 Signature changes
- Compare a changed function's parameters before and after (tree-sitter on both sides of the diff).
- For each caller, check the call's argument count / keyword names against the new signature → *likely broken call*.
- **Done when:** a test suite of signature changes (added required param, removed param, renamed keyword) is flagged
  with no false alarms on optional-parameter additions.

### 7.3 Ground truth for "tests to run"
- On 3–5 real PRs, run the project's test suite with coverage at the PR's head commit and record which tests execute
  the changed lines. Compare with the tool's list → recall/precision of *tests to run* (today only spot-checked).

## Working rules

- **Small commits**, one idea each ("bm25: inverted index, 12x faster on 10k chunks").
- Every feature: tests + a number (speed, accuracy or a hand check) + a README section on what was learned.
- Keep the precision-first rule: a wrong result is worse than a missing one; say what static analysis can't see.
- Be able to explain every design choice without notes.

## Checklist

- [x] 0.1 Benchmark BM25 — measured 7–12 ms per query at the 20k-piece limit; rewrite **deferred** (not a bottleneck)
- [x] 0.2 LRU for loaded indexes
- [x] 0.3 ruff, pyright, pre-commit, API tests (+ CI on GitHub Actions)
- [ ] 1.1 Local folder indexing (`.gitignore`, local ids, local links)
- [ ] 1.2 CLI: index, ask, search, who-calls, tour, repos
- [ ] 2   Incremental re-index (+ `--watch`)
- [x] 3   Change impact: diff parsing → changed symbols → affected → tests → AI review; API + MCP + UI (CLI with 1.2)
- [x] 4.1 Eval: 5 repos, 120 questions (dev/test split), latency
- [x] 4.2 Query rewriting — measured, no held-out gain; off by default
- [x] 4.3 Reranker — 6 models/modes measured, no held-out gain; off by default
- [x] 4.4 Citation faithfulness eval — 91% of cited claims supported
- [ ] 5   Agentic answering with step streaming
- [ ] 6.1 Health report
- [ ] 6.2 Module map + cycles
- [ ] 6.3 Explain from a line link
- [x] 7.1 Removed definitions across languages + "removed but still called"
- [ ] 7.2 Signature changes → likely broken calls
- [ ] 7.3 Coverage ground truth for tests-to-run
