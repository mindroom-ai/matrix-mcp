from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from click import unstyle
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from typer.testing import CliRunner

from matrix_mcp.cli import app
from matrix_mcp.config import MatrixMCPConfig, default_config_path, legacy_default_config_path
from matrix_mcp.e2ee import e2ee_store_path
from matrix_mcp.id_state import MatrixIdStore, id_store_path


@pytest.fixture(autouse=True)
def isolated_config_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_user_state: None
) -> None:
    del isolated_user_state
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setattr(
        "matrix_mcp.config.user_config_dir", lambda *_a, **_kw: str(tmp_path / "platform")
    )
    # Exercise real state-path selection inside the isolated home.
    monkeypatch.setattr("matrix_mcp.e2ee.legacy_default_config_path", legacy_default_config_path)
    monkeypatch.setattr(
        "matrix_mcp.id_state.legacy_default_config_path", legacy_default_config_path
    )


def credentials() -> MatrixMCPConfig:
    return MatrixMCPConfig(
        homeserver="https://matrix.example.org",
        user_id="@alice:example.org",
        device_id="TESTDEVICE",
        access_token="test-token",
    )


@pytest.mark.parametrize(
    ("command", "explicit"),
    [
        (["serve"], True),
        (["e2ee", "setup"], False),
        (["e2ee", "setup"], True),
        (["e2ee", "verify"], False),
        (["e2ee", "verify"], True),
    ],
)
def test_missing_selected_config_never_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: list[str], *, explicit: bool
) -> None:
    fallback = Path.home() / ".config" / "matrix-mcp" / "config.json"
    credentials().save(fallback)
    selected = tmp_path / "second" / "matrix-mcp" / "config.json"
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(selected.parent.parent))
    monkeypatch.setattr(
        "matrix_mcp.config.user_config_dir",
        lambda *_a, **_kw: str(fallback.parent if explicit else selected.parent),
    )
    monkeypatch.setattr(FastMCP, "run", lambda _self: pytest.fail("Started with missing config"))
    args = [*command, "--config", str(selected)] if explicit else command
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 1
    assert "Cannot read Matrix MCP credentials" in result.output
    assert str(selected) in result.output
    assert fallback.exists()
    assert not selected.exists()


@pytest.mark.parametrize("path_argument", ["second/config.json", "./~/second/config.json"])
def test_serve_pins_explicit_path_and_reloads_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path_argument: str
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    selected = work / path_argument
    credentials().save(selected)
    fallback = credentials().model_copy(update={"user_id": "@bob:example.org"})
    fallback.save()
    home_config = Path.home() / "second" / "config.json"
    fallback.save(home_config)

    async def exercise_session(server: FastMCP) -> None:
        monkeypatch.chdir(selected.parent)
        async with Client(server) as client:
            assert (await client.call_tool("matrix_whoami")).data["user_id"] == "@alice:example.org"
            fallback.save(selected)
            assert (await client.call_tool("matrix_whoami")).data["user_id"] == "@bob:example.org"
            selected.unlink()
            with pytest.raises(ToolError, match="No such file"):
                await client.call_tool("matrix_whoami")

    monkeypatch.setattr(FastMCP, "run", lambda server: asyncio.run(exercise_session(server)))
    result = CliRunner().invoke(app, ["serve", "--config", path_argument])
    assert result.exit_code == 0, result.exception
    assert MatrixMCPConfig.load(home_config) == fallback


def test_logout_uses_literal_tilde_path_without_touching_home_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    selected = work / "~" / "second" / "config.json"
    config = credentials().model_copy(update={"device_id": None})
    config.save(selected)
    home_config = Path.home() / "second" / "config.json"
    other = config.model_copy(update={"user_id": "@bob:example.org"})
    other.save(home_config)

    result = CliRunner().invoke(app, ["auth", "logout", "--config", "./~/second/config.json"])

    assert result.exit_code == 0, result.exception
    assert not selected.exists()
    assert MatrixMCPConfig.load(home_config) == other


@pytest.mark.parametrize("override", ["", "   "])
def test_plain_serve_initializes_before_login_and_rediscovers_credentials(
    monkeypatch: pytest.MonkeyPatch, override: str
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", override)
    legacy = Path.home() / ".config" / "matrix-mcp" / "config.json"

    async def exercise_session(server: FastMCP) -> None:
        async with Client(server) as client:
            assert await client.list_tools()
            credentials().save(legacy)
            assert (await client.call_tool("matrix_whoami")).data["user_id"] == "@alice:example.org"
            legacy.unlink()
            credentials().model_copy(update={"user_id": "@bob:example.org"}).save()
            assert (await client.call_tool("matrix_whoami")).data["user_id"] == "@bob:example.org"

    monkeypatch.setattr(FastMCP, "run", lambda server: asyncio.run(exercise_session(server)))
    result = CliRunner().invoke(app, ["serve"])
    assert result.exit_code == 0, result.exception


@pytest.mark.parametrize("xdg", [".config", "second"])
def test_serve_with_xdg_initializes_before_login_without_credential_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, xdg: str
) -> None:
    selected = tmp_path / xdg / "matrix-mcp" / "config.json"
    other = (
        tmp_path / ("platform" if xdg == ".config" else ".config") / "matrix-mcp" / "config.json"
    )
    credentials().model_copy(update={"user_id": "@bob:example.org"}).save(other)
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(selected.parent.parent))
    monkeypatch.setattr(
        "matrix_mcp.config.user_config_dir", lambda *_a, **_kw: str(selected.parent)
    )

    async def exercise_session(server: FastMCP) -> None:
        async with Client(server) as client:
            assert await client.list_tools()
            with pytest.raises(ToolError, match="No such file"):
                await client.call_tool("matrix_whoami")
            credentials().save()
            assert selected.exists()
            assert (await client.call_tool("matrix_whoami")).data["user_id"] == "@alice:example.org"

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
def test_validation_errors_only_report_field_names(
    tmp_path: Path, data: dict[str, object], field: str
) -> None:
    selected = tmp_path / "config.json"
    selected.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match=field) as error:
        MatrixMCPConfig.load(selected)
    assert "private-test-token" not in str(error.value)
    result = CliRunner().invoke(app, ["serve", "--config", str(selected)])
    assert result.exit_code == 1
    assert field in result.output
    assert "private-test-token" not in result.output
    assert "input_value" not in result.output


