"""Recovery-key and SAS verification for the configured Matrix device."""

from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from aiohttp import ClientError
from nio import AsyncClient, KeysQueryResponse, SyncResponse, ToDeviceMessage, ToDeviceResponse

from matrix_mcp.cross_signing import (
    SELF_SIGNING_SECRET,
    SecretStorageError,
    check_key,
    decode_recovery_key,
    decrypt_secret,
    passphrase_key,
    public_key,
    sign_json,
    signature_is_valid,
    signing_key,
)
from matrix_mcp.crypto_sync import (
    E2EEUnavailableError,
    has_wire_to_device_events,
    require_olm,
    send_queued_to_device,
    sync_to_device,
    upload_keys,
)
from matrix_mcp.matrix_http import MatrixHTTP, MatrixHTTPError, quote_matrix_id
from matrix_mcp.sas_verification import (
    MISMATCHED_SAS,
    SAS_METHOD,
    UNEXPECTED_MESSAGE,
    SasVerification,
    VerificationCancelledError,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from contextlib import AbstractAsyncContextManager


VERIFICATION_TIMEOUT_SECONDS = 300.0
_VERIFICATION_POLL_MILLISECONDS = 10_000
_VERIFICATION_CANCEL_TIMEOUT_SECONDS = 5.0
_MAX_REQUEST_AGE_MILLISECONDS = 10 * 60 * 1000
_MAX_REQUEST_CLOCK_SKEW_MILLISECONDS = 5 * 60 * 1000
_SIGNATURE_CHECKS = 5
_SIGNATURE_CHECK_INTERVAL_SECONDS = 2.0


def escape_terminal_text(value: str) -> str:
    """Render untrusted text as a single printable line for terminal display."""
    return "".join(
        ch if ch.isprintable() else ch.encode("unicode_escape").decode("ascii") for ch in value
    )


@dataclass(frozen=True)
class InteractiveVerification:
    verified_by: str
    signed: bool


@dataclass
class _VerificationAttempt:
    active: SasVerification | None = None
    confirm_task: asyncio.Task[bool] | None = None
    their_done: bool = False
    done_sent: bool = False

    async def cancel_if_unfinished(
        self, client: AsyncClient, *, code: str = "m.user", reason: str = "User cancelled"
    ) -> None:
        if self.active is not None and not self.done_sent:
            await _cancel_verification(client, self.active, code=code, reason=reason)


@dataclass(frozen=True)
class DeviceVerification:
    device_id: str
    self_signing_key: str
    already_signed: bool


class DeviceVerifier:
    """Verify this device while the caller holds its crypto session."""

    def __init__(self, http: MatrixHTTP, user_id: str, device_id: str) -> None:
        self._http = http
        self._user_id = user_id
        self._device_id = device_id

    async def verify_device(
        self,
        session: AbstractAsyncContextManager[AsyncClient],
        *,
        recovery_key: str | None,
        passphrase: str | None,
    ) -> DeviceVerification:
        """Sign this device with the account's self-signing key from secret storage.

        Other clients of the account then trust the device, as after an interactive
        verification. Secret storage is unlocked with its recovery key or passphrase.
        """
        if (recovery_key is None) == (passphrase is None):
            msg = "Give either the recovery key or the passphrase"
            raise ValueError(msg)
        key = decode_recovery_key(recovery_key) if recovery_key is not None else None
        async with session as client:
            key_id, key_description = await self._default_secret_storage_key()
            if key is None:
                key = passphrase_key(passphrase or "", key_description)
            check_key(key, key_description)
            self_signing = signing_key(await self._secret(SELF_SIGNING_SECRET, key_id, key))
            self_signing_id = public_key(self_signing)
            device = await self._published_device(self_signing_id)
            if not self._is_our_signed_device(client, device):
                msg = "The published device keys or their self-signature do not match; not signing"
                raise RuntimeError(msg)
            if signature_is_valid(device, self._user_id, self_signing_id):
                return DeviceVerification(self._device_id, self_signing_id, already_signed=True)
            signatures = _nested_dict(device, "signatures", self._user_id)
            replacing = signatures is not None and f"ed25519:{self_signing_id}" in signatures
            signed = sign_json(device, self_signing, self._user_id)
            response = await self._http.json(
                "POST",
                "/_matrix/client/v3/keys/signatures/upload",
                body={self._user_id: {self._device_id: signed}},
            )
            if response.get("failures"):
                msg = "The homeserver rejected this device's signature"
                raise RuntimeError(msg)
            if replacing:
                # Some servers return success without overwriting an existing signature ID.
                refreshed = self._device_from(await self._query_account_keys())
                if not self._is_cross_signed(client, refreshed, self_signing_id):
                    msg = (
                        "The homeserver kept an invalid signature for this device "
                        "and did not replace it"
                    )
                    raise RuntimeError(msg)
            return DeviceVerification(self._device_id, self_signing_id, already_signed=False)

    async def verify_with_device(
        self,
        session: AbstractAsyncContextManager[AsyncClient],
        confirm: Callable[[SasVerification], Awaitable[bool]],
        notify: Callable[[str], None],
        *,
        max_wait: float,
    ) -> InteractiveVerification:
        """Answer a SAS verification started from another of the user's devices.

        That device then signs this one with the account's self-signing key, if it holds it.
        """
        async with session as client:
            notify(
                f"Waiting for a verification request for device {self._device_id}. In another "
                "verified client of this account, open the session list, select this device, and "
                "choose Verify."
            )
            attempt = _VerificationAttempt()
            deadline = asyncio.timeout(max_wait)
            try:
                async with deadline:
                    verification = await self._run_verification(client, confirm, notify, attempt)
            except VerificationCancelledError as exc:
                if attempt.active is not None:
                    await _cancel_verification(
                        client, attempt.active, code=exc.code, reason=exc.reason
                    )
                raise
            except RuntimeError:
                await attempt.cancel_if_unfinished(client)
                raise
            except (ClientError, TimeoutError) as exc:
                if isinstance(exc, TimeoutError) and deadline.expired():
                    await attempt.cancel_if_unfinished(client, code="m.timeout", reason="Timed out")
                    msg = "No verification finished in time; start it again from the other device"
                else:
                    await attempt.cancel_if_unfinished(client)
                    msg = "Matrix connection failed during the verification"
                raise RuntimeError(msg) from exc
            except (asyncio.CancelledError, KeyboardInterrupt):
                await attempt.cancel_if_unfinished(client)
                raise
            signed = await self._wait_for_self_signature(
                client, verification.master_key if verification.master_key_verified else None
            )
            return InteractiveVerification(verification.their_device_id, signed=signed)

    async def _run_verification(
        self,
        client: AsyncClient,
        confirm: Callable[[SasVerification], Awaitable[bool]],
        notify: Callable[[str], None],
        attempt: _VerificationAttempt,
    ) -> SasVerification:
        store = client.store
        if store is None:
            msg = "End-to-end encryption store is not loaded"
            raise E2EEUnavailableError(msg)
        since = store.load_sync_token()
        catching_up = True
        olm = require_olm(client)
        try:
            while True:
                response = await _verification_sync(
                    client, since, catching_up=catching_up, confirm_task=attempt.confirm_task
                )
                if response is not None:
                    olm.uploaded_key_count = response.device_key_count.signed_curve25519 or 0
                    await upload_keys(client)
                    await send_queued_to_device(client)
                    await self._process_verification_events(
                        client, self._verification_events(response), attempt, confirm, notify
                    )
                    catching_up = catching_up and await has_wire_to_device_events(client, response)
                await _send_verification_progress(client, attempt)
                if response is not None:
                    # Acknowledge only after processing the batch and sending any required replies.
                    since = response.next_batch
                    store.save_sync_token(since)
                if attempt.active is not None and attempt.done_sent and attempt.their_done:
                    return attempt.active
        finally:
            if attempt.confirm_task is not None:
                await _cancel_task(attempt.confirm_task)

    async def _process_verification_events(
        self,
        client: AsyncClient,
        events: list[tuple[str, dict[str, Any]]],
        attempt: _VerificationAttempt,
        confirm: Callable[[SasVerification], Awaitable[bool]],
        notify: Callable[[str], None],
    ) -> None:
        # A queued request already cancelled by its sender must not take the active slot.
        cancelled_txns = {
            txn
            for event_type, content in events
            if event_type == "m.key.verification.cancel"
            and isinstance(txn := content.get("transaction_id"), str)
        }
        for event_type, content in events:
            verification = attempt.active
            txn = content.get("transaction_id")
            if verification is None:
                if event_type != "m.key.verification.request" or (
                    isinstance(txn, str) and txn in cancelled_txns
                ):
                    continue
                verification = await self._answer_request(client, content, notify)
                if verification is not None:
                    await _send_verification(
                        client, verification, "m.key.verification.ready", verification.ready()
                    )
                    attempt.active = verification
                    peer = escape_terminal_text(verification.their_device_id)
                    notify(f"Verification requested by device {peer}")
            elif txn == verification.transaction_id:
                if event_type == "m.key.verification.cancel":
                    attempt.active = None
                    if verification.accepted:
                        msg = _peer_cancellation_message(content.get("code"))
                        raise RuntimeError(msg)
                    peer = escape_terminal_text(verification.their_device_id)
                    notify(f"Device {peer} cancelled its verification request")
                    continue
                await self._verification_step(
                    client, verification, event_type, content, their_done=attempt.their_done
                )
                if event_type == "m.key.verification.key":
                    attempt.confirm_task = asyncio.create_task(_confirm_code(confirm, verification))
                elif event_type == "m.key.verification.done":
                    attempt.their_done = True

    def _verification_events(self, response: SyncResponse) -> list[tuple[str, dict[str, Any]]]:
        events = []
        for event in response.to_device_events:
            source = getattr(event, "source", None)
            if not isinstance(source, dict) or source.get("sender") != self._user_id:
                continue
            event_type, content = source.get("type"), source.get("content")
            if isinstance(event_type, str) and event_type.startswith("m.key.verification."):
                events.append((event_type, content if isinstance(content, dict) else {}))
        return events

    async def _answer_request(
        self, client: AsyncClient, content: dict[str, Any], notify: Callable[[str], None]
    ) -> SasVerification | None:
        from_device, transaction_id = content.get("from_device"), content.get("transaction_id")
        if not isinstance(from_device, str) or not isinstance(transaction_id, str):
            return None
        timestamp = content.get("timestamp")
        now = int(time.time() * 1000)
        earliest = now - _MAX_REQUEST_AGE_MILLISECONDS
        latest = now + _MAX_REQUEST_CLOCK_SKEW_MILLISECONDS
        if not isinstance(timestamp, int) or isinstance(timestamp, bool):
            return None
        peer = escape_terminal_text(from_device)
        if not earliest <= timestamp <= latest:
            notify(f"Ignored an expired verification request from device {peer}")
            return None
        methods = content.get("methods")
        if not isinstance(methods, list) or SAS_METHOD not in methods:
            notify(f"Ignored a request from device {peer}: it does not offer SAS verification")
            return None
        olm = require_olm(client)
        olm.users_for_key_query.add(self._user_id)
        keys = await client.keys_query()
        if not isinstance(keys, KeysQueryResponse) or keys.failures:
            msg = "Matrix key query failed; cannot look up the requesting device"
            raise RuntimeError(msg)
        device = next(
            (d for d in olm.device_store.active_user_devices(self._user_id) if d.id == from_device),
            None,
        )
        if device is None:
            notify(f"Ignored a request from unknown device {peer}")
            return None
        response = await self._query_account_keys()
        if response.get("failures"):
            msg = "Matrix key query failed; cannot look up the account's master key"
            raise RuntimeError(msg)
        return SasVerification(
            user_id=self._user_id,
            device_id=self._device_id,
            device_key=olm.account.identity_keys["ed25519"],
            their_device_id=from_device,
            their_device_key=device.ed25519,
            transaction_id=transaction_id,
            master_key=self._published_master_key(response),
        )

    async def _verification_step(
        self,
        client: AsyncClient,
        verification: SasVerification,
        event_type: str,
        content: dict[str, Any],
        *,
        their_done: bool,
    ) -> None:
        if event_type == "m.key.verification.start":
            accept = verification.receive_start(content)
            await _send_verification(client, verification, "m.key.verification.accept", accept)
        elif event_type == "m.key.verification.key":
            key = verification.receive_key(content)
            await _send_verification(client, verification, "m.key.verification.key", key)
        elif event_type == "m.key.verification.mac":
            verification.receive_mac(content)
        elif event_type != "m.key.verification.done" or not verification.confirmed or their_done:
            raise VerificationCancelledError(*UNEXPECTED_MESSAGE)

    async def _wait_for_self_signature(self, client: AsyncClient, master_key: str | None) -> bool:
        if master_key is None:
            return False
        for check in range(_SIGNATURE_CHECKS):
            try:
                response = await self._query_account_keys()
            except (RuntimeError, ClientError, TimeoutError):
                # SAS succeeded even if the homeserver can't confirm cross-signing now.
                return False
            ssk = self._master_signed_self_signing_key(response, expected_master_key=master_key)
            if ssk is not None and self._is_cross_signed(client, self._device_from(response), ssk):
                return True
            if check + 1 < _SIGNATURE_CHECKS:
                await asyncio.sleep(_SIGNATURE_CHECK_INTERVAL_SECONDS)
        return False

    def _is_cross_signed(
        self, client: AsyncClient, device: dict[str, Any] | None, self_signing_key: str
    ) -> bool:
        return (
            device is not None
            and self._is_our_signed_device(client, device)
            and signature_is_valid(device, self._user_id, self_signing_key)
        )

    def _is_our_signed_device(self, client: AsyncClient, device: dict[str, Any]) -> bool:
        keys = _nested_dict(device, "keys")
        ours = require_olm(client).account.identity_keys
        ed25519_id = f"ed25519:{self._device_id}"
        return bool(
            device.get("user_id") == self._user_id
            and device.get("device_id") == self._device_id
            and keys is not None
            and keys.get(ed25519_id) == ours["ed25519"]
            and keys.get(f"curve25519:{self._device_id}") == ours["curve25519"]
            and signature_is_valid(device, self._user_id, ours["ed25519"], key_id=ed25519_id)
        )

    async def _default_secret_storage_key(self) -> tuple[str, dict[str, Any]]:
        default = await self._account_data("m.secret_storage.default_key")
        key_id = default.get("key") if isinstance(default, dict) else None
        if not isinstance(key_id, str) or not key_id:
            msg = "This account has no secret storage; set up recovery in another Matrix client"
            raise SecretStorageError(msg)
        description = await self._account_data(f"m.secret_storage.key.{key_id}")
        if not isinstance(description, dict):
            msg = "The default secret storage key is missing from the account"
            raise SecretStorageError(msg)
        return key_id, description

    async def _secret(self, name: str, key_id: str, key: bytes) -> str:
        stored = await self._account_data(name)
        encrypted = _nested_dict(stored, "encrypted", key_id)
        if encrypted is None:
            msg = f"Secret storage holds no {name} secret; set up cross-signing in another client"
            raise SecretStorageError(msg)
        return decrypt_secret(key, name, encrypted)

    async def _account_data(self, event_type: str) -> dict[str, Any] | None:
        user = quote_matrix_id(self._user_id, sigil="@", label="user ID")
        try:
            return await self._http.json(
                "GET", f"/_matrix/client/v3/user/{user}/account_data/{quote(event_type, safe='')}"
            )
        except MatrixHTTPError as exc:
            if exc.status_code == HTTPStatus.NOT_FOUND and exc.errcode == "M_NOT_FOUND":
                return None
            raise

    async def _query_account_keys(self) -> dict[str, Any]:
        return await self._http.json(
            "POST", "/_matrix/client/v3/keys/query", body={"device_keys": {self._user_id: []}}
        )

    async def _published_device(self, self_signing_id: str) -> dict[str, Any]:
        response = await self._query_account_keys()
        if self._master_signed_self_signing_key(response) != self_signing_id:
            msg = (
                "The self-signing key in secret storage is not the account's published one "
                "or is not signed by its master key"
            )
            raise SecretStorageError(msg)
        device = self._device_from(response)
        if device is None:
            msg = "The homeserver does not list this device's encryption keys"
            raise RuntimeError(msg)
        return device

    def _device_from(self, response: dict[str, Any]) -> dict[str, Any] | None:
        return _nested_dict(response, "device_keys", self._user_id, self._device_id)

    def _published_master_key(self, response: dict[str, Any]) -> str | None:
        master = _nested_dict(response, "master_keys", self._user_id)
        return _published_cross_signing_key(master, self._user_id, "master")

    def _master_signed_self_signing_key(
        self, response: dict[str, Any], *, expected_master_key: str | None = None
    ) -> str | None:
        master_key = self._published_master_key(response)
        if master_key is None or (
            expected_master_key is not None and master_key != expected_master_key
        ):
            return None
        ssk = _nested_dict(response, "self_signing_keys", self._user_id)
        if ssk is None:
            return None
        key = _published_cross_signing_key(ssk, self._user_id, "self_signing")
        return (
            key if key is not None and signature_is_valid(ssk, self._user_id, master_key) else None
        )


def _peer_cancellation_message(code: object) -> str:
    match code:
        case "m.timeout":
            return "The other device timed out the verification"
        case "m.mismatched_sas":
            return "The other device reported that the verification codes did not match"
        case "m.key_mismatch":
            return "The other device reported a key mismatch"
        case _:
            return "The other device cancelled the verification"


def _nested_dict(obj: Any, *path: str) -> dict[str, Any] | None:
    for name in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(name)
    return obj if isinstance(obj, dict) else None


def _published_cross_signing_key(
    obj: dict[str, Any] | None, user_id: str, usage: str
) -> str | None:
    if obj is None or obj.get("user_id") != user_id:
        return None
    usages = obj.get("usage")
    if not isinstance(usages, list) or usage not in usages:
        return None
    keys = _nested_dict(obj, "keys")
    if keys is None or len(keys) != 1:
        return None
    [(name, key)] = keys.items()
    return key if isinstance(key, str) and key and name == f"ed25519:{key}" else None


def _successful_transport_status(response: object) -> bool:
    # nio can parse a non-JSON error response as an empty success object.
    status = getattr(getattr(response, "transport_response", None), "status", None)
    return not isinstance(status, int) or HTTPStatus.OK <= status < HTTPStatus.MULTIPLE_CHOICES


async def _verification_sync(
    client: AsyncClient,
    since: str | None,
    *,
    catching_up: bool,
    confirm_task: asyncio.Task[bool] | None,
) -> SyncResponse | None:
    if confirm_task is not None and confirm_task.done():
        return None
    sync = sync_to_device(
        client,
        since,
        poll_milliseconds=0 if catching_up else _VERIFICATION_POLL_MILLISECONDS,
    )
    if confirm_task is None:
        response = await sync
    else:
        sync_task: asyncio.Task[object] = asyncio.create_task(sync)
        try:
            await asyncio.wait((sync_task, confirm_task), return_when=asyncio.FIRST_COMPLETED)
            if not sync_task.done():
                return None
            # If both completed, handle the received events first (including peer cancellation).
            response = sync_task.result()
        finally:
            interrupted = not sync_task.done()
            await _cancel_task(sync_task)
            if interrupted:
                # nio updates this before finishing sync. Do not inherit a discarded token.
                client.next_batch = since or ""
    if not isinstance(response, SyncResponse) or not _successful_transport_status(response):
        msg = "Matrix sync failed during the verification"
        raise RuntimeError(msg)
    return response


async def _confirm_code(
    confirm: Callable[[SasVerification], Awaitable[bool]], verification: SasVerification
) -> bool:
    return await confirm(verification)


async def _send_verification_progress(client: AsyncClient, attempt: _VerificationAttempt) -> None:
    verification = attempt.active
    if verification is None:
        return
    if attempt.confirm_task is not None and attempt.confirm_task.done():
        confirmed, attempt.confirm_task = attempt.confirm_task, None
        if not confirmed.result():
            raise VerificationCancelledError(*MISMATCHED_SAS)
        await _send_verification(
            client, verification, "m.key.verification.mac", verification.confirm()
        )
    if verification.finished and not attempt.done_sent:
        await _send_verification(
            client, verification, "m.key.verification.done", verification.done()
        )
        attempt.done_sent = True


async def _cancel_task(task: asyncio.Task[Any]) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def _send_verification(
    client: AsyncClient, verification: SasVerification, event_type: str, content: dict[str, Any]
) -> None:
    message = ToDeviceMessage(
        event_type, verification.user_id, verification.their_device_id, content
    )
    response = await client.to_device(message)
    if not isinstance(response, ToDeviceResponse) or not _successful_transport_status(response):
        msg = f"Could not send the {event_type} message"
        raise RuntimeError(msg)


async def _cancel_verification(
    client: AsyncClient, verification: SasVerification, *, code: str, reason: str
) -> None:
    with suppress(Exception):
        async with asyncio.timeout(_VERIFICATION_CANCEL_TIMEOUT_SECONDS):
            await _send_verification(
                client,
                verification,
                "m.key.verification.cancel",
                {"transaction_id": verification.transaction_id, "code": code, "reason": reason},
            )
