from __future__ import annotations

import base64
import struct
import zlib
from io import BytesIO
from typing import TYPE_CHECKING, Any, cast

import pytest
from fastmcp import Client
from mcp.types import ImageContent, TextContent
from PIL import Image

from matrix_mcp.matrix_client import MatrixEvent
from matrix_mcp.matrix_events import EventContext, HistoryPage, MediaMetadata, TimelineEvent
from matrix_mcp.matrix_images import load_images
from matrix_mcp.matrix_media import DownloadedMedia, EventAttachment
from matrix_mcp.mcp_server import MatrixMCPClient, create_mcp_server

if TYPE_CHECKING:
    from collections.abc import Sequence

    from mcp.types import ContentBlock

    from matrix_mcp.matrix_events import MatrixEvents
    from matrix_mcp.matrix_media import MatrixMedia

ROOM = "!room:example.com"


def picture(
    size: tuple[int, int] = (40, 20), kind: str = "PNG", color: object = "red", mode: str = "RGB"
) -> bytes:
    output = BytesIO()
    Image.new(mode, size, cast("Any", color)).save(output, kind)
    return output.getvalue()


def multi_picture_jpeg() -> bytes:
    output = BytesIO()
    frame = Image.new("RGB", (40, 20))
    frame.save(output, "MPO", save_all=True, append_images=[frame.copy()])
    return output.getvalue()


def png_with_broken_exif() -> bytes:
    chunk = b"eXIf" + b"II*\x00"
    header_end = 33
    data = picture()
    return (
        data[:header_end]
        + struct.pack(">I", 4)
        + chunk
        + struct.pack(">I", zlib.crc32(chunk))
        + data[header_end:]
    )


class FakeEvents:
    async def attachment(self, room_id: str, event_id: str) -> EventAttachment:
        assert room_id == ROOM
        return EventAttachment(url=f"mxc://example.com/{event_id[1:]}", encryption={"key": "k"})


class FakeMedia:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.downloads: list[tuple[str, bool]] = []

    async def download(
        self, media_url: str, *, attachment: EventAttachment | None, max_bytes: int
    ) -> DownloadedMedia:
        assert max_bytes == 20 * 1024 * 1024
        name = media_url.rsplit("/", 1)[1]
        self.downloads.append((name, attachment is not None))
        if name not in self.files:
            msg = "Matrix media download failed with HTTP 404 (M_NOT_FOUND)"
            raise RuntimeError(msg)
        data = self.files[name]
        return DownloadedMedia(
            media_url=media_url,
            content_type="image/png",
            size=len(data),
            data_base64=base64.b64encode(data).decode(),
        )


def image_event(
    name: str,
    *,
    encrypted: bool = False,
    msgtype: str = "m.image",
    mimetype: str | None = "image/png",
) -> MatrixEvent:
    return MatrixEvent(
        event_id=f"${name}",
        sender="@alice:example.com",
        msgtype=msgtype,
        body=name,
        media=MediaMetadata(
            url=f"mxc://example.com/{name}", mimetype=mimetype, encrypted=encrypted
        ),
    )


async def load(
    media: FakeMedia, events: Sequence[MatrixEvent], limit: int = 3
) -> list[ContentBlock]:
    return await load_images(
        cast("MatrixEvents", FakeEvents()), cast("MatrixMedia", media), ROOM, events, limit
    )


def opened(block: ContentBlock) -> Image.Image:
    assert isinstance(block, ImageContent)
    assert block.mimeType == "image/jpeg"
    image = Image.open(BytesIO(base64.b64decode(block.data)))
    assert image.format == "JPEG"
    return image


def texts(blocks: list[ContentBlock]) -> list[str]:
    return [block.text for block in blocks if isinstance(block, TextContent)]


@pytest.mark.parametrize("kind", ["PNG", "JPEG", "GIF", "WEBP"])
async def test_image_follows_a_line_naming_its_event(kind: str) -> None:
    label, image = await load(FakeMedia({"a": picture(kind=kind)}), [image_event("a")])

    assert texts([label]) == ["Image in $a:"]
    assert opened(image).size == (40, 20)


