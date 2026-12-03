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

## "Removed but still called" on real history (Dec 3, 2026)

Before building rename/move detection (FEATURE_IDEAS #3), `signature_history.py` counted this alert on merged
commits of 5 repos (itsdangerous, click, starlette, THEncrypterX, this repo). It fired **22 times, and all 22 were
wrong** — but mostly not because of renames. The name was still defined in a form the call graph doesn't list: a
function nested inside another (starlette `wrap`, click `_fetch`), a definition inside `if`/`try` or an assignment
(click `get_buffer = None` plus a Windows-only `def`), an import alias after a move (THEncrypterX
`from app.format._io import read_exact as _read_exact`), a parameter (`callback(ctx, value)`), a library function of
the same name (`anyio.open_file`, httpx's `client.options`), or an alias (`__unicode__ = __str__`).

Now a name counts as still defined in any of those forms (an import from one of the repo's own modules doesn't
count: that module may be where it was deleted), and calls on other objects (`client.options(...)`) are ignored;
`self.x(...)` still counts. Result on the same history: **22 alerts → 1, and that one is a real bug that shipped**:
click `cf31c15` (2015) imports `_check_for_unicode_literals` from `._unicodefun`, a module the commit forgot to add;
the next commit is "Added missing module".

The "forgot the callers" replay (files where functions were deleted from the commit, everything else from its
parent): 7 files alerted, 5 of them files the developer did edit; the other 2 are replay artifacts (a function
moved out of the alerted file itself, and a file rename). Several real fixes are not alerted, because after the
change the name still exists somewhere (precision was chosen over recall here). The replay also found that `if`
was parsed as a deleted function (`func if cond else ...`: a Python variable named `func` matched the Go `func`
pattern); keywords are no longer definition names.

Rename *pairing* (old name → new name by body similarity) was not built: the measured false alarms didn't need it.

```bash
uv run python eval/signature_history.py https://github.com/pallets/click --commits 400 --forgot-callers
```

## Docs drift (Dec 3, 2026)

`amc/docsdrift.py`: when a change deletes a function for good (same "gone" rule as above), docs that still show it
are flagged. Replayed on the same 5 repos' merged history, the first version (any code-formatted mention of the
word) raised **11 alerts, all wrong**: `<head>` in HTML, `**options`, `print("Run at startup!")`,
`anyio.create_task_group()`, `exception_handler[500]` (a dict key), and a doc example defining its own
`def get_commit_message():`. Now only references in code form count — a call `name(`, `@name`, an import, an inline
span that is just `name`/`name()`, or `ourmodule.name` — never inside a string, an HTML tag, a parameter, a doc's own
definition, or another object's member; changelogs are skipped. Result: **0 alerts**.

A "forgot the docs" replay (docs from the parent commit, for deletions whose commit also edited docs mentioning the
name) found one candidate (click `invoke`), and it was not drift: a docs helper had changed and the examples were
updated to pass a new argument. So in this history there was no real drift to catch; catching it is shown by tests
(calls, imports, decorators, RST literal blocks), and real-world recall is unmeasured.

## Code health: "unused" checked by hand (Dec 3, 2026)

`amc/health.py` lists possibly unused code, hotspots (most callers) and, given coverage data, called functions no
test ran. "Unused" is the claim that can do harm (someone deletes live code), so every listed item was checked by
hand on 8 repos (click, starlette, itsdangerous, express, chi, fastapi template, THEncrypterX, this repo).

**First version** (callers in the graph, minus decorated/special/config-named/exported code): on click, starlette and
THEncrypterX it listed 15 private "unused" items. **All 13 I traced by hand were live code** (the other 2 were
removed by the same rule before I looked at them): methods passed as values (`partial(self._handle_simple, ...)`,
`start_task(self._run)`, a thread `target=self._sample_loop`), functions stored in a dict (click's
`_get_text_stdin`), exception classes that are raised and caught, aliases returned from `__getattr__`, and
`TextWrapper(textwrap.TextWrapper)`, whose dotted outside base was mistaken for the repo class of the same name. Rules added: a name mentioned anywhere
besides its definition counts as used; a dotted base is outside the repo. Then, among public items: `test_*`
functions outside `tests/` (pytest collects them), Go methods with a receiver (`Less` behind `sort.Interface`),
TypeScript `.d.ts` declarations, and Alembic `upgrade`/`downgrade` (called by name) — each now left out.

**Final version**: 0 private "unused" items on all 8 repos, and 9 public "no caller in the repo" items, all correct:
library API (`CommandCollection.add_source`, `Router.add_websocket_route`), a generated API client's unused methods
(4), an exported Go function in an example, and `config_text_for` before it was wired up. Finding dead code is shown
by tests (a private function nobody calls is listed); on these well-kept repos there was none to find, so its
real-world recall is unmeasured.

**"No test reaches it" from the call graph alone was wrong 74% of the time** (14 of 19 functions it flagged in this
repo were run by tests, through routes, the CLI and runtime wiring), so that list now comes only from coverage
(`amc health --coverage .coverage`). With coverage it found real gaps here: `amc index` / `ask` / `repos` have no
tests, and the code talking to Redis, GitHub OAuth and the embedding model only runs against fakes.

## "Tests to run" against coverage ground truth (Dec 3, 2026)

Until now the *tests to run* list was spot-checked, never measured. `eval/impact_coverage.py` measures it against
what really happens: the test suite runs once with per-test coverage (`pytest --cov --cov-context=test`), so every
line knows which tests executed it. For **every** function, the truth is the tests that ran at least one line of
its body (not the `def` line, which runs at import), and the prediction is what `amc impact` lists if only that
function changed. Run on two repos whose code may be executed here (this repo, and THEncrypterX), never third-party
code.

| repo, depth 3 | functions | recall | precision | functions with every test missed | suite selected |
|---|---|---|---|---|---|
| THEncrypterX (library + CLI + GUI) | 111 | 59% → **66%** | 84% → 84% | 50 → **40** | 12% |
| this repo (web API + workers + CLI) | 262 | 42% → **58%** | 56% → 52% | 117 → **57** | 10% |

(before → after the two rules below; recall keeps rising with depth: this repo 69% at depth 5, precision 47%.)

What the misses were, and what changed:
- **Special methods** (`__init__`, `__enter__`, `__exit__`, `__call__`...) run without being named: `Vault(...)`,
  `with Vault():`. The call graph skips those names (every class has them), so their tests were missed entirely. Now
  a change to one also follows the callers of its class.
- **HTTP routes**: tests call handlers with `client.get("/api/repos/x/status")`, not by name. The call graph now
  links a test-side URL to the one route declared as `@app.get("/api/repos/{rid}/status")` (method must match,
  `APIRouter(prefix=...)` applied, an f-string's `{expr}` is one segment; Python decorators only, no unique match ->
  no link). 65 links in this repo; the share of functions with every test missed fell from 40% to 22%.
- **Still missed** (dynamic, so left alone): functions swapped in at runtime (`bot._start = bot.process_run`),
  methods called on objects of unknown type (`graph.find`), code reached through `main()` (skipped as too common a
  name), CLI frameworks dispatching by command name (Typer, argparse), Qt signals, and Express routes.

Signature replay after these changes: still 0 alerts on merged history (starlette 516 calls, this repo 61,
THEncrypterX 233).

```bash
COVERAGE_FILE=/tmp/amc.coverage uv run pytest --cov=amc --cov-context=test --cov-report=
uv run python eval/impact_coverage.py --root . --coverage /tmp/amc.coverage --source amc/
```

## Retrieval gate in CI (Dec 3, 2026)

`eval/ci_gate.py` runs the dev questions of click, chi and itsdangerous (27 single-hop, 7 multi-hop with 14 gold
pieces; Python + Go) with the baseline search and no AI, and compares counts with `ci_baseline.json`. The workflow
`.github/workflows/eval.yml` runs it on every pull request or push that touches the search code (`index.py`,
`chunker.py`, `retrieval.py`, `callgraph.py`, `fetch.py`, `config.py`, `eval/`, `uv.lock`). The model and the
indexes are cached; the index cache key includes the indexing code, so a chunking change re-indexes. From an empty
cache it took 3.6 min locally and reproduced the committed numbers exactly (the eval is deterministic).

A count may drop by at most 1 (one question is ~4%). Tried on purpose, one line each:

| deliberately broken change | top 5 | first place | multi-hop top 8 | gate |
|---|---|---|---|---|
| BM25 weight rule disabled (`KEYWORD_WEIGHT = 1.0`) | 18 → 16 | 4 → 5 | 9 → 9 | **fails** |
| filler words kept in keyword search | 18 → 18 | 4 → 2 | 9 → 9 | **fails** |
| tests no longer ranked below code | 18 → 11 | 4 → 4 | 9 → 9 | **fails** |
| a comment edited | unchanged | unchanged | unchanged | passes |

The first version gated only the top 5 and the multi-hop count; the second break passed it, so first place is gated
too. Accept an intended change (or raise the bar after a gain) with `uv run python eval/ci_gate.py --update`.

## Graph-RAG: expanding results along the call graph (Dec 3, 2026)

Multi-hop questions need a function *and* one it calls, and a single search often ranks only one of them (dev
multi-hop all@8 = 29%). `retrieval.expand_with_graph`: the top 3 hits lend their direct callers/callees (confident
links only) to the answer's last 2 places; a first-stage hit the graph also points to is never pushed out. The k
answer pieces stay 8, so the prompt doesn't grow. Compared with `baseline8`, the same search at the app's k=8.

| split | config | R@1 | R@5 | all@8 | cover@8 | single-hop answers that lost their piece |
|---|---|---|---|---|---|---|
| dev (66 + 14) | baseline8 | 44% | 79% | 29% | 57% | |
| dev | graph=3:0.9:2 | 44% | 79% | **71%** | 79% | 1 of 66 |
| test (33 + 7), held out | baseline8 | 36% | 76% | 71% | 86% | |
| test, **first run** | graph=3:0.9:2 (before the protection rule) | 36% | 76% | **43%** | 71% | 1 of 33 |
| test, *after a fix found on test* | graph=3:0.9:2 | 36% | 76% | 57% | 79% | 0 of 33 |

**Verdict: not proven, so off by default** (`GRAPH_EXPAND=0`; enable with `GRAPH_EXPAND=3 GRAPH_SLOTS=2`). The big dev
gain did not hold on the held-out questions, whose baseline was already 71%: there the expansion pushed out pieces
that were already in the last places. Looking at those losses led to the "never push out a hit the graph also points
to" rule; it is sound on its own, but because it came from test errors, the third row no longer counts as held out.
7 multi-hop test questions can't settle it either way; more multi-hop questions (drafted with `make_questions.py`
and reviewed by hand, a new held-out set) would.

