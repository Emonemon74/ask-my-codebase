"""Draft evaluation questions from the code itself, to be reviewed by hand.

Single-hop: pick a real function, ask an LLM to write the question a newcomer would ask whose answer is that
function, without using its name. Multi-hop: take a caller -> callee pair from the call graph and ask for a
question that needs BOTH. The gold answer is the function(s) the question was written from.

    uv run python eval/make_questions.py express 20 4      # repo, single-hop count, multi-hop count

Output: eval/questions/<repo>.candidates.jsonl. Read it, delete bad questions, save as <repo>.jsonl.
The generator is a convenience; the review is what makes the set trustworthy (see eval/README.md).
"""

import hashlib
import json
import random
import re
import sys
import time
from pathlib import Path

from amc import callgraph, llm
from amc.config import settings
from amc.registry import Registry

HERE = Path(__file__).parent
SKIP_PATHS = re.compile(r"(\.gen\.|generated|migrations?/|alembic/versions/|/ui/|examples?/|docs?/)")
SINGLE_PROMPT = """You help build a code-search test set. Below is ONE function from the repository "{repo}".
Write ONE question that a developer new to this repository might type into a search box, whose answer is this function.
Rules:
- 8 to 20 words, plain English, about what the code DOES or HOW something works (not "what does X do").
- Do NOT use the function's name or any identifier copied from the code. Describe the behaviour in your own words.
- It must be answerable by this function, but not be a paraphrase of its docstring.
Return JSON: {{"question": "..."}}

File: {path}
```
{code}
```"""
MULTI_PROMPT = """You help build a code-search test set. Below are TWO functions from the repository "{repo}":
function A calls function B. Write ONE question a developer new to the repository might ask whose full answer
needs BOTH functions (for example how something flows from A into B).
Rules: 12 to 28 words, plain English, do NOT use either function's name or identifiers copied from the code.
Return JSON: {{"question": "..."}}

A ({path_a}):
```
{code_a}
```
B ({path_b}):
```
{code_b}
```"""


def split_of(question: str) -> str:
    """Deterministic 50/50 dev/test split from the question text. Tune on dev; report test."""
    return "dev" if int(hashlib.sha1(question.encode()).hexdigest(), 16) % 2 == 0 else "test"


def name_parts(name: str) -> set[str]:
    out = set()
    for piece in re.split(r"[._]", name):
        out.update(p.lower() for p in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", piece) if len(p) >= 4)
    return out


def leaks_name(question: str, name: str) -> bool:
    """Reject a question containing the full function name, or every distinctive part of it."""
    short = name.split(".")[-1]
    q = question.lower()
    if short.lower() in q:
        return True
    parts = name_parts(short)
    return len(parts) >= 2 and all(p in q for p in parts)


def ask(prompt: str) -> str | None:
    for attempt in range(4):
        try:
            raw = llm.chat([{"role": "user", "content": prompt}], max_tokens=300, json_mode=True)
            return str(json.loads(raw).get("question", "")).strip() or None
        except llm.LLMUnavailable as e:
            if "RateLimit" not in str(e):
                return None  # a bad request (e.g. the model failed JSON validation) won't succeed on retry
            time.sleep(8 * (attempt + 1))  # free-tier rate limit: wait and retry
        except (json.JSONDecodeError, ValueError):
            return None
    return None


def main(repo_name: str, n_single: int, n_multi: int, seed: int = 7) -> None:
    settings.llm_tokens_per_minute = settings.llm_tokens_per_minute or 7000  # stay under the free tier's 8k/min
    repos = json.loads((HERE / "repos.json").read_text())
    reg = Registry()
    rid = reg.start(repos[repo_name]["url"], background=False).id
    idx = reg.get(rid)
    graph = callgraph.get_graph(idx)
    files = idx.folder / "files"
    rng = random.Random(seed)

    def code_of(n) -> str:
        lines = (files / n.path).read_text(errors="replace").splitlines()
        return "\n".join(lines[n.start - 1 : n.end])[:1800]  # enough to understand it; keeps prompts small

    counts: dict[str, int] = {}
    for n in graph.nodes:
        counts[n.name.split(".")[-1]] = counts.get(n.name.split(".")[-1], 0) + 1
    pool = [
        n
        for n in graph.nodes
        if n.kind in ("function", "method")
        and not n.is_test
        and 6 <= n.end - n.start + 1 <= 70
        and not n.name.split(".")[-1].startswith("_")
        and counts[n.name.split(".")[-1]] == 1  # unique name: the gold answer is unambiguous
        and not SKIP_PATHS.search(n.path)
    ]
    rng.shuffle(pool)
    per_file: dict[str, int] = {}
    picked = []
    for n in pool:
        if per_file.get(n.path, 0) < 3:
            per_file[n.path] = per_file.get(n.path, 0) + 1
            picked.append(n)
        if len(picked) >= n_single * 2:  # draft extra: some get rejected
            break

    out = HERE / "questions"
    out.mkdir(exist_ok=True)
    rows = []
    for n in picked:
        if sum(1 for r in rows if r["type"] == "single") >= n_single + 4:
            break
        q = ask(SINGLE_PROMPT.format(repo=idx.meta["slug"], path=n.path, code=code_of(n)))
        if not q or leaks_name(q, n.name):
            continue
        rows.append(
            {
                "repo": repo_name,
                "type": "single",
                "question": q,
                "gold": [{"path": n.path, "symbol": n.name}],
                "split": split_of(q),
                "generated_by": settings.llm_model,
            }
        )

    # multi-hop: caller -> callee links that are not guesses, both substantial, different functions
    pairs = []
    for e in graph.edges:
        a, b = graph.nodes[e.src], graph.nodes[e.dst]
        if (
            e.how in ("import", "same-file", "self", "unique-name")
            and a.kind in ("function", "method")
            and b.kind in ("function", "method")
            and not a.is_test
            and not b.is_test
            and a.id != b.id
            and 5 <= a.end - a.start + 1 <= 50
            and 5 <= b.end - b.start + 1 <= 50
            and counts[a.name.split(".")[-1]] == 1
            and counts[b.name.split(".")[-1]] == 1
            and not a.name.split(".")[-1].startswith("_")
            and not b.name.split(".")[-1].startswith("_")
            and not SKIP_PATHS.search(a.path)
            and not SKIP_PATHS.search(b.path)
        ):
            pairs.append((a, b))
    rng.shuffle(pairs)
    made = 0
    for attempt, (a, b) in enumerate(pairs):
        if made >= n_multi + 2 or attempt >= (n_multi + 2) * 3:  # each try costs a paced AI call
            break
        q = ask(
            MULTI_PROMPT.format(
                repo=idx.meta["slug"], path_a=a.path, code_a=code_of(a), path_b=b.path, code_b=code_of(b)
            )
        )
        if not q or leaks_name(q, a.name) or leaks_name(q, b.name):
            continue
        rows.append(
            {
                "repo": repo_name,
                "type": "multi",
                "question": q,
                "gold": [{"path": a.path, "symbol": a.name}, {"path": b.path, "symbol": b.name}],
                "split": split_of(q),
                "generated_by": settings.llm_model,
            }
        )
        made += 1

    path = out / f"{repo_name}.candidates.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    print(
        f"{repo_name}: wrote {len(rows)} candidates ({sum(r['type'] == 'single' for r in rows)} single, "
        f"{sum(r['type'] == 'multi' for r in rows)} multi) -> {path}"
    )


if __name__ == "__main__":
    main(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]))
