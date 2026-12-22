from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.config import Settings
from app.download_flow import (
    downloader_for_task,
    execute_download_flow,
    remove_task,
    safe_delete_message,
)
from app.stats import StatsManager
from app.tasks import FAILED, PendingTaskStore
from downloader.base import InstagramAuthError, InvalidUrlError, MetadataError, UnsupportedStoryUrlError, UnsupportedUrlError
from downloader.instagram_post_downloader import InstagramPostDownloader
from downloader.platform_detector import detect_platform
from storage.paths import create_task_work_dir
from telegram.sender import send_preview

logger = logging.getLogger(__name__)

URL_PATTERN = re.compile(r"https?://[^\s<>()]+", re.IGNORECASE)
GROUP_CHAT_TYPES = {"group", "supergroup"}


class GroupSettingsManager:
    def __init__(self, file_path: Path) -> None:
        self._file_path = file_path
        self._lock = asyncio.Lock()
        self._data: dict[str, dict[str, Any]] = {}
        self._load_sync()

    def _load_sync(self) -> None:
        if not self._file_path.exists():
            return
        try:
            self._data = json.loads(self._file_path.read_text(encoding="utf-8"))
        except Exception:
            logger.exception("Failed to load group settings from %s", self._file_path)

    def _save_sync(self) -> None:
        try:
            tmp = self._file_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._file_path)
        except Exception:
            logger.exception("Failed to save group settings to %s", self._file_path)

    async def get(self, chat_id: int) -> dict[str, bool]:
        async with self._lock:
            raw = self._data.get(str(chat_id)) or {}
            return {
                "auto_download": bool(raw.get("auto_download", True)),
                "delete_source_link": bool(raw.get("delete_source_link", False)),
            }

    async def toggle(self, chat_id: int, key: str) -> dict[str, bool]:
        async with self._lock:
            cid = str(chat_id)
            entry = self._data.setdefault(cid, {"auto_download": True, "delete_source_link": False})
            entry[key] = not bool(entry.get(key, False))
            self._save_sync()
            return {
                "auto_download": bool(entry.get("auto_download", True)),
                "delete_source_link": bool(entry.get("delete_source_link", False)),
            }


def _group_mode_view(cfg: dict[str, bool]) -> tuple[str, InlineKeyboardMarkup]:
    auto_str = "ВКЛ ⚡" if cfg["auto_download"] else "ВЫКЛ ⏸️"
    del_str = "ВКЛ 🧹" if cfg["delete_source_link"] else "ВЫКЛ"
    text = (
        "⚙️ <b>Настройки бота для этой группы:</b>\n\n"
        f"• Авто-скачивание коротких видео, каруселей и треков: <b>{auto_str}</b>\n"
        f"• Удалять исходное сообщение (если в нём только ссылка): <b>{del_str}</b>\n\n"
        "<i>Обычные сообщения без ссылок бот игнорирует. Длинные YouTube-ролики (&gt;5 мин) предлагаются кнопкой.</i>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"⚡ Авто-скачивание: {'ВКЛ' if cfg['auto_download'] else 'ВЫКЛ'}",
                    callback_data="grp_toggle:auto_download",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"🧹 Удалять ссылку: {'ВКЛ' if cfg['delete_source_link'] else 'ВЫКЛ'}",
                    callback_data="grp_toggle:delete_source_link",
                )
            ],
        ]
    )
    return text, kb


def create_group_router(
    settings: Settings,
    store: PendingTaskStore,
    download_semaphore: asyncio.Semaphore,
    stats: StatsManager,
    group_settings: GroupSettingsManager,
) -> Router:
    router = Router()

    @router.message(F.chat.type.in_(GROUP_CHAT_TYPES), Command("groupmode"))
    async def groupmode_command(message: Message) -> None:
        cfg = await group_settings.get(message.chat.id)
        text, kb = _group_mode_view(cfg)
        await message.answer(text, reply_markup=kb)

    @router.callback_query(F.data.startswith("grp_toggle:"))
    async def grp_toggle_cb(callback: CallbackQuery) -> None:
        if not callback.message:
            return
        key = (callback.data or "").split(":", 1)[-1]
        if key not in {"auto_download", "delete_source_link"}:
            return
        cfg = await group_settings.toggle(callback.message.chat.id, key)
        await callback.answer("Настройка обновлена")
        text, kb = _group_mode_view(cfg)
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.message(F.chat.type.in_(GROUP_CHAT_TYPES), F.text)
    async def group_link_message(message: Message, bot: Bot) -> None:
        if message.from_user is None or message.from_user.is_bot:
            return
        text = message.text or ""
        if text.startswith("/"):
            return

        match = URL_PATTERN.search(text)
        if not match:
            return

        cfg = await group_settings.get(message.chat.id)
        if not cfg["auto_download"]:
            return

        url = match.group(0).rstrip(".,;!?)>]\"'")
        try:
            detected = detect_platform(url)
        except (InvalidUrlError, UnsupportedStoryUrlError, UnsupportedUrlError):
            return

        # In groups, ignore generic web URLs (articles, news, etc.)
        if detected.platform == "Web":
            return

        user_id = message.from_user.id
        chat_id = message.chat.id
        await stats.add_user(user_id)

        task = await store.create(
            user_id=user_id,
            chat_id=chat_id,
            url=url,
            platform=detected.platform,
            content_type=detected.content_type,
        )
        work_dir = create_task_work_dir(settings, task.task_id)
        await store.update(
            task.task_id,
            work_dir=work_dir,
            context={"domain": detected.domain, "group": True},
        )

        downloader = downloader_for_task(settings, task)
        try:
            try:
                metadata = await downloader.get_metadata(url)
            except Exception:
                if (
                    task.platform == "Instagram"
                    and task.content_type != "instagram_story"
                    and not isinstance(downloader, InstagramPostDownloader)
                ):
                    post_dl = InstagramPostDownloader(settings)
                    metadata = await post_dl.get_metadata(url)
                    task.content_type = metadata.content_type
                    await store.update(task.task_id, content_type=metadata.content_type)
                else:
                    raise

            await store.update(task.task_id, metadata=metadata)

            # Long YouTube videos (>5 min) or music playlists: offer button instead of flooding group
            is_long_video = metadata.duration is not None and metadata.duration > 300
            if is_long_video or task.content_type == "music_playlist":
                await send_preview(message, metadata, task.task_id)
                return

            status_msg = await message.reply("⏳ <b>Загружаю медиа...</b>")
            target = (
                "music"
                if task.content_type == "music_track"
                else ("post" if task.content_type == "instagram_post" else "720")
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

            # Optionally delete original message if it contained only the bare URL
            if cfg["delete_source_link"] and text.strip() == url:
                await safe_delete_message(message)

        except (InstagramAuthError, MetadataError, UnsupportedUrlError):
            await remove_task(task, store, settings, FAILED)
        except Exception:
            logger.exception("Group link processing error chat_id=%s url=%s", chat_id, url)
            await remove_task(task, store, settings, FAILED)

    return router
