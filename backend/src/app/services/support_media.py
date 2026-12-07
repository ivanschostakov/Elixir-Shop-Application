from functools import partial
from io import BytesIO
from pathlib import Path
from typing import Literal

import anyio
from fastapi import HTTPException
from PIL import Image, ImageOps
from starlette.responses import FileResponse, Response

SupportPreview = Literal["thumbnail", "inline"]
IMAGE_TYPES = frozenset({"image/gif", "image/heic", "image/heif", "image/jpeg", "image/png", "image/webp"})
HEIF_TYPES = {"image/heic", "image/heif"}
PRIVATE_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
PREVIEW_THREADS = anyio.CapacityLimiter(2)


def _image_preview(path: Path, max_side: int, *, heif: bool) -> bytes:
    formats = ["GIF", "JPEG", "PNG", "WEBP"]
    if heif:
        from pillow_heif import register_heif_opener
        register_heif_opener()
        formats = ["HEIF"]
    try:
        with Image.open(path, formats=formats) as image:
            if image.width * image.height > 40_000_000:
                raise HTTPException(413, "Image is too large for preview")
            image.thumbnail((max_side, max_side))
            oriented = ImageOps.exif_transpose(image)
            rgba = oriented.convert("RGBA")
            rgb = Image.new("RGB", rgba.size, "white")
            rgb.paste(rgba, mask=rgba.getchannel("A"))
            output = BytesIO()
            rgb.save(output, format="JPEG", quality=85)
            return output.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError) as error:
        raise HTTPException(415, "Image cannot be previewed") from error


async def support_attachment_response(attachment, preview: SupportPreview | None) -> Response:
    path = Path(attachment.path)
    if not path.is_file():
        raise HTTPException(404, "Support attachment file not found")
    mime_type = attachment.mime_type
    if preview == "thumbnail" or (preview == "inline" and mime_type in HEIF_TYPES):
        if mime_type not in IMAGE_TYPES:
            raise HTTPException(415, "Only image attachments have thumbnails")
        encode = partial(_image_preview, path, 480 if preview == "thumbnail" else 2048,
                         heif=mime_type in HEIF_TYPES)
        body = await anyio.to_thread.run_sync(encode, limiter=PREVIEW_THREADS)
        return Response(body, media_type="image/jpeg", headers=PRIVATE_HEADERS)
    if preview == "inline" and mime_type not in IMAGE_TYPES | {"application/pdf"}:
        raise HTTPException(415, "Attachment format does not support preview")
    return FileResponse(
        path, media_type=mime_type, filename=attachment.original_filename, headers=PRIVATE_HEADERS,
        content_disposition_type="inline" if preview == "inline" else "attachment",
    )
