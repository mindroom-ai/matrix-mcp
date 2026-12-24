from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from matrix_mcp.config import MatrixMCPConfig
from matrix_mcp.matrix_events import MatrixEvents
from matrix_mcp.matrix_http import MatrixHTTP
from matrix_mcp.matrix_schedule import MatrixSchedule, resolve_send_at
from tests.test_matrix_events import ROOM, FakeCrypto, MatrixEndpoint

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

UNSTABLE = "/_matrix/client/unstable/org.matrix.msc4140"
SCHEDULE_PATH = f"{UNSTABLE}/rooms/{ROOM}/delayed_event/m.room.message/tx-1"
CAPABILITIES = "/_matrix/client/v3/capabilities"
DAY_MS = 86_400_000


def limits(**values: int) -> dict[str, Any]:
    return {"capabilities": {"org.matrix.msc4140.delayed_events": values}}


@pytest.fixture
async def matrix() -> AsyncIterator[tuple[MatrixSchedule, MatrixEndpoint]]:
    endpoint = MatrixEndpoint()
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", endpoint.handle)
    async with TestServer(app) as server:
        http = MatrixHTTP(
            MatrixMCPConfig(
                homeserver=str(server.make_url("/")),
                user_id="@alice:example.com",
                device_id="DEVICE",
                access_token="token",
            )
        )
        yield MatrixSchedule(http, MatrixEvents(http)), endpoint


@pytest.mark.parametrize(
    ("send_at", "timezone", "expected_utc"),
    [
        ("2027-01-15T09:00", "Asia/Seoul", "2027-01-15T00:00:00+00:00"),
        ("2027-01-15 09:00:30", "Asia/Kolkata", "2027-01-15T03:30:30+00:00"),
        # The same wall time means different instants across a DST change.
        ("2027-01-15T09:00", "America/New_York", "2027-01-15T14:00:00+00:00"),
        ("2027-07-15T09:00", "America/New_York", "2027-07-15T13:00:00+00:00"),
        ("2027-01-15T09:00", "Pacific/Kiritimati", "2027-01-14T19:00:00+00:00"),
        ("2027-01-15T09:00:00Z", None, "2027-01-15T09:00:00+00:00"),
        ("2027-01-15T09:00+09:00", None, "2027-01-15T00:00:00+00:00"),
        # An explicit offset picks one of the two 01:30s when clocks go back.
        ("2027-11-07T01:30-04:00", "America/New_York", "2027-11-07T05:30:00+00:00"),
        ("2027-11-07T01:30-05:00", "America/New_York", "2027-11-07T06:30:00+00:00"),
    ],
)
def test_send_at_resolves_to_one_instant(
    send_at: str, timezone: str | None, expected_utc: str
) -> None:
    assert resolve_send_at(send_at, timezone).astimezone(UTC).isoformat() == expected_utc


