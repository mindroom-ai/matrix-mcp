from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from click import unstyle
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from filelock import FileLock, Timeout
from typer.testing import CliRunner

from matrix_mcp.cli import app
from matrix_mcp.config import MatrixMCPConfig, default_config_path
from matrix_mcp.e2ee import MatrixE2EE, e2ee_lock_path, e2ee_store_path
from matrix_mcp.id_state import MatrixIdStore, id_store_path


def credentials() -> MatrixMCPConfig:
    return MatrixMCPConfig(
        homeserver="https://matrix.example.org",
        user_id="@alice:example.org",
        device_id="TESTDEVICE",
        access_token="test-token",
    )


@pytest.mark.parametrize("explicit", [False, True], ids=["xdg", "config-flag"])
@pytest.mark.parametrize("command", [["serve"], ["e2ee", "setup"], ["e2ee", "verify"]])
def test_missing_selected_config_never_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: list[str], *, explicit: bool
) -> None:
    fallback = Path.home() / ".config" / "matrix-mcp" / "config.json"
    credentials().save(fallback)
    selected = tmp_path / "second" / "matrix-mcp" / "config.json"
    monkeypatch.setenv(
        "XDG_CONFIG_HOME", str(fallback.parent.parent if explicit else selected.parent.parent)
    )
    # Simulate a platform that honors XDG, independent of the test runner's OS.
    monkeypatch.setattr(
        "matrix_mcp.config.user_config_dir",
        lambda *_args, **_kwargs: str(fallback.parent if explicit else selected.parent),
    )
    # Startup must reject missing credentials before starting the server or asking for secrets.
    monkeypatch.setattr(FastMCP, "run", lambda _self: pytest.fail("Started with missing config"))

    async def unexpected_setup(_self: MatrixE2EE) -> None:
        pytest.fail("Attempted E2EE setup with missing config")

    monkeypatch.setattr(MatrixE2EE, "setup", unexpected_setup)
    args = [*command, "--config", str(selected)] if explicit else command

    result = CliRunner().invoke(app, args)

    assert result.exit_code == 1
    assert "Cannot read Matrix MCP credentials" in result.output
    assert str(selected) in result.output
    assert fallback.exists()
    assert not selected.exists()


@pytest.mark.parametrize("explicit", [False, True], ids=["default", "config-flag"])
def test_serve_uses_selected_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, explicit: bool
) -> None:
    credentials().model_copy(update={"user_id": "@bob:example.org"}).save(default_config_path())
    selected = tmp_path / "second" / "config.json"
    credentials().save(selected)
    observed = []

    async def call_whoami(server: FastMCP) -> None:
        async with Client(server) as client:
            result = await client.call_tool("matrix_whoami")
            observed.append(result.data)

    monkeypatch.setattr(FastMCP, "run", lambda server: asyncio.run(call_whoami(server)))
    args = ["serve", "--config", str(selected)] if explicit else ["serve"]

    result = CliRunner().invoke(app, args)

    assert result.exit_code == 0, result.output
    assert observed == [
        {
            "user_id": "@alice:example.org" if explicit else "@bob:example.org",
            "device_id": "TESTDEVICE",
        }
    ]


def test_serve_reloads_pinned_config_after_relogin_and_logout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setattr(
        "matrix_mcp.config.user_config_dir", lambda *_a, **_kw: str(tmp_path / "platform")
    )
    selected = tmp_path / "second" / "config.json"
    credentials().save(selected)
    # A surviving legacy config must not replace the selected file after logout.
    credentials().save(Path.home() / ".config" / "matrix-mcp" / "config.json")

    async def exercise_session(server: FastMCP) -> None:
        async with Client(server) as client:
            before = await client.call_tool("matrix_whoami")
            assert before.data["user_id"] == "@alice:example.org"
            credentials().model_copy(update={"user_id": "@bob:example.org"}).save(selected)
            after = await client.call_tool("matrix_whoami")
            assert after.data["user_id"] == "@bob:example.org"
            selected.unlink()
            with pytest.raises(ToolError, match="No such file"):
                await client.call_tool("matrix_whoami")

    monkeypatch.setattr(FastMCP, "run", lambda server: asyncio.run(exercise_session(server)))
    result = CliRunner().invoke(app, ["serve", "--config", str(selected)])

    assert result.exit_code == 0, result.exception


