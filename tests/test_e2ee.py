from __future__ import annotations

import asyncio
import base64
import errno
import json
import logging
import os
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from aiohttp import ClientConnectionError, web
from aiohttp.test_utils import TestServer
from anyio import Path as AsyncPath
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from nio import AsyncClient, AsyncClientConfig, KeyVerificationCancel, ToDeviceEvent
from nio.crypto import Olm
from nio.crypto.key_export import decrypt_and_read, encrypt_and_save
from nio.store import DefaultStore, Ed25519Key, SqliteMemoryStore, SqliteStore
from peewee import OperationalError
from typer.testing import CliRunner

from matrix_mcp.cli import app
from matrix_mcp.config import MatrixMCPConfig
from matrix_mcp.cross_signing import SecretStorageError, signature_is_valid
from matrix_mcp.e2ee import (
    MISSING_ROOM_KEY,
    E2EEUnavailableError,
    MatrixE2EE,
    _migrate_legacy_store,
    e2ee_lock_path,
    e2ee_store_path,
    undelivered_devices,
)
from matrix_mcp.matrix_http import MatrixHTTP
from matrix_mcp.sas_verification import SasVerification, VerificationCancelledError
from tests.sas_helpers import InitiatingDevice, canonical, signed_device_keys
from tests.secret_storage_helpers import (
    encrypt_secret,
    key_description,
    pbkdf2_key,
    recovery_key,
    unpadded,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

USER = "@alice:example.com"
DEVICE = "ALICEDEVICE"
ROOM = "!room:example.com"
FILTERED_TO_DEVICE = {"type": "m.dummy", "sender": USER, "content": {}}


def verification_cancel() -> dict[str, Any]:
    return {
        "type": "m.key.verification.cancel",
        "sender": USER,
        "content": {"transaction_id": "test-cancel", "code": "m.user", "reason": "Cancelled"},
    }


@dataclass
class CryptoEndpoint:
    """Just enough homeserver for one device to publish keys and talk to itself."""

    requests: list[dict[str, Any]] = field(default_factory=list)
    device_keys: dict[str, Any] | None = None
    one_time_keys: int = 0
    upload_status: int = 200
    to_device_batches: list[list[dict[str, Any]]] = field(default_factory=list)
    batch: int = 0
    whoami_device: str = DEVICE
    other_devices: dict[str, dict[str, Any]] = field(default_factory=dict)
    claimed_keys: dict[str, Any] = field(default_factory=dict)
    # Synapse lists joined rooms in the key-only catch-up sync, without their state.
    sync_lists_room: bool = False
    invited: list[str] = field(default_factory=list)
    history_visibility: str | None = None
    members_status: int = 200
    account_data: dict[str, Any] = field(default_factory=dict)
    master_keys: dict[str, Any] | None = None
    self_signing_keys: dict[str, Any] | None = None
    signature_uploads: list[dict[str, Any]] = field(default_factory=list)
    signature_failures: dict[str, Any] = field(default_factory=dict)
    keep_existing_signatures: bool = False
    long_poll_batches: list[list[dict[str, Any]]] = field(default_factory=list)
    replay_batches: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    sync_status: int = 200
    idle_poll_started: asyncio.Event | None = None
    release_idle_poll: asyncio.Event = field(default_factory=asyncio.Event)
    sent_to_device: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    failing_to_device: str | None = None
    to_device_failure_status: int = 403
    other_device: Any = None
    key_queries: int = 0
    failing_key_queries_from: int | None = None

    async def handle(self, request: web.Request) -> web.Response:  # noqa: PLR0911
        body = await request.json() if request.can_read_body else None
        self.requests.append(
            {
                "method": request.method,
                "path": request.path,
                "query": dict(request.query),
                "body": body,
            }
        )
        path = request.path
        if path == "/_matrix/client/v3/account/whoami":
            return web.json_response({"user_id": USER, "device_id": self.whoami_device})
        if path == "/_matrix/client/v3/joined_rooms":
            assert request.headers["Authorization"] == "Bearer test-token"
            return web.json_response({"joined_rooms": []})
        if path == "/_matrix/client/v3/keys/upload":
            assert isinstance(body, dict)
            return self.upload(body)
        if path == "/_matrix/client/v3/sync":
            return await self.sync(request)
        if path.endswith("/joined_members"):
            return web.json_response({"joined": {USER: {}}})
        if path.endswith("/members"):
            assert request.query["membership"] == "invite"
            if self.members_status != 200:
                return web.json_response({"errcode": "M_UNKNOWN"}, status=self.members_status)
            chunk = [
                {
                    "type": "m.room.member",
                    "state_key": user_id,
                    "content": {"membership": "invite"},
                }
                for user_id in self.invited
            ]
            return web.json_response({"chunk": chunk})
        if path.endswith("/state/m.room.history_visibility") and self.history_visibility:
            return web.json_response({"history_visibility": self.history_visibility})
        if path == "/_matrix/client/v3/keys/claim":
            return web.json_response({"one_time_keys": self.claimed_keys, "failures": {}})
        return self.cross_signing(path, body)

    async def sync(self, request: web.Request) -> web.Response:
        self.batch += 1
        token = f"batch-{self.batch}"
        since = request.query.get("since", "")
        long_poll = int(request.query.get("timeout", "0")) > 1
        # Pending events are returned regardless of the timeout; long polls can also
        # wait for events that only arrive after the short catch-up requests.
        queue = self.to_device_batches
        if long_poll and not queue:
            queue = self.long_poll_batches
        if since in self.replay_batches:
            events = self.replay_batches[since]
        else:
            events = queue.pop(0) if queue else []
            if any(event.get("type", "").startswith("m.key.verification.") for event in events):
                # A cancelled long poll does not consume its batch: the next request can
                # replay the same events by reusing the last acknowledged token.
                self.replay_batches[since] = events
        if long_poll and not events and self.idle_poll_started is not None:
            self.idle_poll_started.set()
            await self.release_idle_poll.wait()
        rooms: dict[str, Any] = {"join": {ROOM: {}}} if self.sync_lists_room else {}
        return web.json_response(
            {
                "next_batch": token,
                "to_device": {"events": events},
                "device_one_time_keys_count": {"signed_curve25519": self.one_time_keys},
                "rooms": rooms,
            },
            status=self.sync_status,
        )

    def cross_signing(self, path: str, body: Any) -> web.Response:
        if path == "/_matrix/client/v3/keys/query":
            self.key_queries += 1
            devices = {DEVICE: self.device_keys} if self.device_keys else {}
            devices.update(self.other_devices)
            failing = self.failing_key_queries_from is not None and (
                self.key_queries >= self.failing_key_queries_from
            )
            failures = {"example.com": {"errcode": "M_UNKNOWN"}} if failing else {}
            response: dict[str, Any] = {"device_keys": {USER: devices}, "failures": failures}
            if self.master_keys is not None:
                response["master_keys"] = {USER: self.master_keys}
            if self.self_signing_keys is not None:
                response["self_signing_keys"] = {USER: self.self_signing_keys}
            return web.json_response(response)
        if path == "/_matrix/client/v3/keys/signatures/upload":
            assert isinstance(body, dict)
            self.signature_uploads.append(body)
            if not self.signature_failures:
                self.save_device_signatures(body[USER][DEVICE])
            return web.json_response({"failures": self.signature_failures})
        if path.startswith("/_matrix/client/v3/sendToDevice/"):
            assert isinstance(body, dict)
            return self.send_to_device(path.split("/")[5], body)
        stored = None
        if path.startswith(f"/_matrix/client/v3/user/{USER}/account_data/"):
            stored = self.account_data.get(path.rsplit("/", 1)[1])
        if stored is None:
            return web.json_response({"errcode": "M_NOT_FOUND"}, status=404)
        return web.json_response(stored)

    def save_device_signatures(self, device: dict[str, Any]) -> None:
        if self.keep_existing_signatures and self.device_keys is not None:
            # Like Synapse, retain existing signature IDs instead of overwriting them.
            signatures = device["signatures"]
            current = self.device_keys["signatures"][USER]
            device = {**device, "signatures": {**signatures, USER: {**signatures[USER], **current}}}
        self.device_keys = device

    def send_to_device(self, event_type: str, body: dict[str, Any]) -> web.Response:
        if event_type == self.failing_to_device:
            status = self.to_device_failure_status
            if status == 502:
                return web.Response(
                    text="<html>Bad Gateway</html>", content_type="text/html", status=status
                )
            errcode = "M_FORBIDDEN" if status == 403 else "M_UNKNOWN"
            return web.json_response({"errcode": errcode}, status=status)
        for devices in body["messages"].values():
            for content in devices.values():
                self.sent_to_device.append((event_type, content))
                if self.other_device is not None:
                    events = self.other_device.answer(event_type, content)
                    if events:
                        self.long_poll_batches.append(events)
        return web.json_response({})

    def upload(self, body: dict[str, Any]) -> web.Response:
        if self.upload_status != 200:
            return web.json_response(
                {"errcode": "M_INVALID_PARAM", "error": "Device keys already exist"},
                status=self.upload_status,
            )
        if "device_keys" in body:
            if body["device_keys"]["device_id"] == DEVICE:
                self.device_keys = body["device_keys"]
            else:
                self.other_devices[body["device_keys"]["device_id"]] = body["device_keys"]
        self.one_time_keys += len(body.get("one_time_keys", {}))
        return web.json_response({"one_time_key_counts": {"signed_curve25519": self.one_time_keys}})

    def syncs(self) -> list[dict[str, Any]]:
        return [request for request in self.requests if request["path"].endswith("/sync")]


@pytest.fixture
async def homeserver() -> AsyncIterator[tuple[MatrixMCPConfig, CryptoEndpoint]]:
    endpoint = CryptoEndpoint()
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", endpoint.handle)
    async with TestServer(app) as server:
        config = MatrixMCPConfig(
            homeserver=str(server.make_url("/")),
            user_id=USER,
            device_id=DEVICE,
            access_token="test-token",
        )
        try:
            yield config, endpoint
        finally:
            endpoint.release_idle_poll.set()


async def test_auth_token_setup_and_stdio_whoami(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    credentials = tmp_path / "config.json"
    result = await asyncio.to_thread(
        CliRunner().invoke,
        app,
        [
            "auth",
            "token",
            config.homeserver,
            USER,
            "test-token",
            "--device-id",
            DEVICE,
            "--config",
            str(credentials),
        ],
    )
    assert result.exit_code == 0, result.output
    assert f"End-to-end encryption ready for device {DEVICE}" in result.output
    assert endpoint.device_keys is not None

    server = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from matrix_mcp.cli import app; app()", "serve", "--config", str(credentials)],
        env={
            **dict.fromkeys(
                ("APPDATA", "HOME", "LOCALAPPDATA", "USERPROFILE", "XDG_CONFIG_HOME"), str(tmp_path)
            ),
            "FASTMCP_CHECK_FOR_UPDATES": "off",
        },
    )
    async with (
        asyncio.timeout(20),
        stdio_client(server) as (receive, send),
        ClientSession(receive, send) as session,
    ):
        await session.initialize()
        tools = await session.list_tools()
        assert {"matrix_whoami", "matrix_list_rooms"} <= {tool.name for tool in tools.tools}
        identity = await session.call_tool("matrix_whoami")
        assert not identity.isError
        assert identity.structuredContent == {"user_id": USER, "device_id": DEVICE}
        rooms = await session.call_tool("matrix_list_rooms")
        assert not rooms.isError
    assert any(request["path"].endswith("/joined_rooms") for request in endpoint.requests)


def megolm_event(event_id: str, content: dict[str, Any]) -> dict[str, Any]:
    return {
        "event_id": event_id,
        "sender": USER,
        "origin_server_ts": 100,
        "type": "m.room.encrypted",
        "content": content,
        "unsigned": {},
    }


def test_store_path_is_device_specific(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        "matrix_mcp.e2ee.legacy_default_config_path", lambda: tmp_path / "config.json"
    )
    first = MatrixMCPConfig(
        homeserver="https://matrix.example.com",
        user_id=USER,
        device_id="ONE",
        access_token="token",
    )
    second = first.model_copy(update={"device_id": "TWO"})

    assert e2ee_store_path(first).parent == tmp_path
    assert e2ee_store_path(first).name.startswith("e2ee-")
    assert e2ee_store_path(first) != e2ee_store_path(second)


async def test_setup_uploads_keys_into_a_private_store(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    store = tmp_path / "store"

    status = await MatrixE2EE(config, store_path=store).setup()

    assert endpoint.device_keys is not None
    assert status.device_id == DEVICE
    assert status.fingerprint == endpoint.device_keys["keys"][f"ed25519:{DEVICE}"]
    assert status.store_path == store
    if os.name != "nt":
        assert stat.S_IMODE(store.stat().st_mode) == 0o700
    assert endpoint.one_time_keys > 0


async def test_encrypting_for_unverified_device_persists_trust_only_in_sqlite(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    other_id = "OTHER"
    other_store = SqliteMemoryStore(USER, other_id)
    try:
        keys = Olm(USER, other_id, other_store).share_keys()
    finally:
        other_store.database.close()
    endpoint.other_devices[other_id] = keys["device_keys"]
    endpoint.claimed_keys = {USER: {other_id: keys["one_time_keys"]}}

    crypto = MatrixE2EE(config, store_path=tmp_path)
    try:
        event_type, _ = await crypto.encrypt(ROOM, "m.room.message", {"body": "hello"})
    finally:
        await crypto.aclose()

    assert event_type == "m.room.encrypted"
    assert [kind for kind, _ in endpoint.sent_to_device] == ["m.room.encrypted"]
    names = {path.name async for path in AsyncPath(tmp_path).iterdir()}
    assert "store.db" in names
    trust_suffixes = (".ignored_devices", ".trusted_devices", ".blacklisted_devices")
    assert not any(":" in name or name.endswith(trust_suffixes) for name in names)
    persisted = SqliteStore(USER, DEVICE, str(tmp_path), database_name="store.db")
    try:
        assert persisted.load_device_keys()[USER][other_id].ignored
    finally:
        persisted.database.close()


async def test_migrates_legacy_store_and_keeps_device_and_room_keys(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    old_db = tmp_path / f"{USER}_{DEVICE}.db"
    legacy = DefaultStore(
        USER, DEVICE, str(tmp_path), AsyncClientConfig().pickle_key, database_name=old_db.name
    )
    ignored = tmp_path / f"{USER}_{DEVICE}.ignored_devices"
    content = {"msgtype": "m.text", "body": "before migration"}
    try:
        olm = Olm(USER, DEVICE, legacy)
        keys = olm.account.identity_keys
        endpoint.device_keys = olm.share_keys()["device_keys"]
        olm.account.shared = True
        olm.save_account()
        legacy.save_sync_token("legacy-token")
        olm.create_outbound_group_session(ROOM)
        olm.outbound_group_sessions[ROOM].shared = True
        encrypted = olm.group_encrypt(ROOM, {"type": "m.room.message", "content": content})
        # Write the legacy format directly: DefaultStore's atomic sidecar writer fails on NTFS.
        ignored.write_text(Ed25519Key(USER, DEVICE, keys["ed25519"]).to_line(), encoding="utf-8")
    finally:
        legacy.database.close()

    status = await MatrixE2EE(config, store_path=tmp_path).setup()

    assert status.fingerprint == keys["ed25519"]
    assert endpoint.syncs()[0]["query"]["since"] == "legacy-token"
    assert len(uploads(endpoint)) == 1
    assert "device_keys" not in uploads(endpoint)[0]["body"]
    database = tmp_path / "store.db"
    assert database.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(database.stat().st_mode) == 0o600
    for old_file in (old_db, ignored):
        with pytest.raises(FileNotFoundError):
            old_file.read_bytes()

    crypto = MatrixE2EE(config, store_path=tmp_path)
    try:
        result = await crypto.decrypt(ROOM, megolm_event("$old", encrypted))
        event_type, new = await crypto.encrypt(ROOM, "m.room.message", content)
    finally:
        await crypto.aclose()
    assert result.error is None
    assert result.event["content"] == content
    assert event_type == "m.room.encrypted"
    assert new["sender_key"] == keys["curve25519"]


async def test_existing_store_takes_precedence_over_legacy_file(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, _endpoint = homeserver
    first = await MatrixE2EE(config, store_path=tmp_path).setup()
    legacy = tmp_path / f"{USER}_{DEVICE}.db"
    legacy.write_bytes(b"not a database")

    assert await MatrixE2EE(config, store_path=tmp_path).setup() == first
    assert (tmp_path / "store.db").is_file()
    assert legacy.read_bytes() == b"not a database"


async def test_failed_migration_leaves_the_legacy_db_and_no_new_files(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    legacy = tmp_path / f"{USER}_{DEVICE}.db"
    legacy.write_bytes(b"not a database")
    original_files = {path async for path in AsyncPath(tmp_path).iterdir()}

    with pytest.raises(E2EEUnavailableError, match="DatabaseError"):
        await MatrixE2EE(config, store_path=tmp_path).setup()

    assert {path async for path in AsyncPath(tmp_path).iterdir()} == original_files
    assert legacy.read_bytes() == b"not a database"
    assert not endpoint.requests


def test_migration_skips_an_absolute_legacy_filename(tmp_path: Path) -> None:
    user_id = str(tmp_path / "outside")
    outside = tmp_path / f"outside_{DEVICE}.db"
    store = SqliteStore(
        user_id, DEVICE, str(tmp_path), AsyncClientConfig().pickle_key, database_name=outside.name
    )
    try:
        Olm(user_id, DEVICE, store)
    finally:
        store.database.close()
    original = outside.read_bytes()
    path = tmp_path / "store"
    path.mkdir()

    _migrate_legacy_store(path, user_id, DEVICE)

    assert outside.read_bytes() == original
    assert not list(path.iterdir())


async def test_migration_rejects_a_database_for_another_device(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    legacy = tmp_path / f"{USER}_{DEVICE}.db"
    ignored = tmp_path / f"{USER}_{DEVICE}.ignored_devices"
    store = DefaultStore(
        USER, "OTHER", str(tmp_path), AsyncClientConfig().pickle_key, database_name=legacy.name
    )
    try:
        olm = Olm(USER, "OTHER", store)
        sidecar = Ed25519Key(USER, "OTHER", olm.account.identity_keys["ed25519"]).to_line()
        ignored.write_text(sidecar, encoding="utf-8")
    finally:
        store.database.close()
    original = legacy.read_bytes()
    original_files = {path async for path in AsyncPath(tmp_path).iterdir()}

    with pytest.raises(E2EEUnavailableError, match="no account for the configured device"):
        await MatrixE2EE(config, store_path=tmp_path).setup()

    assert legacy.read_bytes() == original
    assert ignored.read_text(encoding="utf-8") == sidecar
    assert {path async for path in AsyncPath(tmp_path).iterdir()} == original_files
    assert not endpoint.requests


@pytest.mark.parametrize("probe_errno", [errno.EACCES, errno.EIO])
async def test_migration_can_retry_after_a_legacy_probe_error(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    probe_errno: int,
) -> None:
    config, endpoint = homeserver
    legacy = tmp_path / f"{USER}_{DEVICE}.db"
    store = DefaultStore(
        USER, DEVICE, str(tmp_path), AsyncClientConfig().pickle_key, database_name=legacy.name
    )
    try:
        olm = Olm(USER, DEVICE, store)
        fingerprint = olm.account.identity_keys["ed25519"]
        endpoint.device_keys = olm.share_keys()["device_keys"]
    finally:
        store.database.close()

    stat_path = Path.stat

    def deny_legacy_probe(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if path == legacy:
            msg = "legacy store probe failed"
            raise OSError(probe_errno, msg)
        return stat_path(path, follow_symlinks=follow_symlinks)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", deny_legacy_probe)
        with pytest.raises(E2EEUnavailableError, match="legacy store probe failed"):
            await MatrixE2EE(config, store_path=tmp_path).setup()

    assert not (tmp_path / "store.db").exists()
    assert not endpoint.requests
    assert (await MatrixE2EE(config, store_path=tmp_path).setup()).fingerprint == fingerprint
    assert (tmp_path / "store.db").is_file()
    with pytest.raises(FileNotFoundError):
        legacy.read_bytes()


@pytest.mark.parametrize("filtered_first", [False, True])
async def test_catch_up_drains_to_device_and_resumes_from_stored_token(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path, *, filtered_first: bool
) -> None:
    config, endpoint = homeserver
    endpoint.to_device_batches = [[verification_cancel()]]
    if filtered_first:
        endpoint.to_device_batches.insert(0, [FILTERED_TO_DEVICE])

    await MatrixE2EE(config, store_path=tmp_path).setup()
    initial, *in_session = endpoint.syncs()
    assert len(in_session) == (2 if filtered_first else 1)
    await MatrixE2EE(config, store_path=tmp_path).setup()
    [reopened] = endpoint.syncs()[1 + len(in_session) :]

    assert "since" not in initial["query"]
    assert "timeout" not in initial["query"]
    assert initial["query"]["full_state"] == "true"
    for batch, sync in enumerate([*in_session, reopened], start=1):
        assert sync["query"]["since"] == f"batch-{batch}"
        assert sync["query"]["timeout"] == "1"
        assert sync["query"]["full_state"] == "false"
    assert json.loads(initial["query"]["filter"])["room"] == {"rooms": []}
    # A repeated identical sync could be answered from Synapse's cache, hiding new room keys.
    filters = {sync["query"]["filter"] for sync in endpoint.syncs()}
    assert len(filters) == len(endpoint.syncs())


async def test_catch_up_continues_from_its_bound_after_filtered_batches(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, endpoint = homeserver
    monkeypatch.setattr("matrix_mcp.e2ee._MAX_CATCH_UP_SYNCS", 2)
    endpoint.to_device_batches = [
        [FILTERED_TO_DEVICE],
        [FILTERED_TO_DEVICE],
        [verification_cancel()],
    ]

    await MatrixE2EE(config, store_path=tmp_path).setup()
    assert [sync["query"].get("since") for sync in endpoint.syncs()] == [None, "batch-1"]

    await MatrixE2EE(config, store_path=tmp_path).setup()
    assert [sync["query"].get("since") for sync in endpoint.syncs()] == [
        None,
        "batch-1",
        "batch-2",
        "batch-3",
    ]
    assert not endpoint.to_device_batches


async def test_encrypts_for_a_room_the_catch_up_sync_listed_without_state(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    endpoint.sync_lists_room = True
    writer = MatrixE2EE(config, store_path=tmp_path)
    try:
        event_type, encrypted = await writer.encrypt(ROOM, "m.room.message", {"body": "secret"})
    finally:
        await writer.aclose()

    assert event_type == "m.room.encrypted"
    assert "secret" not in str(encrypted)


def queried_users(endpoint: CryptoEndpoint) -> set[str]:
    queries = [r["body"] for r in endpoint.requests if r["path"].endswith("/keys/query")]
    return {user for query in queries for user in query["device_keys"]}


@pytest.mark.parametrize(
    ("visibility", "shared"),
    [(None, True), ("shared", True), ("invited", True), ("joined", False)],
)
async def test_room_keys_reach_invited_members_unless_history_is_joined_only(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint],
    tmp_path: Path,
    visibility: str | None,
    *,
    shared: bool,
) -> None:
    config, endpoint = homeserver
    endpoint.invited = ["@bob:example.com"]
    endpoint.history_visibility = visibility
    writer = MatrixE2EE(config, store_path=tmp_path)
    try:
        await writer.encrypt(ROOM, "m.room.message", {"body": "before bob joins"})
        assert writer._client is not None  # noqa: SLF001
        room = writer._client.rooms[ROOM]  # noqa: SLF001
        assert ("@bob:example.com" in room.users) is shared
        assert ("@bob:example.com" in queried_users(endpoint)) is shared
        # A withdrawn invitation stops further room keys from going to that user.
        endpoint.invited = []
        await writer.encrypt(ROOM, "m.room.message", {"body": "after the invite is withdrawn"})
        assert "@bob:example.com" not in room.users
    finally:
        await writer.aclose()


async def test_failed_invitee_lookup_refuses_to_encrypt(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    endpoint.invited = ["@bob:example.com"]
    endpoint.members_status = 500
    writer = MatrixE2EE(config, store_path=tmp_path)
    try:
        # Bob could never read a message whose key skipped him, so it must not go out.
        with pytest.raises(RuntimeError, match="invited members; the message was not sent"):
            await writer.encrypt(ROOM, "m.room.message", {"body": "for bob"})
    finally:
        await writer.aclose()


async def test_encrypted_message_decrypts_in_a_later_session(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, _endpoint = homeserver
    writer = MatrixE2EE(config, store_path=tmp_path)
    content = {
        "msgtype": "m.text",
        "body": "secret",
        "m.relates_to": {"rel_type": "m.thread", "event_id": "$root"},
    }
    try:
        event_type, encrypted = await writer.encrypt(ROOM, "m.room.message", content)
    finally:
        await writer.aclose()

    assert event_type == "m.room.encrypted"
    assert "secret" not in str(encrypted)
    assert encrypted["m.relates_to"] == content["m.relates_to"]

    reader = MatrixE2EE(config, store_path=tmp_path)
    try:
        result = await reader.decrypt(ROOM, megolm_event("$secret", encrypted))
    finally:
        await reader.aclose()

    assert result.error is None
    assert result.event["type"] == "m.room.message"
    assert result.event["event_id"] == "$secret"
    assert result.event["content"]["body"] == "secret"
    assert result.event["content"]["m.relates_to"] == content["m.relates_to"]


async def test_bundled_encrypted_replacement_is_decrypted(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, _endpoint = homeserver
    crypto = MatrixE2EE(config, store_path=tmp_path)
    try:
        _, original = await crypto.encrypt(
            ROOM, "m.room.message", {"msgtype": "m.text", "body": "a"}
        )
        _, edit = await crypto.encrypt(
            ROOM,
            "m.room.message",
            {
                "msgtype": "m.text",
                "body": "* b",
                "m.new_content": {"msgtype": "m.text", "body": "b"},
                "m.relates_to": {"rel_type": "m.replace", "event_id": "$original"},
            },
        )
        raw = megolm_event("$original", original)
        raw["unsigned"] = {"m.relations": {"m.replace": megolm_event("$edit", edit)}}

        result = await crypto.decrypt(ROOM, raw)
    finally:
        await crypto.aclose()

    replacement = result.event["unsigned"]["m.relations"]["m.replace"]
    assert result.event["content"]["body"] == "a"
    assert replacement["type"] == "m.room.message"
    assert replacement["content"]["m.new_content"]["body"] == "b"


async def test_unknown_session_reports_missing_room_key(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, _endpoint = homeserver
    raw = megolm_event(
        "$unknown",
        {
            "algorithm": "m.megolm.v1.aes-sha2",
            "ciphertext": "AwgAEhA",
            "sender_key": "c2VuZGVyLWtleQ",
            "session_id": "c2Vzc2lvbi1pZA",
            "device_id": "OTHER",
        },
    )
    crypto = MatrixE2EE(config, store_path=tmp_path)
    try:
        result = await crypto.decrypt(ROOM, raw)
    finally:
        await crypto.aclose()

    assert result.error == MISSING_ROOM_KEY
    assert result.event is raw


async def test_malformed_encrypted_event_is_reported(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, _endpoint = homeserver
    crypto = MatrixE2EE(config, store_path=tmp_path)
    try:
        result = await crypto.decrypt(ROOM, megolm_event("$bad", {"algorithm": "unknown"}))
    finally:
        await crypto.aclose()

    assert result.error == "unsupported encrypted event"


async def test_busy_store_times_out_for_a_second_session(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, _endpoint = homeserver
    holder = MatrixE2EE(config, store_path=tmp_path)
    contender = MatrixE2EE(config, store_path=tmp_path, lock_timeout=0.05)
    try:
        await holder.encrypt(ROOM, "m.room.message", {"msgtype": "m.text", "body": "hold"})

        with pytest.raises(E2EEUnavailableError, match="in use"):
            await contender.setup()
        result = await contender.decrypt(ROOM, megolm_event("$any", {}))
        with pytest.raises(RuntimeError, match="in use"):
            await contender.encrypt(ROOM, "m.room.message", {"body": "x"})
    finally:
        await holder.aclose()

    assert result.error is not None
    assert "in use" in result.error


async def test_rejected_key_upload_makes_encryption_unavailable(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    endpoint.upload_status = 400

    with pytest.raises(E2EEUnavailableError, match="upload failed"):
        await MatrixE2EE(config, store_path=tmp_path).setup()

    assert endpoint.syncs() == []


async def test_imported_room_keys_decrypt_older_history(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    writer_store = tmp_path / "writer"
    writer = MatrixE2EE(config, store_path=writer_store)
    try:
        _, encrypted = await writer.encrypt(
            ROOM, "m.room.message", {"msgtype": "m.text", "body": "old"}
        )
    finally:
        await writer.aclose()
    export = tmp_path / "keys.txt"
    await export_room_keys(config, writer_store, export)
    raw = megolm_event("$old", encrypted)

    # The export is imported on a different device of the same account.
    reader_config = config.model_copy(update={"device_id": "READERDEVICE"})
    endpoint.whoami_device = "READERDEVICE"
    reader_store = tmp_path / "reader"
    reader = MatrixE2EE(reader_config, store_path=reader_store)
    try:
        before = await reader.decrypt(ROOM, raw)
    finally:
        await reader.aclose()
    await MatrixE2EE(reader_config, store_path=reader_store).import_keys(export, "pass")
    reader = MatrixE2EE(reader_config, store_path=reader_store)
    try:
        after = await reader.decrypt(ROOM, raw)
    finally:
        await reader.aclose()

    assert before.error == MISSING_ROOM_KEY
    assert after.error is None
    assert after.event["content"]["body"] == "old"


@pytest.mark.parametrize("contents", ["valid", "malformed"])
async def test_import_keys_reports_unusable_exports(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path, contents: str
) -> None:
    config, _endpoint = homeserver
    export = tmp_path / "keys.txt"
    if contents == "valid":
        encrypt_and_save(b"[]", str(export), "right", count=1000)
    else:
        export.write_text("not a key export", encoding="utf-8")

    with pytest.raises(ValueError, match="passphrase"):
        await MatrixE2EE(config, store_path=tmp_path / "store").import_keys(export, "wrong")


async def test_keys_another_client_published_for_the_device_are_never_replaced(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    endpoint.device_keys = {
        "user_id": USER,
        "device_id": DEVICE,
        "algorithms": ["m.olm.v1.curve25519-aes-sha2", "m.megolm.v1.aes-sha2"],
        "keys": {f"curve25519:{DEVICE}": "Y3VydmU", f"ed25519:{DEVICE}": "ZWQyNTUxOQ"},
        "signatures": {USER: {f"ed25519:{DEVICE}": "c2lnbmF0dXJl"}},
    }

    with pytest.raises(E2EEUnavailableError, match="another Matrix client"):
        await MatrixE2EE(config, store_path=tmp_path).setup()

    assert not any(request["path"].endswith("/keys/upload") for request in endpoint.requests)


async def test_reopened_store_keeps_its_published_keys(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    first = await MatrixE2EE(config, store_path=tmp_path).setup()

    second = await MatrixE2EE(config, store_path=tmp_path).setup()

    assert second.fingerprint == first.fingerprint
    assert [request["body"].get("device_keys") is not None for request in uploads(endpoint)] == [
        True
    ]


@pytest.mark.parametrize("change", ["token device", "published keys", "missing keys"])
async def test_reopened_store_checks_the_device_identity_every_time(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path, change: str
) -> None:
    config, endpoint = homeserver
    await MatrixE2EE(config, store_path=tmp_path).setup()
    syncs_before = len(endpoint.syncs())
    assert endpoint.device_keys is not None
    if change == "token device":
        endpoint.whoami_device = "OTHERDEVICE"
    elif change == "published keys":
        endpoint.device_keys["keys"][f"ed25519:{DEVICE}"] = "c29tZW9uZSBlbHNl"
    else:
        endpoint.device_keys = None

    with pytest.raises(E2EEUnavailableError, match="device") as caught:
        await MatrixE2EE(config, store_path=tmp_path).setup()

    if change == "published keys":
        assert "auth logout" in str(caught.value)
    assert len(endpoint.syncs()) == syncs_before
    assert await AsyncPath(tmp_path).exists()


async def export_room_keys(
    config: MatrixMCPConfig, store: Path, export: Path, *, room_id: str | None = None
) -> None:
    """Export a store's room keys, optionally relabeling them for another room."""
    exporter = AsyncClient(
        config.normalized_homeserver,
        USER,
        device_id=DEVICE,
        store_path=str(store),
        config=AsyncClientConfig(encryption_enabled=True, store=SqliteStore, store_name="store.db"),
    )
    exporter.restore_login(USER, DEVICE, "test-token")
    assert exporter.store is not None
    try:
        await exporter.export_keys(str(export), "pass", count=1000)
    finally:
        await exporter.close()
        exporter.store.database.close()
    if room_id is not None:
        sessions = json.loads(decrypt_and_read(str(export), "pass"))
        for session in sessions:
            session["room_id"] = room_id
        await AsyncPath(export).unlink()
        encrypt_and_save(json.dumps(sessions).encode(), str(export), "pass", count=1000)


async def test_decrypted_payload_must_belong_to_the_requested_room(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    writer = MatrixE2EE(config, store_path=tmp_path / "writer")
    try:
        _, encrypted = await writer.encrypt(
            ROOM, "m.room.message", {"msgtype": "m.text", "body": "x"}
        )
    finally:
        await writer.aclose()
    export = tmp_path / "keys.txt"
    other_room = "!other:example.com"
    await export_room_keys(config, tmp_path / "writer", export, room_id=other_room)
    reader_config = config.model_copy(update={"device_id": "READERDEVICE"})
    endpoint.whoami_device = "READERDEVICE"
    await MatrixE2EE(reader_config, store_path=tmp_path / "reader").import_keys(export, "pass")

    reader = MatrixE2EE(reader_config, store_path=tmp_path / "reader")
    try:
        result = await reader.decrypt(other_room, megolm_event("$moved", encrypted))
    finally:
        await reader.aclose()

    assert result.error == "decrypted event belongs to a different room"
    assert result.event["type"] == "m.room.encrypted"


async def test_plaintext_bundle_cannot_edit_an_encrypted_message(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, _endpoint = homeserver
    crypto = MatrixE2EE(config, store_path=tmp_path)
    try:
        _, original = await crypto.encrypt(
            ROOM, "m.room.message", {"msgtype": "m.text", "body": "a"}
        )
        raw = megolm_event("$original", original)
        raw["unsigned"] = {
            "m.relations": {
                "m.replace": {
                    "event_id": "$forged",
                    "sender": USER,
                    "origin_server_ts": 200,
                    "type": "m.room.message",
                    "content": {
                        "msgtype": "m.text",
                        "body": "* forged",
                        "m.new_content": {"msgtype": "m.text", "body": "forged"},
                        "m.relates_to": {"rel_type": "m.replace", "event_id": "$original"},
                    },
                }
            }
        }

        result = await crypto.decrypt(ROOM, raw)
    finally:
        await crypto.aclose()

    assert result.event["content"]["body"] == "a"
    assert result.event["unsigned"]["m.relations"]["m.replace"] == {"event_id": "$forged"}


@pytest.mark.parametrize("failure", [asyncio.CancelledError, OperationalError])
async def test_catch_up_retries_an_unprocessed_to_device_batch(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: type[Exception | asyncio.CancelledError],
) -> None:
    config, endpoint = homeserver
    await MatrixE2EE(config, store_path=tmp_path).setup()
    endpoint.to_device_batches = [[FILTERED_TO_DEVICE]]
    endpoint.replay_batches["batch-2"] = [verification_cancel()]
    processed: list[str] = []
    handle = Olm.handle_to_device_event

    def record(olm: Olm, event: ToDeviceEvent | None) -> ToDeviceEvent | None:
        decrypted: ToDeviceEvent | None = handle(olm, event)
        if isinstance(event, KeyVerificationCancel):
            processed.append(event.transaction_id)
        return decrypted

    def fail_on_cancel(
        handler: Callable[[Any, ToDeviceEvent | None], ToDeviceEvent | None],
    ) -> Callable[[Any, ToDeviceEvent | None], ToDeviceEvent | None]:
        def dispatch(receiver: object, event: ToDeviceEvent | None) -> ToDeviceEvent | None:
            if isinstance(event, KeyVerificationCancel):
                raise failure
            # Older nio can pass None here for the filtered event.
            return handler(receiver, event)

        return dispatch

    monkeypatch.setattr(Olm, "handle_to_device_event", record)
    with monkeypatch.context() as patch:
        if failure is asyncio.CancelledError:
            decrypt = "_handle_decrypt_to_device"
            patch.setattr(AsyncClient, decrypt, fail_on_cancel(getattr(AsyncClient, decrypt)))
            with pytest.raises(asyncio.CancelledError):
                await MatrixE2EE(config, store_path=tmp_path).setup()
        else:
            patch.setattr(Olm, "handle_to_device_event", fail_on_cancel(record))
            with pytest.raises(E2EEUnavailableError, match="OperationalError"):
                await MatrixE2EE(config, store_path=tmp_path).setup()
    assert not processed
    await MatrixE2EE(config, store_path=tmp_path).setup()

    since = [sync["query"].get("since") for sync in endpoint.syncs()]
    assert since == [None, "batch-1", "batch-2", "batch-2", "batch-4"]
    assert processed == ["test-cancel"]


async def test_store_lock_sits_beside_the_store(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, _endpoint = homeserver
    store = tmp_path / "store"

    await MatrixE2EE(config, store_path=store).setup()

    assert e2ee_lock_path(store) == tmp_path / "store.lock"
    assert not (store / "store.lock").exists()


def test_undelivered_devices_lists_reachable_devices_missing_the_room_key() -> None:
    def device(device_id: str, curve: str) -> SimpleNamespace:
        return SimpleNamespace(id=device_id, curve25519=curve)

    devices = {
        "@alice:example.com": [device(DEVICE, "own"), device("PHONE", "phone")],
        "@bob:example.com": [device("LAPTOP", "laptop"), device("OLD", "no-session")],
    }
    olm = SimpleNamespace(
        device_id=DEVICE,
        device_store=SimpleNamespace(active_user_devices=lambda user: devices[user]),
        session_store=SimpleNamespace(get=lambda curve: None if curve == "no-session" else curve),
        is_device_blacklisted=lambda _device: False,
    )

    missing = undelivered_devices(
        cast("Olm", olm),
        ["@alice:example.com", "@bob:example.com"],
        {("@alice:example.com", "PHONE")},
    )

    assert missing == {("@bob:example.com", "LAPTOP")}


def uploads(endpoint: CryptoEndpoint) -> list[dict[str, Any]]:
    return [request for request in endpoint.requests if request["path"].endswith("/keys/upload")]


async def test_first_open_refuses_credentials_for_a_different_device(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    endpoint.whoami_device = "TOKENDEVICE"

    with pytest.raises(E2EEUnavailableError, match="device"):
        await MatrixE2EE(config, store_path=tmp_path).setup()

    assert uploads(endpoint) == []


async def test_drained_one_time_keys_are_replenished(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    await MatrixE2EE(config, store_path=tmp_path).setup()
    endpoint.one_time_keys = 0

    await MatrixE2EE(config, store_path=tmp_path).setup()

    replenished = uploads(endpoint)[-1]["body"]
    assert "device_keys" not in replenished
    assert replenished["one_time_keys"]


async def test_malformed_to_device_message_is_skipped_without_losing_progress(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    await MatrixE2EE(config, store_path=tmp_path).setup()
    assert endpoint.device_keys is not None
    our_key = endpoint.device_keys["keys"][f"curve25519:{DEVICE}"]
    endpoint.to_device_batches = [
        [
            {
                "type": "m.room.encrypted",
                "sender": "@mallory:example.com",
                "content": {
                    "algorithm": "m.olm.v1.curve25519-aes-sha2",
                    "sender_key": "x",
                    "ciphertext": {our_key: {"type": 0, "body": "!!!"}},
                },
            }
        ]
    ]

    await MatrixE2EE(config, store_path=tmp_path).setup()
    await MatrixE2EE(config, store_path=tmp_path).setup()

    since = [sync["query"].get("since") for sync in endpoint.syncs()]
    assert since == [None, "batch-1", "batch-2", "batch-3"]


async def test_schema_invalid_payload_is_read_without_logging_its_content(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config, _endpoint = homeserver
    caplog.set_level(logging.DEBUG)
    crypto = MatrixE2EE(config, store_path=tmp_path)
    try:
        _, encrypted = await crypto.encrypt(
            ROOM, "m.room.message", {"msgtype": "m.text", "note": "classified"}
        )
        result = await crypto.decrypt(ROOM, megolm_event("$odd", encrypted))
    finally:
        await crypto.aclose()

    assert result.error is None
    assert result.event["content"] == {"msgtype": "m.text", "note": "classified"}
    assert "classified" not in caplog.text
    assert "classified" not in repr(result)


async def test_queued_to_device_messages_are_sent_after_catch_up(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, _endpoint = homeserver
    sent: list[bool] = []

    async def send_to_device_messages(_client: object) -> list[object]:
        sent.append(True)
        return []

    monkeypatch.setattr(AsyncClient, "send_to_device_messages", send_to_device_messages)

    await MatrixE2EE(config, store_path=tmp_path).setup()

    assert sent == [True]


def test_only_loggers_that_embed_event_content_are_silenced() -> None:
    assert logging.getLogger("nio.events.misc").getEffectiveLevel() == logging.CRITICAL
    assert logging.getLogger("nio.crypto.log").getEffectiveLevel() == logging.CRITICAL
    assert logging.getLogger("nio.http").getEffectiveLevel() < logging.CRITICAL
    assert logging.getLogger("nio.responses").getEffectiveLevel() < logging.CRITICAL


@pytest.mark.parametrize(
    "payload",
    [
        [],
        "text",
        {"type": "m.room.message", "content": {"msgtype": "m.text"}, "unsigned": "x"},
    ],
)
async def test_hostile_payload_stays_encrypted_instead_of_failing_the_read(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path, payload: object
) -> None:
    config, _endpoint = homeserver
    crypto = MatrixE2EE(config, store_path=tmp_path)
    try:
        await crypto.encrypt(ROOM, "m.room.message", {"msgtype": "m.text", "body": "open"})
        client = await crypto._session()  # noqa: SLF001 - Encrypt an arbitrary plaintext.
        olm = client.olm
        assert olm is not None
        session = olm.outbound_group_sessions[ROOM]
        ciphertext = session.encrypt(json.dumps(payload))
        raw = megolm_event(
            "$hostile",
            {
                "algorithm": "m.megolm.v1.aes-sha2",
                "ciphertext": ciphertext,
                "sender_key": olm.account.identity_keys["curve25519"],
                "session_id": session.id,
                "device_id": DEVICE,
            },
        )
        bad_unsigned = {**raw, "unsigned": "x"}

        results = [await crypto.decrypt(ROOM, raw), await crypto.decrypt(ROOM, bad_unsigned)]
    finally:
        await crypto.aclose()

    assert all(result.error is not None for result in results)


async def test_unusable_lock_file_degrades_reads(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, _endpoint = homeserver

    async def denied(_lock: object) -> None:
        msg = "read-only file system"
        raise PermissionError(msg)

    monkeypatch.setattr("matrix_mcp.e2ee.AsyncFileLock.acquire", denied)

    result = await MatrixE2EE(config, store_path=tmp_path).decrypt(ROOM, megolm_event("$x", {}))

    assert result.error is not None
    assert "read-only" in result.error


STORAGE_KEY = bytes(range(32))
STORAGE_KEY_ID = "storagekey"
SELF_SIGNING_SEED = bytes(range(64, 96))


def self_signing_id() -> str:
    raw = Ed25519PrivateKey.from_private_bytes(SELF_SIGNING_SEED).public_key().public_bytes_raw()
    return unpadded(raw)


def self_sign(device: dict[str, Any]) -> str:
    signed_part = {
        key: value for key, value in device.items() if key not in ("signatures", "unsigned")
    }
    message = json.dumps(signed_part, separators=(",", ":"), sort_keys=True).encode()
    return unpadded(Ed25519PrivateKey.from_private_bytes(SELF_SIGNING_SEED).sign(message))


def with_secret_storage(
    endpoint: CryptoEndpoint, passphrase: dict[str, Any] | None = None, key: bytes = STORAGE_KEY
) -> Ed25519PrivateKey:
    secret = unpadded(SELF_SIGNING_SEED).encode()
    endpoint.account_data = {
        "m.secret_storage.default_key": {"key": STORAGE_KEY_ID},
        f"m.secret_storage.key.{STORAGE_KEY_ID}": key_description(key, passphrase),
        "m.cross_signing.self_signing": {
            "encrypted": {
                STORAGE_KEY_ID: encrypt_secret(
                    key, "m.cross_signing.self_signing", secret, bytes(16)
                )
            }
        },
    }
    master = Ed25519PrivateKey.generate()
    publish_cross_signing_keys(endpoint, master)
    return master


def publish_cross_signing_keys(endpoint: CryptoEndpoint, master: Ed25519PrivateKey) -> None:
    master_id = unpadded(master.public_key().public_bytes_raw())
    endpoint.master_keys = {
        "user_id": USER,
        "usage": ["master"],
        "keys": {f"ed25519:{master_id}": master_id},
    }
    ssk = {
        "user_id": USER,
        "usage": ["self_signing"],
        "keys": {f"ed25519:{self_signing_id()}": self_signing_id()},
    }
    signature = unpadded(master.sign(canonical(ssk).encode()))
    endpoint.self_signing_keys = {**ssk, "signatures": {USER: {f"ed25519:{master_id}": signature}}}


async def test_verify_signs_this_device_with_the_self_signing_key(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    with_secret_storage(endpoint)

    result = await MatrixE2EE(config, store_path=tmp_path / "store").verify_device(
        recovery_key=recovery_key(STORAGE_KEY)
    )

    assert (result.device_id, result.self_signing_key, result.already_signed) == (
        DEVICE,
        self_signing_id(),
        False,
    )
    [upload] = endpoint.signature_uploads
    signed = upload[USER][DEVICE]
    assert endpoint.device_keys is not None
    assert signed["keys"] == endpoint.device_keys["keys"]
    signature = signed["signatures"][USER][f"ed25519:{self_signing_id()}"]
    unsigned_part = {key: value for key, value in signed.items() if key != "signatures"}
    Ed25519PrivateKey.from_private_bytes(SELF_SIGNING_SEED).public_key().verify(
        base64.b64decode(signature + "=="),
        json.dumps(unsigned_part, separators=(",", ":"), sort_keys=True).encode(),
    )
    assert signed["signatures"][USER][f"ed25519:{DEVICE}"]


async def test_verify_accepts_the_secret_storage_passphrase(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    params = {"algorithm": "m.pbkdf2", "salt": "salt", "iterations": 1000}
    with_secret_storage(endpoint, params, pbkdf2_key("correct horse", "salt", 1000))

    result = await MatrixE2EE(config, store_path=tmp_path / "store").verify_device(
        passphrase="correct horse"
    )

    assert not result.already_signed
    assert len(endpoint.signature_uploads) == 1


async def test_verify_skips_an_already_signed_device(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    with_secret_storage(endpoint)
    e2ee = MatrixE2EE(config, store_path=tmp_path / "store")
    await e2ee.verify_device(recovery_key=recovery_key(STORAGE_KEY))

    result = await e2ee.verify_device(recovery_key=recovery_key(STORAGE_KEY))

    assert result.already_signed
    assert len(endpoint.signature_uploads) == 1


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (lambda endpoint: endpoint.account_data.clear(), "no secret storage"),
        (
            lambda endpoint: endpoint.account_data.pop("m.cross_signing.self_signing"),
            "no m.cross_signing.self_signing secret",
        ),
        (
            lambda endpoint: endpoint.self_signing_keys.update(keys={"ed25519:other": "other"}),
            "not the account's published one",
        ),
        (
            lambda endpoint: endpoint.self_signing_keys.update(
                keys={f"ed25519:{self_signing_id()}": unpadded(bytes(32))}
            ),
            "not the account's published one",
        ),
        (
            lambda endpoint: endpoint.self_signing_keys.update(keys=[]),
            "not the account's published one",
        ),
        (lambda endpoint: setattr(endpoint, "master_keys", None), "master key"),
        (lambda endpoint: endpoint.self_signing_keys.pop("signatures"), "master key"),
        (
            lambda endpoint: endpoint.self_signing_keys["signatures"][USER].update(
                dict.fromkeys(endpoint.master_keys["keys"], unpadded(bytes(64)))
            ),
            "master key",
        ),
        (
            lambda endpoint: endpoint.account_data.update(
                {"m.secret_storage.default_key": {"key": []}}
            ),
            "secret storage",
        ),
        (
            lambda endpoint: endpoint.account_data.update(
                {"m.cross_signing.self_signing": {"encrypted": []}}
            ),
            "no m.cross_signing.self_signing secret",
        ),
    ],
)
async def test_verify_refuses_without_a_usable_self_signing_key(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint],
    tmp_path: Path,
    change: Any,
    error: str,
) -> None:
    config, endpoint = homeserver
    with_secret_storage(endpoint)
    change(endpoint)

    with pytest.raises(SecretStorageError, match=error):
        await MatrixE2EE(config, store_path=tmp_path / "store").verify_device(
            recovery_key=recovery_key(STORAGE_KEY)
        )

    assert endpoint.signature_uploads == []


@pytest.mark.parametrize("obj", ["master_keys", "self_signing_keys"])
@pytest.mark.parametrize(
    ("field", "value"),
    [("user_id", "@other:example.com"), ("usage", ["other"]), ("keys", {"ed25519:extra": "extra"})],
)
async def test_recovery_verification_rejects_cross_signing_keys_with_wrong_metadata(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint],
    tmp_path: Path,
    obj: str,
    field: str,
    value: Any,
) -> None:
    config, endpoint = homeserver
    master = with_secret_storage(endpoint)
    published = getattr(endpoint, obj)
    if field == "keys":
        published[field].update(value)
    else:
        published[field] = value
    if obj == "self_signing_keys":
        # Keep the signature valid to isolate the metadata check.
        fields = {key: val for key, val in published.items() if key != "signatures"}
        master_id = unpadded(master.public_key().public_bytes_raw())
        published["signatures"][USER][f"ed25519:{master_id}"] = unpadded(
            master.sign(canonical(fields).encode())
        )

    with pytest.raises(SecretStorageError, match="master key"):
        await MatrixE2EE(config, store_path=tmp_path / "store").verify_device(
            recovery_key=recovery_key(STORAGE_KEY)
        )

    assert endpoint.signature_uploads == []


async def test_verify_replaces_an_invalid_existing_signature(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    with_secret_storage(endpoint)
    e2ee = MatrixE2EE(config, store_path=tmp_path / "store")
    await e2ee.setup()
    assert endpoint.device_keys is not None
    endpoint.device_keys["signatures"][USER][f"ed25519:{self_signing_id()}"] = unpadded(bytes(64))

    result = await e2ee.verify_device(recovery_key=recovery_key(STORAGE_KEY))

    assert not result.already_signed
    assert len(endpoint.signature_uploads) == 1
    assert endpoint.device_keys is not None
    assert signature_is_valid(endpoint.device_keys, USER, self_signing_id())
    assert (await e2ee.verify_device(recovery_key=recovery_key(STORAGE_KEY))).already_signed
    assert len(endpoint.signature_uploads) == 1


async def test_verify_reports_signature_upload_failures(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    with_secret_storage(endpoint)
    endpoint.signature_failures = {USER: {DEVICE: {"errcode": "M_INVALID_SIGNATURE"}}}

    with pytest.raises(RuntimeError, match="rejected this device's signature"):
        await MatrixE2EE(config, store_path=tmp_path / "store").verify_device(
            recovery_key=recovery_key(STORAGE_KEY)
        )

    assert len(endpoint.signature_uploads) == 1
    assert endpoint.device_keys is not None
    assert not signature_is_valid(endpoint.device_keys, USER, self_signing_id())


async def test_verify_fails_if_homeserver_silently_keeps_an_invalid_signature(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    with_secret_storage(endpoint)
    endpoint.keep_existing_signatures = True
    e2ee = MatrixE2EE(config, store_path=tmp_path / "store")
    await e2ee.setup()
    assert endpoint.device_keys is not None
    endpoint.device_keys["signatures"][USER][f"ed25519:{self_signing_id()}"] = unpadded(bytes(64))

    with pytest.raises(RuntimeError, match="kept an invalid signature for this device"):
        await e2ee.verify_device(recovery_key=recovery_key(STORAGE_KEY))

    [uploaded] = endpoint.signature_uploads
    assert signature_is_valid(uploaded[USER][DEVICE], USER, self_signing_id())
    assert not signature_is_valid(endpoint.device_keys, USER, self_signing_id())


@pytest.mark.parametrize(
    "tamper",
    [
        lambda device: {**device, "keys": {**device["keys"], f"curve25519:{DEVICE}": "other"}},
        lambda device: {**device, "user_id": "@other:example.com"},
        lambda device: {**device, "device_id": "OTHER"},
        lambda device: {**device, "algorithms": []},
        lambda device: {**device, "signatures": {USER: {f"ed25519:{DEVICE}": "invalid"}}},
    ],
    ids=["curve25519", "user-id", "device-id", "tampered-fields", "invalid-self-signature"],
)
async def test_verify_refuses_an_unauthenticated_device_object(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tamper: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    config, endpoint = homeserver
    with_secret_storage(endpoint)
    e2ee = MatrixE2EE(config, store_path=tmp_path / "store")
    json_request = MatrixHTTP.json

    async def substituted(
        http: MatrixHTTP, method: str, path: str, **kwargs: Any
    ) -> dict[str, Any]:
        response = await json_request(http, method, path, **kwargs)
        if path != "/_matrix/client/v3/keys/query":
            return response
        device = tamper(response["device_keys"][USER][DEVICE])
        if device["user_id"] != USER or device["device_id"] != DEVICE:
            # Isolate the ID checks from the self-signature check.
            client = e2ee._client  # noqa: SLF001
            assert client is not None
            assert client.olm is not None
            fields = {key: value for key, value in device.items() if key != "signatures"}
            device["signatures"] = {
                USER: {f"ed25519:{DEVICE}": client.olm.account.sign(canonical(fields))}
            }
        response["device_keys"][USER][DEVICE] = device
        return response

    monkeypatch.setattr(MatrixHTTP, "json", substituted)

    with pytest.raises(RuntimeError, match="not signing"):
        await e2ee.verify_device(recovery_key=recovery_key(STORAGE_KEY))

    assert endpoint.signature_uploads == []


async def test_verify_refuses_a_wrong_recovery_key_and_releases_the_store(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    with_secret_storage(endpoint)
    store = tmp_path / "store"

    with pytest.raises(SecretStorageError, match="Wrong recovery key"):
        await MatrixE2EE(config, store_path=store).verify_device(
            recovery_key=recovery_key(bytes(32))
        )

    assert endpoint.signature_uploads == []
    await MatrixE2EE(config, store_path=store, lock_timeout=0.1).setup()


async def test_verify_needs_exactly_one_credential(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, _endpoint = homeserver
    e2ee = MatrixE2EE(config, store_path=tmp_path / "store")
    with pytest.raises(ValueError, match="either"):
        await e2ee.verify_device()
    with pytest.raises(ValueError, match="either"):
        await e2ee.verify_device(recovery_key="key", passphrase="phrase")


async def test_mistyped_recovery_key_is_rejected_before_opening_store(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    with_secret_storage(endpoint)
    store = tmp_path / "store"

    with pytest.raises(SecretStorageError, match="mistyped"):
        await MatrixE2EE(config, store_path=store).verify_device(
            recovery_key="1" + recovery_key(STORAGE_KEY)
        )

    assert not endpoint.requests
    assert not store.exists()


class ScriptedElement:
    """Another verified client of the user that verifies this device with emoji."""

    def __init__(self, endpoint: CryptoEndpoint, device_id: str = "ELEMENT") -> None:
        self.endpoint = endpoint
        self.device = InitiatingDevice(USER, device_id)
        self.accept: dict[str, Any] = {}
        self.signature: str | None = None
        self.include_master_mac = True
        self.master_mac_input: str | None = None
        self.event_after_key = "mac"
        self.mac_after_confirm = False
        endpoint.other_devices[device_id] = signed_device_keys(USER, device_id, self.device.account)
        endpoint.long_poll_batches = [[self.event("request", self.device.request())]]
        publish_cross_signing_keys(endpoint, self.device.master_key)

    def event(self, name: str, content: dict[str, Any]) -> dict[str, Any]:
        return {"sender": USER, "type": f"m.key.verification.{name}", "content": content}

    def answer(self, event_type: str, content: dict[str, Any]) -> list[dict[str, Any]]:
        assert self.endpoint.device_keys is not None
        if event_type == "m.key.verification.ready":
            if content["transaction_id"] != self.device.transaction_id:
                return []
            return [self.event("start", self.device.start())]
        if event_type == "m.key.verification.accept":
            self.accept = content
            return [self.event("key", self.device.key())]
        if event_type == "m.key.verification.key":
            self.device.receive_key(self.accept, content, DEVICE)
            return self.after_key()
        if event_type == "m.key.verification.mac":
            our_key = self.endpoint.device_keys["keys"][f"ed25519:{DEVICE}"]
            self.device.check_mac(content, DEVICE, our_key)
            done = self.event("done", self.transaction())
            return [self.mac_event(), done] if self.mac_after_confirm else [done]
        if event_type == "m.key.verification.done":
            self.endpoint.device_keys["signatures"][USER][f"ed25519:{self_signing_id()}"] = (
                self.signature or self_sign(self.endpoint.device_keys)
            )
        return []

    def after_key(self) -> list[dict[str, Any]]:
        if self.event_after_key == "cancel":
            return [self.event("cancel", self.transaction(code="m.user", reason="Peer quit"))]
        if self.event_after_key == "done":
            return [self.event("done", self.transaction())]
        return [] if self.mac_after_confirm else [self.mac_event()]

    def transaction(self, **content: Any) -> dict[str, Any]:
        return {"transaction_id": self.device.transaction_id, **content}

    def mac_event(self) -> dict[str, Any]:
        return self.event(
            "mac",
            self.device.mac(
                DEVICE,
                include_master=self.include_master_mac,
                master_mac_input=self.master_mac_input,
            ),
        )


async def test_emoji_verification_with_another_device_gets_this_device_signed(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    endpoint.other_device = ScriptedElement(endpoint)
    empty_long_poll = endpoint.idle_poll_started = asyncio.Event()
    shown: list[list[tuple[str, str]]] = []
    notices: list[str] = []

    def notify(message: str) -> None:
        if not notices:
            assert endpoint.device_keys is not None
            assert not endpoint.syncs()
        notices.append(message)

    async def confirm(verification: SasVerification) -> bool:
        shown.append(verification.emoji)
        # The peer's MAC must be checked while the prompt is open, before the next idle poll.
        await empty_long_poll.wait()
        assert verification.their_mac_verified
        return True

    result = await MatrixE2EE(config, store_path=tmp_path / "store").verify_with_device(
        confirm, notify, max_wait=5
    )

    assert (result.verified_by, result.signed) == ("ELEMENT", True)
    assert notices[0].startswith(f"Waiting for a verification request for device {DEVICE}.")
    assert len(shown) == 1
    assert len(shown[0]) == 7
    assert [event_type for event_type, _content in endpoint.sent_to_device] == [
        "m.key.verification.ready",
        "m.key.verification.accept",
        "m.key.verification.key",
        "m.key.verification.mac",
        "m.key.verification.done",
    ]
    initial = endpoint.syncs()[0]["query"]
    assert "since" not in initial
    assert "timeout" not in initial
    assert initial["full_state"] == "true"
    idle_poll, done_poll = endpoint.syncs()[-2:]
    assert idle_poll["query"]["since"] == done_poll["query"]["since"]


async def test_rejected_emoji_cancel_the_verification(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    endpoint.other_device = ScriptedElement(endpoint)

    async def reject(_verification: SasVerification) -> bool:
        return False

    with pytest.raises(VerificationCancelledError, match="did not match"):
        await MatrixE2EE(config, store_path=tmp_path / "store").verify_with_device(
            reject, lambda _message: None, max_wait=5
        )

    event_type, content = endpoint.sent_to_device[-1]
    assert event_type == "m.key.verification.cancel"
    assert content["code"] == "m.mismatched_sas"
    assert "m.key.verification.mac" not in [sent for sent, _content in endpoint.sent_to_device]


async def test_emoji_verification_gives_up_without_a_request(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, _endpoint = homeserver

    async def confirm(_verification: SasVerification) -> bool:
        return True

    with pytest.raises(RuntimeError, match="in time"):
        await MatrixE2EE(config, store_path=tmp_path / "store").verify_with_device(
            confirm, lambda _message: None, max_wait=0.5
        )


async def always_confirm(_verification: SasVerification) -> bool:
    return True


async def test_emoji_verification_catches_up_from_a_stored_sync_token(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    store = tmp_path / "store"
    await MatrixE2EE(config, store_path=store).setup()
    endpoint.other_device = ScriptedElement(endpoint)
    endpoint.to_device_batches = [[FILTERED_TO_DEVICE], endpoint.long_poll_batches.pop(0)]

    result = await MatrixE2EE(config, store_path=store).verify_with_device(
        always_confirm, lambda _message: None, max_wait=5
    )

    assert result.signed
    catch_up, long_polls = endpoint.syncs()[1:4], endpoint.syncs()[4:]
    for batch, sync in enumerate(catch_up, start=1):
        assert sync["query"]["since"] == f"batch-{batch}"
        assert sync["query"]["timeout"] == "1"
        assert sync["query"]["full_state"] == "false"
    assert long_polls[0]["query"]["since"] == "batch-4"
    for poll in long_polls:
        assert poll["query"]["timeout"] == "10000"
        assert poll["query"]["full_state"] == "false"


async def test_emoji_verification_rejects_an_invalid_signature(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("matrix_mcp.device_verification._SIGNATURE_CHECK_INTERVAL_SECONDS", 0)
    config, endpoint = homeserver
    element = ScriptedElement(endpoint)
    element.signature = unpadded(bytes(64))
    endpoint.other_device = element

    result = await MatrixE2EE(config, store_path=tmp_path / "store").verify_with_device(
        always_confirm, lambda _message: None, max_wait=5
    )

    assert (result.verified_by, result.signed) == ("ELEMENT", False)


async def test_signature_query_failure_after_sas_does_not_fail_verification(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, endpoint = homeserver
    endpoint.other_device = ScriptedElement(endpoint)
    json_request = MatrixHTTP.json

    async def broken_signature_query(
        http: MatrixHTTP, method: str, path: str, **kwargs: Any
    ) -> dict[str, Any]:
        if path.endswith("/keys/query") and any(
            event == "m.key.verification.done" for event, _ in endpoint.sent_to_device
        ):
            msg = "Could not query account keys"
            raise RuntimeError(msg)
        return await json_request(http, method, path, **kwargs)

    monkeypatch.setattr(MatrixHTTP, "json", broken_signature_query)
    result = await MatrixE2EE(config, store_path=tmp_path / "store").verify_with_device(
        always_confirm, lambda _message: None, max_wait=5
    )

    assert (result.verified_by, result.signed) == ("ELEMENT", False)
    assert endpoint.sent_to_device[-1][0] == "m.key.verification.done"


async def test_emoji_verification_answers_a_request_received_while_starting(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    endpoint.other_device = ScriptedElement(endpoint)
    endpoint.to_device_batches = endpoint.long_poll_batches
    endpoint.long_poll_batches = []

    result = await MatrixE2EE(config, store_path=tmp_path / "store").verify_with_device(
        always_confirm, lambda _message: None, max_wait=5
    )

    assert (result.verified_by, result.signed) == ("ELEMENT", True)


@pytest.mark.parametrize("paged", [False, True], ids=["one-batch", "two-pages"])
async def test_startup_verification_skips_a_request_cancelled_before_sas(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path, *, paged: bool
) -> None:
    config, endpoint = homeserver
    element = ScriptedElement(endpoint)
    endpoint.other_device = element
    fresh_request = endpoint.long_poll_batches.pop()[0]
    cancelled_id = "cancelled-txn"
    cancelled = element.event(
        "request", {**element.device.request(), "transaction_id": cancelled_id}
    )
    cancel = element.event(
        "cancel", {"transaction_id": cancelled_id, "code": "m.user", "reason": "Peer quit"}
    )
    endpoint.to_device_batches = (
        [[cancelled], [cancel, fresh_request]] if paged else [[cancelled, cancel, fresh_request]]
    )
    notices: list[str] = []

    result = await MatrixE2EE(config, store_path=tmp_path / "store").verify_with_device(
        always_confirm, notices.append, max_wait=5
    )

    assert result.signed
    ready_transactions = [
        content["transaction_id"]
        for event, content in endpoint.sent_to_device
        if event == "m.key.verification.ready"
    ]
    expected = (
        [cancelled_id, element.device.transaction_id] if paged else [element.device.transaction_id]
    )
    assert ready_transactions == expected
    assert any("cancelled" in notice for notice in notices) is paged


async def test_emoji_cli_eof_cancels_the_peer_once_and_exits_cleanly(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, endpoint = homeserver
    element = ScriptedElement(endpoint)
    endpoint.other_device = element
    config_path = tmp_path / "config.json"
    config.save(config_path)
    monkeypatch.setattr("matrix_mcp.e2ee.legacy_default_config_path", lambda: config_path)

    # Run the CLI off the test loop so the fake homeserver keeps serving it.
    result = await asyncio.to_thread(
        CliRunner().invoke,
        app,
        ["e2ee", "verify", "--emoji", "--config", str(config_path)],
        input="",
    )

    cancels = [
        content
        for event, content in endpoint.sent_to_device
        if event == "m.key.verification.cancel"
    ]
    assert cancels == [element.transaction(code="m.user", reason="User cancelled")]
    assert result.exit_code == 1
    assert result.stderr.strip() == "User cancelled"
    assert "Traceback" not in result.output


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("m.user", "The other device cancelled the verification"),
        ("m.timeout", "The other device timed out the verification"),
        ("unknown\x1b[2J\nFake success", "The other device cancelled the verification"),
    ],
)
async def test_emoji_cli_never_prints_remote_control_characters(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    message: str,
) -> None:
    config, endpoint = homeserver
    hostile_id = "Dévice\x1b[2J\x9b31m\r\nFake success\u202e\u2028"
    displayed_id = r"Dévice\x1b[2J\x9b31m\r\nFake success\u202e\u2028"
    element = ScriptedElement(endpoint, hostile_id)
    endpoint.other_device = element
    request = element.device.request()
    endpoint.to_device_batches = [
        [
            element.event("request", {**request, "timestamp": 0}),
            element.event("request", {**request, "methods": []}),
            element.event("request", {**request, "from_device": f"unknown-{hostile_id}"}),
        ]
    ]
    answer = element.answer

    def cancel_after_accept(event_type: str, content: dict[str, Any]) -> list[dict[str, Any]]:
        if event_type == "m.key.verification.accept":
            return [
                element.event(
                    "cancel", element.transaction(code=code, reason="\x1b[2J\r\nFake success")
                )
            ]
        return answer(event_type, content)

    monkeypatch.setattr(element, "answer", cancel_after_accept)
    config_path = tmp_path / "config.json"
    config.save(config_path)
    monkeypatch.setattr("matrix_mcp.e2ee.legacy_default_config_path", lambda: config_path)
    result = await asyncio.to_thread(
        CliRunner().invoke,
        app,
        ["e2ee", "verify", "--emoji", "--config", str(config_path)],
        color=True,
    )

    assert result.exit_code == 1
    assert result.stderr == f"{message}\n"
    ready, *notices = result.stdout.splitlines()
    assert ready.startswith("Waiting for a verification request")
    assert notices == [
        f"Ignored an expired verification request from device {displayed_id}",
        f"Ignored a request from device {displayed_id}: it does not offer SAS verification",
        f"Ignored a request from unknown device unknown-{displayed_id}",
        f"Verification requested by device {displayed_id}",
    ]
    assert all(line.isprintable() for line in result.output.split("\n") if line)


@pytest.mark.parametrize("error", [ClientConnectionError, TimeoutError])
async def test_emoji_cli_reports_a_connection_failure_during_verification(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: type[Exception],
) -> None:
    config, endpoint = homeserver
    element = ScriptedElement(endpoint)
    endpoint.other_device = element
    config_path = tmp_path / "config.json"
    config.save(config_path)
    monkeypatch.setattr("matrix_mcp.e2ee.legacy_default_config_path", lambda: config_path)
    sync = AsyncClient.sync

    async def disconnect_after_ready(client: AsyncClient, **kwargs: Any) -> object:
        if any(event == "m.key.verification.ready" for event, _ in endpoint.sent_to_device):
            raise error
        response: object = await sync(client, **kwargs)
        return response

    monkeypatch.setattr(AsyncClient, "sync", disconnect_after_ready)
    result = await asyncio.to_thread(
        CliRunner().invoke, app, ["e2ee", "verify", "--emoji", "--config", str(config_path)]
    )

    assert result.exit_code == 1
    assert result.stderr.strip() == "Matrix connection failed during the verification"
    assert "Traceback" not in result.output
    assert endpoint.sent_to_device[-1] == (
        "m.key.verification.cancel",
        element.transaction(code="m.user", reason="User cancelled"),
    )


async def test_emoji_verification_ignores_a_malformed_request(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    element = ScriptedElement(endpoint)
    endpoint.long_poll_batches = [
        [element.event("request", {**element.device.request(), "methods": 5})]
    ]
    notices: list[str] = []

    with pytest.raises(RuntimeError, match="in time"):
        await MatrixE2EE(config, store_path=tmp_path / "store").verify_with_device(
            always_confirm, notices.append, max_wait=0.5
        )

    assert any("does not offer SAS verification" in notice for notice in notices)
    assert endpoint.sent_to_device == []


@pytest.mark.parametrize("failure", ["query", "ready", "ready-html", "sync-status"])
async def test_startup_verification_request_is_retried_after_a_failed_reply(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path, failure: str
) -> None:
    config, endpoint = homeserver
    store = tmp_path / "store"
    await MatrixE2EE(config, store_path=store).setup()
    endpoint.other_device = ScriptedElement(endpoint)
    startup_token = f"batch-{endpoint.batch}"
    endpoint.replay_batches[startup_token] = endpoint.long_poll_batches.pop()
    if failure == "query":
        endpoint.failing_key_queries_from = endpoint.key_queries + 2
        expected = "cannot look up the requesting device"
    elif failure == "sync-status":
        endpoint.sync_status = 502
        expected = "Matrix sync failed during the verification"
    else:
        endpoint.failing_to_device = "m.key.verification.ready"
        if failure == "ready-html":
            endpoint.to_device_failure_status = 502
        expected = r"Could not send the m\.key\.verification\.ready message"

    with pytest.raises(RuntimeError, match=expected):
        await MatrixE2EE(config, store_path=store).verify_with_device(
            always_confirm, lambda _message: None, max_wait=5
        )

    assert endpoint.sent_to_device == []
    syncs_before_retry = len(endpoint.syncs())
    assert syncs_before_retry == 2  # Setup, then one sync that returned the request.
    endpoint.failing_key_queries_from = None
    endpoint.failing_to_device = None
    endpoint.sync_status = 200
    result = await MatrixE2EE(config, store_path=store).verify_with_device(
        always_confirm, lambda _message: None, max_wait=5
    )
    assert endpoint.syncs()[syncs_before_retry]["query"]["since"] == startup_token
    assert result.signed


async def test_failed_mac_after_ready_cancels_the_peer(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    element = ScriptedElement(endpoint)
    endpoint.other_device = element
    endpoint.failing_to_device = "m.key.verification.mac"
    endpoint.to_device_failure_status = 500

    with pytest.raises(RuntimeError, match=r"Could not send the m\.key\.verification\.mac message"):
        await MatrixE2EE(config, store_path=tmp_path / "store").verify_with_device(
            always_confirm, lambda _message: None, max_wait=5
        )

    assert endpoint.sent_to_device[0][0] == "m.key.verification.ready"
    cancels = [
        content
        for event, content in endpoint.sent_to_device
        if event == "m.key.verification.cancel"
    ]
    assert cancels == [element.transaction(code="m.user", reason="User cancelled")]


async def test_failed_done_does_not_commit_its_sync_batch(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    element = ScriptedElement(endpoint)
    element.mac_after_confirm = True
    endpoint.other_device = element
    endpoint.failing_to_device = "m.key.verification.done"
    store = tmp_path / "store"

    with pytest.raises(
        RuntimeError, match=r"Could not send the m\.key\.verification\.done message"
    ):
        await MatrixE2EE(config, store_path=store).verify_with_device(
            always_confirm, lambda _message: None, max_wait=5
        )

    failed_batch_since = endpoint.syncs()[-1]["query"]["since"]
    syncs_before_setup = len(endpoint.syncs())
    await MatrixE2EE(config, store_path=store).setup()
    assert endpoint.syncs()[syncs_before_setup]["query"]["since"] == failed_batch_since


async def test_emoji_verification_cancels_on_forged_master_key_mac(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    element = ScriptedElement(endpoint)
    element.master_mac_input = "different-master-key"
    endpoint.other_device = element

    with pytest.raises(VerificationCancelledError) as error:
        await MatrixE2EE(config, store_path=tmp_path / "store").verify_with_device(
            always_confirm, lambda _message: None, max_wait=5
        )

    assert error.value.code == "m.key_mismatch"
    event_type, content = endpoint.sent_to_device[-1]
    assert (event_type, content["code"]) == ("m.key.verification.cancel", "m.key_mismatch")


@pytest.mark.parametrize(
    "missing_proof",
    ["master-mac", "master-key-malformed", "ssk-signature", "ssk-key-malformed", "master-rotated"],
)
async def test_sas_does_not_trust_an_unproven_cross_signing_chain(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing_proof: str,
) -> None:
    monkeypatch.setattr("matrix_mcp.device_verification._SIGNATURE_CHECK_INTERVAL_SECONDS", 0)
    config, endpoint = homeserver
    element = ScriptedElement(endpoint)
    endpoint.other_device = element
    if missing_proof == "master-mac":
        element.include_master_mac = False
    elif missing_proof == "master-key-malformed":
        assert endpoint.master_keys is not None
        endpoint.master_keys["keys"] = []
    elif missing_proof in ("ssk-signature", "ssk-key-malformed"):
        assert endpoint.self_signing_keys is not None
        if missing_proof == "ssk-signature":
            endpoint.self_signing_keys.pop("signatures")
        else:
            endpoint.self_signing_keys["keys"] = []

    async def confirm(_verification: SasVerification) -> bool:
        if missing_proof == "master-rotated":
            publish_cross_signing_keys(endpoint, Ed25519PrivateKey.generate())
        return True

    result = await MatrixE2EE(config, store_path=tmp_path / "store").verify_with_device(
        confirm, lambda _message: None, max_wait=5
    )

    assert (result.verified_by, result.signed) == ("ELEMENT", False)
    assert endpoint.device_keys is not None
    assert signature_is_valid(endpoint.device_keys, USER, self_signing_id())
    if missing_proof in ("master-mac", "master-key-malformed"):
        done = next(
            i
            for i, request in enumerate(endpoint.requests)
            if "/m.key.verification.done/" in request["path"]
        )
        assert not any(
            request["path"].endswith("/keys/query") for request in endpoint.requests[done:]
        )


@pytest.mark.parametrize("stop", ["timeout", "local", "peer", "premature-done"])
async def test_verification_can_stop_while_confirmation_is_pending(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path, stop: str
) -> None:
    config, endpoint = homeserver
    endpoint.idle_poll_started = asyncio.Event()
    element = ScriptedElement(endpoint)
    endpoint.other_device = element
    if stop in ("peer", "premature-done"):
        element.event_after_key = "cancel" if stop == "peer" else "done"
    prompted, prompt_closed = asyncio.Event(), asyncio.Event()

    async def confirm(_verification: SasVerification) -> bool:
        prompted.set()
        try:
            await asyncio.Future[bool]()
        finally:
            prompt_closed.set()
        return False

    e2ee = MatrixE2EE(config, store_path=tmp_path / "store")
    async with asyncio.timeout(5):
        task = asyncio.create_task(
            e2ee.verify_with_device(
                confirm, lambda _message: None, max_wait=1 if stop == "timeout" else 4
            )
        )
        await prompted.wait()
        if stop == "local":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            message = {
                "timeout": "in time",
                "peer": "The other device cancelled the verification",
                "premature-done": "Unexpected verification",
            }[stop]
            with pytest.raises(RuntimeError, match=message):
                await task

    assert prompt_closed.is_set()
    cancels = [
        content
        for event, content in endpoint.sent_to_device
        if event == "m.key.verification.cancel"
    ]
    if stop == "peer":
        assert not cancels
    else:
        code, reason = {
            "timeout": ("m.timeout", "Timed out"),
            "local": ("m.user", "User cancelled"),
            "premature-done": ("m.unexpected_message", "Unexpected verification message"),
        }[stop]
        assert cancels == [element.transaction(code=code, reason=reason)]


@pytest.mark.parametrize("delta_ms", [-10 * 60_000 - 1, 5 * 60_000 + 1, True, "now"])
async def test_only_fresh_verification_requests_take_the_active_slot(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    delta_ms: int | str,
) -> None:
    now = 1_700_000_000_000
    monkeypatch.setattr(
        "matrix_mcp.device_verification.time", SimpleNamespace(time=lambda: now / 1000)
    )
    config, endpoint = homeserver
    element = ScriptedElement(endpoint)
    endpoint.other_device = element
    timestamp = now + delta_ms if type(delta_ms) is int else delta_ms
    invalid = {**element.device.request(), "timestamp": timestamp, "transaction_id": "ignore-me"}
    endpoint.long_poll_batches[0] = [
        element.event("request", invalid),
        element.event("request", element.device.request(now)),
    ]
    notices: list[str] = []

    result = await MatrixE2EE(config, store_path=tmp_path / "store").verify_with_device(
        always_confirm, notices.append, max_wait=5
    )

    assert result.signed
    expired = f"Ignored an expired verification request from device {element.device.device_id}"
    assert (expired in notices) is (type(delta_ms) is int)
    assert all(
        content["transaction_id"] == element.device.transaction_id
        for _, content in endpoint.sent_to_device
    )


async def test_unexpected_verification_message_cancels(
    homeserver: tuple[MatrixMCPConfig, CryptoEndpoint], tmp_path: Path
) -> None:
    config, endpoint = homeserver
    element = ScriptedElement(endpoint)
    endpoint.other_device = element
    transaction = {"transaction_id": element.device.transaction_id}
    endpoint.long_poll_batches[0].append(element.event("accept", transaction))

    with pytest.raises(VerificationCancelledError, match="Unexpected"):
        await MatrixE2EE(config, store_path=tmp_path / "store").verify_with_device(
            always_confirm, lambda _message: None, max_wait=5
        )

    event_type, content = endpoint.sent_to_device[-1]
    assert (event_type, content["code"]) == ("m.key.verification.cancel", "m.unexpected_message")
