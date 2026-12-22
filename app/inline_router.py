from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from pathlib import Path

from aiogram import Bot, Router
from aiogram.enums import ParseMode
from aiogram.types import (
    ChosenInlineResult,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputMediaAudio,
    InputMediaPhoto,
    InputMediaVideo,
    InputTextMessageContent,
)

from app.config import Settings
from app.download_flow import downloader_for_task
from app.stats import StatsManager
from app.tasks import PendingTask
from downloader.base import InvalidUrlError, UnsupportedStoryUrlError, UnsupportedUrlError
from downloader.instagram_post_downloader import InstagramPostDownloader
from downloader.music_downloader import MusicDownloader
from downloader.platform_detector import detect_platform
from downloader.ytdlp_downloader import YtDlpDownloader
from storage.paths import create_task_work_dir, remove_task_work_dir
from telegram.captions import build_video_caption
from video.probe import probe_video

logger = logging.getLogger(__name__)

URL_PATTERN = re.compile(r"https?://[^\s<>()]+", re.IGNORECASE)


def create_inline_router(
    settings: Settings,
    download_semaphore: asyncio.Semaphore,
    stats: StatsManager,
) -> Router:
    router = Router()

    @router.inline_query()
    async def inline_query_handler(query: InlineQuery) -> None:
        raw = (query.query or "").strip()
        match = URL_PATTERN.search(raw)
        if not match:
            await query.answer(
                results=[
                    InlineQueryResultArticle(
                        id="help",
                        title="📥 Вставьте ссылку на видео, Reels, Shorts или трек",
                        description="YouTube, Instagram, TikTok, X, Spotify, SoundCloud, VK...",
                        input_message_content=InputTextMessageContent(
                            message_text="Отправьте ссылку боту или введите <code>@multifetcher_bot &lt;ссылка&gt;</code>",
                            parse_mode=ParseMode.HTML,
                        ),
                    )
                ],
                cache_time=60,
                is_personal=True,
            )
            return

        url = match.group(0).rstrip(".,;!?)>]\"'")
        try:
            detected = detect_platform(url)
        except (InvalidUrlError, UnsupportedStoryUrlError, UnsupportedUrlError):
            await query.answer(results=[], cache_time=5, is_personal=True)
            return

        res_id = hashlib.md5(url.encode("utf-8")).hexdigest()[:24]
        is_music = detected.content_type in {"music_track", "music_playlist"}
        action_title = (
            f"🎵 Отправить трек ({detected.platform})"
            if is_music
            else f"🎬 Отправить медиа ({detected.platform})"
        )
        # reply_markup is REQUIRED so Telegram provides inline_message_id in ChosenInlineResult
        loading_kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="⏳ Загружаю...", callback_data="noop")]]
        )

        await query.answer(
            results=[
                InlineQueryResultArticle(
                    id=res_id,
                    title=action_title,
                    description=url[:90],
                    input_message_content=InputTextMessageContent(
                        message_text=f"⏳ <b>Загружаю медиа из {detected.platform}...</b>",
                        parse_mode=ParseMode.HTML,
                    ),
                    reply_markup=loading_kb,
                )
            ],
            cache_time=5,
            is_personal=True,
        )

    @router.chosen_inline_result()
    async def chosen_inline_handler(chosen: ChosenInlineResult, bot: Bot) -> None:
        inline_message_id = chosen.inline_message_id
        if not inline_message_id:
            return

        match = URL_PATTERN.search(chosen.query or "")
        if not match:
            return
        url = match.group(0).rstrip(".,;!?)>]\"'")

        storage_chat_id = settings.inline_storage_chat_id or settings.admin_user_id
        if not storage_chat_id:
            await _edit_inline_error(
                bot,
                inline_message_id,
                "❌ Inline-режим не настроен (нужен INLINE_STORAGE_CHAT_ID или ADMIN_USER_ID).",
            )
            return

        try:
            detected = detect_platform(url)
        except Exception:
            await _edit_inline_error(bot, inline_message_id, "❌ Ссылка не поддерживается.")
            return

        work_dir = create_task_work_dir(settings, f"inline_{chosen.result_id}")
        await stats.add_user(chosen.from_user.id)

        async with download_semaphore:
            try:
                task = PendingTask(
                    task_id=f"inline_{chosen.result_id}",
                    user_id=chosen.from_user.id,
                    chat_id=storage_chat_id,
                    url=url,
                    platform=detected.platform,
                    content_type=detected.content_type,
                    work_dir=work_dir,
                )
                downloader = downloader_for_task(settings, task)

                if isinstance(downloader, MusicDownloader):
                    tracks = await downloader.download_tracks(url, work_dir)
                    t = tracks[0]
                    caption, _ = build_video_caption(t.metadata)
                    audio_input = _input_file(t.audio_path, settings.telegram_local_mode)
                    thumb = FSInputFile(t.thumbnail_path) if t.thumbnail_path else None
                    sent = await bot.send_audio(
                        chat_id=storage_chat_id,
                        audio=audio_input,
                        title=t.metadata.title or "Track",
                        performer=t.metadata.uploader or None,
                        thumbnail=thumb,
                        disable_notification=True,
                    )
                    file_id = sent.audio.file_id if sent.audio else None
                    await _cleanup_buffer_msg(bot, storage_chat_id, sent.message_id, settings)
                    if not file_id:
                        raise RuntimeError("No audio file_id returned")
                    await bot.edit_message_media(
                        inline_message_id=inline_message_id,
                        media=InputMediaAudio(
                            media=file_id,
                            caption=caption,
                            parse_mode=ParseMode.HTML,
                            title=t.metadata.title or "Track",
                            performer=t.metadata.uploader or None,
                        ),
                    )
                    await stats.increment_downloads()
                    return

                # Video or Instagram photo/reel
                metadata = None
                file_path: Path | None = None
                if detected.content_type == "instagram_post":
                    post_dl = InstagramPostDownloader(settings)
                    metadata = await post_dl.get_metadata(url)
                    files = await post_dl.download(url, work_dir)
                    file_path = files[0]
                else:
                    yt_dl = YtDlpDownloader(settings, detected.platform, detected.content_type)
                    try:
                        metadata = await yt_dl.get_metadata(url)
                        file_path = await yt_dl.download(url, work_dir, max_height=720)
                    except Exception:
                        if detected.platform == "Instagram":
                            post_dl = InstagramPostDownloader(settings)
                            metadata = await post_dl.get_metadata(url)
                            files = await post_dl.download(url, work_dir)
                            file_path = files[0]
                        else:
                            raise

                if not file_path or not file_path.exists():
                    raise RuntimeError("No media downloaded")

                caption, _ = build_video_caption(metadata) if metadata else ("", None)
                media_input = _input_file(file_path, settings.telegram_local_mode)

                if file_path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
                    sent = await bot.send_photo(
                        chat_id=storage_chat_id,
                        photo=media_input,
                        disable_notification=True,
                    )
                    file_id = sent.photo[-1].file_id if sent.photo else None
                    await _cleanup_buffer_msg(bot, storage_chat_id, sent.message_id, settings)
                    if not file_id:
                        raise RuntimeError("No photo file_id")
                    await bot.edit_message_media(
                        inline_message_id=inline_message_id,
                        media=InputMediaPhoto(media=file_id, caption=caption, parse_mode=ParseMode.HTML),
                    )
                else:
                    probe_kwargs = {}
                    try:
                        p = await probe_video(file_path)
                        if p.width:
                            probe_kwargs["width"] = p.width
                        if p.height:
                            probe_kwargs["height"] = p.height
                        if p.duration:
                            probe_kwargs["duration"] = max(1, round(p.duration))
                    except Exception:
                        pass
                    sent = await bot.send_video(
                        chat_id=storage_chat_id,
                        video=media_input,
                        supports_streaming=True,
                        disable_notification=True,
                        **probe_kwargs,
                    )
                    file_id = sent.video.file_id if sent.video else None
                    await _cleanup_buffer_msg(bot, storage_chat_id, sent.message_id, settings)
                    if not file_id:
                        raise RuntimeError("No video file_id")
                    await bot.edit_message_media(
                        inline_message_id=inline_message_id,
                        media=InputMediaVideo(
                            media=file_id,
                            caption=caption,
                            parse_mode=ParseMode.HTML,
                            supports_streaming=True,
                            **probe_kwargs,
                        ),
                    )
                await stats.increment_downloads()
            except Exception as exc:
                logger.warning("Inline download failed for %s: %s", url, exc)
                await _edit_inline_error(
                    bot,
                    inline_message_id,
                    f"❌ Не удалось загрузить медиа через inline.\nПопробуйте отправить ссылку напрямую боту:\n{url}",
                )
            finally:
                try:
                    remove_task_work_dir(work_dir, settings)
                except Exception:
                    pass

    return router


def _input_file(file_path: Path, use_file_uri: bool):
    return file_path.resolve().as_uri() if use_file_uri else FSInputFile(file_path)


async def _cleanup_buffer_msg(bot: Bot, chat_id: int, message_id: int, settings: Settings) -> None:
    # Delete buffer message right after extracting file_id so admin chat / buffer stays clean
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass


async def _edit_inline_error(bot: Bot, inline_message_id: str, text: str) -> None:
    try:
        await bot.edit_message_text(
            inline_message_id=inline_message_id,
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=None,
            disable_web_page_preview=True,
        )
    except Exception:
        pass