@pytest.mark.parametrize("explicit", [False, True], ids=["default", "config-flag"])
def test_invalid_live_credentials_do_not_leak_in_mcp_errors_or_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    *,
    explicit: bool,
) -> None:
    selected = tmp_path / "second" / "config.json" if explicit else default_config_path()
    credentials().save(selected)

    async def exercise_session(server: FastMCP) -> None:
        async with Client(server) as client:
            await client.call_tool("matrix_whoami")
            selected.write_text('{"access_token": "private-reload-token"}', encoding="utf-8")
            with pytest.raises(ToolError) as error:
                await client.call_tool("matrix_whoami")
            assert "homeserver" in str(error.value)
            assert "private-reload-token" not in str(error.value)

    monkeypatch.setattr(FastMCP, "run", lambda server: asyncio.run(exercise_session(server)))
    args = ["serve", "--config", str(selected)] if explicit else ["serve"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.exception
    assert "private-reload-token" not in result.output + caplog.text


def test_http_rejects_explicit_config(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        app,
        ["serve", "--transport", "http", "--config", str(tmp_path / "config.json")],
        env={"COLUMNS": "120"},
    )
    assert result.exit_code == 2
    assert "--config applies only to stdio" in " ".join(unstyle(result.output).split())


@pytest.mark.parametrize(
    ("platform", "xdg", "strict"),
    [
        ("linux", "raw", True),
        ("linux", "trimmed", True),
        ("darwin", "native", True),
        ("darwin", "different", False),
        ("linux", "blank", False),
        ("win32", "native", False),
    ],
)
def test_xdg_strict_selection_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, xdg: str, *, strict: bool
) -> None:
    native = tmp_path / "Library" / "Application Support" / "matrix-mcp"
    fallback = Path.home() / ".config" / "matrix-mcp" / "config.json"
    credentials().save(fallback)
    raw = str(native.parent) + ("  " if xdg in {"raw", "trimmed"} else "")
    env_value = " " if xdg == "blank" else str(tmp_path / "other") if xdg == "different" else raw
    selected = Path(raw) / "matrix-mcp" if xdg == "raw" else native
    monkeypatch.setenv("XDG_CONFIG_HOME", env_value)
    monkeypatch.setattr("sys.platform", platform)
    # A native-path coincidence deliberately fails closed even if XDG was ignored.
    monkeypatch.setattr("matrix_mcp.config.user_config_dir", lambda *_a, **_kw: str(selected))
    assert default_config_path() == (selected / "config.json" if strict else fallback)
    if strict:
        with pytest.raises(FileNotFoundError):
            MatrixMCPConfig.load()
    else:
        assert MatrixMCPConfig.load().user_id == "@alice:example.org"


@pytest.mark.parametrize("existing", ["platform", "legacy", "neither"])
def test_explicit_credentials_keep_original_state_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: str
) -> None:
    platform = tmp_path / "xdg" / "matrix-mcp" / "config.json"
    legacy = Path.home() / ".config" / "matrix-mcp" / "config.json"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(platform.parent.parent))
    monkeypatch.setattr(
        "matrix_mcp.config.user_config_dir", lambda *_a, **_kw: str(platform.parent)
    )
    if existing != "neither":
        credentials().save(legacy)
    if existing == "platform":
        credentials().save(platform)
    expected = legacy.parent if existing == "legacy" else platform.parent
    selected = tmp_path / "second" / "config.json"
    credentials().save(selected)
    loaded = MatrixMCPConfig.load(selected)
    # State beside explicit credentials must not redirect the original state paths.
    adjacent_keys = selected.with_name("e2ee-d4418386573216c9")
    adjacent_keys.mkdir()
    adjacent_ids = selected.with_name("ids-8f295e37dc5ead90.json")
    MatrixIdStore(adjacent_ids).room_ref("!adjacent:example.org")
    assert e2ee_store_path(loaded) == expected / adjacent_keys.name
    assert id_store_path(loaded) == expected / adjacent_ids.name
    assert MatrixIdStore.for_config(loaded).room_ref("!original:example.org") == 1
    assert (
        MatrixIdStore.for_config(MatrixMCPConfig.load(selected)).resolve_room(1)
        == "!original:example.org"
    )
    assert MatrixIdStore(adjacent_ids).resolve_room(1) == "!adjacent:example.org"


def test_loading_explicit_config_does_not_change_default_save(tmp_path: Path) -> None:
    selected = tmp_path / "second" / "config.json"
    credentials().save(selected)
    loaded = MatrixMCPConfig.load(selected)
    loaded.save()
    assert default_config_path().exists()
    assert MatrixMCPConfig.load() == loaded
