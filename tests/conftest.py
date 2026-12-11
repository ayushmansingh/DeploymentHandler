import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture
def data_dir(monkeypatch):
    """Point the launcher's config at a throwaway directory for each test."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        from launcher import config

        monkeypatch.setattr(config, "DATA_DIR", root)
        monkeypatch.setattr(config, "UPLOAD_DIR", root / "uploads")
        monkeypatch.setattr(config, "SRC_DIR", root / "src")
        monkeypatch.setattr(config, "LOG_DIR", root / "logs")
        monkeypatch.setattr(config, "APPDATA_DIR", root / "appdata")
        monkeypatch.setattr(config, "DB_PATH", root / "launcher.db")
        config.ensure_dirs()
        yield root


@pytest.fixture(autouse=True)
def no_real_browser(monkeypatch):
    """No test may start a real browser.

    The screenshot code looks for Chrome or Edge on the machine running it.
    Where one is installed, any test that let the supervisor run a pass would
    launch it for real against an app that does not exist - slow, noisy on
    the network, and it held the screenshot lock long enough to make the next
    test skip its turn. Tests that are about screenshots replace
    thumbs.capture themselves.
    """
    from launcher import thumbs

    monkeypatch.setattr(thumbs, "browser_path", lambda: None)
