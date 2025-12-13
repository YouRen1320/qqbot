"""Opt-in, bounded local archive for positively reviewed community images."""

from __future__ import annotations

import hashlib
from pathlib import Path

_MIME_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}
_ARCHIVE_SCOPES = frozenset({"highlights", "capsules"})


def _detected_mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _archive_reviewed_image(
    data: bytes,
    mime_type: str,
    *,
    group_id: int,
    scope: str,
    enabled: bool,
    max_mb: int,
    data_root: Path,
) -> str:
    if not enabled:
        return ""
    if scope not in _ARCHIVE_SCOPES:
        raise ValueError("unsupported community media archive scope")
    extension = _MIME_EXTENSIONS.get(mime_type)
    if extension is None:
        raise ValueError("unsupported community media MIME type")
    if not data or len(data) > max_mb * 1024 * 1024:
        raise ValueError("community media exceeds configured size limit")
    if _detected_mime(data) != mime_type:
        raise ValueError("community media signature does not match MIME type")
    if group_id <= 0:
        raise ValueError("group_id must be positive")
    digest = hashlib.sha256(data).hexdigest()
    root = data_root.resolve()
    directory = (root / "community" / scope / str(group_id)).resolve()
    if root not in directory.parents:
        raise ValueError("community archive path escapes data root")
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / f"{digest}{extension}"
    if not destination.exists():
        destination.write_bytes(data)
    return str(destination)


def archive_reviewed_image(
    data: bytes,
    mime_type: str,
    *,
    group_id: int,
    enabled: bool,
    max_mb: int,
    data_root: Path,
) -> str:
    """Backwards-compatible highlight archive entrypoint."""
    return _archive_reviewed_image(
        data,
        mime_type,
        group_id=group_id,
        scope="highlights",
        enabled=enabled,
        max_mb=max_mb,
        data_root=data_root,
    )


def archive_capsule_image(
    data: bytes,
    mime_type: str,
    *,
    group_id: int,
    enabled: bool,
    max_mb: int,
    data_root: Path,
) -> str:
    """Archive a reviewed image for one time capsule."""
    return _archive_reviewed_image(
        data,
        mime_type,
        group_id=group_id,
        scope="capsules",
        enabled=enabled,
        max_mb=max_mb,
        data_root=data_root,
    )


def delete_archived_media(
    media_ref: str,
    *,
    data_root: Path,
    scopes: tuple[str, ...] = ("highlights",),
) -> bool:
    if not media_ref:
        return False
    valid_scopes = tuple(scope for scope in scopes if scope in _ARCHIVE_SCOPES)
    if not valid_scopes:
        return False
    path = Path(media_ref).resolve()
    roots = tuple((data_root / "community" / scope).resolve() for scope in valid_scopes)
    if not path.is_file() or not any(root in path.parents for root in roots):
        return False
    path.unlink()
    return True
