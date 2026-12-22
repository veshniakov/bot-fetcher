from __future__ import annotations

import asyncio
import logging
import re

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, KeyboardButton, Message, ReplyKeyboardMarkup

from app.config import Settings
from app.download_flow import (
    INSTAGRAM_USER_AUTH_MESSAGE,
    INTERNAL_ERROR_MESSAGE,
    downloader_for_task,
    execute_download_flow,
    notify_instagram_auth_problem,
    remove_task,
)
from app.stats import StatsManager
from app.tasks import (
    CANCELLED,
    FAILED,
    WAITING_DOWNLOAD_CONFIRMATION,
    PendingTask,
    PendingTaskStore,
)
from app.user_settings import UserSettingsManager
from downloader.base import (
    InstagramAuthError,
    InvalidUrlError,
    MetadataError,
    UnsupportedStoryUrlError,
    UnsupportedUrlError,
)
from downloader.instagram_post_downloader import InstagramPostDownloader
from downloader.platform_detector import SUPPORTED_MESSAGE, detect_platform
from storage.paths import create_task_work_dir, remove_task_work_dir
from telegram.keyboards import mode_settings_keyboard
from telegram.sender import send_preview
from utils.formatting import format_duration

logger = logging.getLogger(__name__)

URL_PATTERN = re.compile(r"https?://[^\s<>()]+", re.IGNORECASE)
CLIP_RANGE_PATTERN = re.compile(
    r"(?<!\d)(\d{1,2}:\d{2}(?::\d{2})?)\s*[-–—]\s*(\d{1,2}:\d{2}(?::\d{2})?)(?!\d)"
)

BROKEN_LINK_MESSAGE = "Не удалось распознать ссылку."
NO_METADATA_MESSAGE = (
    "Не удалось получить информацию о медиа. Возможно, ссылка приватная "
    "или сервис временно ограничил доступ."
)
SPECIFIC_STORY_REQUIRED_MESSAGE = (
    "Для Instagram Stories нужна ссылка на конкретную Story, а не общий профиль/stories."
)


