# Ask My Codebase — High-Level Design (HLD)

> Status: reflects `main` (Dec 2, 2026), including the fixes for the issues listed in LLD §16. Planned parts are marked **(planned)**.
> Low-level details (classes, algorithms, file formats): [`LLD.md`](LLD.md).

## 1. Problem

A developer new to a codebase needs to answer three kinds of questions quickly:

1. **Where / how:** "Where is the logged-in user checked?" → the exact function, with file and lines.
2. **Who uses this:** "Who calls `get_current_user`? What breaks if I change it?"
3. **What does this change affect:** "This PR touches 4 functions — what could break, which tests should I run?"

Generic chat-with-code tools answer (1) loosely and can't answer (2) or (3) with evidence.

## 2. Goals and non-goals

**Goals**
- Answers **grounded in real code**: every claim cites a code piece `[n]` with a GitHub link to the exact lines.
- **Facts come from analysis, not the AI.** Call graph, impact lists and tests-to-run are computed; the LLM only explains them.
- **Works without an AI key** (search, call graph, impact all still work; only written answers need it).
- **Measured quality:** retrieval recall, citation faithfulness and impact precision/recall are tracked in `eval/`.
- Usable by people (website) **and by AI agents** (MCP server for Claude Code / Cursor).
- Safe to run as a **public demo** (no code execution, size caps, rate limits).

**Non-goals (for now)**
- Private repositories and local folders (**planned**: Phase 1 of the roadmap).
- Runtime/dynamic analysis (dynamic dispatch, reflection, callbacks in dicts are not followed).
- Horizontal scaling (accounts and saved history now exist: Sign in with GitHub + Postgres).

## 3. Users and interfaces

| User | Interface | Typical use |
|---|---|---|
| Developer in a browser | Web page (`amc/web/index.html`) served by FastAPI | paste repo → tour → ask questions → "who calls this?" → paste PR |
| Scripts / other apps | REST + Server-Sent Events API (`amc/api.py`) | search, ask, impact as JSON |
| AI coding assistants | MCP server over stdio (`amc/mcp_server.py`) | `search_code`, `who_calls`, `change_impact`, `get_file` … the assistant's own model writes the answer |
| Terminal users | CLI (`amc/cli.py`) | `amc impact` on the local working tree before pushing (no network or AI key needed; exit code 3 on a likely-broken call); `amc index`, `amc ask`, `amc repos` for GitHub repos. Q&A over a local folder is **planned** |
| Teams on GitHub | **PR bot** (GitHub App, `amc/bot.py`) | every pull request gets an impact comment, edited on each push |

## 4. System context

```mermaid
flowchart LR
    U[Developer<br/>browser] -->|HTTPS| APP
    A[Claude Code / Cursor] -->|MCP stdio| APP
    subgraph APP[Ask My Codebase service]
        direction TB
        API[FastAPI app + MCP server]
        CORE[Core engine<br/>fetch · chunk · index · call graph · impact]
        DISK[(Local disk<br/>data/repos/&lt;id&gt;)]
        API --> CORE --> DISK
    end
    APP -->|REST API + tarball download| GH[GitHub]
    APP -->|OpenAI-compatible chat API| LLM[LLM provider<br/>Groq by default + fallbacks]
```

External dependencies:
- **GitHub**: REST API (resolve commit, PR metadata and patches) and `codeload.github.com` (tarballs). An optional token raises the limit from 60 to 5,000 requests/hour.
- **LLM provider**: any OpenAI-compatible endpoint. Groq by default, with fallback models when the main one is rate-limited.
- **Embedding model** runs **locally** (ONNX `bge-small-en-v1.5` via fastembed), so indexing makes no paid calls.

## 5. Architecture

Three layers. Interfaces stay thin; all logic lives in plain Python functions in `amc/`.

