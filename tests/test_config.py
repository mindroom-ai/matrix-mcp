from __future__ import annotations

import errno
import json
import os
import stat
import sys
from typing import TYPE_CHECKING

import pytest

from matrix_mcp.config import AuthConfig, MatrixMCPConfig

if TYPE_CHECKING:
    from pathlib import Path


def test_config_round_trips_token_auth(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    config = MatrixMCPConfig(
        homeserver="https://matrix.example.com",
        user_id="@alice:example.com",
        device_id="CLAUDECODE",
        access_token="test-token",
        http_headers={"X-Test": "secret"},
        http_header_commands={"X-Dynamic": "print-token"},
    )

    config.save(path)

    assert MatrixMCPConfig.load(path) == config


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_save_restricts_config_file_to_owner(tmp_path: Path) -> None:
    path = tmp_path / "matrix-mcp" / "config.json"
    path.parent.mkdir()
    path.parent.chmod(0o755)
    path.write_text(
        json.dumps({"homeserver": "https://matrix.example.com", "padding": "x" * 512}),
        encoding="utf-8",
    )
    path.chmod(0o644)
    config = MatrixMCPConfig(
        homeserver="https://matrix.example.com",
        user_id="@alice:example.com",
        access_token="test-token",
    )

    config.save(path)

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert MatrixMCPConfig.load(path) == config
    assert (path.parent.stat().st_mode & 0o777) == 0o755

    fresh = tmp_path / "new-dir" / "config.json"
    config.save(fresh)
    assert stat.S_IMODE(fresh.stat().st_mode) == 0o600
    assert (fresh.parent.stat().st_mode & 0o777) == 0o700


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX descriptor permissions")
def test_save_preserves_existing_config_and_closes_fd_when_fchmod_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "config.json"
    original = '{"homeserver": "https://matrix.example.com", "access_token": "original-token"}\n'
    path.write_text(original, encoding="utf-8")
    path.chmod(0o644)
    config = MatrixMCPConfig(homeserver="https://matrix.example.com", access_token="test-token")
    real_open = os.open
    opened_fd: int | None = None

    def record_open(file: Path, flags: int, mode: int) -> int:
        nonlocal opened_fd
        opened_fd = real_open(file, flags, mode)
        return opened_fd

    def fail_fchmod(_fd: int, _mode: int) -> None:
        msg = "permission change denied"
        raise PermissionError(msg)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", record_open)
        patch.setattr(os, "fchmod", fail_fchmod)
        with pytest.raises(PermissionError, match="permission change denied"):
            config.save(path)

    assert path.read_text(encoding="utf-8") == original
    assert opened_fd is not None
    with pytest.raises(OSError) as exc_info:  # noqa: PT011 - checked via errno
        os.fstat(opened_fd)
    assert exc_info.value.errno == errno.EBADF


def test_default_config_loads_existing_home_dot_config_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform_config_dir = tmp_path / "Library" / "Application Support" / "matrix-mcp"
    fallback_config = tmp_path / ".config" / "matrix-mcp" / "config.json"
    fallback_config.parent.mkdir(parents=True)
    fallback_config.write_text(
        MatrixMCPConfig(
            homeserver="https://matrix.example.com",
            user_id="@alice:example.com",
            device_id="TESTDEVICE",
            access_token="test-token",
        ).model_dump_json(),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

    def fake_user_config_dir(_appname: str, *, appauthor: bool) -> str:
        assert appauthor is False
        return str(platform_config_dir)

    monkeypatch.setattr(
        "matrix_mcp.config.user_config_dir",
        fake_user_config_dir,
    )

    config = MatrixMCPConfig.load()

    assert config.user_id == "@alice:example.com"


def test_auth_config_redacts_access_token() -> None:
    config = AuthConfig(
        homeserver="https://matrix.example.com",
        user_id="@alice:example.com",
        device_id="CLAUDECODE",
        access_token="test-token",
        http_headers={"X-Test": "secret"},
        http_header_commands={"X-Dynamic": "print-token"},
    )

    dumped = config.model_dump_safe()

    assert dumped["access_token"] == "<configured>"
    assert dumped["http_headers"] == {"X-Test": "<configured>"}
    assert dumped["http_header_commands"] == {"X-Dynamic": "<configured>"}
    assert dumped["user_id"] == "@alice:example.com"
