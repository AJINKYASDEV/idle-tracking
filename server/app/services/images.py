"""Screenshot validation and Cloudinary storage.

Images never touch this server's disk: the decoded bytes are checked in
memory (size, real PNG/JPEG content, sane dimensions) and streamed to
Cloudinary as `authenticated` assets, so they can only be viewed through
URLs this server signs — never by guessing a public URL.
"""

from __future__ import annotations

import base64
import binascii
import io
import re
from datetime import datetime
from typing import Iterable, List, Tuple

import cloudinary
import cloudinary.api
import cloudinary.uploader
import cloudinary.utils
from PIL import Image, UnidentifiedImageError

from ..config import settings

ALLOWED_FORMATS = {"PNG": "png", "JPEG": "jpg"}
MAX_PIXELS = 8000 * 8000
DELIVERY_TYPE = "authenticated"
THUMB_TRANSFORMATION = {"width": 360, "height": 220, "crop": "fill", "gravity": "north", "quality": "auto", "fetch_format": "auto"}

_configured = False


class ImageRejected(ValueError):
    pass


class StorageUnavailable(RuntimeError):
    pass


def _ensure_configured() -> None:
    global _configured
    if not settings.cloudinary_configured:
        raise StorageUnavailable("Cloudinary is not configured (CLOUDINARY_* env vars).")
    if not _configured:
        cloudinary.config(
            cloud_name=settings.cloudinary_cloud_name, api_key=settings.cloudinary_api_key,
            api_secret=settings.cloudinary_api_secret, secure=True,
        )
        _configured = True


def decode_and_validate(image_base64: str) -> Tuple[bytes, str, int, int]:
    """Returns (bytes, format extension, width, height) or raises ImageRejected."""
    # Rough pre-check on the encoded length so a huge payload isn't decoded at all.
    if len(image_base64) > settings.max_screenshot_bytes * 4 // 3 + 4:
        raise ImageRejected("image too large")
    try:
        data = base64.b64decode(image_base64, validate=True)
    except (binascii.Error, ValueError):
        raise ImageRejected("image_base64 is not valid base64")
    if len(data) > settings.max_screenshot_bytes:
        raise ImageRejected("image too large")
    try:
        with Image.open(io.BytesIO(data)) as probe:
            fmt = probe.format
            width, height = probe.size
            if fmt not in ALLOWED_FORMATS:
                raise ImageRejected("only PNG or JPEG images are accepted")
            if width * height > MAX_PIXELS or width < 1 or height < 1:
                raise ImageRejected("image dimensions out of range")
            probe.verify()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise ImageRejected("not a valid image")
    return data, ALLOWED_FORMATS[fmt], width, height


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "employee"


def upload_screenshot(data: bytes, employee_id: int, employee_name: str, taken_at: datetime,
                      device_uid: str, client_shot_id: int) -> dict:
    """Uploads to <folder>/<employee>/<YYYY-MM-DD>/. The public id is derived
    from (device, client shot id), so a retried upload overwrites the same
    asset instead of creating a duplicate."""
    _ensure_configured()
    folder = f"{settings.cloudinary_folder}/{employee_id}-{_slug(employee_name)}/{taken_at:%Y-%m-%d}"
    try:
        result = cloudinary.uploader.upload(
            io.BytesIO(data), folder=folder, public_id=f"{device_uid[:12]}-{client_shot_id}",
            type=DELIVERY_TYPE, resource_type="image", overwrite=True, unique_filename=False,
        )
    except Exception as exc:  # noqa: BLE001 — SDK raises various error types for network/auth problems
        raise StorageUnavailable(f"Cloudinary upload failed: {exc}") from exc
    return {
        "public_id": result["public_id"], "url": result["secure_url"], "width": result.get("width"),
        "height": result.get("height"), "bytes": result.get("bytes"), "format": result.get("format"),
    }


def signed_url(public_id: str, thumbnail: bool = False, download: bool = False) -> str:
    _ensure_configured()
    options: dict = {"type": DELIVERY_TYPE, "sign_url": True, "secure": True, "resource_type": "image"}
    if thumbnail:
        options["transformation"] = [THUMB_TRANSFORMATION]
    elif download:
        options["flags"] = "attachment"
    url, _ = cloudinary.utils.cloudinary_url(public_id, **options)
    return url


def delete_images(public_ids: Iterable[str]) -> List[str]:
    """Deletes in batches of 100; returns the ids Cloudinary confirmed (or
    reported as already gone), so only those DB rows get removed."""
    _ensure_configured()
    ids = list(public_ids)
    done: List[str] = []
    for i in range(0, len(ids), 100):
        batch = ids[i:i + 100]
        result = cloudinary.api.delete_resources(batch, type=DELIVERY_TYPE, resource_type="image")
        for pid, outcome in (result.get("deleted") or {}).items():
            if outcome in ("deleted", "not_found"):
                done.append(pid)
    return done