def create_router(
    settings: Settings,
    store: PendingTaskStore,
    download_semaphore: asyncio.Semaphore,
    stats: StatsManager,
    user_settings: UserSettingsManager,
) -> Router:
    router = Router()

    def is_admin(user_id: int) -> bool:
        return settings.admin_user_id is not None and user_id == settings.admin_user_id

    @router.message(Command("id"))
    async def id_command(message: Message) -> None:
        if message.from_user is None:
            return
        await message.answer(
            f"Ваш Telegram ID: <code>{message.from_user.id}</code>\n"
            f"ID этого чата: <code>{message.chat.id}</code>"
        )

    @router.message(Command("start"))
    async def start_command(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        reply_markup = None
        if is_admin(user_id) and message.chat.type == "private":
            reply_markup = ReplyKeyboardMarkup(
                keyboard=[[KeyboardButton(text="📊 Статистика")]],
                resize_keyboard=True,
            )

        await message.answer(
            "👋 <b>Привет!</b> Я скачиваю видео, фото-карусели и музыку с обложками.\n\n"
            "📥 <b>Видео и фото:</b>\n"
            "• YouTube &amp; Shorts (с обрезкой по таймкодам <code>1:20-2:45</code>)\n"
            "• Instagram (Reels, посты, карусели до 20 медиа, Stories)\n"
            "• TikTok (без водяного знака), X/Twitter, Reddit, Pinterest, VK\n\n"
            "🎧 <b>Музыка (MP3 + обложка и теги):</b>\n"
            "• Яндекс Музыка и Spotify (треки, альбомы, плейлисты)\n"
            "• SoundCloud, Apple Music, Shazam, YouTube Music\n\n"
            "✨ <b>Дополнительно:</b>\n"
            "• /watch — подписка на новые видео YouTube-каналов\n"
            "• /mode — Быстрый режим (авто-скачивание)\n"
            "• Групповые чаты (/groupmode) и Inline (<code>@multifetcher_bot ссылка</code>)",
            reply_markup=reply_markup,
        )

    @router.message(Command("help"))
    async def help_command(message: Message) -> None:
        await message.answer(
            "📖 <b>Как пользоваться ботом:</b>\n\n"
            "1. Отправьте ссылку на видео, пост или трек (можно до 5 ссылок подряд).\n"
            "2. Выберите формат: <b>720p / 1080p / 480p / MP3</b>.\n\n"
            "✂️ <b>Обрезка по таймкодам:</b>\n"
            "<code>https://youtu.be/... 1:20-2:45</code> — скачает только выбранный фрагмент.\n\n"
            "🎧 <b>Музыка и плейлисты:</b>\n"
            "Кидайте ссылки из <b>Яндекс Музыки, Spotify, SoundCloud, Apple Music, Shazam, YouTube Music</b> — бот пришлёт MP3 с обложкой и ID3-тегами (до 15 треков в плейлисте).\n\n"
            "📡 <b>Подписки на YouTube:</b>\n"
            "• <code>/watch @handle</code> — подписаться на канал\n"
            "• /subscriptions — управлять подписками и авто-скачиванием\n\n"
            "💬 <b>Группы и Inline:</b>\n"
            "• Добавьте бота в группу — он сам превращает ссылки в видео (настройка: /groupmode).\n"
            "• В любом чате введите <code>@multifetcher_bot &lt;ссылка&gt;</code>.\n\n"
            "⚡ /mode — переключить Быстрый режим."
        )

    @router.message(Command("mode"))
    async def mode_command(message: Message) -> None:
        if message.from_user is None:
            return
        is_quick = await user_settings.is_quick_mode(message.from_user.id)
        await message.answer(
            _mode_status_text(is_quick),
            reply_markup=mode_settings_keyboard(is_quick),
        )

    @router.callback_query(F.data == "toggle_quick_mode")
    async def toggle_quick_mode_callback(callback: CallbackQuery) -> None:
        if callback.from_user is None:
            return
        new_val = await user_settings.toggle_quick_mode(callback.from_user.id)
        await callback.answer(f"Режим переключен: {'Быстрый' if new_val else 'Обычный'}")
        if callback.message:
            try:
                await callback.message.edit_text(
                    _mode_status_text(new_val),
                    reply_markup=mode_settings_keyboard(new_val),
                )
            except TelegramBadRequest:
                pass

    @router.callback_query(F.data == "noop")
    async def noop_callback(callback: CallbackQuery) -> None:
        await callback.answer("Загрузка ещё идёт, подождите немного...")

    @router.message(Command("stats"))
    async def stats_command(message: Message) -> None:
        if message.from_user is None or not is_admin(message.from_user.id):
            return
        await _show_stats(message, stats, store, settings)

    @router.message(F.chat.type == "private", F.text == "📊 Статистика")
    async def stats_text_handler(message: Message) -> None:
        if message.from_user is None or not is_admin(message.from_user.id):
            return
        await _show_stats(message, stats, store, settings)

    @router.message(F.chat.type == "private", F.text)
    async def link_message(message: Message, bot: Bot) -> None:
        if message.from_user is None:
            return

        text = message.text or ""
        if text == "📊 Статистика":
            return

        user_id = message.from_user.id
        chat_id = message.chat.id
        await stats.add_user(user_id)

        urls = _extract_urls(text, limit=settings.max_user_queue_size)
        if not urls:
            await message.answer(BROKEN_LINK_MESSAGE)
            return

        active_count = await store.count_user_active_downloads(user_id)
        if active_count >= settings.max_user_queue_size:
            await message.answer(
                f"⏳ У вас уже скачивается {active_count} задач(и) (лимит {settings.max_user_queue_size}). "
                "Дождитесь завершения хотя бы одной."
            )
            return

        stale_tasks = await store.cancel_waiting_tasks(user_id)
        for stale in stale_tasks:
            try:
                remove_task_work_dir(stale.work_dir, settings)
            except Exception:
                logger.debug("Failed to cleanup stale task workdir %s", stale.task_id)

        clip_range = _extract_clip_range(text) if len(urls) == 1 else None
        is_batch = len(urls) > 1
        available_slots = settings.max_user_queue_size - active_count
        urls_to_process = urls[:available_slots]

        if is_batch:
            await message.answer(
                f"📦 <b>Принял {len(urls_to_process)} ссылок в очередь.</b> Скачиваю по порядку..."
            )

        for url in urls_to_process:
            await _process_single_url(
                message=message,
                bot=bot,
                url=url,
                user_id=user_id,
                chat_id=chat_id,
                clip_range=clip_range,
                force_auto_download=is_batch,
                store=store,
                settings=settings,
                stats=stats,
                user_settings=user_settings,
                download_semaphore=download_semaphore,
            )

    @router.callback_query(F.data.startswith("cancel_download:"))
    async def cancel_download_callback(callback: CallbackQuery) -> None:
        task = await _task_from_callback(
            callback,
            store,
            expected_status=WAITING_DOWNLOAD_CONFIRMATION,
        )
        if task is None:
            return
        await callback.answer()
        await _clear_callback_keyboard(callback)
        await remove_task(task, store, settings, CANCELLED)
        if callback.message:
            await callback.message.answer("Отменено.")

    @router.callback_query(F.data.startswith("dl:") | F.data.startswith("confirm_download:"))
    async def download_callback(callback: CallbackQuery, bot: Bot) -> None:
        data = callback.data or ""
        if data.startswith("dl:"):
            parts = data.split(":")
            task_id = parts[1] if len(parts) > 1 else ""
            target = parts[2] if len(parts) > 2 else "720"
        else:
            task_id = data.split(":", 1)[-1]
            target = "720"

        task = await _task_from_callback(
            callback,
            store,
            expected_status=WAITING_DOWNLOAD_CONFIRMATION,
            task_id_override=task_id,
        )
        if task is None:
            return

        await callback.answer()
        await _clear_callback_keyboard(callback)

        if target == "audio":
            format_label = "аудио (MP3)"
        elif target == "music":
            format_label = "музыки (MP3)"
        elif target == "post":
            format_label = "публикации"
        else:
            format_label = f"видео ({target}p)"

        clip_suffix = ""
        if task.clip_range:
            s, e = task.clip_range
            clip_suffix = f" [✂️ {format_duration(s)}–{format_duration(e)}]"

        status_msg = None
        if callback.message:
            status_msg = await callback.message.answer(
                f"⏳ Готовлю скачивание {format_label}{clip_suffix}..."
            )

        await execute_download_flow(
            bot=bot,
            task=task,
            target=target,
            status_message=status_msg,
            store=store,
            settings=settings,
            stats=stats,
            download_semaphore=download_semaphore,
        )

    return router


async def _process_single_url(
    *,
    message: Message,
    bot: Bot,
    url: str,
    user_id: int,
    chat_id: int,
    clip_range: tuple[int, int] | None,
    force_auto_download: bool,
    store: PendingTaskStore,
    settings: Settings,
    stats: StatsManager,
    user_settings: UserSettingsManager,
    download_semaphore: asyncio.Semaphore,
) -> None:
    try:
        detected = detect_platform(url)
    except InvalidUrlError:
        await message.answer(BROKEN_LINK_MESSAGE)
        return
    except UnsupportedStoryUrlError:
        await message.answer(SPECIFIC_STORY_REQUIRED_MESSAGE)
        return
    except UnsupportedUrlError:
        await message.answer(SUPPORTED_MESSAGE)
        return

    task = await store.create(
        user_id=user_id,
        chat_id=chat_id,
        url=url,
        platform=detected.platform,
        content_type=detected.content_type,
        clip_range=clip_range,
    )
    work_dir = create_task_work_dir(settings, task.task_id)
    await store.update(
        task.task_id,
        work_dir=work_dir,
        context={
            "domain": detected.domain,
            "story_username": detected.story_username,
            "story_id": detected.story_id,
        },
    )

    downloader = downloader_for_task(settings, task)

    try:
        try:
            metadata = await downloader.get_metadata(url)
        except Exception as meta_exc:
            if (
                task.platform == "Instagram"
                and task.content_type != "instagram_story"
                and not isinstance(downloader, InstagramPostDownloader)
            ):
                logger.info("Retrying Instagram metadata with InstagramPostDownloader: %s", meta_exc)
                post_dl = InstagramPostDownloader(settings)
                metadata = await post_dl.get_metadata(url)
                task.content_type = metadata.content_type
                await store.update(task.task_id, content_type=metadata.content_type)
            else:
                raise

        await store.update(task.task_id, metadata=metadata)
        logger.info(
            "metadata_ok user_id=%s platform=%s content_type=%s domain=%s duration=%s clip=%s",
            user_id,
            detected.platform,
            task.content_type,
            detected.domain,
            metadata.duration,
            clip_range,
        )

        is_quick = await user_settings.is_quick_mode(user_id)
        is_music_track = task.content_type == "music_track"
        is_auto_downloadable = (
            force_auto_download
            or bool(clip_range)
            or is_music_track
            or (metadata.duration is not None and metadata.duration <= 300)
            or (task.content_type == "instagram_post")
        )
        if (is_quick or force_auto_download) and is_auto_downloadable:
            label = "📦 <b>Очередь:</b>" if force_auto_download else "⚡ <b>Быстрый режим:</b>"
            status_msg = await message.answer(f"{label} начинаю скачивание...")
            if task.content_type in {"music_track", "music_playlist"}:
                auto_target = "music"
            elif task.content_type == "instagram_post":
                auto_target = "post"
            else:
                auto_target = "720"
            await execute_download_flow(
                bot=bot,
                task=task,
                target=auto_target,
                status_message=status_msg,
                store=store,
                settings=settings,
                stats=stats,
                download_semaphore=download_semaphore,
            )
            return

        await send_preview(message, metadata, task.task_id, clip_range=clip_range)
    except UnsupportedUrlError:
        await remove_task(task, store, settings, FAILED)
        await message.answer(SUPPORTED_MESSAGE)
    except InstagramAuthError:
        await remove_task(task, store, settings, FAILED)
        await notify_instagram_auth_problem(bot, settings)
        await message.answer(INSTAGRAM_USER_AUTH_MESSAGE)
    except MetadataError:
        await remove_task(task, store, settings, FAILED)
        await message.answer(NO_METADATA_MESSAGE)
    except Exception:
        logger.exception("Unhandled metadata error for user_id=%s domain=%s", user_id, detected.domain)
        await remove_task(task, store, settings, FAILED)
        await message.answer(INTERNAL_ERROR_MESSAGE)


async def _show_stats(
    message: Message,
    stats: StatsManager,
    store: PendingTaskStore,
    settings: Settings,
) -> None:
    users, downloads = stats.get_audience_stats()
    active_tasks = await store.get_active_tasks_count()
    free_bytes, _ = StatsManager.get_system_stats(settings.workdir)
    free_gb = free_bytes / (1024**3)

    text = (
        "📊 <b>Статистика бота:</b>\n\n"
        f"👥 Уникальных пользователей: <b>{users}</b>\n"
        f"📥 Всего скачано: <b>{downloads}</b>\n\n"
        "⚙️ <b>Система:</b>\n"
        f"🔄 В работе (качается): <b>{active_tasks}</b> из {settings.max_concurrent_downloads}\n"
        f"💾 Диск: свободно <b>{free_gb:.1f} GB</b>"
    )
    await message.answer(text)


def _mode_status_text(is_quick: bool) -> str:
    status_str = "⚡ <b>Быстрый (Quick Mode)</b>" if is_quick else "📋 <b>Обычный (с превью)</b>"
    desc = (
        "Короткие ролики (до 5 минут), карусели, музыкальные треки и фрагменты по таймкоду скачиваются автоматически."
        if is_quick
        else "Для каждой ссылки показывается превью с возможностью выбора качества и аудио."
    )
    return f"Текущий режим скачивания: {status_str}\n\n{desc}"


def _extract_urls(text: str, limit: int = 5) -> list[str]:
    seen: set[str] = set()
    urls: list[str] = []
    for match in URL_PATTERN.finditer(text):
        cleaned = match.group(0).rstrip(".,;!?)>]\"'")
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            urls.append(cleaned)
            if len(urls) >= limit:
                break
    return urls


def _extract_clip_range(text: str) -> tuple[int, int] | None:
    without_urls = URL_PATTERN.sub(" ", text)
    match = CLIP_RANGE_PATTERN.search(without_urls)
    if not match:
        return None
    start = _parse_timestamp_to_seconds(match.group(1))
    end = _parse_timestamp_to_seconds(match.group(2))
    if start is None or end is None or end <= start:
        return None
    return (start, end)


def _parse_timestamp_to_seconds(ts: str) -> int | None:
    parts = ts.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 2:
        minutes, seconds = nums
        if seconds >= 60:
            return None
        return minutes * 60 + seconds
    if len(nums) == 3:
        hours, minutes, seconds = nums
        if minutes >= 60 or seconds >= 60:
            return None
        return hours * 3600 + minutes * 60 + seconds
    return None


async def _task_from_callback(
    callback: CallbackQuery,
    store: PendingTaskStore,
    *,
    expected_status: str,
    task_id_override: str | None = None,
) -> PendingTask | None:
    task_id = task_id_override or (callback.data or "").split(":", 1)[-1]
    task = await store.get(task_id)
    if task is None:
        await callback.answer("Задача устарела. Отправьте ссылку заново.", show_alert=True)
        if callback.message:
            await callback.message.answer("Задача устарела. Отправьте ссылку заново.")
        return None
    if callback.from_user.id != task.user_id:
        await callback.answer("Это не ваша задача.", show_alert=True)
        return None
    if task.status != expected_status:
        await callback.answer("Задача устарела. Отправьте ссылку заново.", show_alert=True)
        return None
    return task


async def _clear_callback_keyboard(callback: CallbackQuery) -> None:
    if callback.message is None:
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
