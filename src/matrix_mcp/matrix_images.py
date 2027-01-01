"""Images from read messages, as MCP image content a model can look at."""

from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from typing import TYPE_CHECKING, cast

import pydantic_core
from fastmcp.tools import ToolResult
from mcp.types import ContentBlock, ImageContent, TextContent
from PIL import Image, ImageOps

if TYPE_CHECKING:
    from collections.abc import Sequence

    from matrix_mcp.matrix_client import MatrixEvent
    from matrix_mcp.matrix_events import MatrixEvents, MediaMetadata, TimelineEvent
    from matrix_mcp.matrix_media import MatrixMedia

_FORMATS = ("PNG", "JPEG", "GIF", "WEBP")
# Models scale larger images down to about this anyway, and screenshots stay readable.
_MAX_EDGE = 1568
_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
# A tiny file can hold a huge image. JPEGs are decoded at reduced size; others need it all in
# memory, up to about 300 MB each at this limit.
_MAX_JPEG_PIXELS = 50_000_000
_MAX_OTHER_PIXELS = 16_000_000
# Progressive JPEGs normally have about ten scans; thousands make decoding take minutes.
_MAX_JPEG_SCANS = 100
_TIMEOUT_SECONDS = 15
# A timeout cannot stop a running decode, so slow ones may only ever hold up other images.
_DECODER = ThreadPoolExecutor(max_workers=2, thread_name_prefix="matrix-image")


async def load_images(
    events: MatrixEvents,
    media: MatrixMedia,
    room_id: str,
    timeline: Sequence[MatrixEvent | TimelineEvent],
    limit: int,
) -> list[ContentBlock]:
    """Load the first `limit` images of a timeline, each after a line naming its event.

    An image that cannot be shown leaves a line saying why; reading never fails over one.
    """
    found = [(event.event_id, event.media) for event in timeline if _is_image(event)]
    blocks: list[ContentBlock] = []
    for event_id, info in found[:limit]:
        if info is None:
            continue
        try:
            async with asyncio.timeout(_TIMEOUT_SECONDS):
                image = await _load(events, media, room_id, event_id, info)
        except TimeoutError:
            blocks.append(_text(f"Image in {event_id} is not shown: downloading it took too long"))
        except (RuntimeError, ValueError) as exc:
            blocks.append(_text(f"Image in {event_id} is not shown: {exc}"))
        else:
            blocks += [_text(f"Image in {event_id}:"), image]
    if limit and len(found) > limit:
        blocks.append(_text(f"{len(found) - limit} more images are not shown; see max_images."))
    return blocks


def with_images[ResultT](result: ResultT, images: list[ContentBlock]) -> ResultT:
    """Add images to a tool's result, keeping the structured result unchanged."""
    if not images:
        return result
    structured = pydantic_core.to_jsonable_python(result)
    wrap = isinstance(result, list)  # FastMCP wraps list results the same way.
    tool_result = ToolResult(
        content=[_text(pydantic_core.to_json(result).decode()), *images],
        structured_content={"result": structured} if wrap else structured,
        meta={"fastmcp": {"wrap_result": True}} if wrap else None,
    )
    # FastMCP passes a ToolResult through; the annotation still describes the output schema.
    return cast("ResultT", tool_result)


async def _load(
    events: MatrixEvents, media: MatrixMedia, room_id: str, event_id: str, info: MediaMetadata
) -> ImageContent:
    attachment = await events.attachment(room_id, event_id) if info.encrypted else None
    downloaded = await media.download(
        info.url, attachment=attachment, max_bytes=_MAX_DOWNLOAD_BYTES
    )
    data = await asyncio.get_running_loop().run_in_executor(
        _DECODER, _viewable_jpeg, base64.b64decode(downloaded.data_base64)
    )
    return ImageContent(
        type="image", data=base64.b64encode(data).decode("ascii"), mimeType="image/jpeg"
    )


class _RefusedImageError(ValueError):
    """An image that was recognized but is unsafe to decode."""


def _refuse_unsafe(image: Image.Image, data: bytes) -> None:
    # Pillow opens a JPEG that holds several pictures, as some phones save, as MPO.
    is_jpeg = image.format in {"JPEG", "MPO"}
    if image.width * image.height > (_MAX_JPEG_PIXELS if is_jpeg else _MAX_OTHER_PIXELS):
        msg = f"it has too many pixels ({image.width}x{image.height})"
        raise _RefusedImageError(msg)
    if is_jpeg and data.count(b"\xff\xda") > _MAX_JPEG_SCANS:
        msg = "it has too many JPEG scans"
        raise _RefusedImageError(msg)


def _viewable_jpeg(data: bytes) -> bytes:
    """Re-encode an untrusted image at a size that every model API accepts."""
    try:
        with Image.open(BytesIO(data), formats=_FORMATS) as opened:
            _refuse_unsafe(opened, data)
            image: Image.Image = opened
            if image.mode.startswith("I"):  # 16-bit gray, which convert() would clip to white.
                image = image.convert("I").point(lambda value: value * (1 / 256)).convert("L")
            image.thumbnail((_MAX_EDGE, _MAX_EDGE))
            upright = ImageOps.exif_transpose(image).convert("RGBA")
    except _RefusedImageError:
        raise
    except Exception as exc:  # Pillow leaks struct.error, TypeError, and more on crafted files.
        msg = "it is not a readable PNG, JPEG, GIF, or WebP image"
        raise ValueError(msg) from exc
    # JPEG has no transparency; without this, transparent areas turn black.
    flat = Image.new("RGB", upright.size, "white")
    flat.paste(upright, mask=upright)
    output = BytesIO()
    flat.save(output, "JPEG", quality=85)
    return output.getvalue()


def _is_image(event: MatrixEvent | TimelineEvent) -> bool:
    return event.media is not None and (
        event.msgtype == "m.image" or (event.media.mimetype or "").lower().startswith("image/")
    )


def _text(text: str) -> TextContent:
    return TextContent(type="text", text=text)
