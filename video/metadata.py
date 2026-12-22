from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class VideoMetadata:
    title: str | None = None
    description: str | None = None
    thumbnail: str | None = None
    duration: float | None = None
    uploader: str | None = None
    platform: str | None = None
    content_type: str | None = None
    estimated_filesize: int | None = None
    webpage_url: str | None = None
    width: int | None = None
    height: int | None = None


def metadata_from_ytdlp(info: dict[str, Any], platform: str, content_type: str) -> VideoMetadata:
    return VideoMetadata(
        title=_clean_text(info.get("title")),
        description=_clean_text(info.get("description") or info.get("caption")),
        thumbnail=_best_thumbnail(info),
        duration=_to_float(info.get("duration")),
        uploader=_clean_text(
            info.get("uploader")
            or info.get("channel")
            or info.get("creator")
            or info.get("artist")
        ),
        platform=platform,
        content_type=content_type,
        estimated_filesize=_estimate_filesize(info),
        webpage_url=info.get("webpage_url"),
        width=_to_int(info.get("width")),
        height=_to_int(info.get("height")),
    )


def _best_thumbnail(info: dict[str, Any]) -> str | None:
    thumbnail = info.get("thumbnail")
    if thumbnail:
        return str(thumbnail)

    thumbnails = info.get("thumbnails") or []
    if not thumbnails:
        return None

    def sort_key(item: dict[str, Any]) -> int:
        return int(item.get("width") or 0) * int(item.get("height") or 0)

    best = max(thumbnails, key=sort_key)
    return best.get("url")


def _estimate_filesize(info: dict[str, Any]) -> int | None:
    direct = info.get("filesize") or info.get("filesize_approx")
    if direct:
        return _to_int(direct)

    formats = info.get("formats") or []
    # Estimate size for a ~720p video stream + best audio stream (not the smallest 144p format)
    video_sizes: list[tuple[int, int]] = []
    audio_sizes: list[int] = []
    for item in formats:
        size = _to_int(item.get("filesize") or item.get("filesize_approx"))
        if not size:
            continue
        vcodec = item.get("vcodec")
        acodec = item.get("acodec")
        height = _to_int(item.get("height")) or 0
        if vcodec and vcodec != "none":
            if height <= 1280:
                video_sizes.append((height, size))
        elif acodec and acodec != "none":
            audio_sizes.append(size)

    if video_sizes:
        # Pick highest resolution <= 720 (or closest)
        preferred = [pair for pair in video_sizes if pair[0] <= 720]
        best_video_size = max(preferred or video_sizes, key=lambda x: (x[0], x[1]))[1]
        best_audio_size = max(audio_sizes) if audio_sizes else 0
        return best_video_size + best_audio_size

    if audio_sizes:
        return max(audio_sizes)

    return None


def _clean_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _to_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
