"""Measure search quality on a hand-written question set.

For each question we know the file + function that answers it. We check
whether search returns that exact piece in the top 1 / 5 / 10 results
(recall@k) and how high it ranks on average (MRR), for each search mode.

    uv run python eval/run_modes.py                       # default repo + questions
    uv run python eval/run_modes.py --repo <url> --gold eval/<file>.jsonl
"""

import argparse
import json
import time
from pathlib import Path

from amc.registry import Registry

DEFAULT_REPO = "https://github.com/fastapi/full-stack-fastapi-template/tree/f8c6c147b12bb1c4d3253cc1b06f8b5ef81b10dd"


def first_hit(results, path: str, symbol: str) -> int | None:
    for rank, h in enumerate(results, 1):
        c = h.chunk
        if c.path == path and (c.name == symbol or c.name.endswith("." + symbol)):
            return rank
    return None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=DEFAULT_REPO)
    ap.add_argument("--gold", default=str(Path(__file__).parent / "fastapi_template.jsonl"))
    ap.add_argument("--out", default=None, help="write the results table as JSON here")
    args = ap.parse_args()

    reg = Registry()
    job = reg.start(args.repo, background=False)
    if job.status != "ready":
        raise SystemExit(f"indexing failed: {job.message}")
    idx = reg.get(job.id)
    gold = [json.loads(line) for line in Path(args.gold).read_text().splitlines() if line.strip()]

    table = {}
    misses = {}
    for mode in ("keyword", "dense", "hybrid"):
        ranks, t0 = [], time.time()
        for g in gold:
            ranks.append(first_hit(idx.search(g["question"], k=10, mode=mode), g["path"], g["symbol"]))
        ms = (time.time() - t0) / len(gold) * 1000
        n = len(gold)
        table[mode] = {
            "recall@1": sum(1 for r in ranks if r and r <= 1) / n,
            "recall@5": sum(1 for r in ranks if r and r <= 5) / n,
            "recall@10": sum(1 for r in ranks if r) / n,
            "mrr@10": sum(1 / r for r in ranks if r) / n,
            "ms_per_query": round(ms, 1),
        }
        misses[mode] = [g["question"] for g, r in zip(gold, ranks, strict=True) if not r or r > 5]

    print(
        f"\nRepo: {idx.meta['slug']} @ {idx.meta['sha'][:7]}  |  {idx.meta['chunks']} pieces  |  "
        f"{len(gold)} questions  |  model {idx.meta['embed_model']}\n"
    )
    print(f"{'mode':<9} {'R@1':>6} {'R@5':>6} {'R@10':>6} {'MRR':>6} {'ms/q':>7}")
    for mode, r in table.items():
        print(
            f"{mode:<9} {r['recall@1']:>6.0%} {r['recall@5']:>6.0%} {r['recall@10']:>6.0%} {r['mrr@10']:>6.2f} {r['ms_per_query']:>7}"
        )
    print("\nHybrid misses (not in top 5):")
    for q in misses["hybrid"] or ["(none)"]:
        print("  -", q)
    if args.out:
        Path(args.out).write_text(json.dumps({"meta": idx.meta, "results": table, "misses": misses}, indent=2))


if __name__ == "__main__":
    main()
