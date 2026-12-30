"""End-to-end encryption for the locally configured Matrix device.

Each tool call opens the device's Olm store under a file lock, catches up on
room keys delivered as to-device messages, and closes it again. Several
matrix-mcp processes can share one device because only one of them holds the
store at a time.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import sqlite3
import stat
from contextlib import asynccontextmanager, closing, suppress
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any, Protocol

from aiohttp import ClientError
from filelock import AsyncFileLock, Timeout
from nio import (
    AsyncClient,
    AsyncClientConfig,
    JoinedMembersResponse,
    KeysQueryResponse,
    MegolmEvent,
    ShareGroupSessionResponse,
    SyncResponse,
    ToDeviceEvent,
    WhoamiResponse,
)
from nio.crypto import OlmAccount
from nio.exceptions import EncryptionError
from nio.rooms import MatrixRoom
from nio.store import SqliteStore
from peewee import PeeweeException

from matrix_mcp.config import legacy_default_config_path
from matrix_mcp.crypto_sync import (
    E2EEUnavailableError,
    has_wire_to_device_events,
    require_olm,
    send_queued_to_device,
    sync_to_device,
    upload_keys,
)
from matrix_mcp.device_verification import (
    VERIFICATION_TIMEOUT_SECONDS,
    DeviceVerification,
    DeviceVerifier,
    InteractiveVerification,
)
from matrix_mcp.http_headers import resolve_http_headers
from matrix_mcp.matrix_http import MatrixHTTP, quote_matrix_id
from matrix_mcp.tls import default_ssl_context

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterable

    from nio.crypto import Olm

    from matrix_mcp.config import MatrixMCPConfig
    from matrix_mcp.sas_verification import SasVerification

__all__ = [
    "E2EE_UNSUPPORTED",
    "MISSING_ROOM_KEY",
    "DecryptedEvent",
    "DeviceVerification",
    "E2EEStatus",
    "E2EEUnavailableError",
    "InteractiveVerification",
    "MatrixE2EE",
    "RoomCrypto",
    "e2ee_lock_path",
    "e2ee_store_path",
    "undelivered_devices",
]

# nio's event validation and crypto logs embed whole events, including decrypted text
# and attachment keys; keep them out of the MCP client's stderr log. Other nio
# loggers, such as HTTP errors, stay as configured.
for _sensitive_logger in ("nio.events", "nio.crypto"):
    logging.getLogger(_sensitive_logger).setLevel(logging.CRITICAL)
_LOGGER = logging.getLogger(__name__)

MISSING_ROOM_KEY = "missing room key"
E2EE_UNSUPPORTED = "end-to-end encryption is not available in this mode"
_UNDECRYPTABLE = "unable to decrypt"
_UNSUPPORTED_EVENT = "unsupported encrypted event"
_OTHER_ROOM = "decrypted event belongs to a different room"
_MAX_CATCH_UP_SYNCS = 10
_LOCK_TIMEOUT_SECONDS = 60.0
_REQUEST_TIMEOUT_SECONDS = 30.0
_MAX_RETRIES = 3
_STORE_DATABASE_NAME = "store.db"
_WINDOWS_ERROR_INVALID_NAME = 123
_DEDICATED_DEVICE_HINT = (
    "log in with `matrix-mcp auth sso` or `matrix-mcp auth password` to create a dedicated device"
)


def e2ee_store_path(config: MatrixMCPConfig) -> Path:
    key = f"{config.normalized_homeserver}|{config.user_id or ''}|{config.device_id or ''}"
    digest = hashlib.sha256(key.encode()).hexdigest()[:16]
    return legacy_default_config_path().with_name(f"e2ee-{digest}")


def e2ee_lock_path(store_path: Path) -> Path:
    """Lock beside the store, so deleting the store cannot race a session using it."""
    return store_path.with_name(f"{store_path.name}.lock")


@dataclass(frozen=True)
class DecryptedEvent:
    """A decrypted raw event, or the original event and why it stayed encrypted."""

    event: dict[str, Any] = field(repr=False)
    error: str | None = None


@dataclass(frozen=True)
class E2EEStatus:
    device_id: str
    fingerprint: str
    store_path: Path


class RoomCrypto(Protocol):
    async def decrypt(self, room_id: str, raw: dict[str, Any]) -> DecryptedEvent: ...

    async def encrypt(
        self, room_id: str, event_type: str, content: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]: ...


class MatrixE2EE:
    """A locked crypto session for the configured Matrix device, opened on first use."""

    def __init__(
        self,
        config: MatrixMCPConfig,
        *,
        store_path: Path | None = None,
        lock_timeout: float = _LOCK_TIMEOUT_SECONDS,
    ) -> None:
        token = config.access_token_value()
        if not token or not config.user_id or not config.device_id:
            msg = "End-to-end encryption needs a Matrix user, device ID, and access token"
            raise RuntimeError(msg)
        self._config = config
        self._http = MatrixHTTP(config)
        self._user_id = config.user_id
        self._device_id = config.device_id
        self._access_token = token
        self._verifier = DeviceVerifier(self._http, self._user_id, self._device_id)
        self._store_path = store_path
        self._lock_timeout = lock_timeout
        self._open_lock = asyncio.Lock()
        self._client: AsyncClient | None = None
        self._file_lock: AsyncFileLock | None = None
        self._error: E2EEUnavailableError | None = None

    @property
    def store_path(self) -> Path:
        return self._store_path or e2ee_store_path(self._config)

    async def setup(self) -> E2EEStatus:
        """Publish this device's keys and catch up on room keys."""
        try:
            client = await self._session()
            return E2EEStatus(
                device_id=self._device_id,
                fingerprint=require_olm(client).account.identity_keys["ed25519"],
                store_path=self.store_path,
            )
        finally:
            await self.aclose()

    async def import_keys(self, path: Path, passphrase: str) -> None:
        """Import a passphrase-protected room key export from another Matrix client."""
        try:
            client = await self._session()
            try:
                await client.import_keys(str(path), passphrase)
            except (EncryptionError, ValueError, TypeError, KeyError) as exc:
                msg = "Could not import room keys: wrong passphrase or invalid key export file"
                raise ValueError(msg) from exc
        finally:
            await self.aclose()

    async def verify_device(
        self, *, recovery_key: str | None = None, passphrase: str | None = None
    ) -> DeviceVerification:
        """Sign this device with the account's self-signing key from secret storage."""
        return await self._verifier.verify_device(
            self._verification_session(), recovery_key=recovery_key, passphrase=passphrase
        )

    async def verify_with_device(
        self,
        confirm: Callable[[SasVerification], Awaitable[bool]],
        notify: Callable[[str], None],
        *,
        max_wait: float = VERIFICATION_TIMEOUT_SECONDS,
    ) -> InteractiveVerification:
        """Answer a SAS verification started from another of the user's devices."""
        return await self._verifier.verify_with_device(
            self._verification_session(interactive=True), confirm, notify, max_wait=max_wait
        )

    @asynccontextmanager
    async def _verification_session(
        self, *, interactive: bool = False
    ) -> AsyncIterator[AsyncClient]:
        try:
            yield await self._session(
                catch_up=not interactive, disable_nio_verification=interactive
            )
        finally:
            await self.aclose()

    async def decrypt(self, room_id: str, raw: dict[str, Any]) -> DecryptedEvent:
        try:
            client = await self._session()
        except E2EEUnavailableError as exc:
            return DecryptedEvent(raw, str(exc))
        return _decrypt_with(client, room_id, raw)

    async def encrypt(
        self, room_id: str, event_type: str, content: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        try:
            client = await self._session()
        except E2EEUnavailableError as exc:
            msg = f"Cannot encrypt for this room: {exc}"
            raise RuntimeError(msg) from exc
        olm = require_olm(client)
        room = client.rooms.get(room_id)
        if room is None:
            room = MatrixRoom(room_id, self._user_id, encrypted=True)
            client.rooms[room_id] = room
        # Callers only encrypt for rooms with an m.room.encryption state event. The key-only
        # catch-up sync can still list the room (Synapse does) without that state.
        room.encrypted = True
        members = await client.joined_members(room_id)
        if not isinstance(members, JoinedMembersResponse):
            msg = f"Matrix joined_members failed: {members}"
            raise RuntimeError(msg)  # noqa: TRY004 - Upstream error response.
        await self._track_invited_members(room, {member.user_id for member in members.members})
        # Refresh every member's devices so new devices receive the room key.
        olm.users_for_key_query.update(room.users)
        keys = await client.keys_query()
        if not isinstance(keys, KeysQueryResponse):
            msg = f"Matrix keys query failed: {keys}"
            raise RuntimeError(msg)  # noqa: TRY004 - Upstream error response.
        if olm.should_share_group_session(room_id):
            shared = await client.share_group_session(room_id, ignore_unverified_devices=True)
            if not isinstance(shared, ShareGroupSessionResponse):
                msg = f"Matrix room key sharing failed: {shared}"
                raise RuntimeError(msg)
            # nio ignores failed to-device sends; a message nobody can decrypt must not go out.
            undelivered = undelivered_devices(olm, room.users, shared.users_shared_with)
            if undelivered:
                msg = (
                    f"Matrix room key delivery failed for {len(undelivered)} device(s); "
                    "the message was not sent"
                )
                raise RuntimeError(msg)
        encrypted_type, encrypted_content = client.encrypt(room_id, event_type, content)
        return encrypted_type, dict(encrypted_content)

    async def _track_invited_members(self, room: MatrixRoom, joined: set[str]) -> None:
        """Invited members get room keys too, unless the room hides history from them.

        Without this, the other person in a new encrypted direct chat could never read
        messages sent before they accepted the invitation.
        """
        try:
            invited = await self._invited_members(room.room_id)
        except RuntimeError as exc:
            # Like an undelivered room key: an invitee who could never read it must not be
            # silently left out of a message.
            msg = "Could not look up the room's invited members; the message was not sent"
            raise RuntimeError(msg) from exc
        # Forget invitations that were declined or withdrawn since the last send.
        for user_id in set(room.invited_users) - invited - joined:
            room.remove_member(user_id)
        for user_id in invited - joined:
            room.add_member(user_id, None, None, invited=True)

    async def _invited_members(self, room_id: str) -> set[str]:
        visibility = await self._http.room_state(room_id, "m.room.history_visibility")
        if (visibility or {}).get("history_visibility", "shared") == "joined":
            return set()
        path = quote_matrix_id(room_id, sigil="!", label="room ID")
        response = await self._http.json(
            "GET",
            f"/_matrix/client/v3/rooms/{path}/members",
            params={"membership": "invite"},
        )
        chunk = response.get("chunk")
        return {
            event["state_key"]
            for event in (chunk if isinstance(chunk, list) else [])
            if isinstance(event, dict)
            and event.get("type") == "m.room.member"
            and isinstance(event.get("state_key"), str)
            and isinstance(event.get("content"), dict)
            and event["content"].get("membership") == "invite"
        }

    async def aclose(self) -> None:
        client, self._client = self._client, None
        file_lock, self._file_lock = self._file_lock, None
        try:
            if client is not None:
                await _close_client(client)
        finally:
            if file_lock is not None:
                await file_lock.release()

    async def _session(
        self, *, catch_up: bool = True, disable_nio_verification: bool = False
    ) -> AsyncClient:
        async with self._open_lock:
            if self._client is not None:
                if disable_nio_verification:
                    _disable_nio_verification(self._client)
                return self._client
            if self._error is not None:
                raise self._error
            try:
                self._client = await self._connect(
                    catch_up=catch_up, disable_nio_verification=disable_nio_verification
                )
            except E2EEUnavailableError as exc:
                self._error = exc
                raise
            return self._client

    async def _connect(self, *, catch_up: bool, disable_nio_verification: bool) -> AsyncClient:
        path = self.store_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            msg = f"Cannot create the end-to-end encryption store at {path}: {exc}"
            raise E2EEUnavailableError(msg) from exc
        file_lock = AsyncFileLock(e2ee_lock_path(path), timeout=self._lock_timeout)
        try:
            await file_lock.acquire()
        except Timeout as exc:
            msg = "The end-to-end encryption store is in use by another matrix-mcp call; retry"
            raise E2EEUnavailableError(msg) from exc
        except OSError as exc:
            raise _unavailable(exc, path) from exc
        client: AsyncClient | None = None
        try:
            _private_directory(path)
            _migrate_legacy_store(path, self._user_id, self._device_id)
            client = self._new_client(path)
            if disable_nio_verification:
                _disable_nio_verification(client)
            await self._check_device_identity(client)
            await upload_keys(client)
            if catch_up:
                await _catch_up(client)
                await upload_keys(client)
                await send_queued_to_device(client)
        except BaseException as exc:
            await _release(client, file_lock)
            if isinstance(exc, E2EEUnavailableError) or not isinstance(exc, Exception):
                raise
            raise _unavailable(exc, path) from exc
        self._file_lock = file_lock
        return client

    async def _check_device_identity(self, client: AsyncClient) -> None:
        """Confirm, before every sync or key upload, that this store owns the device.

        The access token must belong to the configured device, and the homeserver must
        list this store's identity keys for it. Homeservers may overwrite a device's keys
        on upload, and syncing consumes the device's to-device messages, so using another
        client's device would break that client. A brand-new store may publish its keys
        only when the device has none yet.
        """
        olm = require_olm(client)
        identity = await client.whoami()
        if not isinstance(identity, WhoamiResponse):
            msg = "Matrix whoami failed; cannot confirm which device the access token belongs to"
            raise E2EEUnavailableError(msg)
        if identity.user_id != self._user_id or identity.device_id != self._device_id:
            msg = (
                f"The access token belongs to device {identity.device_id}, not "
                f"{self._device_id}; {_DEDICATED_DEVICE_HINT}"
            )
            raise E2EEUnavailableError(msg)
        olm.users_for_key_query.add(self._user_id)
        response = await client.keys_query()
        if not isinstance(response, KeysQueryResponse) or response.failures:
            msg = "Matrix key query failed; cannot check this device's published keys"
            raise E2EEUnavailableError(msg)
        published = response.device_keys.get(self._user_id, {}).get(self._device_id)
        if not published:
            if olm.account.shared:
                msg = (
                    "The homeserver no longer lists this device's encryption keys; "
                    f"{_DEDICATED_DEVICE_HINT}"
                )
                raise E2EEUnavailableError(msg)
            return
        keys = published.get("keys", {})
        ours = olm.account.identity_keys
        if (
            keys.get(f"ed25519:{self._device_id}") != ours["ed25519"]
            or keys.get(f"curve25519:{self._device_id}") != ours["curve25519"]
        ):
            msg = (
                "This device's published encryption keys belong to another Matrix client or "
                "to a store removed by `matrix-mcp auth logout`, and matrix-mcp will not use "
                f"or replace them; {_DEDICATED_DEVICE_HINT}"
            )
            raise E2EEUnavailableError(msg)

    def _new_client(self, path: Path) -> AsyncClient:
        config = self._config
        try:
            headers = resolve_http_headers(config.http_headers, config.http_header_commands)
        except (RuntimeError, ValueError):
            msg = "Matrix custom HTTP header resolution failed"
            raise E2EEUnavailableError(msg) from None
        client = _CryptoClient(
            config.normalized_homeserver,
            self._user_id,
            device_id=self._device_id,
            store_path=str(path),
            config=AsyncClientConfig(
                encryption_enabled=True,
                store=SqliteStore,
                store_name=_STORE_DATABASE_NAME,
                # Our sync loops save the token themselves, after processing each batch.
                store_sync_tokens=False,
                custom_headers=headers or None,
                max_timeouts=_MAX_RETRIES,
                max_limit_exceeded=_MAX_RETRIES,
                request_timeout=_REQUEST_TIMEOUT_SECONDS,
            ),
            # nio annotates ssl as bool but forwards it to aiohttp, which
            # accepts an SSLContext.
            ssl=default_ssl_context(),  # ty: ignore[invalid-argument-type]
        )
        # Loads the Olm account from the store, creating it on first use.
        client.restore_login(
            user_id=self._user_id,
            device_id=self._device_id,
            access_token=self._access_token,
        )
        if client.olm is None:
            msg = "End-to-end encryption support is not installed"
            raise E2EEUnavailableError(msg)
        return client


async def _catch_up(client: AsyncClient) -> None:
    """Receive queued room keys; the homeserver delivers to-device messages in batches.

    The sync token acknowledges the batch to the homeserver, so it is saved only after
    nio has processed the batch and stored its room keys.
    """
    store = client.store
    if store is None:
        msg = "End-to-end encryption store is not loaded"
        raise E2EEUnavailableError(msg)
    since = store.load_sync_token()
    olm = require_olm(client)
    for _ in range(_MAX_CATCH_UP_SYNCS):
        async with asyncio.timeout(_REQUEST_TIMEOUT_SECONDS):
            response = await sync_to_device(client, since)
            if not isinstance(response, SyncResponse):
                msg = "Matrix sync for end-to-end encryption keys failed"
                raise E2EEUnavailableError(msg)
            has_events = await has_wire_to_device_events(client, response)
        since = response.next_batch
        store.save_sync_token(since)
        # nio ignores a count of zero, which would stop one-time key uploads for good
        # once other devices claim them all; an absent count also means zero.
        olm.uploaded_key_count = response.device_key_count.signed_curve25519 or 0
        if not has_events:
            return
    # Later tool calls continue from the saved token.
    _LOGGER.info("End-to-end encryption catch-up stopped after %s syncs", _MAX_CATCH_UP_SYNCS)


def _disable_nio_verification(client: AsyncClient) -> None:
    require_olm(client).handle_key_verification = _ignore_verification_event  # ty: ignore[invalid-assignment]


def _ignore_verification_event(_event: object) -> None:
    return None


class _CryptoClient(AsyncClient):  # type: ignore[misc]  # nio ships no type stubs.
    """An AsyncClient that skips to-device messages it cannot process.

    nio raises on some malformed encrypted to-device messages, which any Matrix user can
    send. Without this, one such message would block every later catch-up.
    """

    def _handle_decrypt_to_device(self, to_device_event: ToDeviceEvent) -> ToDeviceEvent | None:
        try:
            return super()._handle_decrypt_to_device(to_device_event)
        except (PeeweeException, sqlite3.Error, OSError):
            # A local storage failure must stop the catch-up before the batch is acknowledged.
            raise
        except Exception:  # noqa: BLE001 - Skip one bad message, keep the rest of the batch.
            _LOGGER.warning(
                "Skipped an unreadable to-device message from %s", to_device_event.sender
            )
            return None


def undelivered_devices(
    olm: Olm, users: Iterable[str], shared_with: set[tuple[str, str]]
) -> set[tuple[str, str]]:
    """Devices with an Olm session that should have received the room key but did not.

    Mirrors nio's recipient selection; devices without an Olm session (no one-time keys
    left) cannot receive keys at all, as in other Matrix clients.
    """
    expected = {
        (user_id, device.id)
        for user_id in users
        for device in olm.device_store.active_user_devices(user_id)
        if device.id != olm.device_id
        and not olm.is_device_blacklisted(device)
        and olm.session_store.get(device.curve25519)
    }
    return expected - shared_with


def _private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, exist_ok=True)
    if os.name != "nt":
        path.chmod(0o700)


