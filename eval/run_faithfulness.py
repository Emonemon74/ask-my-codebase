"""Answer-level evaluation: are the citations in an answer honest?

For each question we generate the answer exactly as the website does, then ask a judge model to
1. list the factual claims the answer makes about the code,
2. for each claim, say which excerpt numbers the answer cited for it, and
3. say whether those excerpts actually support the claim (yes / partly / no).

    uv run python eval/run_faithfulness.py --n 24 --config baseline --out eval/faithfulness_baseline.json

Reports citation precision (claims with citations that the cited excerpts support), the share of claims
with no citation at all, and, because a judge can be wrong, `--audit` prints claims for a human spot check.
Limits worth knowing: the judge is also an LLM (by default the same model that wrote the answer, which can
flatter it), and one judge call per answer is cheaper but coarser than one call per claim.
"""

import argparse
import json
import random
import re
import time
from pathlib import Path

from run_eval import HERE, load_questions, parse_config

from amc import llm
from amc.config import settings
from amc.registry import Registry
from amc.retrieval import retrieve

JUDGE = """You check whether an answer about a code repository is supported by the code excerpts it cites.
Excerpts are numbered. The answer cites them like [1] or [2][3].

1. List the factual claims the answer makes about the code (skip greetings, advice and restating the question).
2. For each claim give the excerpt numbers the answer cited for it ([] if none).
3. If it cited excerpts, say whether those excerpts support the claim: "yes", "partly" or "no".
   Judge ONLY from the excerpt text shown, not from your own knowledge of the library.

Return JSON: {{"claims": [{{"claim": "...", "cites": [1], "support": "yes|partly|no|none"}}]}}
Use "none" for support when cites is empty.

QUESTION: {question}

EXCERPTS:
{excerpts}

ANSWER:
{answer}"""


def excerpt_block(hits, only: set[int] | None = None, limit: int = 1300) -> str:
    out = []
    for n, h in enumerate(hits, 1):
        if only is not None and n not in only:
            continue
        c = h.chunk
        out.append(f"[{n}] {c.path} lines {c.start}-{c.end}\n{c.text[:limit]}")
    return "\n\n".join(out)


def parse_json(text: str) -> dict:
    """The judge's JSON, even when wrapped in prose or a code fence."""
    m = re.search(r"\{.*\}", text, re.S)
    try:
        return json.loads(m.group(0) if m else text)
    except json.JSONDecodeError:
        return {"claims": []}


def call(msgs, json_mode=False, tries=6, model=None, info=None):
    for attempt in range(tries):
        try:
            return llm.chat(msgs, max_tokens=1500, json_mode=json_mode, model=model, info=info)
        except llm.LLMUnavailable:
            time.sleep(10 * (attempt + 1))  # free-tier limits: back off and retry
    raise RuntimeError("AI unavailable after retries")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=24)
    ap.add_argument("--config", default="baseline")
    ap.add_argument("--split", default="test")
    ap.add_argument(
        "--judge-model",
        default="openai/gpt-oss-20b",
        help="should differ from the model that answers (see the answer_model column in the output)",
    )
    ap.add_argument("--out", default=None)
    ap.add_argument("--audit", type=int, default=0, help="print this many random judged claims for a human check")
    args = ap.parse_args()

    repos_cfg = json.loads((HERE / "repos.json").read_text())
    settings.rewrite_cache = str(HERE / "rewrite_cache.json")
    settings.llm_tokens_per_minute = settings.llm_tokens_per_minute or 7000
    cfg = parse_config(args.config)
    reg = Registry()
    qs = [q for q in load_questions(None) if q["split"] == args.split and q["type"] == "single"]
    random.Random(3).shuffle(qs)
    qs = qs[: args.n]

    rows = []
    for i, q in enumerate(qs, 1):
        idx = reg.get(reg.start(repos_cfg[q["repo"]]["url"], background=False).id)
        res = retrieve(
            idx,
            q["question"],
            k=8,
            rewrite=cfg["rewrite"],
            rerank_model=cfg["rerank_model"],
            rerank_top=cfg["rerank_top"],
        )
        info: dict = {}
        answer = llm.fix_citations(call(llm.build_messages(q["question"], res.hits, idx.meta), info=info))
        cited = {int(n) for n in re.findall(r"\[(\d+)\]", answer)}
        verdict = parse_json(
            call(
                [
                    {
                        "role": "user",
                        "content": JUDGE.format(
                            question=q["question"], excerpts=excerpt_block(res.hits), answer=answer
                        ),
                    }
                ],
                model=args.judge_model,  # plain text + lenient parsing: some models fail strict JSON mode
            )
        )
        claims = [c for c in verdict.get("claims", []) if isinstance(c, dict)]
        rows.append(
            {
                "repo": q["repo"],
                "question": q["question"],
                "answer_model": info.get("model"),
                "judge_model": args.judge_model,
                "answer": answer,
                "claims": claims,
                "cited": sorted(cited),
            }
        )
        cited_claims = [c for c in claims if c.get("cites")]
        print(
            f"[{i}/{len(qs)}] {q['repo']}: {len(claims)} claims, {len(cited_claims)} cited, "
            f"{sum(c.get('support') == 'yes' for c in cited_claims)} fully supported",
            flush=True,
        )

    claims = [c for r in rows for c in r["claims"]]
    cited_claims = [c for c in claims if c.get("cites")]
    yes = sum(c.get("support") == "yes" for c in cited_claims)
    partly = sum(c.get("support") == "partly" for c in cited_claims)
    summary = {
        "config": args.config,
        "answer_models": sorted({str(r["answer_model"]) for r in rows}),
        "judge_model": args.judge_model,
        "answers": len(rows),
        "claims": len(claims),
        "cited_claims": len(cited_claims),
        "citation_precision_strict": yes / max(1, len(cited_claims)),
        "citation_precision_lenient": (yes + partly) / max(1, len(cited_claims)),
        "uncited_claims": 1 - len(cited_claims) / max(1, len(claims)),
    }
    print(json.dumps(summary, indent=2))
    if args.audit:
        pairs = [(row_, c) for row_ in rows for c in row_["claims"] if c.get("cites")]
        for row, claim in random.Random(5).sample(pairs, min(args.audit, len(pairs))):
            print(
                f"\nQ: {row['question']}\n  CLAIM: {claim['claim']}\n  cites {claim['cites']} judged {claim['support']}"
            )
    if args.out:
        Path(args.out).write_text(json.dumps({"summary": summary, "rows": rows}, indent=2))


if __name__ == "__main__":
    main()
