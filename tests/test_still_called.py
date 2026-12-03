"""'Removed but still called': each false alarm found on merged history is now silent, real breaks still fire."""

import numpy as np
import pytest

import amc.index as index_mod
from amc import callgraph, impact
from amc.chunker import chunk_file
from amc.index import RepoIndex


@pytest.fixture
def check(tmp_path, monkeypatch):
    monkeypatch.setattr(index_mod, "embed", lambda texts, query=False: np.ones((len(texts), 4), dtype="float32") / 2)

    def run(files: dict[str, str], removed: str) -> list[str]:
        folder = tmp_path / f"o__r__{abs(hash(tuple(files.items()))) % 10**8}"
        for p, text in files.items():
            (folder / "files" / p).parent.mkdir(parents=True, exist_ok=True)
            (folder / "files" / p).write_text(text)
        idx = RepoIndex.build(folder, [c for p, s in files.items() for c in chunk_file(p, s)],
                              {"id": folder.name, "slug": "o/r", "sha": "abc"})  # fmt: skip
        return [x["name"] for x in impact.still_called(idx, callgraph.get_graph(idx), [removed])]

    return run


@pytest.mark.parametrize(
    "files",
    [
        # nested function (starlette's `wrap`, click's `_fetch`)
        {"m.py": "def outer(x):\n    def _fetch_item(c):\n        return c\n    return _fetch_item(x)\n"},
        # conditional definition (click's `get_buffer`, `_get_argv_encoding`)
        {
            "m.py": "import sys\nif sys.platform == 'win32':\n    def get_buffer(b):\n        return b\nelse:\n"
            "    get_buffer = None\n\n\ndef use(b):\n    return get_buffer(b)\n"
        },  # fmt: skip
        # moved and imported under the old name (THEncrypterX's `_read_exact`)
        {
            "io.py": "def read_exact(s, n):\n    return s\n",
            "h.py": "from io_mod import read_exact as _read_exact_bytes\n\n\ndef parse(s):\n    return _read_exact_bytes(s, 4)\n",
        },  # fmt: skip
        # now comes from a library (starlette's `open_file` -> anyio)
        {"r.py": "from anyio import open_file_async\n\n\nasync def send(p):\n    return await open_file_async(p)\n"},
        # a parameter with the same name (click's `callback`)
        {"c.py": "def invoke(run_callback, ctx):\n    return run_callback(ctx)\n"},
        # a method of some other object (httpx's `client.options`)
        {"t.py": "def test_cors(client):\n    client.preflight_check('/')\n"},
    ],
    ids=["nested", "conditional", "import-alias", "library-import", "parameter", "other-object-method"],
)
def test_names_still_defined_in_another_form_are_not_alarms(check, files):
    names = ("_fetch_item", "get_buffer", "_read_exact_bytes", "open_file_async", "run_callback", "preflight_check")
    name = next(n for n in names if any(n in t for t in files.values()))  # the one name each case is about
    assert check(files, name) == []


def test_real_breaks_still_fire(check):
    # deleted from app/old.py, still imported from there and called: the import is the break, not a definition
    files = {"app/old.py": "def keep():\n    return 1\n",
             "app/user.py": "from app.old import legacy_hash\n\n\ndef save(p):\n    return legacy_hash(p)\n"}  # fmt: skip
    assert check(files, "legacy_hash") == ["legacy_hash"]
    own = {"a.py": "class Box:\n    def run_all(self):\n        return self._do_work()\n"}  # self.x() counts
    assert check(own, "_do_work") == ["_do_work"]
