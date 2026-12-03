import os
import sys
from pathlib import Path

# The evaluation scripts live in eval/ (not a package); make them importable from tests.
sys.path.insert(0, str(Path(__file__).parent.parent / "eval"))

# Tests replace the embedder with a fake; don't load the real model in the background when an app starts.
os.environ.setdefault("PRELOAD_MODEL", "false")

import pytest


@pytest.fixture(autouse=True)
def _no_real_github_credentials(monkeypatch):
    """Tests never use the developer's GitHub credentials from .env (a token or the bot App), so nothing reaches
    GitHub by accident; tests that need them set fake ones themselves."""
    from amc import fetch, githubapp
    from amc.config import settings

    for name in ("github_token", "github_app_id", "github_app_private_key", "github_app_private_key_path",
                 "github_webhook_secret", "bot_allowed_owners"):  # fmt: skip
        monkeypatch.setattr(settings, name, "")
    monkeypatch.setattr(githubapp, "_read_inst", {})
    monkeypatch.setattr(fetch, "_public", {})
