from __future__ import annotations

import logging
from pathlib import Path

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile, InputMediaPhoto, InputMediaVideo, Message

from telegram.captions import build_preview_caption, build_video_caption, split_plain_text_as_html
from telegram.keyboards import download_confirmation_keyboard
from video.metadata import VideoMetadata
from video.probe import probe_video

logger = logging.getLogger(__name__)

MEDIA_GROUP_LIMIT = 10


async def send_preview(
    message: Message,
    metadata: VideoMetadata,
    task_id: str,
    *,
    clip_range: tuple[int, int] | None = None,
) -> None:
    caption = build_preview_caption(metadata, clip_range=clip_range)
    is_album_or_photo = metadata.content_type == "instagram_post"
    is_music = metadata.content_type in {"music_track", "music_playlist"}
    keyboard = download_confirmation_keyboard(
        task_id,
        is_album_or_photo=is_album_or_photo,
        is_music=is_music,
    )
    if metadata.thumbnail:
        try:
            await message.answer_photo(
                photo=metadata.thumbnail,
                caption=caption,
                reply_markup=keyboard,
                parse_mode=ParseMode.HTML,
            )
            return
        except TelegramBadRequest:
            logger.info("Telegram rejected preview thumbnail, falling back to text")

    await message.answer(caption, reply_markup=keyboard, parse_mode=ParseMode.HTML)


async def send_video_result(
    bot: Bot,
    *,
    chat_id: int,
    file_path: Path,
    metadata: VideoMetadata,
    use_file_uri: bool = False,
) -> None:
    caption, extra_description = build_video_caption(metadata)
    video = _file_uri(file_path) if use_file_uri else FSInputFile(file_path)
    kwargs = {
        "chat_id": chat_id,
        "video": video,
        "caption": caption,
        "parse_mode": ParseMode.HTML,
        "supports_streaming": True,
    }
    kwargs.update(await _video_display_kwargs(file_path))

    try:
        await bot.send_video(**kwargs, show_caption_above_media=True)
    except TypeError:
        await bot.send_video(**kwargs)

    await _send_extra_description(bot, chat_id, extra_description)


async def send_photo_result(
    bot: Bot,
    *,
    chat_id: int,
    file_path: Path,
    metadata: VideoMetadata,
    use_file_uri: bool = False,
) -> None:
    caption, extra_description = build_video_caption(metadata)
    photo = _file_uri(file_path) if use_file_uri else FSInputFile(file_path)

    await bot.send_photo(
        chat_id=chat_id,
        photo=photo,
        caption=caption,
        parse_mode=ParseMode.HTML,
    )
    await _send_extra_description(bot, chat_id, extra_description)


async def send_audio_result(
    bot: Bot,
    *,
    chat_id: int,
    file_path: Path,
    metadata: VideoMetadata,
    use_file_uri: bool = False,
    thumbnail_path: Path | None = None,
) -> None:
    caption, extra_description = build_video_caption(metadata)
    audio = _file_uri(file_path) if use_file_uri else FSInputFile(file_path)
    duration = max(1, round(metadata.duration)) if metadata.duration else None
    thumb = FSInputFile(thumbnail_path) if (thumbnail_path and thumbnail_path.exists()) else None

    await bot.send_audio(
        chat_id=chat_id,
        audio=audio,
        caption=caption,
        title=metadata.title or "Аудиозапись",
        performer=metadata.uploader or None,
        duration=duration,
        thumbnail=thumb,
        parse_mode=ParseMode.HTML,
    )
    await _send_extra_description(bot, chat_id, extra_description)


async def send_media_group_result(
    bot: Bot,
    *,
    chat_id: int,
    file_paths: list[Path],
    metadata: VideoMetadata,
    use_file_uri: bool = False,
) -> None:
    if not file_paths:
        return

    caption, extra_description = build_video_caption(metadata)

    for chunk_start in range(0, len(file_paths), MEDIA_GROUP_LIMIT):
        chunk = file_paths[chunk_start : chunk_start + MEDIA_GROUP_LIMIT]
        media_list: list[InputMediaPhoto | InputMediaVideo] = []

        for idx, path in enumerate(chunk):
            media_file = _file_uri(path) if use_file_uri else FSInputFile(path)
            attach_caption = chunk_start == 0 and idx == 0
            ext = path.suffix.lower()

            if ext in {".jpg", ".jpeg", ".png", ".webp"}:
                media_list.append(
                    InputMediaPhoto(
                        media=media_file,
                        caption=caption if attach_caption else None,
                        parse_mode=ParseMode.HTML if attach_caption else None,
                    )
                )
            else:
                display_kwargs = await _video_display_kwargs(path)
                media_list.append(
                    InputMediaVideo(
                        media=media_file,
                        caption=caption if attach_caption else None,
                        parse_mode=ParseMode.HTML if attach_caption else None,
                        supports_streaming=True,
                        **display_kwargs,
                    )
                )

        if len(media_list) == 1:
            single = chunk[0]
            if single.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
                await bot.send_photo(
                    chat_id=chat_id,
                    photo=_file_uri(single) if use_file_uri else FSInputFile(single),
                )
            else:
                display_kwargs = await _video_display_kwargs(single)
                await bot.send_video(
                    chat_id=chat_id,
                    video=_file_uri(single) if use_file_uri else FSInputFile(single),
                    supports_streaming=True,
                    **display_kwargs,
                )
        else:
            await bot.send_media_group(chat_id=chat_id, media=media_list)

    await _send_extra_description(bot, chat_id, extra_description)


async def _send_extra_description(bot: Bot, chat_id: int, extra_description: str | None) -> None:
    if not extra_description:
        return
    for chunk in split_plain_text_as_html(extra_description):
        await bot.send_message(
            chat_id=chat_id,
            text=chunk,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )


def _file_uri(file_path: Path) -> str:
    return file_path.resolve().as_uri()


async def _video_display_kwargs(file_path: Path) -> dict[str, int]:
    try:
        probe = await probe_video(file_path)
    except Exception:
        logger.info("Failed to probe video before sending", exc_info=True)
        return {}

    kwargs: dict[str, int] = {}
    if probe.width and probe.width > 0:
        kwargs["width"] = probe.width
    if probe.height and probe.height > 0:
        kwargs["height"] = probe.height
    if probe.duration and probe.duration > 0:
        kwargs["duration"] = max(1, round(probe.duration))
    return kwargs
