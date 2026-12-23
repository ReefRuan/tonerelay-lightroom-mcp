"""Default local references to the exact native image bytes already returned.

This adapter only supplies references. The agent and client own reply rendering.
Clients without shared file access can disable references and keep native media.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
from pathlib import Path
from urllib.parse import quote, urlunsplit


_EXTENSIONS = {"image/jpeg": ".jpg", "image/png": ".png",
               "image/webp": ".webp", "image/gif": ".gif"}


def _publish(root: Path, content: bytes, suffix: str) -> tuple[Path, str]:
    digest = hashlib.sha256(content).hexdigest()
    root = root.absolute()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = root / f"{digest}{suffix}"
    publish_image(path, content)
    return path, digest


def publish_image(path: Path, content: bytes) -> None:
    """Publish complete bytes; concurrent readers never see a partial JPEG."""
    if path.is_file() and not path.is_symlink() and path.read_bytes() == content:
        return
    descriptor, temporary = tempfile.mkstemp(prefix=".image-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
        try:
            os.replace(temporary, path)
        except PermissionError:
            # Another writer may have published the same bytes and a reader
            # on Windows can temporarily prevent replacement.
            if path.is_symlink() or not path.is_file() or path.read_bytes() != content:
                raise
    finally:
        Path(temporary).unlink(missing_ok=True)


def add_local_image_references(result: dict, root: Path, *, inline_preview=False, workbuddy=False) -> dict:
    """Precede each native image with its reference, without changing the image.

    Reference failure must not turn a completed editing operation into a tool
    failure that the agent might retry. Native media stays available in all cases.
    """
    blocks = []
    index = 0
    for block in result.get("content", []):
        if block.get("type") == "image":
            try:
                mime_type = block["mimeType"]
                suffix = _EXTENSIONS[mime_type]
                content = base64.b64decode(block["data"], validate=True)
                if not content:
                    raise ValueError("empty image")
                path, digest = _publish(root, content, suffix)
                display = {"kind": "local_file", "path": str(path),
                           "mime_type": mime_type, "sha256": digest,
                           "image_index": index}
                if inline_preview:
                    # A Markdown destination enclosed in angle brackets supports spaces
                    # and parentheses. Never interpolate user-controlled photo names.
                    destination = path.as_posix()
                    if workbuddy:
                        url = urlunsplit(("local-file", "local", "/" + quote(destination.lstrip("/"), safe="/"), "", ""))
                        display["reply_image_markdown"] = f"![Lightroom 预览]({url})"
                    elif not any(c in destination for c in "<>\r\n\\"):
                        display["reply_image_markdown"] = f"![Lightroom 预览](<{destination}>)"
            except (OSError, ValueError, TypeError, KeyError):
                display = {"kind": "unavailable", "image_index": index,
                           "reason": "local_image_reference_unavailable"}
            blocks.append({"type": "text", "text": json.dumps(
                {"display": display}, ensure_ascii=False)})
            index += 1
        blocks.append(block)
    return {**result, "content": blocks}


def comparison_grid(frames: list[bytes], edge: int) -> bytes:
    """Arrange verified historical renders in order without cropping or upscaling."""
    import io
    import math
    from PIL import Image, ImageCms, ImageDraw, ImageFont, ImageOps

    columns = 2 if len(frames) in (2, 4) else 3
    rows = math.ceil(len(frames) / columns)
    gap = max(2, edge // 160)
    cell = (edge - gap * (columns - 1)) // columns
    if cell < 32:
        raise ValueError("Preview budget too small for a grid. Use individual or a larger preview_max_edge.")
    caption = max(14, cell // 16)
    tiles = []
    for frame in frames:
        with Image.open(io.BytesIO(frame)) as src:
            src.thumbnail((cell, cell - caption), Image.Resampling.LANCZOS)
            tile = ImageOps.exif_transpose(src).convert("RGB")
            if tile.height > cell - caption:
                tile.thumbnail((cell, cell - caption), Image.Resampling.LANCZOS)
            icc = src.info.get("icc_profile")
            if icc:
                try:
                    tile = ImageCms.profileToProfile(tile, io.BytesIO(icc), ImageCms.createProfile("sRGB"))
                except (ImageCms.PyCMSError, OSError) as exc:
                    raise ValueError("Cannot convert preview color profile. Use layout=individual.") from exc
            tiles.append(tile)
    width = max(t.width for t in tiles)
    height = max(t.height for t in tiles)
    canvas = Image.new("RGB", (columns * (width + gap) - gap, rows * (height + caption + gap) - gap), "#17191c")
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default(size=max(10, caption * 2 // 3))
    for i, tile in enumerate(tiles):
        x = i % columns * (width + gap)
        y = i // columns * (height + caption + gap)
        canvas.paste(tile, (x + (width - tile.width)//2, y + (height - tile.height)//2))
        draw.text((x + width//2, y + height + caption//2), chr(65+i), anchor="mm", fill="white", font=font)
    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()
