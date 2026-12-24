"""Scheduled messages, held and sent by the homeserver as delayed events (MSC4140)."""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from urllib.parse import quote
from uuid import uuid4
from zoneinfo import ZoneInfo, available_timezones

from pydantic import BaseModel, ConfigDict, Field

from matrix_mcp.matrix_formatting import build_text_message_content
from matrix_mcp.matrix_http import MatrixHTTPError, quote_matrix_id, quote_transaction_id

if TYPE_CHECKING:
    from datetime import tzinfo

    from matrix_mcp.matrix_events import MatrixEvents
    from matrix_mcp.matrix_http import MatrixHTTP

# Synapse serves only the unstable paths, and listing has no stable path yet (MSC4486).
# ponytail: switch to the stable paths once a homeserver drops the unstable ones.
_PREFIX = "/_matrix/client/unstable/org.matrix.msc4140"
_CAPABILITIES = ("m.delayed_events", "org.matrix.msc4140.delayed_events")
_LOCAL_TIME = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
_MESSAGE_TYPES = frozenset({"m.room.message", "m.room.encrypted"})


class ScheduledMessage(BaseModel):
    model_config = ConfigDict(frozen=True)

    delay_id: str = Field(description="Pass to matrix_cancel_scheduled_message to cancel.")
    room_id: str
    send_at: str = Field(description="When it will be sent, in the requested timezone.")
    send_at_utc: str
    body: str | None = Field(default=None, description="Null in a list when encrypted.")
    thread_id: str | None = None
    encrypted: bool = False


class ScheduledMessages(BaseModel):
    model_config = ConfigDict(frozen=True)

    messages: list[ScheduledMessage]


class MatrixSchedule:
    def __init__(self, http: MatrixHTTP, events: MatrixEvents) -> None:
        self.http = http
        self.events = events

    async def message(  # noqa: PLR0913 - Message content plus its send time.
        self,
        room_id: str,
        body: str,
        *,
        send_at: str,
        timezone: str | None = None,
        thread_id: str | None = None,
        mentions: list[str] | None = None,
        transaction_id: str | None = None,
    ) -> ScheduledMessage:
        """Hand a message to the homeserver, which sends it at the given time."""
        room = quote_matrix_id(room_id, sigil="!", label="room ID")
        if thread_id is not None:
            quote_matrix_id(thread_id, sigil="$", label="thread ID")
        if not body.strip():
            msg = "Matrix message body must not be empty"
            raise ValueError(msg)
        transaction = quote_transaction_id(transaction_id or uuid4().hex)
        due = resolve_send_at(send_at, timezone)
        _delay_ms(due)
        await self._require_allowed(due)
        relates_to = (
            {"rel_type": "m.thread", "event_id": thread_id, "is_falling_back": False}
            if thread_id
            else None
        )
        event_type, content = await self.events.seal(
            room_id,
            "m.room.message",
            build_text_message_content(body, mentions=mentions, relates_to=relates_to),
        )
        # The dedicated endpoint, never the older `?delay=` query on /send: a server that
        # does not know that query ignores it and posts the message immediately.
        try:
            payload = await self.http.json(
                "PUT",
                f"{_PREFIX}/rooms/{room}/delayed_event/{event_type}/{transaction}",
                # Measured per attempt, so encrypting or a rate limit does not make it late.
                body=lambda: {"delay_ms": _delay_ms(due), "content": content},
            )
        except MatrixHTTPError as exc:
            if exc.status_code != HTTPStatus.TOO_MANY_REQUESTS:
                raise
            msg = (
                "The homeserver refused another scheduled message: too many are waiting, "
                f"or requests are too fast ({exc})"
            )
            raise RuntimeError(msg) from exc
        return ScheduledMessage(
            delay_id=_required(payload, "delay_id", str),
            room_id=room_id,
            send_at=due.isoformat(),
            send_at_utc=due.astimezone(UTC).isoformat(),
            body=body,
            thread_id=thread_id,
            encrypted=event_type == "m.room.encrypted",
        )

    async def pending(self, *, timezone: str | None = None) -> ScheduledMessages:
        """List messages still waiting to be sent, soonest first."""
        zone = UTC if timezone is None else _zone(timezone)
        payload = await self.http.json("GET", f"{_PREFIX}/delayed_events")
        waiting = _required(payload, "delayed_events", list)
        messages = [
            _scheduled(raw, zone)
            for raw in waiting
            if isinstance(raw, dict) and raw.get("type") in _MESSAGE_TYPES
        ]
        return ScheduledMessages(messages=sorted(messages, key=lambda item: item.send_at_utc))

    async def cancel(self, delay_id: str) -> None:
        try:
            await self.http.json(
                "POST", f"{_PREFIX}/delayed_events/{quote(delay_id, safe='')}/cancel", body={}
            )
        except MatrixHTTPError as exc:
            if exc.status_code not in {HTTPStatus.NOT_FOUND, HTTPStatus.CONFLICT}:
                raise
            msg = "No such scheduled message: it was already sent or canceled, or never existed"
            raise RuntimeError(msg) from exc

    async def _require_allowed(self, due: datetime) -> None:
        payload = await self.http.json("GET", "/_matrix/client/v3/capabilities")
        capabilities = _required(payload, "capabilities", dict)
        limits = next(
            (value for name in _CAPABILITIES if isinstance(value := capabilities.get(name), dict)),
            None,
        )
        if limits is None or 0 in (limits.get("max_delay_ms"), limits.get("max_scheduled")):
            msg = "This homeserver does not support scheduled messages (MSC4140 delayed events)"
            raise RuntimeError(msg)
        maximum = limits.get("max_delay_ms")
        if isinstance(maximum, int) and _delay_ms(due) > maximum:
            msg = (
                "This homeserver schedules messages at most "
                f"{timedelta(milliseconds=maximum)} ahead; its administrator can raise the limit"
            )
            raise ValueError(msg)


