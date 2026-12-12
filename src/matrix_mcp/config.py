from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

from filelock import FileLock
from platformdirs import user_config_dir
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, PrivateAttr

APP_NAME = "matrix-mcp"


def default_config_path() -> Path:
    candidates = _default_config_path_candidates()
    xdg_config_home = os.environ.get("XDG_CONFIG_HOME", "").strip()
    # Only suppress fallback when platformdirs honored the XDG override.
    if xdg_config_home and candidates[0] == Path(xdg_config_home) / APP_NAME / "config.json":
        return candidates[0]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


def _default_config_path_candidates() -> tuple[Path, ...]:
    platform_path = Path(user_config_dir(APP_NAME, appauthor=False)) / "config.json"
    home_dot_config_path = Path.home() / ".config" / APP_NAME / "config.json"
    if home_dot_config_path == platform_path:
        return (platform_path,)
    return (platform_path, home_dot_config_path)


class AuthConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    homeserver: str
    user_id: str | None = None
    device_id: str | None = None
    access_token: str | None = Field(default=None, repr=False)
    http_headers: dict[str, str] = Field(default_factory=dict, repr=False)
    http_header_commands: dict[str, str] = Field(default_factory=dict, repr=False)

    def access_token_value(self) -> str | None:
        return self.access_token

    def model_dump_safe(self) -> dict[str, Any]:
        dumped = self.model_dump(mode="json")
        if self.access_token_value():
            dumped["access_token"] = "<configured>"
        if self.http_headers:
            dumped["http_headers"] = dict.fromkeys(self.http_headers, "<configured>")
        if self.http_header_commands:
            dumped["http_header_commands"] = dict.fromkeys(
                self.http_header_commands,
                "<configured>",
            )
        return dumped


class MatrixMCPConfig(AuthConfig):
    default_limit: int = 20
    _config_path: Path | None = PrivateAttr(default=None)

    @property
    def config_path(self) -> Path:
        """The file backing these credentials; never serialized into the config."""
        return self._config_path or default_config_path()

    def state_path(self, name: str) -> Path:
        """Move matching legacy state beside these credentials on first use."""
        path = self.config_path.with_name(name)
        if path.exists():
            return path
        # State can outlive the config files in either pre-override default directory.
        for candidate in _default_config_path_candidates():
            legacy = candidate.with_name(name)
            if legacy == path or not legacy.exists():
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            # E2EE sessions and logout use these locks too. Never move live keys.
            with FileLock(f"{legacy}.lock", timeout=0), FileLock(f"{path}.lock", timeout=0):
                if not path.exists() and legacy.exists():
                    shutil.move(str(legacy), str(path))
            break
        return path

    @classmethod
    def load(cls, path: Path | None = None) -> MatrixMCPConfig:
        resolved_path = (path or default_config_path()).expanduser().absolute()
        data = json.loads(resolved_path.read_text(encoding="utf-8"))
        config = cls.model_validate(data)
        config._config_path = resolved_path  # noqa: SLF001
        return config

    def save(self, path: Path | None = None) -> None:
        resolved_path = (path or self.config_path).expanduser().absolute()
        resolved_path.parent.mkdir(parents=True, exist_ok=True)
        resolved_path.write_text(self.model_dump_json(indent=2) + "\n", encoding="utf-8")
        self._config_path = resolved_path

    @property
    def normalized_homeserver(self) -> str:
        return str(AnyHttpUrl(self.homeserver)).rstrip("/")
