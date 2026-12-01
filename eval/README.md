# Evaluation

How search quality is measured, and how to reproduce every number in the main README.

## Repos (pinned commits, see `repos.json`)

| repo | language | why it's here |
|---|---|---|
| fastapi/full-stack-fastapi-template | Python + TypeScript | app code: routes, auth, CRUD, React frontend |
| pallets/itsdangerous | Python | small library with class hierarchies |
| expressjs/express | JavaScript | older Node style: `res.json = function json() {}` |
| go-chi/chi | Go | router library, interfaces and methods |
| pallets/click | Python | larger library (1,700+ pieces) |

## Questions

- `fastapi_template.jsonl` (25) and `fastapi_template_identifiers.jsonl` (10): written by hand at the start.
  **I tuned the keyword weight on these**, so they're only ever reported as *dev*.
- `questions/<repo>.jsonl`: drafted by `make_questions.py`, then **reviewed by hand** (see below).
  - *Single-hop:* a real function is picked at random (non-test, 6–70 lines, unique name, max 3 per file, no
    generated/example code). An LLM sees only that function's code and writes the question a newcomer would ask,
    without the function's name. Questions that still contain the name (or all its parts) are rejected automatically.
  - *Multi-hop:* a caller → callee pair from the call graph (high-confidence links only); the question must need both.
  - Each question records `generated_by` (the model that drafted it). Drafting was split across three models
    (`gpt-oss-120b`, `gpt-oss-20b`, `qwen3.8-27b`) to fit the free tier, which also means the answering model
    didn't write most of the questions.
- **Split:** each question is `dev` or `test` by a hash of its text (about 50/50, deterministic). Every choice
  (reranker model, blend mode, top-N, whether to rewrite) is made on **dev**. **Test** is run once per final setup.

### What the hand review removes
- the question isn't actually answered by the gold function, or another function answers it just as well
- the question gives the answer away (names a distinctive identifier from the body)
- it's vague ("how does this work") or about a trivial detail

The drafts are kept next to the final files (`*.candidates.jsonl`) so the review itself can be checked.

## Metrics

- **Single-hop:** R@1, R@5 (gold function in the top 1 / 5), MRR@10.
- **Multi-hop:** all@8 (every gold function in the top 8, which is what the AI sees when answering) and cover@8.
- **Latency:** the retrieval step only (p50 / p95), including the rewrite AI call and the reranker when enabled.
  Rewrites are cached in `rewrite_cache.json` together with the time the original AI call took, so cached runs
  still report realistic latency and the eval reproduces without an API key (`--offline`).
- **Δ vs baseline:** mean change in a per-question score (R@5 for single-hop, cover@8 for multi-hop) with a
  paired-bootstrap 95% interval. If the interval contains 0, the change is reported as *within noise*.

## Results (Phase 4)

120 questions over 5 repos: 85 drafted-then-reviewed (from 98 drafts) + the original 35. 80 dev, 40 test;
21 multi-hop. Raw outputs: `results/`.

**Dev (80 questions): every setup tried**

| setup | R@1 | R@5 | MRR | multi all@8 | p50 / p95 latency | Δ vs baseline |
|---|---|---|---|---|---|---|
| baseline (FAISS + BM25) | 44% | 77% | 0.57 | 29% | **6 ms** / 8 ms | |
| query rewrite | 45% | 77% | 0.59 | 36% | 738 ms / 2.9 s | within noise |
| rerank MiniLM-L6, replace | 36% | 71% | 0.51 | 29% | 395 ms | within noise (trend worse) |
| rerank MiniLM-L6, blend | 44% | 80% | 0.59 | 29% | 440 ms | within noise |
| rerank jina-v2, blend, top 15 | 50% | 82% | 0.64 | 36% | 3.2 s / 4.2 s | **better** +4.4% [+0.6, +9.4] |
| rerank jina-v2, blend, top 10 | 48% | 82% | 0.63 | 36% | 2.3 s / 3.3 s | **better** +4.4% [+0.6, +9.4] |
| rerank jina-v2, blend, top 6 | 45% | 80% | 0.61 | 36% | 1.4 s | within noise |
| rewrite + MiniLM blend | 44% | 80% | 0.59 | 29% | 1.1 s | within noise |

Earlier, on the 35 fastapi questions only: `bge-reranker-base` replace R@5 69% vs 86% (worse), jina-tiny blend no change.

**Test (40 held-out questions): the 4 finalists, run once**

| setup | R@1 | R@5 | MRR | multi cover@8 | p50 latency | Δ vs baseline |
|---|---|---|---|---|---|---|
| **baseline** | 36% | 76% | 0.54 | 86% | **6 ms** | |
| query rewrite | 36% | 76% | 0.53 | 86% | 970 ms | none |
| rerank MiniLM-L6, blend | 45% | 76% | 0.60 | 64% | 614 ms | within noise (R@1 up, multi-hop down) |
| rerank jina-v2, blend, top 10 | 36% | 76% | 0.56 | 86% | 2.2 s | none |

**Decision: keep the baseline.** No addition improved held-out results enough to justify 0.6–2.2 s more per
question (streaming shows first words at ~1.5 s today). The options stay available (`REWRITE_QUERIES`,
`RERANK_MODEL`, `RERANK_TOP`, `RERANK_FUSE`), off by default.

**What I learned**
- *A dev win that didn't replicate.* jina-v2 looked significantly better on dev, but I had tried ~8 setups there,
  so one "significant" result by chance was likely. On the held-out half it added nothing. This is the reason the split exists.
- *General rerankers hurt code search when they replace the first-stage order* (trained on web passages, not code);
  blending with the original ranking removes the damage but adds little.
- *Query rewriting* doesn't help when the first stage already reaches ~77% R@5; its one apparent dev gain (multi-hop)
  was one question and vanished on test.
- *Building the eval found more than the eval measured*: JavaScript functions written as `res.json = function () {}`
  were invisible (express `lib/` went from 11 to 60 named functions); Go method calls like `encoder.Reset()` were
  linked to the wrong `Reset`; the question generator's example-code filter missed multi-hop pairs; and batch pacing
  had inflated rewrite latency.

**Are the answers' citations honest?** (`run_faithfulness.py`, 14 held-out questions, 5 repos)

| answers | claims | claims with a citation | cited claims supported (yes) | (yes + partly) |
|---|---|---|---|---|
| 14 | 70 | 96% | **91%** | 94% |

A judge model (`gpt-oss-20b`) lists each answer's claims and checks them against the cited excerpts only. Answers
came from `gpt-oss-120b` and, once its daily token budget ran out mid-run, the `qwen3.8-27b` fallback, so the judge
was never the answering model. I checked 10 of 12 randomly sampled verdicts against the code myself: all 10 agreed
(including the one "not supported" verdict). Raw output: `results/faithfulness.json`.

**Caveats:** 40 test questions is small (wide intervals); questions are LLM-drafted from a single function, which
favours searches that match function-level wording; while warming the rewrite cache I printed baseline/rewrite
test numbers once before the final run (no choice used them).

## Reproduce

```bash
uv run python eval/run_eval.py --split test --offline \
    --configs baseline,rewrite,rerank=minilm6:15:fuse,rerank=jina-v2:10:fuse
uv run python eval/run_modes.py            # the original keyword vs meaning vs hybrid comparison
uv run python eval/run_faithfulness.py --n 24 --audit 10   # needs an API key
```
