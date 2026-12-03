"""Measure code-search quality across several repos, comparing retrieval setups.

    uv run python eval/run_eval.py                                  # baseline, dev + test
    uv run python eval/run_eval.py --configs baseline,rewrite,rerank,both
    uv run python eval/run_eval.py --split test --repos express,chi --out eval/results.json

Questions: eval/questions/<repo>.jsonl (reviewed) plus the original 35 fastapi-template questions.
Each has `gold` = the function(s) that answer it, `type` single|multi, and `split` dev|test.
Tune on dev, report test: the original 35 questions were used to pick the keyword weight, so they are dev.

Metrics: single-hop R@1, R@5, MRR@10; multi-hop all@8 (every gold piece in the top 8, which is what an answer
sees) and cover@8 (fraction of gold pieces found); latency of the retrieval step (p50/p95, includes the
rewrite AI call and the reranker when enabled). Differences vs baseline come with a paired-bootstrap 95% interval:
if it contains 0, the difference is not distinguishable from noise at this sample size.
"""

import argparse
import json
import time
from pathlib import Path

import numpy as np

from amc.config import settings
from amc.index import Hit, RepoIndex
from amc.registry import Registry
from amc.retrieval import retrieve

HERE = Path(__file__).parent
K = 10
ANSWER_K = 8  # pieces an answer is built from (api.AskReq.k)
RERANKERS = {
    "minilm6": "Xenova/ms-marco-MiniLM-L-6-v2",
    "minilm12": "Xenova/ms-marco-MiniLM-L-12-v2",
    "jina-tiny": "jinaai/jina-reranker-v1-tiny-en",
    "jina-turbo": "jinaai/jina-reranker-v1-turbo-en",
    "jina-v2": "jinaai/jina-reranker-v2-base-multilingual",
    "bge-base": "BAAI/bge-reranker-base",
}


def parse_config(spec: str) -> dict:
    """baseline | rewrite | rerank[=model[:N[:fuse]]] | both[=model[:N[:fuse]]] | graph[=seeds[:decay[:slots]]]"""
    name, _, arg = spec.partition("=")
    if name == "baseline8":  # the baseline at the app's answer size: the fair comparison for graph configs
        return {**parse_config("baseline"), "name": spec, "k": ANSWER_K}
    if name == "graph":  # Graph-RAG on top of the baseline search
        seeds, _, rest = (arg or "3").partition(":")
        decay, _, slots = rest.partition(":")
        return {"name": spec, "rewrite": False, "rerank_model": "", "rerank_top": 15, "rerank_fuse": False,
                "graph_expand": int(seeds), "graph_decay": float(decay or 0.8), "graph_slots": int(slots or 0),
                # it fills the last places of what an answer sees (8 pieces, as in the app); with k=10 those places
                # would be 9-10, outside every metric except MRR@10. The search's candidate pool depends on k, so
                # compare against `baseline8`, not `baseline`.
                "k": ANSWER_K}  # fmt: skip
    model, _, rest = (arg or "minilm6").partition(":")
    top, _, mode = rest.partition(":")
    if name not in ("baseline", "rewrite", "rerank", "both"):
        raise SystemExit(f"unknown config {spec!r}")
    return {
        "name": spec,
        "rewrite": name in ("rewrite", "both"),
        "rerank_model": RERANKERS.get(model, model) if name in ("rerank", "both") else "",
        "rerank_top": int(top or 15),
        "rerank_fuse": mode == "fuse",
        "graph_expand": 0,
        "graph_decay": 0.8,
        "graph_slots": 0,
        "k": K,
    }


def load_questions(repos: list[str] | None) -> list[dict]:
    rows = []
    for legacy in (HERE / "fastapi_template.jsonl", HERE / "fastapi_template_identifiers.jsonl"):
        if not legacy.exists():
            continue
        for line in legacy.read_text().splitlines():
            if line.strip():
                d = json.loads(line)
                rows.append(
                    {
                        "repo": "fastapi-template",
                        "type": "single",
                        "question": d["question"],
                        "gold": [{"path": d["path"], "symbol": d["symbol"]}],
                        "split": "dev",
                    }
                )
    for f in sorted((HERE / "questions").glob("*.jsonl")):
        if f.name.endswith(".candidates.jsonl"):
            continue
        rows += [json.loads(line) for line in f.read_text().splitlines() if line.strip()]
    return [r for r in rows if not repos or r["repo"] in repos]


def gold_rank(hits: list[Hit], gold: dict) -> int | None:
    for rank, h in enumerate(hits, 1):
        c = h.chunk
        if c.path == gold["path"] and (c.name == gold["symbol"] or c.name.endswith("." + gold["symbol"])):
            return rank
    return None


def score(q: dict, hits: list[Hit]) -> dict:
    ranks = [gold_rank(hits, g) for g in q["gold"]]
    if q["type"] == "single":
        r = ranks[0]
        return {"r1": float(r == 1), "r5": float(bool(r and r <= 5)), "mrr": 1 / r if r else 0.0}
    found8 = [bool(r and r <= 8) for r in ranks]
    return {"all8": float(all(found8)), "cover8": sum(found8) / len(found8)}


