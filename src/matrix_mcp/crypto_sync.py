"""Shared transport and key maintenance for to-device sync consumers."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from aiohttp import ClientError, ClientResponse
from nio import AsyncClient, KeysUploadResponse, SyncResponse

from matrix_mcp.matrix_http import uncached_sync_filter

if TYPE_CHECKING:
    from nio.crypto import Olm

_LOGGER = logging.getLogger(__name__)
_CATCH_UP_POLL_MILLISECONDS = 1

# Only to-device messages (room keys) and key counts are needed from /sync.
_CATCH_UP_FILTER: dict[str, Any] = {
    "presence": {"types": []},
    "account_data": {"types": []},
    "room": {"rooms": []},
}


class E2EEUnavailableError(RuntimeError):
    """The local device cannot use end-to-end encryption right now."""


async def sync_to_device(
    client: AsyncClient, since: str | None, *, poll_milliseconds: int = 0
) -> object:
    # matrix-nio drops timeout=0, so use full_state=True to skip the default
    # long poll on initial catch-up. With since, full_state=True makes Synapse
    # scan all joined rooms even with an empty room filter. Use full_state=False
    # and timeout=1 instead; homeservers with a higher minimum may clamp it.
    catch_up = poll_milliseconds == 0
    if catch_up and since:
        poll_milliseconds = _CATCH_UP_POLL_MILLISECONDS
    response: object = await client.sync(
        timeout=poll_milliseconds,
        since=since,
        sync_filter=uncached_sync_filter(_CATCH_UP_FILTER),
        full_state=catch_up and not since,
        set_presence="offline",
    )
    return response


async def has_wire_to_device_events(client: AsyncClient, response: SyncResponse) -> bool:
    """A catch-up batch is drained only when the homeserver sends no to-device events."""
    if response.to_device_events:
        return True
    transport = response.transport_response
    if not isinstance(transport, ClientResponse):
        return False
    # nio can filter every event in a nonempty batch; more events may still be queued.
    # Read the already-buffered body without issuing another request.
    body = await client.parse_body(transport)
    to_device = body.get("to_device")
    events = to_device.get("events") if isinstance(to_device, dict) else None
    return isinstance(events, list) and bool(events)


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
