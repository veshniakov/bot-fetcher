from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path
from typing import Any

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.types import Message

from app.config import Settings
from app.stats import StatsManager
from app.tasks import (
    COMPLETED,
    DOWNLOADING,
    FAILED,
    SENDING,
    PendingTask,
    PendingTaskStore,
)
from downloader.base import DownloadError, InstagramAuthError
from downloader.instagram_post_downloader import InstagramPostDownloader
from downloader.instagram_story_downloader import InstagramStoryDownloader
from downloader.music_downloader import MusicDownloader
from downloader.ytdlp_downloader import YtDlpDownloader
from storage.paths import file_size, remove_task_work_dir
from telegram.sender import (
    send_audio_result,
    send_media_group_result,
    send_photo_result,
    send_video_result,
)
from utils.formatting import url_domain
from utils.progress import DownloadProgressReporter
from video.metadata import VideoMetadata
from video.probe import probe_video

logger = logging.getLogger(__name__)

DOWNLOAD_FAILED_MESSAGE = (
    "Не удалось получить медиа. Возможно, ссылка приватная или сервис временно ограничил доступ."
)
TOO_LARGE_MESSAGE = (
    "Не удалось подобрать версию видео, которая помещается в лимит Telegram Bot API Server."
)
INTERNAL_ERROR_MESSAGE = "Произошла ошибка при обработке ссылки."
INSTAGRAM_USER_AUTH_MESSAGE = (
    "Не удалось получить Instagram-видео. Возможно, нужна повторная авторизация Instagram."
)
INSTAGRAM_ADMIN_AUTH_MESSAGE = (
    "Instagram-сессия устарела или недоступна. Нужно обновить cookies/session на сервере."
)


def downloader_for_task(settings: Settings, task: PendingTask):
    if task.content_type in {"music_track", "music_playlist"}:
        return MusicDownloader(settings, task.platform, task.content_type)
    if task.content_type == "instagram_story":
        return InstagramStoryDownloader(settings)
    if task.content_type == "instagram_post":
        return InstagramPostDownloader(settings)
    return YtDlpDownloader(settings, task.platform, task.content_type)


async def execute_download_flow(
    bot: Bot,
    task: PendingTask,
    target: str,
    status_message: Message | None,
    store: PendingTaskStore,
    settings: Settings,
    stats: StatsManager,
    download_semaphore: asyncio.Semaphore,
) -> None:
    reporter = DownloadProgressReporter(status_message) if status_message else None

    if download_semaphore.locked() and status_message:
        await safe_edit_text(status_message, "⏳ <b>Очередь сервера занята. Ожидайте...</b>")

    async with download_semaphore:
        await store.set_status(task.task_id, DOWNLOADING)
        started_domain = task.context.get("domain") or url_domain(task.url)
        work_dir = task.work_dir or settings.workdir

        if reporter:
            await reporter.start()

        try:
            if target == "music" or task.content_type in {"music_track", "music_playlist"}:
                await _handle_music_download(
                    bot=bot,
                    task=task,
                    work_dir=work_dir,
                    status_message=status_message,
                    reporter=reporter,
                    store=store,
                    settings=settings,
                    stats=stats,
                )
                return

            if target == "audio":
                await _handle_audio_download(
                    bot=bot,
                    task=task,
                    work_dir=work_dir,
                    status_message=status_message,
                    reporter=reporter,
                    store=store,
                    settings=settings,
                    stats=stats,
                )
                return

            all_media = await _download_media_files(
                task=task,
                target=target,
                work_dir=work_dir,
                status_message=status_message,
                reporter=reporter,
                store=store,
                settings=settings,
            )

            if not all_media:
                raise DownloadError("No downloaded files found")

            total_size = sum(file_size(p) for p in all_media)
            logger.info(
                "download_ok user_id=%s platform=%s domain=%s files_count=%s total_size=%s",
                task.user_id,
                task.platform,
                started_domain,
                len(all_media),
                total_size,
            )

            if total_size > settings.telegram_upload_limit_bytes:
                await remove_task(task, store, settings, FAILED)
                if status_message:
                    await safe_edit_text(status_message, TOO_LARGE_MESSAGE)
                return

            await store.set_status(task.task_id, SENDING)
            metadata = task.metadata or _fallback_metadata(task)

            if len(all_media) > 1:
                if status_message:
                    await safe_edit_text(
                        status_message,
                        f"📤 <b>Отправка альбома ({len(all_media)} медиа) в Telegram...</b>",
                    )
                await send_media_group_result(
                    bot,
                    chat_id=task.chat_id,
                    file_paths=all_media,
                    metadata=metadata,
                    use_file_uri=settings.telegram_local_mode,
                )
            else:
                single_file = all_media[0]
                if single_file.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
                    if status_message:
                        await safe_edit_text(status_message, "📤 <b>Отправка фото в Telegram...</b>")
                    await send_photo_result(
                        bot,
                        chat_id=task.chat_id,
                        file_path=single_file,
                        metadata=metadata,
                        use_file_uri=settings.telegram_local_mode,
                    )
                else:
                    if status_message:
                        await safe_edit_text(status_message, "📤 <b>Отправка видео в Telegram...</b>")
                    await send_video_result(
                        bot,
                        chat_id=task.chat_id,
                        file_path=single_file,
                        metadata=metadata,
                        use_file_uri=settings.telegram_local_mode,
                    )

            await stats.increment_downloads()
            if status_message:
                await safe_delete_message(status_message)
            await remove_task(task, store, settings, COMPLETED)

        except InstagramAuthError:
            if reporter:
                await reporter.stop()
            await remove_task(task, store, settings, FAILED)
            await notify_instagram_auth_problem(bot, settings)
            if status_message:
                await safe_edit_text(status_message, INSTAGRAM_USER_AUTH_MESSAGE)
        except DownloadError:
            if reporter:
                await reporter.stop()
            await remove_task(task, store, settings, FAILED)
            if status_message:
                await safe_edit_text(status_message, DOWNLOAD_FAILED_MESSAGE)
        except Exception:
            if reporter:
                await reporter.stop()
            logger.exception("Unhandled download flow error task_id=%s user_id=%s", task.task_id, task.user_id)
            await remove_task(task, store, settings, FAILED)
            if status_message:
                await safe_edit_text(status_message, INTERNAL_ERROR_MESSAGE)
        finally:
            if reporter:
                await reporter.stop()


