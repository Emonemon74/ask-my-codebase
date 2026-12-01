"""Index build/load/search with a fake embedder, so tests run offline and fast."""

import io
import tarfile

import numpy as np
import pytest

import amc.index as index_mod
from amc.chunker import chunk_file
from amc.fetch import RepoRef, download_files
from amc.index import RepoIndex


@pytest.fixture(autouse=True)
def fake_embed(monkeypatch):
    vocab = ["password", "hash", "email", "send", "user", "login", "item"]

    def embed(texts, query=False):
        v = np.array([[t.lower().count(w) for w in vocab] + [0.01] for t in texts], dtype="float32")
        return v / np.linalg.norm(v, axis=1, keepdims=True)

    monkeypatch.setattr(index_mod, "embed", embed)


SRC = {
    "app/security.py": "def get_password_hash(p):\n    '''hash the password'''\n    return hasher.hash(p)\n",
    "app/mail.py": "def send_email(to):\n    '''send an email'''\n    smtp.send(to)\n",
    "tests/test_security.py": "def test_hash():\n    assert get_password_hash('password hash password hash')\n",
}


def build(tmp_path):
    chunks = [c for p, s in SRC.items() for c in chunk_file(p, s)]
    folder = tmp_path / "r"
    (folder / "files" / "app").mkdir(parents=True)
    (folder / "files" / "app" / "mail.py").write_text(SRC["app/mail.py"])
    return RepoIndex.build(folder, chunks, {"id": "r", "slug": "o/r", "sha": "abc"})


def test_build_load_search_roundtrip(tmp_path):
    idx = build(tmp_path)
    again = RepoIndex.load(tmp_path / "r")
    assert len(again.chunks) == len(idx.chunks) == 3
    assert again.search("how is the password hashed")[0].chunk.name == "get_password_hash"
    assert again.search("send_email")[0].chunk.name == "send_email"


def test_tests_rank_below_real_code_unless_asked(tmp_path):
    idx = build(tmp_path)
    assert idx.search("password hash", mode="dense")[0].chunk.path == "app/security.py"
    names = [h.chunk.name for h in idx.search("test for password hash")]
    assert "test_hash" in names[:2]


def test_path_prefix_filter(tmp_path):
    idx = build(tmp_path)
    assert all(h.chunk.path.startswith("app/mail") for h in idx.search("password", path_prefix="app/mail"))


def test_file_text_blocks_path_traversal(tmp_path):
    idx = build(tmp_path)
    assert idx.file_text("app/mail.py").startswith("def send_email")
    (tmp_path / "secret.txt").write_text("nope")
    assert idx.file_text("../../secret.txt") is None
    assert idx.file_text("app/missing.py") is None


# ---- tarball extraction safety ------------------------------------------
class FakeStream:
    def __init__(self, data):
        self.data, self.status_code = data, 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def iter_bytes(self):
        yield self.data


class FakeClient:
    def __init__(self, data):
        self.data = data

    def stream(self, *a, **k):
        return FakeStream(self.data)


def make_tar(entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data, kind in entries:
            info = tarfile.TarInfo(name)
            if kind == "link":
                info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
            else:
                info.size = len(data)
            tar.addfile(info, io.BytesIO(data) if kind != "link" else None)
    return buf.getvalue()


def test_download_skips_links_traversal_binary_and_vendor():
    data = make_tar(
        [
            ("repo-abc/src/app.py", b"print('hi')\n", "file"),
            ("repo-abc/src/evil.py", b"", "link"),
            ("repo-abc/../escape.py", b"x = 1\n", "file"),
            ("repo-abc/node_modules/x.js", b"x\n", "file"),
            ("repo-abc/bin/tool.py", b"\x00\x01binary", "file"),
        ]
    )
    files = download_files(RepoRef("o", "r"), "abc", FakeClient(data))
    assert files == {"src/app.py": "print('hi')\n"}
