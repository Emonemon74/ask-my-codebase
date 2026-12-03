"""Retrieval regression gate for CI: a small, fixed slice of the eval must not get worse.

    uv run python eval/ci_gate.py            # compare with eval/ci_baseline.json; exit 1 on a regression
    uv run python eval/ci_gate.py --update   # accept the current numbers as the new baseline

The slice: the dev questions of 3 pinned repos (Python + Go), baseline search, no AI. Numbers are compared as
counts of questions, because on ~30 questions one question is ~4% and percentages invite reading noise as signal.
A change fails the gate when more than `allowed_drop` single-hop questions lose their gold piece from the top 5 or from first place, or
more than `allowed_drop` multi-hop gold pieces drop out of the top 8. (First place was ungated at first; a
deliberately broken change that halved it while leaving the top 5 alone passed, so it's gated too.) Gains never fail; they're reported so the
baseline can be raised with --update.
"""

import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from run_eval import load_questions, parse_config, run  # noqa: E402

from amc.registry import Registry  # noqa: E402

BASELINE = HERE / "ci_baseline.json"
REPOS = ["click", "chi", "itsdangerous"]


def measure() -> dict:
    repos_cfg = json.loads((HERE / "repos.json").read_text())
    qs = [q for q in load_questions(REPOS) if q["split"] == "dev"]
    cfg = parse_config("baseline")
    rows = run(qs, cfg, Registry(), repos_cfg, allow_llm=False)
    single = [r for q, r in zip(qs, rows, strict=True) if q["type"] == "single"]
    multi = [(q, r) for q, r in zip(qs, rows, strict=True) if q["type"] == "multi"]
    return {
        "repos": REPOS,
        "single_questions": len(single),
        "single_top5": int(sum(r["r5"] for r in single)),
        "single_top1": int(sum(r["r1"] for r in single)),
        "multi_questions": len(multi),
        "multi_pieces": sum(len(q["gold"]) for q, _ in multi),
        "multi_pieces_top8": round(sum(r["cover8"] * len(q["gold"]) for q, r in multi)),
    }


def compare(now: dict, base: dict, allowed: int) -> tuple[bool, list[str]]:
    lines, ok = [], True
    for key, label in (
        ("single_top5", "single-hop questions with the gold piece in the top 5"),
        ("single_top1", "single-hop questions with the gold piece first"),
        ("multi_pieces_top8", "multi-hop gold pieces in the top 8"),
    ):
        total = now["single_questions"] if key.startswith("single") else now["multi_pieces"]
        diff = now[key] - base[key]
        bad = diff < -allowed  # deterministic eval: a count only moves when the code does
        ok = ok and not bad
        mark = "❌" if bad else ("⬆️" if diff > 0 else "✅")
        lines.append(f"| {mark} | {label} | {base[key]}/{total} | {now[key]}/{total} | {diff:+d} |")
    return ok, lines


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--update", action="store_true", help="write the current numbers as the new baseline")
    ap.add_argument("--allowed-drop", type=int, default=1, help="questions/pieces allowed to get worse (default 1)")
    args = ap.parse_args()
    now = measure()
    if args.update or not BASELINE.exists():
        BASELINE.write_text(json.dumps(now, indent=2) + "\n")
        print(f"Baseline written: {now}")
        return 0
    base = json.loads(BASELINE.read_text())
    if (base["single_questions"], base["multi_pieces"]) != (now["single_questions"], now["multi_pieces"]):
        print("The question set changed: run `uv run python eval/ci_gate.py --update` and commit the baseline.")
        return 1
    ok, rows = compare(now, base, args.allowed_drop)
    report = "\n".join(
        [
            f"### Retrieval gate ({', '.join(REPOS)}, dev): {'passed' if ok else 'FAILED'}",
            "",
            "| | metric | baseline | now | change |",
            "|---|---|---|---|---|",
            *rows,
            "",
            f"Fails when a gated count drops by more than {args.allowed_drop}. "
            "If a drop is intended (or a gain should become the new bar): `uv run python eval/ci_gate.py --update`.",
        ]
    )
    print(report)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as f:
            f.write(report + "\n")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
