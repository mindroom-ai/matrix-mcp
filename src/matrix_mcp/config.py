from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from platformdirs import user_config_dir
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, ValidationError

APP_NAME = "matrix-mcp"


def default_config_path() -> Path:
    if (xdg_path := strict_xdg_config_path()) is not None:
        return xdg_path
    return legacy_default_config_path()


def legacy_default_config_path() -> Path:
    """Keep the original first-existing-config rule for account state."""
    candidates = _default_config_path_candidates()
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


def strict_xdg_config_path() -> Path | None:
    """Fail closed on POSIX when a nonblank XDG path matches the platform path."""
    raw = os.environ.get("XDG_CONFIG_HOME", "")
    if sys.platform == "win32" or not raw.strip():
        return None
    platform_path = Path(user_config_dir(APP_NAME, appauthor=False)) / "config.json"
    # platformdirs versions differ in whether they trim the environment value.
    # A native-path coincidence is deliberately strict even if XDG was ignored.
    if platform_path in (
        Path(raw) / APP_NAME / "config.json",
        Path(raw.strip()) / APP_NAME / "config.json",
    ):
        return platform_path
    return None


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

    @classmethod
    def load(cls, path: Path | None = None) -> MatrixMCPConfig:
        resolved_path = path or default_config_path()
        data = json.loads(resolved_path.read_text(encoding="utf-8"))
        try:
            return cls.model_validate(data)
        except ValidationError as exc:
            errors = exc.errors(include_input=False, include_context=False)
            fields = sorted(
                {str(error["loc"][0]) if error["loc"] else "config" for error in errors}
            )
            msg = f"Invalid credential fields: {', '.join(fields)}"
            raise ValueError(msg) from None

    def save(self, path: Path | None = None) -> None:
        resolved_path = path or default_config_path()
        payload = self.model_dump_json(indent=2) + "\n"
        resolved_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_BINARY", 0)
        fd = os.open(resolved_path, flags, 0o600)
        try:
            # Tighten the opened descriptor to owner-only on POSIX before truncating or writing.
            if os.name != "nt":
                os.fchmod(fd, 0o600)
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            handle.truncate(0)
            handle.write(payload)

    @property
    def normalized_homeserver(self) -> str:
        return str(AnyHttpUrl(self.homeserver)).rstrip("/")
