from __future__ import annotations

from html import escape

from utils.formatting import format_duration, format_size
from video.metadata import VideoMetadata

TELEGRAM_CAPTION_LIMIT = 1024
TELEGRAM_MESSAGE_LIMIT = 4096


def build_preview_caption(
    metadata: VideoMetadata,
    *,
    clip_range: tuple[int, int] | None = None,
) -> str:
    if metadata.content_type == "instagram_story":
        lines = ["<b>Нашёл Instagram Story:</b>", ""]
        if metadata.uploader:
            lines.append(f"<b>Автор:</b> {escape(metadata.uploader)}")
        lines.append("<b>Тип:</b> Story")
        duration = format_duration(metadata.duration)
        if duration:
            lines.append(f"<b>Длительность:</b> {escape(duration)}")
        lines.extend(["", "Это то видео, которое нужно скачать?"])
        return "\n".join(lines)

    if metadata.content_type == "instagram_post":
        lines = ["<b>Нашёл публикацию Instagram:</b>", ""]
        if metadata.title:
            lines.append(f"<b>Описание:</b> {escape(metadata.title)}")
        if metadata.uploader:
            lines.append(f"<b>Автор:</b> {escape(metadata.uploader)}")
        lines.extend(["", "Скачать эту публикацию?"])
        return "\n".join(lines)

    if metadata.content_type in {"music_track", "music_playlist"}:
        header = "🎧 <b>Нашёл плейлист/альбом:</b>" if metadata.content_type == "music_playlist" else "🎵 <b>Нашёл трек:</b>"
        lines = [header, ""]
        if metadata.title:
            lines.append(f"<b>Название:</b> {escape(metadata.title)}")
        if metadata.uploader:
            lines.append(f"<b>Исполнитель:</b> {escape(metadata.uploader)}")
        if metadata.platform:
            lines.append(f"<b>Источник:</b> {escape(metadata.platform)}")
        duration = format_duration(metadata.duration)
        if duration:
            lines.append(f"<b>Длительность:</b> {escape(duration)}")
        lines.extend(["", "Скачать в MP3 с обложкой и тегами?"])
        return "\n".join(lines)

    lines = ["<b>Нашёл видео:</b>", ""]
    if metadata.title:
        lines.append(f"<b>Название:</b> {escape(metadata.title)}")
    if metadata.platform:
        lines.append(f"<b>Источник:</b> {escape(metadata.platform)}")
    if metadata.uploader:
        lines.append(f"<b>Автор:</b> {escape(metadata.uploader)}")
    if clip_range:
        start_s, end_s = clip_range
        start_fmt = format_duration(start_s) or "00:00"
        end_fmt = format_duration(end_s) or "00:00"
        lines.append(f"<b>✂️ Фрагмент:</b> {escape(start_fmt)} – {escape(end_fmt)}")
    else:
        duration = format_duration(metadata.duration)
        if duration:
            lines.append(f"<b>Длительность:</b> {escape(duration)}")
        estimated_size = format_size(metadata.estimated_filesize)
        if estimated_size:
            lines.append(f"<b>Примерный размер (720p):</b> {escape(estimated_size)}")
    lines.extend(["", "Выберите формат для скачивания:"])
    return "\n".join(lines)


def build_video_caption(metadata: VideoMetadata) -> tuple[str, str | None]:
    title = metadata.title or "Видео"
    description = metadata.description or ""
    source_url = metadata.webpage_url or ""

    caption = _build_video_caption_text(title=title, source_url=source_url, description=description)
    if len(caption) <= TELEGRAM_CAPTION_LIMIT:
        return caption, None

    trimmed_title = title
    while len(_build_video_caption_text(title=trimmed_title, source_url=source_url, description="")) > TELEGRAM_CAPTION_LIMIT:
        if len(trimmed_title) <= 1:
            break
        trimmed_title = _trim_tail(trimmed_title, max(1, len(trimmed_title) - 10))

    while (
        source_url
        and len(_build_video_caption_text(title=trimmed_title, source_url=source_url, description=""))
        > TELEGRAM_CAPTION_LIMIT
    ):
        next_limit = max(0, int(len(source_url) * 0.9))
        if next_limit >= len(source_url):
            next_limit = len(source_url) - 1
        source_url = _trim_tail(source_url, next_limit)

    base_caption = _build_video_caption_text(title=trimmed_title, source_url=source_url, description="")
    return base_caption, description or None


def split_plain_text_as_html(text: str, limit: int = TELEGRAM_MESSAGE_LIMIT) -> list[str]:
    chunks: list[str] = []
    remaining = text

    while remaining:
        take = min(len(remaining), limit)
        while take > 1 and len(escape(remaining[:take])) > limit:
            take = max(1, int(take * 0.9))

        if take < len(remaining):
            split_at = remaining.rfind("\n", 0, take)
            if split_at < take // 2:
                split_at = remaining.rfind(" ", 0, take)
            if split_at >= take // 2:
                take = split_at

        chunk = remaining[:take].strip()
        if chunk:
            chunks.append(escape(chunk))
        remaining = remaining[take:].strip()

    return chunks


def _build_video_caption_text(*, title: str, source_url: str, description: str) -> str:
    lines = [f"<b>{escape(title)}</b>"]
    if source_url:
        lines.extend(["", escape(source_url)])
    if description:
        lines.extend(["", escape(description)])
    return "\n".join(lines)


def _trim_tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rstrip()