def _migrate_legacy_store(path: Path, user_id: str, device_id: str) -> None:
    """Move the old DefaultStore database while holding the store lock."""
    target = path / _STORE_DATABASE_NAME
    if target.exists():
        return

    stem = f"{user_id}_{device_id}"
    # Only probe a local filename, including legacy NTFS streams starting with an MXID.
    if not stem.startswith("@") or PureWindowsPath(stem).name != stem:
        return
    legacy = path / f"{stem}.db"
    try:
        mode = legacy.stat(follow_symlinks=False).st_mode
    except FileNotFoundError:
        return
    except OSError as exc:
        # Some filesystems reject the colon in legacy filenames.
        if getattr(exc, "winerror", None) != _WINDOWS_ERROR_INVALID_NAME:
            raise
        return
    if not stat.S_ISREG(mode):
        msg = "The legacy encryption store is not a regular file"
        raise E2EEUnavailableError(msg)

    with NamedTemporaryFile(dir=path, prefix="store-", suffix=".migrating", delete=False) as file:
        temporary = Path(file.name)
    try:
        # Backup includes committed WAL frames and works even when the old path is an
        # NTFS alternate data stream that cannot be renamed with os.replace().
        with (
            closing(sqlite3.connect(str(legacy))) as source,
            closing(sqlite3.connect(temporary)) as destination,
        ):
            source.backup(destination)
            # Check the backup itself before publishing it or deleting the original.
            account = destination.execute(
                "SELECT account FROM accounts WHERE user_id = ? AND device_id = ?",
                (user_id, device_id),
            ).fetchone()
            if account is None:
                msg = "The legacy encryption store has no account for the configured device"
                raise E2EEUnavailableError(msg)
            (pickle,) = account
            OlmAccount.from_pickle(
                pickle.encode() if isinstance(pickle, str) else pickle,
                AsyncClientConfig().pickle_key,
            )
        if os.name != "nt":
            temporary.chmod(0o600)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)

    # Device trust lives in SQLite now; ignored devices are recorded again on the next send.
    suffixes = (
        ".db",
        ".db-wal",
        ".db-shm",
        ".db-journal",
        ".trusted_devices",
        ".blacklisted_devices",
        ".ignored_devices",
    )
    for suffix in suffixes:
        with suppress(OSError):
            (path / f"{stem}{suffix}").unlink()