Two measurement problems this found: graph configs must be scored at k=8, the size an answer uses (the eval used
k=10, so "the last places" were 9-10, outside all@8); and the search's candidate pool is `max(50, 6k)`, so the
baseline itself differs between k=8 and k=10 (R@5 79% vs 77% on dev), hence the separate `baseline8`.

```bash
uv run python eval/run_eval.py --split dev --offline --configs baseline8,graph=3:0.9:2
```

## Signature-change detection (Dec 3, 2026)

`eval/signature_history.py` replays real history: every first-parent commit (up to 400) that changed a Python `def`
line is analysed like `amc impact` does, reading files with `git archive` (nothing is checked out or run).

**1. Merged commits (false alarms).** Merged code almost always works, so any alert here is suspect.

| repo | commits | signature changes | calls checked | alerts |
|---|---|---|---|---|
| pallets/itsdangerous | 167 | 27 | 15 | 0 |
| pallets/click | 400 | 73 | 188 | 0 |
| encode/starlette | 400 | 31 | 516 | 0 |
| fastapi/full-stack-fastapi-template | 400 | 1 | 0 | 0 |
| Emonemon74/THEncrypterX | 36 | 16 | 233 | 0 |
| this repo | 37 | 19 | 61 | 0 |
| **total** | | **167** | **1,013** | **0** |