async def test_phone_multi_picture_jpeg_is_shown() -> None:
    [_, image] = await load(FakeMedia({"a": multi_picture_jpeg()}), [image_event("a")])

    assert opened(image).size == (40, 20)


async def test_large_screenshot_is_scaled_down_in_proportion() -> None:
    [_, image] = await load(FakeMedia({"a": picture((1000, 9000))}), [image_event("a")])

    assert opened(image).size == (174, 1568)


async def test_sixteen_bit_gray_keeps_its_brightness() -> None:
    data = picture((2000, 1000), mode="I;16", color=32768)
    [_, image] = await load(FakeMedia({"a": data}), [image_event("a")])

    assert opened(image).size == (1568, 784)
    assert opened(image).getpixel((5, 5)) == (128, 128, 128)


async def test_transparent_areas_become_white() -> None:
    data = picture(mode="RGBA", color=(0, 0, 0, 0))
    [_, image] = await load(FakeMedia({"a": data}), [image_event("a")])

    assert opened(image).getpixel((5, 5)) == (255, 255, 255)


async def test_phone_photo_is_turned_upright() -> None:
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: rotate 90 degrees to view.
    output = BytesIO()
    Image.new("RGB", (40, 20)).save(output, "JPEG", exif=exif)
    [_, image] = await load(FakeMedia({"a": output.getvalue()}), [image_event("a")])

    assert opened(image).size == (20, 40)


async def test_only_encrypted_images_are_decrypted_through_their_event() -> None:
    media = FakeMedia({"a": picture(), "b": picture()})
    await load(media, [image_event("a"), image_event("b", encrypted=True)])

    assert media.downloads == [("a", False), ("b", True)]


async def test_limit_keeps_the_first_images_and_reports_the_rest() -> None:
    media = FakeMedia({"a": picture(), "b": picture()})
    events = [image_event("a"), image_event("b")]

    blocks = await load(media, events, limit=1)
    assert texts(blocks) == ["Image in $a:", "1 more images are not shown; see max_images."]
    assert media.downloads == [("a", False)]
    assert await load(media, events, limit=0) == []


async def test_images_sent_as_plain_files_are_shown_and_other_files_are_not() -> None:
    media = FakeMedia({"a": picture()})
    blocks = await load(
        media,
        [
            image_event("a", msgtype="m.file"),
            image_event("b", msgtype="m.file", mimetype="application/pdf"),
            MatrixEvent(event_id="$text", sender="@alice:example.com", body="hi"),
        ],
    )

    assert texts(blocks) == ["Image in $a:"]


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"<svg xmlns='http://www.w3.org/2000/svg'/>", "not a readable"),
        (picture((400, 400), color="blue")[:-60], "not a readable"),
        (picture((4100, 4100), mode="1", color=0), "too many pixels"),
        (picture(kind="JPEG") + b"\xff\xda" * 101, "too many JPEG scans"),
        (multi_picture_jpeg() + b"\xff\xda" * 101, "too many JPEG scans"),
        (png_with_broken_exif(), "not a readable"),
        (None, "HTTP 404"),
    ],
    ids=["svg", "truncated", "bomb", "scans", "mpo-scans", "exif", "missing"],
)
async def test_unusable_image_is_explained_and_the_others_still_load(
    data: bytes | None, reason: str
) -> None:
    files = {"good": picture()} | ({} if data is None else {"bad": data})
    blocks = await load(FakeMedia(files), [image_event("bad"), image_event("good")])

    assert "Image in $bad is not shown" in texts(blocks)[0]
    assert reason in texts(blocks)[0]
    assert opened(blocks[-1]).size == (40, 20)


