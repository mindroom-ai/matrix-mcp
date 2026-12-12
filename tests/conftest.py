from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolated_user_state(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep credentials, encryption stores, and numeric refs out of real user directories."""
    root: Path = tmp_path_factory.mktemp("config")
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root / ".config"))
    # Native Windows paths need isolation even when platformdirs ignores XDG.
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: Path(os.environ["HOME"])))
    monkeypatch.setattr(
        "matrix_mcp.config.user_config_dir", lambda *_args, **_kwargs: str(root / "platform")
    )
