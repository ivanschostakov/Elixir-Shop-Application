from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from PIL import Image

from src.app.services.support_media import support_attachment_response


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_attachment_thumbnail_is_small_private_and_keeps_original(tmp_path, anyio_backend):
    src = tmp_path / "photo.png"
    Image.new("RGBA", (1200, 600), (255, 10, 0, 128)).save(src)
    original = src.read_bytes()
    attachment = SimpleNamespace(path=src, mime_type="image/png", original_filename="photo.png")
    response = await support_attachment_response(attachment, "thumbnail")
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["cache-control"] == "private, no-store"
    with Image.open(BytesIO(response.body)) as thumbnail:
        assert thumbnail.size == (480, 240)
    assert src.read_bytes() == original
    assert (await support_attachment_response(attachment, "inline")).headers["content-disposition"].startswith("inline;")


@pytest.mark.anyio
async def test_heic_can_be_previewed_as_a_jpeg(tmp_path, anyio_backend):
    heif = pytest.importorskip("pillow_heif")
    heif.register_heif_opener()
    src = tmp_path / "photo.heic"
    Image.new("RGB", (100, 200), "red").save(src, format="HEIF")
    attachment = SimpleNamespace(path=src, mime_type="image/heic", original_filename="photo.heic")
    preview = await support_attachment_response(attachment, "inline")
    assert preview.headers["content-type"] == "image/jpeg"
    with Image.open(BytesIO(preview.body)) as decoded:
        assert decoded.size == (100, 200)
    assert (await support_attachment_response(attachment, None)).headers["content-type"] == "image/heic"


@pytest.mark.anyio
async def test_inline_rejects_active_content(tmp_path, anyio_backend):
    src = tmp_path / "file.html"
    src.write_text("<p>test</p>")
    attachment = SimpleNamespace(path=src, mime_type="text/html", original_filename="file.html")
    with pytest.raises(HTTPException) as error:
        await support_attachment_response(attachment, "inline")
    assert error.value.status_code == 415
