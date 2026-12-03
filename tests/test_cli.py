"""`amc impact` on real (temporary) git repos: uncommitted and unpushed changes, exit codes, output."""

import json
import subprocess
from pathlib import Path

import pytest

from amc import cli
from amc.config import settings

APP = "def add_one(x):\n    return x + 1\n\n\ndef compute_total(x):\n    return add_one(x)\n"
TEST = "from app import compute_total\n\n\ndef test_total():\n    assert compute_total(1) == 2\n"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    git(work, "config", "user.email", "t@example.com")
    git(work, "config", "user.name", "t")
    git(work, "checkout", "-q", "-b", "main")
    (work / "app.py").write_text(APP)
    (work / "tests").mkdir()
    (work / "tests" / "test_app.py").write_text(TEST)
    git(work, "add", ".")
    git(work, "commit", "-qm", "init")
    git(work, "push", "-q", "-u", "origin", "main")
    return work


def run_cli(*args: str) -> tuple[int, str]:
    import contextlib
    import io

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.main(list(args))
    return code, out.getvalue()


def test_no_changes(repo):
    assert run_cli("impact", str(repo)) == (0, "No changes compared with origin/main.\n")


def test_uncommitted_change_lists_callers_and_tests(repo):
    (repo / "app.py").write_text(APP.replace("x + 1", "x + 2"))
    code, out = run_cli("impact", str(repo))
    assert code == 0 and "Compared with origin/main" in out
    assert "- add_one (app.py:1)" in out and "- compute_total (app.py:5) level 1" in out
    assert "pytest tests/test_app.py::test_total" in out


def test_committed_but_unpushed_changes_count_too(repo):
    (repo / "app.py").write_text(APP.replace("x + 1", "x + 2"))
    git(repo, "commit", "-qam", "local only")
    code, out = run_cli("impact", str(repo))
    assert code == 0 and "- add_one (app.py:1)" in out  # on main, comparing with local main would hide this


def test_docstring_only_change_needs_no_tests(repo):
    (repo / "app.py").write_text(APP.replace("def add_one(x):\n", 'def add_one(x):\n    """Add one."""\n'))
    code, out = run_cli("impact", str(repo), "--json")
    data = json.loads(out)
    assert code == 0 and data["changed"][0]["docs_only"] is True and data["tests"] == []
    assert data["changed"][0]["url"] == "app.py:1"  # local files, not a made-up GitHub link


def test_removed_function_still_called_exits_3(repo):
    (repo / "app.py").write_text("def compute_total(x):\n    return add_one(x)\n")
    code, out = run_cli("impact", str(repo))
    assert code == cli.EXIT_LIKELY_BROKEN and "LIKELY BROKEN: `add_one`" in out


def test_outside_a_git_repo_is_a_clear_error(tmp_path, capsys):
    assert cli.main(["impact", str(tmp_path)]) == 2
    assert "amc:" in capsys.readouterr().err


def test_unchanged_tree_reuses_its_snapshot(repo):
    (repo / "app.py").write_text(APP.replace("x + 1", "x + 2"))
    run_cli("impact", str(repo))
    run_cli("impact", str(repo))
    assert len(list((settings.data_dir / "local").glob("work-*"))) == 1


def test_health_on_a_local_repo(repo):
    (repo / "app.py").write_text(APP + "\n\ndef _forgotten(x):\n    return x * 2\n")
    code, out = run_cli("health", str(repo))
    assert code == 0 and "_forgotten (app.py:9, 2 lines)" in out


def test_health_with_coverage_lists_called_functions_no_test_ran(repo, tmp_path):
    import subprocess as sp
    import sys

    (repo / "app.py").write_text(APP + "\n\ndef double(x):\n    return compute_total(x) * 2\n")
    cov = tmp_path / "cov.data"
    test = repo / "tests" / "test_app.py"
    sp.run([sys.executable, "-m", "coverage", "run", f"--data-file={cov}", "-m", "pytest", "-q", "-p", "no:cacheprovider",
            str(test)], cwd=repo, check=True, capture_output=True)  # fmt: skip
    code, out = run_cli("health", str(repo), "--coverage", str(cov))
    assert code == 0 and "CALLED, BUT NO TEST RAN IT" in out
    untested = out.split("CALLED, BUT NO TEST RAN IT")[1]
    assert "compute_total" not in untested and "add_one" not in untested  # the test ran both