class FakeClient:
    def __init__(self) -> None:
        self.image_requests: list[tuple[str | int, list[str], int]] = []

    async def read_room_recent(self, _room_id: str | int, *, limit: int) -> list[MatrixEvent]:
        assert limit == 20
        return [image_event("new"), image_event("old")]

    async def read_thread(
        self, _room_id: str | int, _thread_id: str | int, *, limit: int
    ) -> list[MatrixEvent]:
        assert limit == 50
        return [image_event("old"), image_event("new")]

    async def read_images(
        self, room_id: str | int, events: Sequence[MatrixEvent], limit: int
    ) -> list[ContentBlock]:
        self.image_requests.append((room_id, [event.event_id for event in events], limit))
        return await load(FakeMedia({"new": picture(), "old": picture()}), events, limit)


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [("matrix_read_room_recent", {}), ("matrix_read_thread", {"thread_id": 1})],
)
async def test_read_tools_add_newest_images_without_changing_the_structured_result(
    tool: str, arguments: dict[str, Any]
) -> None:
    fake = FakeClient()
    server = create_mcp_server(lambda: cast("MatrixMCPClient", fake))
    async with Client(server) as client:
        plain = await client.call_tool(tool, {"room_id": 7, "max_images": 0, **arguments})
        shown = await client.call_tool(tool, {"room_id": 7, "max_images": 1, **arguments})

    assert fake.image_requests[-1] == (7, ["$new", "$old"], 1)
    assert [block.type for block in plain.content] == ["text"]
    assert [block.type for block in shown.content] == ["text", "text", "image", "text"]
    assert shown.structured_content == plain.structured_content
    assert shown.content[0] == plain.content[0]
    assert shown.meta == plain.meta


class FakeConversationClient:
    def __init__(self) -> None:
        self.events = self
        self.media = FakeMedia({"near": picture(), "far": picture()})

    async def history(self, _room_id: str, **_: object) -> HistoryPage:
        return HistoryPage(events=[timeline_event("near"), timeline_event("far")])

    async def context(self, _room_id: str, event_id: str, **_: object) -> EventContext:
        return EventContext(
            event=timeline_event(event_id[1:]),
            events_before=[timeline_event("far")],
            events_after=[],
        )


def timeline_event(name: str) -> TimelineEvent:
    return TimelineEvent(
        event_id=f"${name}",
        sender="@alice:example.com",
        type="m.room.message",
        msgtype="m.image",
        media=MediaMetadata(url=f"mxc://example.com/{name}"),
    )


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [("matrix_read_history", {}), ("matrix_get_event_context", {"event_id": "$near"})],
)
async def test_history_and_context_show_the_nearest_image_first(
    tool: str, arguments: dict[str, Any]
) -> None:
    server = create_mcp_server(lambda: cast("MatrixMCPClient", FakeConversationClient()))
    async with Client(server) as client:
        result = await client.call_tool(tool, {"room_id": ROOM, "max_images": 1, **arguments})

    assert texts(result.content)[1] == "Image in $near:"
    assert opened(result.content[2]).size == (40, 20)
    assert result.structured_content is not None
    assert "events" in result.structured_content or "event" in result.structured_content


class SurroundedConversationClient(FakeConversationClient):
    def __init__(self) -> None:
        super().__init__()
        self.names = ["asked", "before-1", "before-2", "after-1", "after-2"]
        self.media = FakeMedia({name: picture() for name in self.names})

    async def context(self, _room_id: str, event_id: str, **_: object) -> EventContext:
        assert event_id == "$asked"
        # Matrix returns both sides starting next to the requested event.
        asked, *around = map(timeline_event, self.names)
        return EventContext(event=asked, events_before=around[:2], events_after=around[2:])


async def test_context_alternates_between_earlier_and_later_images() -> None:
    server = create_mcp_server(lambda: cast("MatrixMCPClient", SurroundedConversationClient()))
    async with Client(server) as client:
        result = await client.call_tool(
            "matrix_get_event_context", {"room_id": ROOM, "event_id": "$asked", "max_images": 4}
        )

    shown = [text for text in texts(result.content)[1:] if text.startswith("Image in")]
    assert shown == [f"Image in ${name}:" for name in ("asked", "before-1", "after-1", "before-2")]