```mermaid
flowchart TB
    subgraph L1[Interface layer]
        WEB[Web page]
        REST[REST / SSE API<br/>api.py]
        MCP[MCP server<br/>mcp_server.py]
        CLI[CLI]
    end
    subgraph L2[Feature layer]
        ASK[Ask: retrieve + cited answer<br/>retrieval.py · llm.py]
        TOUR[Repo tour<br/>overview.py]
        WHO[Who calls / impact of a symbol<br/>callgraph.py]
        IMP[Change impact / PR review<br/>impact.py]
    end
    subgraph L3[Core layer]
        REG[Registry + job queue<br/>registry.py]
        FET[Fetch + filter<br/>fetch.py]
        CHK[Chunker - tree-sitter<br/>chunker.py]
        IDX[Hybrid index<br/>FAISS + BM25 · index.py]
        CG[Call graph builder<br/>callgraph.py]
        OPT[Optional: rewrite.py · rerank.py]
    end
    STORE[(Per-commit folder on disk)]
    WEB --> REST
    REST --> ASK & TOUR & WHO & IMP
    MCP --> ASK & TOUR & WHO & IMP
    CLI -.-> ASK & IMP
    ASK --> IDX & CG & OPT
    TOUR --> IDX & CG
    WHO --> CG
    IMP --> CG
    REST --> REG
    MCP --> REG
    REG --> FET --> CHK --> IDX
    IDX --> STORE
    CG --> STORE
```

## 6. Main flows

### 6.1 Indexing a repository (asynchronous)

```mermaid
sequenceDiagram
    participant C as Client
    participant API
    participant R as Registry
    participant GH as GitHub
    participant W as Worker thread
    C->>API: POST /api/repos {url}
    API->>R: start(url)
    R->>GH: resolve branch → commit SHA
    alt this commit is already indexed
        R-->>C: job (ready)
    else new commit
        R-->>C: job (queued)
        R->>W: run (waits for a free slot)
        W->>GH: download tarball (≤ 40 MB, streamed)
        W->>W: filter files → chunk (tree-sitter) → embed (local) → FAISS + BM25
        W->>W: write to temp folder, then rename (atomic)
        W->>R: evict oldest repos beyond MAX_REPOS
    end
    loop until ready / error
        C->>API: GET /api/repos/{id}/status
    end
```

### 6.2 Asking a question (streamed)

```mermaid
sequenceDiagram
    participant C as Browser
    participant API
    participant I as Index
    participant G as Call graph
    participant L as LLM
    C->>API: POST /api/ask/stream {repo, question, history}
    API->>I: hybrid search (FAISS + BM25, ~6 ms)
    API->>G: facts for any function named in the question
    API-->>C: event: meta (sources + call graph) ~0.5 s
    API->>L: prompt = excerpts [1..k] + graph facts + question
    loop tokens
        L-->>API: piece
        API-->>C: event: token
    end
    API-->>C: event: done (answer, model, timings)
    Note over API,C: AI down before first word → event: error (sources stay)<br/>cut off mid-answer → partial answer kept
```

### 6.3 Change impact for a pull request

```mermaid
flowchart LR
    PR[PR URL] --> F[Fetch PR metadata + patches]
    F --> Q{Head commit<br/>indexed?}
    Q -- no --> IX[Start indexing → 202, client polls]
    Q -- yes --> D[Parse diff → changed lines]
    D --> S[Lines → innermost function/method]
    S --> B[Reverse BFS over callers, depth 3]
    B --> T[Test callers → runnable test ids]
    S --> RK[Risk per changed function]
    T & RK & B --> OUT[JSON result]
    OUT --> AI[Optional: one LLM call writes a review<br/>from the facts only]
```

### 6.4 Repo tour
Facts first (README, folder tree, manifests, entry points, files ranked by how many other files use them, ~0.05 s) → **one** LLM call in JSON mode → every path the AI names is checked against the real repo and invented ones are dropped → cached per commit. If the AI fails, a basic map built from the facts is returned and not cached, so it retries next time.

## 7. Data and storage

Everything is keyed by **repo + commit**: `owner__name__<sha12>`. A commit never changes, so there is no cache invalidation problem; a new commit is a new index.

```
data/
  models/                      embedding / reranker model files
  repos/<owner__name__sha12>/
     meta.json                 slug, sha, counts, embed model, dim
     chunks.json               every code piece (path, lines, kind, name, text)
     index.faiss               vectors (exact inner-product index)
     files/…                   the source files as text (never executed)
     callgraph.json            built on first use, carries a logic VERSION
     overview.json             the tour, carries a VERSION
```

In memory: up to `MAX_LOADED_INDEXES` (4) indexes (LRU), the job table, rate-limit counters, a PR cache (10 min).

## 8. Key design decisions