@pytest.mark.parametrize(
    ("send_at", "timezone", "message"),
    [
        ("2027-01-15T09:00", None, "timezone"),
        ("2027-01-15", "Asia/Seoul", "date and time"),
        ("tomorrow 9am", "Asia/Seoul", "date and time"),
        ("2027-02-30T09:00", "Asia/Seoul", "date and time"),
        ("2027-01-15T09:00", "KST", "IANA"),
        ("2027-07-15T09:00", "EST", "IANA"),
        ("2027-01-15T09:00", "../etc/passwd", "IANA"),
        ("2027-01-15T09:00", "America", "IANA"),
        ("2027-01-15T09:00Z", "Asia/Seoul", "offset"),
        ("2027-03-14T02:30", "America/New_York", "skipped"),
        ("2027-11-07T01:30", "America/New_York", "twice"),
    ],
)
def test_send_at_refuses_ambiguous_or_invalid_times(
    send_at: str, timezone: str | None, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        resolve_send_at(send_at, timezone)


async def test_schedule_sends_a_relative_delay_to_the_dedicated_endpoint(
    matrix: tuple[MatrixSchedule, MatrixEndpoint],
) -> None:
    schedule, endpoint = matrix
    endpoint.respond("GET", CAPABILITIES, limits(max_delay_ms=DAY_MS, max_scheduled=100))
    endpoint.respond("PUT", SCHEDULE_PATH, {"delay_id": "delay-1"})
    send_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()

    result = await schedule.message(
        ROOM,
        "**hello**",
        send_at=send_at,
        thread_id="$root",
        mentions=["@bob:example.com"],
        transaction_id="tx-1",
    )

    assert result.delay_id == "delay-1"
    assert result.body == "**hello**"
    assert result.thread_id == "$root"
    request = endpoint.requests[-1]
    # A query-parameter delay is ignored by servers without support, which send at once.
    assert request["path"] == SCHEDULE_PATH
    assert request["query"] == {}
    assert 3_590_000 < request["body"]["delay_ms"] <= 3_600_000
    content = request["body"]["content"]
    assert content["formatted_body"] == "<p><strong>hello</strong></p>"
    assert content["m.mentions"] == {"user_ids": ["@bob:example.com"]}
    assert content["m.relates_to"]["event_id"] == "$root"


async def test_schedule_measures_the_delay_again_after_a_rate_limit(
    matrix: tuple[MatrixSchedule, MatrixEndpoint],
) -> None:
    schedule, endpoint = matrix
    endpoint.respond("GET", CAPABILITIES, limits(max_delay_ms=DAY_MS, max_scheduled=100))
    limited = {"errcode": "M_LIMIT_EXCEEDED", "retry_after_ms": 300}
    endpoint.respond("PUT", SCHEDULE_PATH, limited, status=429)
    endpoint.respond("PUT", SCHEDULE_PATH, {"delay_id": "delay-1"})
    send_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()

    await schedule.message(ROOM, "hi", send_at=send_at, transaction_id="tx-1")

    first, second = (request["body"] for request in endpoint.requests[-2:])
    assert first["delay_ms"] - second["delay_ms"] >= 300
    assert first["content"] == second["content"]


async def test_schedule_gives_up_when_a_rate_limit_outlasts_the_send_time(
    matrix: tuple[MatrixSchedule, MatrixEndpoint],
) -> None:
    schedule, endpoint = matrix
    endpoint.respond("GET", CAPABILITIES, limits(max_delay_ms=DAY_MS, max_scheduled=100))
    limited = {"errcode": "M_LIMIT_EXCEEDED", "retry_after_ms": 1500}
    endpoint.respond("PUT", SCHEDULE_PATH, limited, status=429)
    endpoint.respond("PUT", SCHEDULE_PATH, {"delay_id": "delay-1"})
    send_at = (datetime.now(UTC) + timedelta(seconds=1)).isoformat()

    with pytest.raises(ValueError, match="in the past"):
        await schedule.message(ROOM, "hi", send_at=send_at, transaction_id="tx-1")

    assert [request["method"] for request in endpoint.requests].count("PUT") == 1


async def test_schedule_reports_local_and_utc_times(
    matrix: tuple[MatrixSchedule, MatrixEndpoint],
) -> None:
    schedule, endpoint = matrix
    endpoint.respond("GET", CAPABILITIES, limits())
    endpoint.respond("PUT", SCHEDULE_PATH, {"delay_id": "delay-1"})

    result = await schedule.message(
        ROOM, "hi", send_at="2099-01-15T09:00", timezone="Asia/Seoul", transaction_id="tx-1"
    )

    assert result.send_at == "2099-01-15T09:00:00+09:00"
    assert result.send_at_utc == "2099-01-15T00:00:00+00:00"


async def test_schedule_encrypts_for_encrypted_rooms(
    matrix: tuple[MatrixSchedule, MatrixEndpoint],
) -> None:
    schedule, endpoint = matrix
    crypto = FakeCrypto()
    schedule.events.crypto = crypto
    endpoint.respond(
        "GET",
        f"/_matrix/client/v3/rooms/{ROOM}/state/m.room.encryption",
        {"algorithm": "m.megolm.v1.aes-sha2"},
    )
    endpoint.respond("GET", CAPABILITIES, limits())
    endpoint.respond(
        "PUT",
        f"{UNSTABLE}/rooms/{ROOM}/delayed_event/m.room.encrypted/tx-1",
        {"delay_id": "delay-1"},
    )

    result = await schedule.message(
        ROOM, "secret", send_at="2099-01-15T09:00Z", transaction_id="tx-1"
    )

    assert result.encrypted is True
    assert [content["body"] for _, _, content in crypto.encrypted] == ["secret"]
    assert "secret" not in str(endpoint.requests[-1]["body"])


@pytest.mark.parametrize(
    ("capabilities", "send_at", "message"),
    [
        ({"capabilities": {}}, "2099-01-15T09:00Z", "does not support"),
        (limits(max_delay_ms=0, max_scheduled=0), "2099-01-15T09:00Z", "does not support"),
        (limits(max_delay_ms=DAY_MS), "2099-01-15T09:00Z", "at most 1 day, 0:00:00 ahead"),
        (limits(), "2001-01-15T09:00Z", "in the past"),
    ],
)
async def test_schedule_refuses_before_sending_anything(
    matrix: tuple[MatrixSchedule, MatrixEndpoint],
    capabilities: dict[str, Any],
    send_at: str,
    message: str,
) -> None:
    schedule, endpoint = matrix
    endpoint.respond("GET", CAPABILITIES, capabilities)

    with pytest.raises((RuntimeError, ValueError), match=message):
        await schedule.message(ROOM, "hi", send_at=send_at)

    assert all(request["method"] == "GET" for request in endpoint.requests)


@pytest.mark.parametrize(
    "timing",
    [
        {"delay": 60_000, "running_since": 1_800_000_000_000},
        {"delay_ms": 60_000, "delayed_since_ts": 1_800_000_000_000},
    ],
)
async def test_list_returns_only_messages_soonest_first(
    matrix: tuple[MatrixSchedule, MatrixEndpoint], timing: dict[str, int]
) -> None:
    schedule, endpoint = matrix
    later = {key: value * 2 if value == 60_000 else value for key, value in timing.items()}
    message = {"room_id": ROOM, "type": "m.room.message", "content": {"body": "hi"}}
    endpoint.respond(
        "GET",
        f"{UNSTABLE}/delayed_events",
        {
            "delayed_events": [
                {**message, **later, "delay_id": "later"},
                {**message, **timing, "delay_id": "sooner"},
                {
                    **message,
                    **timing,
                    "delay_id": "sealed",
                    "type": "m.room.encrypted",
                    "content": {"ciphertext": "sealed"},
                },
                # Calls schedule a "hang up" state event; it is not a message to cancel.
                {**message, **timing, "delay_id": "call", "type": "m.call.member", "state_key": ""},
            ]
        },
    )

    page = await schedule.pending(timezone="Asia/Seoul")

    assert [item.delay_id for item in page.messages] == ["sooner", "sealed", "later"]
    assert page.messages[0].send_at == "2027-01-15T17:01:00+09:00"
    assert page.messages[0].body == "hi"
    assert page.messages[1].body is None
    assert page.messages[1].encrypted is True


async def test_cancel_uses_the_cancel_action(
    matrix: tuple[MatrixSchedule, MatrixEndpoint],
) -> None:
    schedule, endpoint = matrix
    endpoint.respond("POST", f"{UNSTABLE}/delayed_events/delay-1/cancel", {})

    await schedule.cancel("delay-1")

    assert endpoint.requests[-1]["path"] == f"{UNSTABLE}/delayed_events/delay-1/cancel"


@pytest.mark.parametrize("status", [404, 409])
async def test_cancel_explains_a_message_that_is_no_longer_scheduled(
    matrix: tuple[MatrixSchedule, MatrixEndpoint], status: int
) -> None:
    schedule, endpoint = matrix
    endpoint.respond(
        "POST",
        f"{UNSTABLE}/delayed_events/delay-1/cancel",
        {"errcode": "M_NOT_FOUND"},
        status=status,
    )

    with pytest.raises(RuntimeError, match="already sent"):
        await schedule.cancel("delay-1")