def bootstrap_diff(a: np.ndarray, b: np.ndarray, n: int = 4000, seed: int = 0) -> tuple[float, float, float]:
    """Mean of (b - a) with a paired-bootstrap 95% interval; questions are resampled together."""
    d = b - a
    rng = np.random.default_rng(seed)
    means = np.array([d[rng.integers(0, len(d), len(d))].mean() for _ in range(n)])
    return float(d.mean()), float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))


def run(questions: list[dict], cfg: dict, reg: Registry, repos_cfg: dict, allow_llm: bool) -> list[dict]:
    out = []
    index_of: dict[str, RepoIndex] = {}  # resolve each repo once, not once per question
    for q in questions:
        if q["repo"] not in index_of:
            index_of[q["repo"]] = reg.get(reg.start(repos_cfg[q["repo"]]["url"], background=False).id)
        idx = index_of[q["repo"]]
        t = time.perf_counter()
        res = retrieve(
            idx,
            q["question"],
            k=cfg["k"],
            rewrite=cfg["rewrite"],
            rerank_model=cfg["rerank_model"],
            rerank_top=cfg["rerank_top"],
            rerank_fuse=cfg["rerank_fuse"],
            graph_expand=cfg["graph_expand"],
            graph_decay=cfg["graph_decay"],
            graph_slots=cfg["graph_slots"],
            allow_llm=allow_llm,
        )
        wall = (time.perf_counter() - t) * 1000
        # A cached rewrite replays instantly, so add the AI call's recorded time to report a realistic latency.
        out.append({**score(q, res.hits), "ms": wall + res.ms.get("rewrite", 0.0), "rewritten": res.rewritten})
    return out


def mean_of(rows: list[dict], key: str) -> float:
    return float(np.mean([r[key] for r in rows])) if rows else float("nan")


def summarise(rows: list[dict], questions: list[dict]) -> dict:
    single = [r for r, q in zip(rows, questions, strict=True) if q["type"] == "single"]
    multi = [r for r, q in zip(rows, questions, strict=True) if q["type"] == "multi"]
    ms = np.array([r["ms"] for r in rows]) if rows else np.zeros(1)
    return {
        "n_single": len(single),
        "n_multi": len(multi),
        "r1": mean_of(single, "r1"),
        "r5": mean_of(single, "r5"),
        "mrr": mean_of(single, "mrr"),
        "all8": mean_of(multi, "all8"),
        "cover8": mean_of(multi, "cover8"),
        "p50_ms": float(np.percentile(ms, 50)),
        "p95_ms": float(np.percentile(ms, 95)),
    }


def per_question(rows: list[dict], questions: list[dict]) -> np.ndarray:
    """One number per question for the bootstrap: R@5 for single-hop, cover@8 for multi-hop."""
    return np.array([r["r5"] if q["type"] == "single" else r["cover8"] for r, q in zip(rows, questions, strict=True)])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--configs", default="baseline")
    ap.add_argument("--split", default="all", choices=["dev", "test", "all"])
    ap.add_argument("--repos", default="")
    ap.add_argument("--out", default=None)
    ap.add_argument("--offline", action="store_true", help="use cached rewrites only; never call the AI")
    args = ap.parse_args()

    repos_cfg = json.loads((HERE / "repos.json").read_text())
    settings.rewrite_cache = str(HERE / "rewrite_cache.json")  # committed, so results reproduce without a key
    settings.llm_tokens_per_minute = settings.llm_tokens_per_minute or 7000
    reg = Registry()
    questions = load_questions([r for r in args.repos.split(",") if r] or None)
    configs = [parse_config(c) for c in args.configs.split(",")]
    results = {c["name"]: run(questions, c, reg, repos_cfg, not args.offline) for c in configs}

    report: dict = {"configs": {}}
    for split in ["dev", "test"] if args.split == "all" else [args.split]:
        sel = [i for i, q in enumerate(questions) if q["split"] == split]
        qs = [questions[i] for i in sel]
        if not qs:
            continue
        base = [results[configs[0]["name"]][i] for i in sel]
        n_single = sum(q["type"] == "single" for q in qs)
        print(
            f"\n### {split}: {n_single} single-hop + {len(qs) - n_single} multi-hop questions, {len({q['repo'] for q in qs})} repos"
        )
        print(
            f"{'config':26} {'R@1':>5} {'R@5':>5} {'MRR':>5} | {'all@8':>5} {'cov@8':>5} | {'p50':>7} {'p95':>7} | change in R@5/cov@8 vs first config (95% interval)"
        )
        for cfg in configs:
            rows = [results[cfg["name"]][i] for i in sel]
            s = summarise(rows, qs)
            delta = ""
            if cfg is not configs[0]:
                d, lo, hi = bootstrap_diff(per_question(base, qs), per_question(rows, qs))
                verdict = "better" if lo > 0 else "worse" if hi < 0 else "within noise"
                delta = f"{d:+.1%} [{lo:+.1%}, {hi:+.1%}] {verdict}"
            print(
                f"{cfg['name']:26} {s['r1']:>5.0%} {s['r5']:>5.0%} {s['mrr']:>5.2f} | {s['all8']:>5.0%} {s['cover8']:>5.0%} | "
                f"{s['p50_ms']:>5.0f}ms {s['p95_ms']:>5.0f}ms | {delta}"
            )
            report["configs"].setdefault(cfg["name"], {})[split] = s
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
