from __future__ import annotations

from typing import TYPE_CHECKING, Any, BinaryIO, ClassVar, cast

import pytest
from anyio import Path as AsyncPath
from nio import (
    AsyncClientConfig,
    Event,
    JoinedRoomsResponse,
    MessageDirection,
    RoomGetEventResponse,
    RoomGetStateEventResponse,
    RoomMessagesResponse,
    RoomMessageText,
    RoomSendResponse,
    UploadResponse,
)
from nio.api import RelationshipType

from matrix_mcp.config import MatrixMCPConfig
from matrix_mcp.e2ee import DecryptedEvent
from matrix_mcp.id_state import MatrixIdStore
from matrix_mcp.matrix_client import MatrixAPIClient, MatrixEvent, MatrixRoom, NioMatrixDriver
from matrix_mcp.matrix_events import HistoryPage, MatrixEvents, MediaMetadata, TimelineEvent

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path

    from matrix_mcp.matrix_client import MatrixDriver


class FakeDriver:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str | None, list[str] | None]] = []
        self.files: list[tuple[str, str, str | None, str | None, str | None]] = []
        self.captions: list[str | None] = []
        self.room_member_calls = 0

    async def whoami(self) -> dict[str, str | None]:
        return {"user_id": "@alice:example.com", "device_id": "CLAUDECODE"}

    async def list_rooms(self) -> list[MatrixRoom]:
        return [MatrixRoom(room_id="!room:example.com", name="Mind")]

    async def read_room_recent(self, room_id: str, *, limit: int = 20) -> list[MatrixEvent]:
        assert room_id == "!room:example.com"
        assert limit == 10
        return [
            MatrixEvent(
                event_id="$event1",
                sender="@alice:example.com",
                timestamp_ms=123,
                body="hello",
                thread_id=None,
            ),
        ]

    async def read_thread(
        self, room_id: str, thread_id: str, *, limit: int = 50
    ) -> list[MatrixEvent]:
        assert room_id == "!room:example.com"
        assert thread_id == "$root"
        assert limit == 25
        return [
            MatrixEvent(
                event_id="$root",
                sender="@alice:example.com",
                timestamp_ms=100,
                body="root",
                thread_id=None,
            ),
            MatrixEvent(
                event_id="$reply",
                sender="@bob:example.com",
                timestamp_ms=200,
                body="reply",
                thread_id="$root",
            ),
        ]

    async def send_message(
        self,
        room_id: str,
        body: str,
        *,
        thread_id: str | None = None,
        mentions: list[str] | None = None,
    ) -> str:
        self.sent.append((room_id, body, thread_id, mentions))
        return "$sent"

    async def send_file(  # noqa: PLR0913 - Matrix attachment metadata.
        self,
        room_id: str,
        file_path: str,
        *,
        thread_id: str | None = None,
        filename: str | None = None,
        content_type: str | None = None,
        caption: str | None = None,
    ) -> str:
        self.files.append((room_id, file_path, thread_id, filename, content_type))
        self.captions.append(caption)
        return "$file"


def text_event(
    event_id: str,
    *,
    sender: str = "@alice:example.com",
    timestamp_ms: int = 123,
    body: str = "hello",
    thread_id: str | None = None,
) -> RoomMessageText:
    content: dict[str, object] = {"body": body, "msgtype": "m.text"}
    if thread_id is not None:
        content["m.relates_to"] = {"rel_type": "m.thread", "event_id": thread_id}
    return RoomMessageText(
        {
            "event_id": event_id,
            "sender": sender,
            "origin_server_ts": timestamp_ms,
            "type": "m.room.message",
            "content": content,
        },
        body,
        None,
        None,
    )


def edit_event(
    event_id: str,
    *,
    replaces: str,
    sender: str = "@alice:example.com",
    timestamp_ms: int = 123,
    body: str = "edited",
) -> RoomMessageText:
    return RoomMessageText(
        {
            "event_id": event_id,
            "sender": sender,
            "origin_server_ts": timestamp_ms,
            "type": "m.room.message",
            "content": {
                "body": f"* {body}",
                "msgtype": "m.text",
                "m.new_content": {"body": body, "msgtype": "m.text"},
                "m.relates_to": {"rel_type": "m.replace", "event_id": replaces},
            },
        },
        f"* {body}",
        None,
        None,
    )


def record_sends(
    driver: NioMatrixDriver,
    monkeypatch: pytest.MonkeyPatch,
    *,
    encrypted: bool = False,
) -> list[tuple[str, str, dict[str, Any]]]:
    """Capture the driver's room sends instead of performing HTTP requests."""
    sends: list[tuple[str, str, dict[str, Any]]] = []

    async def room_is_encrypted(room_id: str) -> bool:
        del room_id
        return encrypted

    async def send(
        room_id: str,
        event_type: str,
        content: dict[str, Any],
        *,
        transaction_id: str | None = None,
    ) -> str:
        del transaction_id
        sends.append((room_id, event_type, content))
        return f"$sent{len(sends)}"

    monkeypatch.setattr(driver.http, "room_is_encrypted", room_is_encrypted)
    monkeypatch.setattr(driver.events, "send", send)
    return sends


