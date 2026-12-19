from __future__ import annotations

from io import BytesIO
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from PIL import Image, ImageOps, UnidentifiedImageError
from backend.kernel.runtime.public import repository_root


PREVIEW_CACHE_DIR = repository_root() / "data" / "preview_cache"
MAX_BROWSER_PREVIEW_BYTES = 1_500_000
MAX_BROWSER_PREVIEW_DIMENSION = 2200


def _media_type_to_suffix(media_type: str) -> str:
    if media_type == "image/png":
        return ".png"
    return ".jpg"


def _suffix_to_media_type(suffix: str) -> str:
    if suffix.lower() == ".png":
        return "image/png"
    return "image/jpeg"


def _cache_dir(namespace: str) -> Path:
    return PREVIEW_CACHE_DIR / namespace


def load_cached_preview(namespace: str, key: str) -> tuple[bytes, str] | None:
    directory = _cache_dir(namespace)
    for suffix in (".jpg", ".png"):
        path = directory / f"{key}{suffix}"
        if path.exists():
            return path.read_bytes(), _suffix_to_media_type(suffix)
    return None


def store_cached_preview(namespace: str, key: str, content: bytes, media_type: str) -> Path:
    directory = _cache_dir(namespace)
    directory.mkdir(parents=True, exist_ok=True)
    suffix = _media_type_to_suffix(media_type)
    path = directory / f"{key}{suffix}"
    with NamedTemporaryFile(dir=directory, delete_on_close=False) as temporary:
        temporary.write(content)
        temporary.close()
        os.replace(temporary.name, path)
    return path


def browser_image_media_type(path: Path) -> str | None:
    """Identify raster bytes, independent of the untrusted source filename."""
    try:
        with Image.open(path) as image:
            media_type = Image.MIME.get(image.format)
            image.verify()
            return media_type
    except (OSError, UnidentifiedImageError, ValueError):
        return None


def prepare_browser_preview(
    content: bytes,
    media_type: str,
    *,
    max_bytes: int = MAX_BROWSER_PREVIEW_BYTES,
    max_dimension: int = MAX_BROWSER_PREVIEW_DIMENSION,
    quality: int = 88,
) -> tuple[bytes, str, bool]:
    """Return browser-friendly image bytes for modal previews.

    Large phone photos routinely exceed 4-6 MB. Serving them directly makes the
    source-trace modal look stuck on slower links, so the web preview is capped
    while still being generated from the original source image.
    """

    if media_type not in {"image/jpeg", "image/png"}:
        return content, media_type, False
    try:
        with Image.open(BytesIO(content)) as raw_image:
            image = ImageOps.exif_transpose(raw_image)
            width, height = image.size
            if len(content) <= max_bytes and max(width, height) <= max_dimension:
                return content, media_type, False
            image.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
            if image.mode in {"RGBA", "LA"}:
                background = Image.new("RGB", image.size, (255, 255, 255))
                alpha = image.getchannel("A") if "A" in image.getbands() else None
                background.paste(image, mask=alpha)
                image = background
            elif image.mode != "RGB":
                image = image.convert("RGB")
            output = BytesIO()
            image.save(output, format="JPEG", quality=max(40, min(int(quality), 95)), optimize=True)
            return output.getvalue(), "image/jpeg", True
    except (OSError, UnidentifiedImageError, ValueError):
        return content, media_type, False
