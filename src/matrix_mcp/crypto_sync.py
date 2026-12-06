"""Shared transport and key maintenance for to-device sync consumers."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from aiohttp import ClientError
from nio import AsyncClient, KeysUploadResponse

from matrix_mcp.matrix_http import uncached_sync_filter

if TYPE_CHECKING:
    from nio.crypto import Olm

_LOGGER = logging.getLogger(__name__)

# Only to-device messages (room keys) and key counts are needed from /sync.
_CATCH_UP_FILTER: dict[str, Any] = {
    "presence": {"types": []},
    "account_data": {"types": []},
    "room": {"rooms": []},
}


class E2EEUnavailableError(RuntimeError):
    """The local device cannot use end-to-end encryption right now."""


async def sync_to_device(
    client: AsyncClient, since: str | None, *, poll_milliseconds: int, full_state: bool
) -> object:
    response: object = await client.sync(
        timeout=poll_milliseconds,
        since=since,
        sync_filter=uncached_sync_filter(_CATCH_UP_FILTER),
        full_state=full_state,
        set_presence="offline",
    )
    return response


async def upload_keys(client: AsyncClient) -> None:
    if not client.should_upload_keys:
        return
    response = await client.keys_upload()
    if not isinstance(response, KeysUploadResponse):
        msg = f"Matrix key upload failed: {response}"
        raise E2EEUnavailableError(msg)


async def send_queued_to_device(client: AsyncClient) -> None:
    """Send the Olm session repairs nio queues for broken sessions, best effort.

    Repairs need the sender's device keys, so only devices this store already knows can
    be repaired, and a failed repair is retried only if that device sends again.
    """
    try:
        if client.should_claim_keys:
            await client.keys_claim(client.get_users_for_key_claiming())
        await client.send_to_device_messages()
    except (ClientError, TimeoutError):
        _LOGGER.info("Could not send queued Olm session repairs")


def require_olm(client: AsyncClient) -> Olm:
    if client.olm is None:
        msg = "End-to-end encryption support is not installed"
        raise E2EEUnavailableError(msg)
    return client.olm
