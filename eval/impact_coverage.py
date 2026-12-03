"""Ground truth for "tests to run": which tests really execute each function, from per-test coverage.

    COVERAGE_FILE=/tmp/x.coverage uv run --with pytest-cov pytest --cov=<pkg> --cov-context=test --cov-report=
    uv run --with coverage python eval/impact_coverage.py --root . --coverage /tmp/x.coverage --source amc/

For every function/method in `--source`, the truth is the set of tests whose run (or fixture setup) executed at
least one line of its body; the prediction is what `amc impact` would list if only that function changed
(`impact.tests_to_run`, ids like `file::Class::test`, `file::Class`, `file`, `folder/` expanded to tests). Reported:
recall (missed tests are the dangerous kind), precision (extra tests cost time), functions whose tests were all
missed, and how much of the suite the selection is.

Only body lines count: `def` lines run when the module is imported, and a test that imports a module inside its
body would otherwise be credited with every function in it.
"""

import argparse
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

from coverage import CoverageData

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from amc import impact
from amc.callgraph import CallGraph
from amc.chunker import _parser

PARAMS = re.compile(r"\[.*\]$")


def test_name(context: str) -> str:
    """'tests/test_a.py::TestX::test_y[p1]|run' -> 'tests/test_a.py::TestX::test_y'."""
    return PARAMS.sub("", context.rsplit("|", 1)[0])


def body_lines(src: str) -> dict[int, tuple[int, int]]:
    """{first line of a definition (decorators included): (first body line, last line)} for Python functions."""
    out: dict[int, tuple[int, int]] = {}
    stack = [_parser("python").parse(src.encode("utf-8")).root_node]
    while stack:
        n = stack.pop()
        if n.type == "function_definition" and (body := n.child_by_field_name("body")) is not None:
            outer = n.parent if n.parent is not None and n.parent.type == "decorated_definition" else n
            # a one-line `def f(): return 1` has its body on the def line: that line counts then
            out[outer.start_point[0] + 1] = (body.start_point[0] + 1, n.end_point[0] + 1)
        stack.extend(n.children)
    return out


def covered_by(selection_id: str, test: str) -> bool:
    if selection_id.endswith("/") or selection_id == ".":
        return selection_id == "." or test.startswith(selection_id)
    return test == selection_id or test.startswith(selection_id + "::")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--coverage", required=True)
    ap.add_argument("--source", required=True, help="path prefix of the code under test, e.g. amc/ or app/")
    ap.add_argument("--depths", default="1,2,3,4,5")
    ap.add_argument("--show-misses", type=int, default=12)
    args = ap.parse_args()
    root = Path(args.root).resolve()

    paths = subprocess.run(["git", "-C", str(root), "ls-files", "*.py"], capture_output=True, text=True, check=True)
    files = {p: (root / p).read_text() for p in paths.stdout.split() if (root / p).is_file()}
    graph = CallGraph.build(files)

    data = CoverageData(args.coverage)
    data.read()
    tests = {test_name(c) for c in data.measured_contexts() if c}
    by_file: dict[str, dict[int, set[str]]] = {}
    for f in data.measured_files():
        rel = str(Path(f).resolve().relative_to(root)) if Path(f).resolve().is_relative_to(root) else None
        if rel and rel.startswith(args.source):
            by_file[rel] = {ln: {test_name(c) for c in cs if c} for ln, cs in data.contexts_by_lineno(f).items()}

    bodies = {p: body_lines(files[p]) for p in by_file}
    funcs = [n for n in graph.nodes if n.kind in ("function", "method") and n.path in by_file and not n.is_test]
    truth: dict[int, set[str]] = {}
    for n in funcs:
        first, last = bodies[n.path].get(n.start, (n.start + 1, n.end))
        hit: set[str] = set()
        for ln in range(first, last + 1):
            hit |= by_file[n.path].get(ln, set())
        truth[n.id] = hit
    tested = [n for n in funcs if truth[n.id]]
    print(f"{root.name}: {len(funcs)} functions in {args.source}, {len(tested)} run by at least one of "
          f"{len(tests)} tests; {len(funcs) - len(tested)} run by none")  # fmt: skip
    print(f"{'depth':>5} | {'recall':>6} {'precision':>9} | {'all missed':>10} | {'selected':>8} | functions")
    misses: list[tuple] = []
    for depth in [int(d) for d in args.depths.split(",")]:
        tp = fn = fp = all_missed = 0
        sizes = []
        for n in tested:
            ids = [t.id for t in impact.tests_to_run(impact.affected_by(graph, [n], depth), [n])]
            pred = {t for t in tests if any(covered_by(i, t) for i in ids)}
            hit = pred & truth[n.id]
            tp += len(hit)
            fn += len(truth[n.id] - pred)
            fp += len(pred - truth[n.id])
            sizes.append(len(pred))
            if not hit:
                all_missed += 1
                if depth == 3:
                    misses.append((n, len(truth[n.id]), sorted(truth[n.id])[:2]))
        recall = tp / (tp + fn) if tp + fn else 0.0
        precision = tp / (tp + fp) if tp + fp else 0.0
        print(f"{depth:>5} | {recall:>6.0%} {precision:>9.0%} | {all_missed:>4} ({all_missed / len(tested):>3.0%}) | "
              f"{sum(sizes) / len(sizes) / len(tests):>7.0%} | {len(tested)}")  # fmt: skip
    if misses and args.show_misses:
        print(f"\nfunctions whose tests were all missed at depth 3 (first {args.show_misses}):")
        per_module = defaultdict(int)
        for n, _, _ in misses:
            per_module[n.path] += 1
        print("  by file:", ", ".join(f"{p} {c}" for p, c in sorted(per_module.items(), key=lambda x: -x[1])[:8]))
        for n, count, sample in misses[: args.show_misses]:
            print(f"  {n.name} ({n.path}:{n.start}) run by {count} tests, e.g. {sample[0]}")


if __name__ == "__main__":
    main()