async def _handle_music_download(
    *,
    bot: Bot,
    task: PendingTask,
    work_dir: Path,
    status_message: Message | None,
    reporter: DownloadProgressReporter | None,
    store: PendingTaskStore,
    settings: Settings,
    stats: StatsManager,
) -> None:
    if status_message:
        await safe_edit_text(status_message, f"🎵 <b>Скачиваю музыку ({task.platform})...</b>")

    music_dl = MusicDownloader(settings, task.platform, task.content_type)
    tracks = await music_dl.download_tracks(
        task.url,
        work_dir,
        progress_hook=reporter.ytdlp_hook if reporter else None,
    )
    if reporter:
        await reporter.stop()

    await store.set_status(task.task_id, SENDING)
    total = len(tracks)
    for idx, t in enumerate(tracks, 1):
        if status_message and total > 1:
            await safe_edit_text(status_message, f"📤 <b>Отправка трека {idx}/{total}...</b>")
        elif status_message:
            await safe_edit_text(status_message, "📤 <b>Отправка аудио в Telegram...</b>")
        await send_audio_result(
            bot,
            chat_id=task.chat_id,
            file_path=t.audio_path,
            metadata=t.metadata,
            use_file_uri=settings.telegram_local_mode,
            thumbnail_path=t.thumbnail_path,
        )

    await stats.increment_downloads()
    if status_message:
        await safe_delete_message(status_message)
    await remove_task(task, store, settings, COMPLETED)