| Decision | Why | Trade-off |
|---|---|---|
| **Split code by syntax** (tree-sitter), one piece per function/method/class | search results are whole, meaningful units; tolerant of new syntax | 14 languages; others fall back to 60-line windows |
| **Hybrid search**: FAISS (meaning) + BM25 (exact names), weighted rank fusion | dense wins on plain English, BM25 wins on identifiers | BM25 weight is 0.2 unless the question contains a code-like token (tuned on dev questions) |
| **Local embeddings** (bge-small, ONNX, CPU) | no cost per indexed piece, works offline | smaller model than hosted ones |
| **Exact FAISS index** (`IndexFlatIP`) | ≤ 20k pieces per repo → exact search is a few ms; no training step | would need IVF/HNSW for much larger repos |
| **No reranker / query rewrite by default** | held-out test showed no gain for +0.6–2.2 s per question | available as settings |
| **Per-commit immutable indexes** | reproducible, no stale mixes, trivial caching | re-index on every new commit (incremental re-index is **planned**) |
| **Call graph by name resolution with precision rules** | fast (0.03–0.2 s), language-agnostic via tree-sitter; "a wrong edge is worse than a missing one" | misses dynamic dispatch, aliases, MRO-dependent `super()` |
| **LLM only explains computed facts** | lists are reproducible and testable; AI can't invent callers or tests | the review is only as good as the graph |
| **Model fallback chain** on rate limits | the free tier runs out (~30 answers/day on the main model) | answer quality varies by model; the model used is reported |
| **SSE streaming, sources first** | something useful on screen in ~0.5 s | more client logic (partial answers, reconnects) |
| **One process by default; Redis + RQ workers when `REDIS_URL` is set** | simple locally, scales out in production | workers share the data folder (same host or shared volume) |
| **Caddy in front, `/api` straight to FastAPI** | automatic HTTPS; streamed answers aren't buffered by the web server | one more container |
| **Prometheus + Grafana, route-template labels** | latency/errors/AI outcomes visible per endpoint; bounded cardinality | Prometheus/Grafana bound to localhost (SSH tunnel) |

## 9. Non-functional requirements

| Area | Target / current |
|---|---|
| Search latency | p50 ~6 ms, p95 ~8 ms (5 eval repos); keyword scoring alone 7–12 ms at the 20k-piece limit |
| Time to first useful output | sources ~0.55 s; first words ~1.5 s; full answer ~3 s (Groq, normal load) |
| Indexing | one repo at a time; peak ~820 MB RAM → server needs ≥ 1 GB |
| Retrieval quality | held-out: R@5 76%, MRR 0.54; multi-hop cover@8 86% (dev all@8 only 29% → see roadmap Phase 5) |
| Answer faithfulness | 96% of claims cited; 91% of cited claims supported (judge ≠ answerer) |
| Impact accuracy | 90% recall / 100% precision of affected callers on 5 real PRs |
| Availability | degrades gracefully: no AI → search + graph + impact still work |

## 10. Security

- **SSRF:** only `github.com` repo/PR URLs are accepted; downloads go only to GitHub hosts.
- **Untrusted code:** stored as text and never executed or imported; pytest is pinned to `tests/` so it can't pick up downloaded tests.
- **Archive safety:** symlinks, hard links, absolute paths, `..`, binaries and oversized files are skipped; download capped at 40 MB; max 4,000 files, 20,000 pieces.
- **Path traversal:** `get_file` resolves paths and refuses anything outside the repo folder.
- **Abuse limits:** per-IP 5 index jobs/hour and 30 questions/10 min; the client IP is read from the **right** end of `X-Forwarded-For` (only hops added by trusted proxies), so it can't be spoofed.
- **Resource bounds:** max 40 stored repos (oldest evicted), 4 in RAM, one indexing job at a time, input length limits on every request body.
- **Prompt injection:** the code being analysed can contain text aimed at the LLM. Answers are constrained to cited excerpts, and facts are computed outside the LLM, but the written answer itself is not hardened against this.

## 11. Scaling path (if it ever needs it)

1. ✅ Job state and rate limits in Redis; indexing in separate RQ workers (`REDIS_URL`, `amc-worker`).
2. Store indexes in object storage so workers can run on other machines (today they share a folder).
3. Switch to an approximate FAISS index (HNSW) and a vectorised/inverted BM25 for repos well above 20k pieces.
4. Incremental re-indexing per changed file (roadmap Phase 2).

## 12. Roadmap view (from `ROADMAP.md`)

Done: hardening, LRU, lint/types/pre-commit/CI, change impact, multi-repo eval, rewrite/rerank experiments, faithfulness eval, model fallback, LLD §16 fixes, impact v2 step 7.1 (removed definitions in all languages + "removed but still called").
Next: impact v2 (7.2 signature changes, 7.3 coverage ground truth for tests-to-run) → CLI + local folders → agentic multi-step answering (measured on multi-hop) → incremental re-index → health report / module map.