def test_default_serve_rediscovers_config_after_legacy_logout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME")
    platform = tmp_path / "platform" / "config.json"
    monkeypatch.setattr(
        "matrix_mcp.config.user_config_dir", lambda *_a, **_kw: str(platform.parent)
    )
    legacy = Path.home() / ".config" / "matrix-mcp" / "config.json"
    credentials().save(legacy)

    async def exercise_session(server: FastMCP) -> None:
        async with Client(server) as client:
            before = await client.call_tool("matrix_whoami")
            assert before.data["user_id"] == "@alice:example.org"
            legacy.unlink()
            credentials().model_copy(update={"user_id": "@bob:example.org"}).save()
            assert platform.exists()
            after = await client.call_tool("matrix_whoami")
            assert after.data["user_id"] == "@bob:example.org"

    monkeypatch.setattr(FastMCP, "run", lambda server: asyncio.run(exercise_session(server)))

    result = CliRunner().invoke(app, ["serve"])

    assert result.exit_code == 0, result.exception


@pytest.mark.parametrize(
    ("data", "field"),
    [
        ({"access_token": "private-test-token"}, "homeserver"),
        (
            {
                "homeserver": "https://matrix.example.org",
                "http_headers": {"private-test-token": []},
            },
            "http_headers",
        ),
    ],
)
@pytest.mark.parametrize("command", [["serve"], ["e2ee", "setup"]])
def test_invalid_credentials_report_fields_without_secret_values(
    tmp_path: Path, data: dict[str, object], field: str, command: list[str]
) -> None:
    selected = tmp_path / "config.json"
    selected.write_text(json.dumps(data), encoding="utf-8")

    result = CliRunner().invoke(app, [*command, "--config", str(selected)])

    assert result.exit_code == 1
    assert field in result.output
    assert "private-test-token" not in result.output
    assert "input_value" not in result.output


def test_http_rejects_explicit_config(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        app,
        ["serve", "--transport", "http", "--config", str(tmp_path / "config.json")],
        env={"COLUMNS": "120"},
    )

    assert result.exit_code == 2
    assert "--config applies only to stdio" in " ".join(unstyle(result.output).split())


@pytest.mark.parametrize("xdg", ["override", " "], ids=["set", "whitespace"])
@pytest.mark.parametrize("location", ["platform", "legacy"])
def test_default_discovery_when_platformdirs_ignores_xdg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, xdg: str, location: str
) -> None:
    platform = tmp_path / "platform" / "config.json"
    legacy = Path.home() / ".config" / "matrix-mcp" / "config.json"
    selected = platform if location == "platform" else legacy
    credentials().save(selected)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / xdg) if xdg.strip() else xdg)
    monkeypatch.setattr(
        "matrix_mcp.config.user_config_dir", lambda *_a, **_kw: str(platform.parent)
    )

    loaded = MatrixMCPConfig.load()

    assert loaded.user_id == "@alice:example.org"
    assert loaded.config_path == selected
    assert e2ee_store_path(loaded).parent == selected.parent
    assert id_store_path(loaded).parent == selected.parent


@pytest.mark.parametrize("reload", [False, True], ids=["saved", "loaded"])
def test_account_state_follows_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, reload: bool
) -> None:
    config = credentials()
    selected = tmp_path / "second" / "config.json"
    config.save(selected)
    if reload:
        config = MatrixMCPConfig.load(selected)
    # A later default-path change must not move this account's state.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "other"))

    assert e2ee_store_path(config).parent == selected.parent
    assert id_store_path(config).parent == selected.parent
    store = MatrixIdStore.for_config(config)
    assert store.room_ref("!room:example.org") == 1
    assert (
        MatrixIdStore.for_config(MatrixMCPConfig.load(selected)).resolve_room(1)
        == "!room:example.org"
    )
    assert len(list(selected.parent.glob("ids-*.json"))) == 1
    assert "config_path" not in config.model_dump()


def test_state_migration_does_not_move_locked_keys(tmp_path: Path) -> None:
    config = credentials()
    legacy = e2ee_store_path(config)
    legacy.mkdir(parents=True)
    config.save(tmp_path / "second" / "config.json")

    with FileLock(e2ee_lock_path(legacy)), pytest.raises(Timeout):
        e2ee_store_path(config)

    assert legacy.exists()
    assert not (config.config_path.parent / legacy.name).exists()


def test_default_state_locations_remain_compatible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setattr(
        "matrix_mcp.config.user_config_dir", lambda *_a, **_kw: str(tmp_path / "platform")
    )
    legacy = Path.home() / ".config" / "matrix-mcp" / "config.json"
    credentials().save(legacy)

    config = MatrixMCPConfig.load()

    assert config.user_id == "@alice:example.org"
    assert e2ee_store_path(config) == legacy.parent / "e2ee-d4418386573216c9"
    assert id_store_path(config) == legacy.parent / "ids-8f295e37dc5ead90.json"