async def _handle_audio_download(
    *,
    bot: Bot,
    task: PendingTask,
    work_dir: Path,
    status_message: Message | None,
    reporter: DownloadProgressReporter | None,
    store: PendingTaskStore,
    settings: Settings,
    stats: StatsManager,
) -> None:
    downloader = YtDlpDownloader(settings, task.platform, task.content_type)
    try:
        audio_path = await downloader.download_audio(
            task.url,
            work_dir,
            progress_hook=reporter.ytdlp_hook if reporter else None,
            clip_range=task.clip_range,
        )
    except Exception as audio_exc:
        if task.platform == "Instagram" and task.content_type != "instagram_story":
            logger.warning("yt-dlp audio failed on Instagram, falling back to ffmpeg: %s", audio_exc)
            post_dl = InstagramPostDownloader(settings)
            files = await post_dl.download(
                task.url,
                work_dir,
                progress_hook=reporter.ytdlp_hook if reporter else None,
            )
            video_file = next(
                (f for f in files if f.suffix.lower() in {".mp4", ".mov", ".mkv", ".webm"}),
                None,
            )
            if not video_file:
                raise DownloadError("No video stream found to extract audio") from audio_exc
            audio_path = work_dir / "audio.mp3"
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-y",
                "-i",
                str(video_file),
                "-vn",
                "-acodec",
                "libmp3lame",
                "-b:a",
                "192k",
                str(audio_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await proc.communicate()
            if not audio_path.exists():
                raise DownloadError("Failed to extract audio from Instagram video") from audio_exc
        else:
            raise

    if reporter:
        await reporter.stop()
    if status_message:
        await safe_edit_text(status_message, "📤 <b>Отправка аудио в Telegram...</b>")

    await store.set_status(task.task_id, SENDING)
    await send_audio_result(
        bot,
        chat_id=task.chat_id,
        file_path=audio_path,
        metadata=task.metadata or _fallback_metadata(task),
        use_file_uri=settings.telegram_local_mode,
    )
    await stats.increment_downloads()
    if status_message:
        await safe_delete_message(status_message)
    await remove_task(task, store, settings, COMPLETED)


async def _download_media_files(
    *,
    task: PendingTask,
    target: str,
    work_dir: Path,
    status_message: Message | None,
    reporter: DownloadProgressReporter | None,
    store: PendingTaskStore,
    settings: Settings,
) -> list[Path]:
    if task.content_type == "instagram_post":
        if status_message:
            await safe_edit_text(status_message, "⏳ <b>Скачиваю публикацию Instagram...</b>")
        post_dl = InstagramPostDownloader(settings)
        all_media = await post_dl.download(
            task.url,
            work_dir,
            progress_hook=reporter.ytdlp_hook if reporter else None,
        )
        if reporter:
            await reporter.stop()
        return all_media

    target_height = int(target) if target.isdigit() else 720
    try:
        downloaded_path = await _download_with_quality_fallback(
            task,
            settings,
            target_height=target_height,
            progress_hook=reporter.ytdlp_hook if reporter else None,
        )
        if reporter:
            await reporter.stop()
        await store.update(task.task_id, downloaded_file_path=downloaded_path)
        await _log_downloaded_media_probe(task, downloaded_path)
        all_media = YtDlpDownloader._find_all_downloaded_files(work_dir)
        if not all_media and downloaded_path.exists():
            all_media = [downloaded_path]
        return all_media
    except Exception as dl_exc:
        if task.platform == "Instagram" and task.content_type != "instagram_story":
            logger.warning("Yt-dlp failed on Instagram, falling back to InstagramPostDownloader: %s", dl_exc)
            if status_message:
                await safe_edit_text(status_message, "⏳ <b>Скачиваю публикацию Instagram...</b>")
            post_dl = InstagramPostDownloader(settings)
            all_media = await post_dl.download(
                task.url,
                work_dir,
                progress_hook=reporter.ytdlp_hook if reporter else None,
            )
            if reporter:
                await reporter.stop()
            return all_media
        raise


async def _download_with_quality_fallback(
    task: PendingTask,
    settings: Settings,
    target_height: int = 720,
    progress_hook: Any = None,
) -> Path:
    if task.content_type == "instagram_story":
        return await InstagramStoryDownloader(settings).download(task.url, task.work_dir or settings.workdir)

    downloader = YtDlpDownloader(settings, task.platform, task.content_type)
    work_dir = task.work_dir or settings.workdir

    possible_heights = [1080, 720, 480, 360]
    heights = [h for h in possible_heights if h <= target_height] or [target_height]

    last_path: Path | None = None
    for height in heights:
        _clear_work_dir_files(work_dir)
        path = await downloader.download(
            task.url,
            work_dir,
            max_height=height,
            progress_hook=progress_hook,
            clip_range=task.clip_range,
        )
        last_path = path
        size = file_size(path)
        logger.info(
            "download_candidate task_id=%s user_id=%s max_height=%s size=%s limit=%s",
            task.task_id,
            task.user_id,
            height,
            size,
            settings.telegram_upload_limit_bytes,
        )
        if size <= settings.telegram_upload_limit_bytes:
            return path

    if last_path is None:
        raise DownloadError("No downloaded file")
    return last_path


async def remove_task(
    task: PendingTask,
    store: PendingTaskStore,
    settings: Settings,
    status: str,
) -> None:
    await store.set_status(task.task_id, status)
    await store.remove(task.task_id)
    try:
        remove_task_work_dir(task.work_dir, settings)
    except Exception:
        logger.exception("Failed to remove task workdir task_id=%s", task.task_id)


async def notify_instagram_auth_problem(bot: Bot, settings: Settings) -> None:
    if settings.admin_user_id is None:
        return
    try:
        await bot.send_message(
            chat_id=settings.admin_user_id,
            text=INSTAGRAM_ADMIN_AUTH_MESSAGE,
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        logger.exception("Failed to notify admin about Instagram auth problem")


async def safe_edit_text(message: Message, text: str) -> None:
    try:
        await message.edit_text(text)
    except Exception:
        pass


async def safe_delete_message(message: Message) -> None:
    try:
        await message.delete()
    except Exception:
        pass


def _clear_work_dir_files(work_dir: Path) -> None:
    work_dir.mkdir(parents=True, exist_ok=True)
    for path in work_dir.iterdir():
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)


def _fallback_metadata(task: PendingTask) -> VideoMetadata:
    return VideoMetadata(title="Видео", platform=task.platform, content_type=task.content_type)


async def _log_downloaded_media_probe(task: PendingTask, downloaded_path: Path) -> None:
    try:
        probe = await probe_video(downloaded_path)
    except Exception:
        logger.info("probe_failed task_id=%s user_id=%s", task.task_id, task.user_id, exc_info=True)
        return

    logger.info(
        "download_probe task_id=%s user_id=%s video_codec=%s audio_codec=%s width=%s height=%s duration=%s",
        task.task_id,
        task.user_id,
        probe.video_codec,
        probe.audio_codec,
        probe.width,
        probe.height,
        probe.duration,
    )