def resolve_send_at(send_at: str, timezone: str | None) -> datetime:
    """Resolve a wall-clock time to exactly one instant, refusing to guess."""
    try:
        if _LOCAL_TIME.match(send_at) is None:
            raise ValueError  # noqa: TRY301 - Same message as a failed parse.
        parsed = datetime.fromisoformat(send_at)
    except ValueError:
        msg = "send_at must be an ISO 8601 date and time, such as 2027-01-15T09:00"
        raise ValueError(msg) from None
    if timezone is None:
        if parsed.tzinfo is None:
            msg = (
                "send_at has no UTC offset, so timezone is required: "
                "pass an IANA name such as Asia/Seoul"
            )
            raise ValueError(msg)
        return parsed
    zone = _zone(timezone)
    if parsed.tzinfo is not None:
        local = parsed.astimezone(zone)
        if local.utcoffset() != parsed.utcoffset():
            msg = (
                f"The offset in send_at is not the offset of {timezone} at that time "
                f"({local.isoformat()}); drop the offset or the timezone"
            )
            raise ValueError(msg)
        return local
    first, second = (parsed.replace(tzinfo=zone, fold=fold) for fold in (0, 1))
    before, after = first.utcoffset(), second.utcoffset()
    if before is not None and after is not None and before != after:
        if before < after:
            msg = f"{send_at} does not exist in {timezone}: clocks are skipped past it"
        else:
            msg = (
                f"{send_at} happens twice in {timezone} because clocks go back; "
                f"pass {first.isoformat()} or {second.isoformat()}"
            )
        raise ValueError(msg)
    return first


def _zone(name: str) -> ZoneInfo:
    # Checking the list first also keeps odd names away from file system lookups.
    # Names without a slash, such as EST, are mostly fixed offsets that ignore daylight saving.
    if name not in available_timezones() or ("/" not in name and name != "UTC"):
        msg = (
            f"Unknown timezone {name!r}: use an IANA name such as Asia/Seoul or "
            "America/New_York, not an abbreviation"
        )
        raise ValueError(msg)
    return ZoneInfo(name)


def _delay_ms(due: datetime) -> int:
    delay = math.ceil((due - datetime.now(UTC)) / timedelta(milliseconds=1))
    if delay <= 0:
        msg = f"send_at is in the past: {due.isoformat()}"
        raise ValueError(msg)
    return delay


def _scheduled(raw: dict[str, Any], zone: tzinfo) -> ScheduledMessage:
    # Listing predates the merged proposal, so field names differ between servers.
    since = _required(
        raw, "delayed_since_ts" if "delayed_since_ts" in raw else "running_since", int
    )
    delay = _required(raw, "delay_ms" if "delay_ms" in raw else "delay", int)
    due = datetime.fromtimestamp((since + delay) / 1000, UTC)
    content = _required(raw, "content", dict)
    body = content.get("body")
    relation = content.get("m.relates_to")
    thread_id = (
        relation.get("event_id")
        if isinstance(relation, dict) and relation.get("rel_type") == "m.thread"
        else None
    )
    return ScheduledMessage(
        delay_id=_required(raw, "delay_id", str),
        room_id=_required(raw, "room_id", str),
        send_at=due.astimezone(zone).isoformat(timespec="seconds"),
        send_at_utc=due.isoformat(timespec="seconds"),
        body=body if isinstance(body, str) else None,
        thread_id=thread_id if isinstance(thread_id, str) else None,
        encrypted=raw.get("type") == "m.room.encrypted",
    )


def _required[T](payload: dict[str, Any], key: str, kind: type[T]) -> T:
    value = payload.get(key)
    if not isinstance(value, kind):
        msg = f"Matrix delayed events response has an invalid {key}"
        raise RuntimeError(msg)  # noqa: TRY004 - Invalid upstream response.
    return value