**2. "Forgot the callers" (`--forgot-callers`).** For each of those commits, the changed function's file is taken
from the commit and every other file from its parent, as if the author had changed the function and forgotten the
callers. The call sites the real commit edited are the candidates; each was checked by hand:

| | count |
|---|---|
| alerts | 9 (click 5, starlette 4) |
| ... at a call the developer really had to fix | **9 (precision 100%)** |
| real breaking call sites | 11 |
| ... flagged | **9 (recall 82%)** |

The 2 misses are click's `get_metavar` / `get_missing_message` gaining a required `ctx`, called as
`self.param.type.get_missing_message(...)`: several classes define the method and the receiver's type is unknown, so
the call graph leaves that call unlinked (by design: a wrong link is worse than a missing one). Every class's version
changed the same way, so a future rule could flag it. The other 15 edited call sites were not breaks: 12
`Jinja2Templates(directory=...)` calls that still fit (edited to add a type-checker comment), two `Starlette(...)`
examples inside docstrings, and one `Starlette()` call edited for another reason.

What the replay changed in the code: the first version checked only one call per caller (the call graph keeps one
edge per caller/callee pair), skipped `@overload`ed functions entirely (now checked against the real
implementation, which found one more break), and treated pytest test functions as callable. A new call-graph rule,
`ClassName.method()` → that class's method, lets static/class methods and explicit `Class.method(obj, ...)` calls be
checked. Small numbers (11 real breaks), so directional.

```bash
uv run python eval/signature_history.py https://github.com/pallets/click --commits 400 --forgot-callers
```

## Reproduce

```bash
uv run python eval/run_eval.py --split test --offline \
    --configs baseline,rewrite,rerank=minilm6:15:fuse,rerank=jina-v2:10:fuse
uv run python eval/run_modes.py            # the original keyword vs meaning vs hybrid comparison
uv run python eval/run_faithfulness.py --n 24 --audit 10   # needs an API key
```
