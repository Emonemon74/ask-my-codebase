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

## Reproduce

```bash
uv run python eval/run_eval.py --configs baseline,rewrite,rerank=minilm6:15:fuse --split test --offline
uv run python eval/run_modes.py            # the original keyword vs meaning vs hybrid comparison
uv run python eval/run_faithfulness.py --n 24 --audit 10   # needs an API key
```