async def _release(client: AsyncClient | None, file_lock: AsyncFileLock) -> None:
    try:
        if client is not None:
            await _close_client(client)
    finally:
        await file_lock.release()


def _unavailable(exc: Exception, path: Path) -> E2EEUnavailableError:
    """Degrade reads to decryption errors instead of failing the whole tool call."""
    if isinstance(exc, ClientError | TimeoutError):
        return E2EEUnavailableError(
            "Matrix end-to-end encryption setup failed to reach the homeserver"
        )
    if isinstance(exc, OSError):
        return E2EEUnavailableError(f"Cannot use the end-to-end encryption store at {path}: {exc}")
    return E2EEUnavailableError(f"End-to-end encryption setup failed ({type(exc).__name__})")


async def _close_client(client: AsyncClient) -> None:
    try:
        await client.close()
    finally:
        if client.store is not None:
            client.store.database.close()


def _decrypt_with(  # noqa: PLR0911 - One exit per reason an event stays encrypted.
    client: AsyncClient, room_id: str, raw: dict[str, Any]
) -> DecryptedEvent:
    # nio raises arbitrary errors on hostile input; neither call writes to the store.
    try:
        event = MegolmEvent.from_dict({**raw, "room_id": room_id})
    except Exception:  # noqa: BLE001 - A malformed event stays encrypted, not fatal.
        return DecryptedEvent(raw, _UNSUPPORTED_EVENT)
    if not isinstance(event, MegolmEvent):
        return DecryptedEvent(raw, _UNSUPPORTED_EVENT)
    olm = require_olm(client)
    if olm.inbound_group_store.get(room_id, event.sender_key, event.session_id) is None:
        return DecryptedEvent(raw, MISSING_ROOM_KEY)
    try:
        decrypted = olm.decrypt_megolm_event(event, room_id)
    except Exception:  # noqa: BLE001 - Includes nio's TypeError on non-object payloads.
        return DecryptedEvent(raw, _UNDECRYPTABLE)
    # nio reports payloads its own event schemas reject as BadEvent, but they did decrypt.
    source = getattr(decrypted, "source", None)
    if (
        not isinstance(source, dict)
        or not isinstance(source.get("type"), str)
        or source["type"] == "m.room.encrypted"
        or not isinstance(source.get("content"), dict)
    ):
        return DecryptedEvent(raw, _UNDECRYPTABLE)
    if source.get("room_id") != room_id:
        return DecryptedEvent(raw, _OTHER_ROOM)
    merged = {**raw, "type": source["type"], "content": source["content"]}
    bundled = _bundled_replacement(raw)
    if bundled is not None:
        # Only an encrypted replacement may edit an encrypted message. Any other
        # bundle stays as a bare reference, which makes readers look the edit up.
        replacement = (
            _decrypt_with(client, room_id, bundled)
            if bundled.get("type") == "m.room.encrypted"
            else None
        )
        trusted = replacement is not None and replacement.error is None
        unsigned = raw["unsigned"]
        relations = {
            **unsigned["m.relations"],
            "m.replace": replacement.event
            if trusted and replacement is not None
            else {"event_id": bundled.get("event_id")},
        }
        merged["unsigned"] = {**unsigned, "m.relations": relations}
    return DecryptedEvent(merged)


def _bundled_replacement(raw: dict[str, Any]) -> dict[str, Any] | None:
    unsigned = raw.get("unsigned")
    relations = unsigned.get("m.relations") if isinstance(unsigned, dict) else None
    replacement = relations.get("m.replace") if isinstance(relations, dict) else None
    return replacement if isinstance(replacement, dict) else None