class FakeCrypto:
    instances: ClassVar[list[FakeCrypto]] = []

    def __init__(self, config: MatrixMCPConfig) -> None:
        self.config = config
        self.closed = False
        FakeCrypto.instances.append(self)

    async def decrypt(self, room_id: str, raw: dict[str, Any]) -> DecryptedEvent:
        del room_id
        plaintext = raw["content"].get("ciphertext")
        if plaintext is None:
            return DecryptedEvent(raw, "missing room key")
        content = {"msgtype": "m.text", "body": plaintext, **raw["content"]}
        del content["ciphertext"]
        return DecryptedEvent({**raw, "type": "m.room.message", "content": content})

    async def encrypt(
        self, room_id: str, event_type: str, content: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        raise AssertionError((room_id, event_type, content))

    async def aclose(self) -> None:
        self.closed = True


def sealed_reply(event_id: str, body: str | None, *, timestamp_ms: int) -> dict[str, Any]:
    content: dict[str, Any] = {
        "algorithm": "m.megolm.v1.aes-sha2",
        "m.relates_to": {"rel_type": "m.thread", "event_id": "$root"},
    }
    if body is not None:
        content["ciphertext"] = body
    return {
        "event_id": event_id,
        "sender": "@bob:example.com",
        "origin_server_ts": timestamp_ms,
        "type": "m.room.encrypted",
        "content": content,
    }


class FakeNioClient:
    instances: ClassVar[list[FakeNioClient]] = []

    def __init__(
        self,
        homeserver: str,
        user_id: str,
        *,
        config: AsyncClientConfig,
        ssl: object | None = None,
    ) -> None:
        del ssl
        self.homeserver = homeserver
        self.user_id = user_id
        self.config = config
        self.restore_login_call: dict[str, str] | None = None
        self.room_messages_call: dict[str, object] | None = None
        self.relations_call: dict[str, object] | None = None
        self.thread_events: list[object] = [
            text_event(
                "$reply",
                sender="@bob:example.com",
                timestamp_ms=200,
                body="reply",
                thread_id="$root",
            )
        ]
        self.root_event: object = text_event("$root", timestamp_ms=100, body="root")
        self.replacement_events: dict[str, list[RoomMessageText]] = {}
        self.replacement_calls: list[dict[str, object]] = []
        self.room_send_calls: list[tuple[str, str, dict[str, object]]] = []
        self.upload_call: dict[str, object] | None = None
        self.closed = False
        FakeNioClient.instances.append(self)

    def restore_login(self, *, user_id: str, device_id: str, access_token: str) -> None:
        self.restore_login_call = {
            "user_id": user_id,
            "device_id": device_id,
            "access_token": access_token,
        }

    async def joined_rooms(self) -> JoinedRoomsResponse:
        return JoinedRoomsResponse(["!room:example.com"])

    async def room_get_state_event(
        self, room_id: str, event_type: str
    ) -> RoomGetStateEventResponse:
        assert room_id == "!room:example.com"
        assert event_type == "m.room.name"
        return RoomGetStateEventResponse(
            {"name": "General"},
            "m.room.name",
            "",
            room_id,
        )

    async def room_messages(
        self,
        room_id: str,
        *,
        direction: MessageDirection,
        limit: int,
    ) -> RoomMessagesResponse:
        self.room_messages_call = {
            "room_id": room_id,
            "direction": direction,
            "limit": limit,
        }
        return RoomMessagesResponse(
            room_id,
            [text_event("$event", body="recent"), cast("Any", object())],
            "start",
            "end",
        )

    async def room_get_event(self, room_id: str, event_id: str) -> RoomGetEventResponse:
        assert room_id == "!room:example.com"
        assert event_id == "$root"
        response = RoomGetEventResponse()
        response.event = cast("Any", self.root_event)
        return response

    async def room_get_event_relations(
        self,
        room_id: str,
        event_id: str,
        **kwargs: object,
    ) -> AsyncIterator[object]:
        call = {"room_id": room_id, "event_id": event_id, **kwargs}
        if kwargs.get("rel_type") == RelationshipType.replacement:
            self.replacement_calls.append(call)
            replacements = self.replacement_events.get(event_id, [])
            if kwargs.get("direction") == MessageDirection.back:
                replacements = list(reversed(replacements))
            for event in replacements:
                yield event
            return

        self.relations_call = call
        thread_events = self.thread_events
        if kwargs.get("direction") == MessageDirection.back:
            thread_events = list(reversed(thread_events))
        for event in thread_events:
            yield event

    async def room_send(
        self, room_id: str, event_type: str, content: dict[str, object]
    ) -> RoomSendResponse:
        self.room_send_calls.append((room_id, event_type, content))
        return RoomSendResponse(f"$sent{len(self.room_send_calls)}", room_id)

    async def upload(
        self,
        file: object,
        *,
        content_type: str,
        filename: str | None,
        filesize: int,
        encrypt: bool = False,
    ) -> tuple[UploadResponse, dict[str, Any] | None]:
        if callable(file):
            provider = cast("Callable[[int, int], str]", file)
            content = await AsyncPath(provider(0, 0)).read_bytes()
        else:
            content = cast("BinaryIO", file).read()
        self.upload_call = {
            "content": content,
            "content_type": content_type,
            "filename": filename,
            "filesize": filesize,
            "encrypt": encrypt,
        }
        keys = {"v": "v2", "key": {"k": "secret-key"}, "iv": "iv", "hashes": {"sha256": "hash"}}
        return UploadResponse("mxc://example.com/report"), keys if encrypt else None

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_nio_driver_uses_matrix_client_for_room_and_message_operations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeNioClient.instances.clear()
    monkeypatch.setattr("matrix_mcp.matrix_client.AsyncClient", FakeNioClient)
    path = tmp_path / "report.txt"
    path.write_text("hello", encoding="utf-8")

    driver = NioMatrixDriver(
        MatrixMCPConfig(
            homeserver="https://matrix.example.com/",
            user_id="@alice:example.com",
            device_id="TESTDEVICE",
            access_token="test-token",
            http_headers={"X-Access": "secret"},
        )
    )
    nio_client = FakeNioClient.instances[0]
    sends = record_sends(driver, monkeypatch)

    assert nio_client.homeserver == "https://matrix.example.com"
    assert nio_client.user_id == "@alice:example.com"
    assert nio_client.config.custom_headers == {"X-Access": "secret"}
    assert nio_client.restore_login_call == {
        "user_id": "@alice:example.com",
        "device_id": "TESTDEVICE",
        "access_token": "test-token",
    }
    assert await driver.whoami() == {
        "user_id": "@alice:example.com",
        "device_id": "TESTDEVICE",
    }
    assert await driver.list_rooms() == [MatrixRoom(room_id="!room:example.com", name="General")]

    recent = await driver.read_room_recent("!room:example.com", limit=500)
    assert recent == [
        MatrixEvent(
            event_id="$event",
            sender="@alice:example.com",
            timestamp_ms=123,
            msgtype="m.text",
            body="recent",
            thread_id=None,
        )
    ]
    assert nio_client.room_messages_call == {
        "room_id": "!room:example.com",
        "direction": MessageDirection.back,
        "limit": 100,
    }

    thread = await driver.read_thread("!room:example.com", "$root", limit=500)
    assert thread == [
        MatrixEvent(
            event_id="$root",
            sender="@alice:example.com",
            timestamp_ms=100,
            msgtype="m.text",
            body="root",
            thread_id=None,
        ),
        MatrixEvent(
            event_id="$reply",
            sender="@bob:example.com",
            timestamp_ms=200,
            msgtype="m.text",
            body="reply",
            thread_id="$root",
        ),
    ]
    assert nio_client.relations_call == {
        "room_id": "!room:example.com",
        "event_id": "$root",
        "rel_type": RelationshipType.thread,
        "direction": MessageDirection.back,
        "limit": 100,
    }

    sent_id = await driver.send_message("!room:example.com", "hi", thread_id="$root")
    assert sent_id == "$sent1"
    assert sends[-1] == (
        "!room:example.com",
        "m.room.message",
        {
            "body": "hi",
            "msgtype": "m.text",
            "m.relates_to": {
                "event_id": "$root",
                "is_falling_back": False,
                "rel_type": "m.thread",
            },
        },
    )

    mentioned_id = await driver.send_message(
        "!room:example.com",
        "hello",
        thread_id="$root",
        mentions=["@alice:example.com", "@helper:example.com"],
    )
    assert mentioned_id == "$sent2"
    mentioned: dict[str, Any] = sends[-1][2]
    assert mentioned["m.mentions"] == {"user_ids": ["@alice:example.com", "@helper:example.com"]}
    assert mentioned["m.relates_to"]["rel_type"] == "m.thread"
    assert mentioned["m.relates_to"]["event_id"] == "$root"

    file_event_id = await driver.send_file("!room:example.com", str(path), thread_id="$root")
    assert file_event_id == "$sent3"
    assert nio_client.upload_call == {
        "content": b"hello",
        "content_type": "text/plain",
        "filename": "report.txt",
        "filesize": 5,
        "encrypt": False,
    }
    assert sends[-1] == (
        "!room:example.com",
        "m.room.message",
        {
            "body": "report.txt",
            "filename": "report.txt",
            "info": {"mimetype": "text/plain", "size": 5},
            "msgtype": "m.file",
            "url": "mxc://example.com/report",
            "m.relates_to": {
                "event_id": "$root",
                "is_falling_back": False,
                "rel_type": "m.thread",
            },
        },
    )

    await driver.aclose()
    assert nio_client.closed is True


@pytest.mark.asyncio
async def test_nio_driver_applies_latest_thread_message_edits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeNioClient.instances.clear()
    monkeypatch.setattr("matrix_mcp.matrix_client.AsyncClient", FakeNioClient)

    driver = NioMatrixDriver(
        MatrixMCPConfig(
            homeserver="https://matrix.example.com/",
            user_id="@alice:example.com",
            device_id="TESTDEVICE",
            access_token="test-token",
        )
    )
    nio_client = FakeNioClient.instances[0]
    nio_client.replacement_events = {
        "$root": [
            edit_event("$root-edit-1", replaces="$root", timestamp_ms=150, body="root draft"),
            edit_event("$root-edit-2", replaces="$root", timestamp_ms=250, body="root final"),
        ],
        "$reply": [
            edit_event(
                "$reply-edit",
                replaces="$reply",
                sender="@bob:example.com",
                timestamp_ms=300,
                body="reply final",
            )
        ],
    }

    thread = await driver.read_thread("!room:example.com", "$root", limit=25)

    assert thread == [
        MatrixEvent(
            event_id="$root",
            sender="@alice:example.com",
            timestamp_ms=100,
            msgtype="m.text",
            body="root final",
            thread_id=None,
            edited=True,
        ),
        MatrixEvent(
            event_id="$reply",
            sender="@bob:example.com",
            timestamp_ms=200,
            msgtype="m.text",
            body="reply final",
            thread_id="$root",
            edited=True,
        ),
    ]
    assert nio_client.replacement_calls == [
        {
            "room_id": "!room:example.com",
            "event_id": "$root",
            "rel_type": RelationshipType.replacement,
            "direction": MessageDirection.back,
            "limit": 25,
        },
        {
            "room_id": "!room:example.com",
            "event_id": "$reply",
            "rel_type": RelationshipType.replacement,
            "direction": MessageDirection.back,
            "limit": 25,
        },
    ]


@pytest.mark.asyncio
async def test_nio_driver_uses_newest_edit_when_replacement_scan_is_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeNioClient.instances.clear()
    monkeypatch.setattr("matrix_mcp.matrix_client.AsyncClient", FakeNioClient)
    driver = NioMatrixDriver(
        MatrixMCPConfig(
            homeserver="https://matrix.example.com",
            user_id="@alice:example.com",
            device_id="TESTDEVICE",
            access_token="test-token",
        )
    )
    FakeNioClient.instances[0].replacement_events["$root"] = [
        edit_event("$old", replaces="$root", timestamp_ms=150, body="old edit"),
        edit_event("$latest", replaces="$root", timestamp_ms=250, body="latest edit"),
    ]

    events = await driver.read_thread("!room:example.com", "$root", limit=1)

    assert events[0].body == "latest edit"
    assert events[0].edited is True


@pytest.mark.asyncio
async def test_nio_driver_orders_bounded_edits_by_timestamp_then_event_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeNioClient.instances.clear()
    monkeypatch.setattr("matrix_mcp.matrix_client.AsyncClient", FakeNioClient)
    driver = NioMatrixDriver(
        MatrixMCPConfig(
            homeserver="https://matrix.example.com",
            user_id="@alice:example.com",
            device_id="TESTDEVICE",
            access_token="test-token",
        )
    )
    FakeNioClient.instances[0].replacement_events["$root"] = [
        edit_event("$tie-z", replaces="$root", timestamp_ms=300, body="latest tie"),
        edit_event("$tie-a", replaces="$root", timestamp_ms=300, body="earlier tie"),
        edit_event("$topology-first", replaces="$root", timestamp_ms=200, body="topology first"),
    ]

    events = await driver.read_thread("!room:example.com", "$root", limit=3)

    assert events[0].body == "latest tie"
    assert events[0].edited is True


def parsed_message_event(  # noqa: PLR0913 - Raw event fixture builder.
    event_id: str,
    *,
    timestamp_ms: int,
    msgtype: str,
    body: str,
    content_update: dict[str, Any] | None = None,
    unsigned: dict[str, Any] | None = None,
) -> object:
    content: dict[str, Any] = {
        "msgtype": msgtype,
        "body": body,
        "m.relates_to": {
            "rel_type": "m.thread",
            "event_id": "$root",
            "is_falling_back": False,
        },
        **(content_update or {}),
    }
    raw: dict[str, Any] = {
        "event_id": event_id,
        "sender": "@bob:example.com",
        "origin_server_ts": timestamp_ms,
        "type": "m.room.message",
        "content": content,
    }
    if unsigned is not None:
        raw["unsigned"] = unsigned
    return Event.parse_event(raw)


@pytest.mark.asyncio
async def test_nio_thread_keeps_nontext_and_redacted_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeNioClient.instances.clear()
    monkeypatch.setattr("matrix_mcp.matrix_client.AsyncClient", FakeNioClient)
    driver = NioMatrixDriver(
        MatrixMCPConfig(
            homeserver="https://matrix.example.com",
            user_id="@alice:example.com",
            device_id="TESTDEVICE",
            access_token="test-token",
        )
    )
    nio_client = FakeNioClient.instances[0]
    nio_client.thread_events = [
        parsed_message_event(
            "$image",
            timestamp_ms=200,
            msgtype="m.image",
            body="image.png",
            content_update={
                "url": "mxc://example.com/image",
                "info": {"mimetype": "image/png", "size": 6, "w": 10, "h": 20},
            },
        ),
        parsed_message_event(
            "$notice",
            timestamp_ms=210,
            msgtype="m.notice",
            body="notice",
        ),
        parsed_message_event(
            "$emote",
            timestamp_ms=220,
            msgtype="m.emote",
            body="waves",
        ),
        Event.parse_event(
            {
                "event_id": "$redacted",
                "sender": "@bob:example.com",
                "origin_server_ts": 230,
                "type": "m.room.message",
                "content": {},
                "unsigned": {
                    "redacted_because": {
                        "event_id": "$redaction",
                        "sender": "@bob:example.com",
                        "origin_server_ts": 240,
                        "type": "m.room.redaction",
                        "content": {},
                        "redacts": "$redacted",
                    }
                },
            }
        ),
    ]

    events = await driver.read_thread("!room:example.com", "$root", limit=4)

    assert [event.event_id for event in events] == [
        "$root",
        "$image",
        "$notice",
        "$emote",
        "$redacted",
    ]
    assert events[1].media == MediaMetadata(
        url="mxc://example.com/image",
        filename="image.png",
        mimetype="image/png",
        size=6,
        width=10,
        height=20,
    )
    assert events[1].thread_id == "$root"
    assert events[2].msgtype == "m.notice"
    assert events[3].msgtype == "m.emote"
    assert events[4].body is None
    assert events[4].redacted is True
    assert events[4].thread_id == "$root"


@pytest.mark.asyncio
async def test_nio_thread_limit_keeps_the_most_recent_media_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeNioClient.instances.clear()
    monkeypatch.setattr("matrix_mcp.matrix_client.AsyncClient", FakeNioClient)
    driver = NioMatrixDriver(
        MatrixMCPConfig(
            homeserver="https://matrix.example.com",
            user_id="@alice:example.com",
            device_id="TESTDEVICE",
            access_token="test-token",
        )
    )
    nio_client = FakeNioClient.instances[0]
    nio_client.thread_events = [
        parsed_message_event(
            "$older-text",
            timestamp_ms=200,
            msgtype="m.text",
            body="older",
        ),
        parsed_message_event(
            "$newer-image",
            timestamp_ms=300,
            msgtype="m.image",
            body="latest.png",
            content_update={
                "url": "mxc://example.com/latest",
                "info": {"mimetype": "image/png", "size": 6},
            },
        ),
    ]

    events = await driver.read_thread("!room:example.com", "$root", limit=1)

    assert [event.event_id for event in events] == ["$root", "$newer-image"]
    assert events[1].media == MediaMetadata(
        url="mxc://example.com/latest",
        filename="latest.png",
        mimetype="image/png",
        size=6,
    )
    assert nio_client.relations_call is not None
    assert nio_client.relations_call["direction"] == MessageDirection.back


@pytest.mark.asyncio
async def test_nio_thread_applies_bundled_attachment_edit_with_original_relationship(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeNioClient.instances.clear()
    monkeypatch.setattr("matrix_mcp.matrix_client.AsyncClient", FakeNioClient)
    driver = NioMatrixDriver(
        MatrixMCPConfig(
            homeserver="https://matrix.example.com",
            user_id="@alice:example.com",
            device_id="TESTDEVICE",
            access_token="test-token",
        )
    )
    replacement = {
        "event_id": "$image-edit",
        "sender": "@bob:example.com",
        "origin_server_ts": 300,
        "type": "m.room.message",
        "content": {
            "msgtype": "m.image",
            "body": "* final.png",
            "m.new_content": {
                "msgtype": "m.image",
                "body": "final.png",
                "url": "mxc://example.com/final",
                "info": {"mimetype": "image/png", "size": 8, "w": 30, "h": 40},
            },
            "m.relates_to": {"rel_type": "m.replace", "event_id": "$image"},
        },
    }
    nio_client = FakeNioClient.instances[0]
    nio_client.thread_events = [
        parsed_message_event(
            "$image",
            timestamp_ms=200,
            msgtype="m.image",
            body="draft.png",
            content_update={
                "url": "mxc://example.com/draft",
                "info": {"mimetype": "image/png", "size": 4, "w": 10, "h": 20},
            },
            unsigned={"m.relations": {"m.replace": replacement}},
        )
    ]

    events = await driver.read_thread("!room:example.com", "$root", limit=1)

    image = events[1]
    assert image.body == "final.png"
    assert image.media == MediaMetadata(
        url="mxc://example.com/final",
        filename="final.png",
        mimetype="image/png",
        size=8,
        width=30,
        height=40,
    )
    assert image.thread_id == "$root"
    assert image.edited is True
    assert all(call["event_id"] != "$image" for call in nio_client.replacement_calls)


@pytest.mark.asyncio
async def test_nio_driver_bounds_thread_relation_traversal_to_recent_replies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeNioClient.instances.clear()
    monkeypatch.setattr("matrix_mcp.matrix_client.AsyncClient", FakeNioClient)
    driver = NioMatrixDriver(
        MatrixMCPConfig(
            homeserver="https://matrix.example.com",
            user_id="@alice:example.com",
            device_id="TESTDEVICE",
            access_token="test-token",
        )
    )
    FakeNioClient.instances[0].thread_events = [
        text_event(
            f"$reply-{index}",
            sender="@bob:example.com",
            timestamp_ms=200 + index,
            body=f"reply {index}",
            thread_id="$root",
        )
        for index in range(5)
    ]

    events = await driver.read_thread("!room:example.com", "$root", limit=2)

    assert [event.event_id for event in events] == ["$root", "$reply-3", "$reply-4"]


@pytest.mark.asyncio
async def test_client_recent_history_uses_grouped_normalization_and_keeps_refs(
    tmp_path: Path,
) -> None:
    class Events(MatrixEvents):
        async def history(
            self, room_id: str, *, limit: int = 20, before: str | None = None
        ) -> HistoryPage:
            assert room_id == "!room:example.com"
            assert limit == 10
            assert before is None
            return HistoryPage(
                events=[
                    TimelineEvent(
                        event_id="$media",
                        sender="@alice:example.com",
                        type="m.room.message",
                        msgtype="m.file",
                        body="final.txt",
                        media=MediaMetadata(
                            url="mxc://example.com/media",
                            filename="final.txt",
                            mimetype="text/plain",
                            size=5,
                        ),
                        edited=True,
                    ),
                    TimelineEvent(
                        event_id="$notice",
                        sender="@alice:example.com",
                        type="m.room.message",
                        msgtype="m.notice",
                        body="notice",
                    ),
                    TimelineEvent(
                        event_id="$emote",
                        sender="@alice:example.com",
                        type="m.room.message",
                        msgtype="m.emote",
                        body="waves",
                    ),
                    TimelineEvent(
                        event_id="$redacted",
                        sender="@alice:example.com",
                        type="m.room.message",
                        body=None,
                        redacted=True,
                    ),
                    TimelineEvent(
                        event_id="$reaction",
                        sender="@alice:example.com",
                        type="m.reaction",
                        body=None,
                    ),
                    TimelineEvent(
                        event_id="$redaction",
                        sender="@alice:example.com",
                        type="m.room.redaction",
                        body=None,
                    ),
                    TimelineEvent(
                        event_id="$state",
                        sender="@alice:example.com",
                        type="m.room.name",
                        body=None,
                    ),
                ]
            )

    driver = FakeDriver()
    cast("Any", driver).events = Events(cast("Any", object()))
    client = MatrixAPIClient(
        driver=cast("MatrixDriver", driver),
        id_store=MatrixIdStore(tmp_path / "ids.json"),
    )

    events = await client.read_room_recent("!room:example.com", limit=10)

    assert events == [
        MatrixEvent(
            id=1,
            event_id="$media",
            sender="@alice:example.com",
            type="m.room.message",
            msgtype="m.file",
            body="final.txt",
            media=MediaMetadata(
                url="mxc://example.com/media",
                filename="final.txt",
                mimetype="text/plain",
                size=5,
            ),
            edited=True,
        ),
        MatrixEvent(
            id=2,
            event_id="$notice",
            sender="@alice:example.com",
            type="m.room.message",
            msgtype="m.notice",
            body="notice",
        ),
        MatrixEvent(
            id=3,
            event_id="$emote",
            sender="@alice:example.com",
            type="m.room.message",
            msgtype="m.emote",
            body="waves",
        ),
        MatrixEvent(
            id=4,
            event_id="$redacted",
            sender="@alice:example.com",
            type="m.room.message",
            body=None,
            redacted=True,
        ),
    ]


def test_client_grouped_properties_reject_legacy_drivers_clearly() -> None:
    client = MatrixAPIClient(driver=cast("MatrixDriver", FakeDriver()))

    for name in ("events", "rooms", "media"):
        with pytest.raises(RuntimeError, match=rf"does not support {name} operations"):
            getattr(client, name)


@pytest.mark.asyncio
async def test_client_builds_default_driver_from_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_configs: list[MatrixMCPConfig] = []

    def fake_driver(config: MatrixMCPConfig) -> FakeDriver:
        created_configs.append(config)
        return FakeDriver()

    config = MatrixMCPConfig(
        homeserver="https://matrix.example.com",
        user_id="@alice:example.com",
        device_id="TESTDEVICE",
        access_token="test-token",
    )
    monkeypatch.setattr("matrix_mcp.matrix_client.NioMatrixDriver", fake_driver)
    client = MatrixAPIClient(config=config, id_store=MatrixIdStore(tmp_path / "ids.json"))

    assert await client.whoami() == {
        "user_id": "@alice:example.com",
        "device_id": "CLAUDECODE",
    }
    assert created_configs == [config]


@pytest.mark.asyncio
async def test_list_rooms_reads_joined_room_names() -> None:
    driver = FakeDriver()
    client = MatrixAPIClient(driver=cast("MatrixDriver", driver))

    rooms = await client.list_rooms()

    assert rooms == [MatrixRoom(room_id="!room:example.com", name="Mind")]


@pytest.mark.asyncio
async def test_client_adds_and_accepts_numeric_refs(tmp_path: Path) -> None:
    driver = FakeDriver()
    id_store = MatrixIdStore(tmp_path / "ids.json")
    client = MatrixAPIClient(driver=cast("MatrixDriver", driver), id_store=id_store)

    rooms = await client.list_rooms()
    assert rooms == [MatrixRoom(id=1, room_id="!room:example.com", name="Mind")]

    events = await client.read_room_recent(1, limit=10)
    assert events == [
        MatrixEvent(
            id=1,
            event_id="$event1",
            sender="@alice:example.com",
            timestamp_ms=123,
            body="hello",
            thread_id=None,
            thread_ref=None,
        ),
    ]

    id_store.event_ref("$root")
    thread_events = await client.read_thread(1, 2, limit=25)
    assert thread_events[0].id == 2
    assert thread_events[0].thread_ref == 2
    assert thread_events[1].id == 3
    assert thread_events[1].thread_ref == 2

    await client.send_message(
        1,
        "hi",
        thread_id=2,
        mentions=["@alice:example.com", "@helper:example.com"],
    )
    assert driver.sent == [
        (
            "!room:example.com",
            "hi",
            "$root",
            ["@alice:example.com", "@helper:example.com"],
        )
    ]


@pytest.mark.asyncio
async def test_read_room_recent_normalizes_text_events() -> None:
    driver = FakeDriver()
    client = MatrixAPIClient(driver=cast("MatrixDriver", driver))

    events = await client.read_room_recent("!room:example.com", limit=10)

    assert events == [
        MatrixEvent(
            event_id="$event1",
            sender="@alice:example.com",
            timestamp_ms=123,
            body="hello",
            thread_id=None,
        ),
    ]


@pytest.mark.asyncio
async def test_read_thread_returns_root_and_replies() -> None:
    driver = FakeDriver()
    client = MatrixAPIClient(driver=cast("MatrixDriver", driver))

    events = await client.read_thread("!room:example.com", "$root", limit=25)

    assert events == [
        MatrixEvent(
            event_id="$root",
            sender="@alice:example.com",
            timestamp_ms=100,
            body="root",
            thread_id=None,
        ),
        MatrixEvent(
            event_id="$reply",
            sender="@bob:example.com",
            timestamp_ms=200,
            body="reply",
            thread_id="$root",
        ),
    ]


@pytest.mark.asyncio
async def test_send_message_uses_transaction_id_and_optional_thread() -> None:
    driver = FakeDriver()
    client = MatrixAPIClient(driver=cast("MatrixDriver", driver))

    event_id = await client.send_message("!room:example.com", "hi", thread_id="$root")

    assert event_id == "$sent"
    assert driver.sent == [("!room:example.com", "hi", "$root", None)]


@pytest.mark.asyncio
async def test_send_message_rejects_malformed_mentions_before_sending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeNioClient.instances.clear()
    monkeypatch.setattr("matrix_mcp.matrix_client.AsyncClient", FakeNioClient)
    driver = NioMatrixDriver(
        MatrixMCPConfig(
            homeserver="https://matrix.example.com",
            user_id="@alice:example.com",
            device_id="TESTDEVICE",
            access_token="test-token",
        )
    )
    nio_client = FakeNioClient.instances[0]

    with pytest.raises(ValueError, match="Invalid Matrix user ID"):
        await driver.send_message(
            "!room:example.com",
            "hello",
            mentions=["alice"],
        )

    assert nio_client.room_send_calls == []


@pytest.mark.asyncio
async def test_send_file_accepts_optional_thread_and_metadata(tmp_path: Path) -> None:
    path = tmp_path / "report.txt"
    path.write_text("hello", encoding="utf-8")
    driver = FakeDriver()
    client = MatrixAPIClient(driver=cast("MatrixDriver", driver))

    event_id = await client.send_file(
        "!room:example.com",
        str(path),
        thread_id="$root",
        filename="summary.txt",
        content_type="text/plain",
    )

    assert event_id == "$file"
    assert driver.files == [
        ("!room:example.com", str(path), "$root", "summary.txt", "text/plain"),
    ]


def nio_driver(monkeypatch: pytest.MonkeyPatch, *, e2ee: bool = True) -> NioMatrixDriver:
    FakeNioClient.instances.clear()
    FakeCrypto.instances.clear()
    monkeypatch.setattr("matrix_mcp.matrix_client.AsyncClient", FakeNioClient)
    monkeypatch.setattr("matrix_mcp.matrix_client.MatrixE2EE", FakeCrypto)
    return NioMatrixDriver(
        MatrixMCPConfig(
            homeserver="https://matrix.example.com",
            user_id="@alice:example.com",
            device_id="TESTDEVICE",
            access_token="test-token",
        ),
        e2ee=e2ee,
    )


async def test_nio_driver_shares_its_crypto_session_and_closes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = nio_driver(monkeypatch)
    [crypto] = FakeCrypto.instances

    assert cast("object", driver.crypto) is crypto
    assert cast("object", driver.events.crypto) is crypto
    assert cast("object", driver.rooms.crypto) is crypto
    await driver.close()
    assert crypto.closed is True
    assert FakeNioClient.instances[0].closed is True


async def test_nio_driver_without_e2ee_has_no_crypto(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = nio_driver(monkeypatch, e2ee=False)

    assert driver.crypto is None
    assert driver.events.crypto is None
    assert FakeCrypto.instances == []


async def test_send_message_goes_through_the_encrypting_send_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = nio_driver(monkeypatch)
    sends = record_sends(driver, monkeypatch, encrypted=True)

    event_id = await driver.send_message("!room:example.com", "secret")

    assert event_id == "$sent1"
    assert sends == [
        ("!room:example.com", "m.room.message", {"body": "secret", "msgtype": "m.text"})
    ]
    assert FakeNioClient.instances[0].room_send_calls == []


async def test_send_message_renders_markdown_and_linkifies_mentions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = nio_driver(monkeypatch)
    sends = record_sends(driver, monkeypatch, encrypted=False)

    event_id = await driver.send_message(
        "!room:example.com",
        "Hi **@alice:example.com**, see `code`",
        thread_id="$root",
        mentions=["@alice:example.com"],
    )

    assert event_id == "$sent1"
    assert sends == [
        (
            "!room:example.com",
            "m.room.message",
            {
                "msgtype": "m.text",
                "body": "Hi **@alice:example.com**, see `code`",
                "format": "org.matrix.custom.html",
                "formatted_body": (
                    '<p>Hi <strong><a href="https://matrix.to/#/@alice:example.com">'
                    "@alice:example.com</a></strong>, see <code>code</code></p>"
                ),
                "m.mentions": {"user_ids": ["@alice:example.com"]},
                "m.relates_to": {
                    "event_id": "$root",
                    "is_falling_back": False,
                    "rel_type": "m.thread",
                },
            },
        )
    ]

    await driver.send_message("!room:example.com", "plain text", mentions=[])
    assert sends[-1] == (
        "!room:example.com",
        "m.room.message",
        {
            "msgtype": "m.text",
            "body": "plain text",
            "m.mentions": {"user_ids": []},
        },
    )


async def test_send_file_encrypts_attachment_for_encrypted_rooms(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    driver = nio_driver(monkeypatch)
    sends = record_sends(driver, monkeypatch, encrypted=True)
    path = tmp_path / "plan.txt"
    path.write_text("secret plan", encoding="utf-8")

    await driver.send_file("!room:example.com", str(path))

    upload = FakeNioClient.instances[0].upload_call
    assert upload is not None
    assert upload["encrypt"] is True
    assert upload["filename"] is None
    [(_, event_type, content)] = sends
    assert event_type == "m.room.message"
    assert "url" not in content
    assert content["file"] == {
        "url": "mxc://example.com/report",
        "v": "v2",
        "key": {"k": "secret-key"},
        "iv": "iv",
        "hashes": {"sha256": "hash"},
    }
    assert content["info"] == {"mimetype": "text/plain", "size": 11}


@pytest.mark.parametrize(
    ("filename", "msgtype"),
    [
        ("shot.png", "m.image"),
        ("clip.mp4", "m.video"),
        ("voice.mp3", "m.audio"),
        ("report.pdf", "m.file"),
        ("unknown", "m.file"),
    ],
)
async def test_send_file_uses_the_message_type_of_its_content(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, filename: str, msgtype: str
) -> None:
    driver = nio_driver(monkeypatch)
    sends = record_sends(driver, monkeypatch, encrypted=False)
    path = tmp_path / filename
    path.write_bytes(b"content")

    await driver.send_file("!room:example.com", str(path))

    [(_, _, content)] = sends
    assert content["msgtype"] == msgtype
    assert content["body"] == content["filename"] == filename


async def test_send_file_puts_a_markdown_caption_next_to_the_file_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    driver = nio_driver(monkeypatch)
    sends = record_sends(driver, monkeypatch, encrypted=True)
    path = tmp_path / "shot.png"
    path.write_bytes(b"content")

    await driver.send_file(
        "!room:example.com", str(path), thread_id="$root", caption="See **this**"
    )

    [(_, _, content)] = sends
    assert content["body"] == "See **this**"
    assert content["formatted_body"] == "<p>See <strong>this</strong></p>"
    assert content["filename"] == "shot.png"
    assert content["m.relates_to"]["event_id"] == "$root"
    assert content["file"]["url"] == "mxc://example.com/report"


async def test_read_thread_decrypts_encrypted_replies_and_keeps_unreadable_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = nio_driver(monkeypatch)
    nio_client = FakeNioClient.instances[0]
    nio_client.thread_events = [
        sealed_reply("$readable", "decrypted reply", timestamp_ms=200),
        sealed_reply("$unreadable", None, timestamp_ms=300),
    ]

    thread = await driver.read_thread("!room:example.com", "$root")

    root, readable, unreadable = thread
    assert root.event_id == "$root"
    assert (readable.body, readable.encrypted, readable.decryption_error) == (
        "decrypted reply",
        True,
        None,
    )
    assert readable.thread_id == "$root"
    assert (unreadable.type, unreadable.body, unreadable.decryption_error) == (
        "m.room.encrypted",
        None,
        "missing room key",
    )


async def test_recent_messages_include_undecryptable_events() -> None:
    class SealedEvents(MatrixEvents):
        def __init__(self) -> None:
            pass

        async def history(
            self, room_id: str, *, limit: int = 20, before: str | None = None
        ) -> HistoryPage:
            del room_id, limit, before
            return HistoryPage(
                events=[
                    TimelineEvent(
                        event_id="$sealed",
                        sender="@bob:example.com",
                        type="m.room.encrypted",
                        encrypted=True,
                        decryption_error="missing room key",
                    ),
                    TimelineEvent(event_id="$state", sender="@bob:example.com", type="m.room.name"),
                    TimelineEvent(
                        event_id="$sealed-reaction",
                        sender="@bob:example.com",
                        type="m.room.encrypted",
                        encrypted=True,
                        decryption_error="missing room key",
                        relation_type="m.annotation",
                    ),
                ]
            )

    driver = FakeDriver()
    setattr(driver, "events", SealedEvents())  # noqa: B010 - Add the grouped surface.
    client = MatrixAPIClient(driver=cast("MatrixDriver", driver))

    events = await client.read_room_recent("!room:example.com")

    assert [(event.event_id, event.decryption_error) for event in events] == [
        ("$sealed", "missing room key")
    ]


async def test_thread_edit_of_encrypted_reply_must_be_encrypted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = nio_driver(monkeypatch)
    nio_client = FakeNioClient.instances[0]
    nio_client.thread_events = [sealed_reply("$reply", "original reply", timestamp_ms=200)]
    nio_client.replacement_events["$reply"] = [
        edit_event("$forged", replaces="$reply", sender="@bob:example.com", timestamp_ms=300)
    ]

    thread = await driver.read_thread("!room:example.com", "$root")

    reply = thread[-1]
    assert (reply.body, reply.edited) == ("original reply", False)


class SortableDriver(FakeDriver):
    def __init__(self) -> None:
        super().__init__()
        self.rooms = self

    async def list_rooms(self) -> list[MatrixRoom]:
        return [
            MatrixRoom(room_id="!quiet:example.com", name="quiet"),
            MatrixRoom(room_id="!busy:example.com", name="Busy"),
            MatrixRoom(room_id="!empty:example.com"),
        ]

    async def latest_activity(self) -> dict[str, int]:
        return {"!quiet:example.com": 100, "!busy:example.com": 300}


async def test_list_rooms_sorts_by_name_or_latest_activity(tmp_path: Path) -> None:
    ids = MatrixIdStore(tmp_path / "ids.json")
    client = MatrixAPIClient(driver=cast("MatrixDriver", SortableDriver()), id_store=ids)

    unsorted = await client.list_rooms()
    by_name = await client.list_rooms(sort="name")
    by_activity = await client.list_rooms(sort="activity")

    assert [room.name for room in unsorted] == ["quiet", "Busy", None]
    assert all(room.last_activity_ms is None for room in unsorted)
    assert [room.name for room in by_name] == ["Busy", "quiet", None]
    assert [(room.room_id, room.last_activity_ms) for room in by_activity] == [
        ("!busy:example.com", 300),
        ("!quiet:example.com", 100),
        ("!empty:example.com", None),
    ]
    # Sorting never renumbers the stable room refs.
    assert {room.room_id: room.id for room in by_activity} == {
        room.room_id: room.id for room in unsorted
    }
