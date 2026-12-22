from __future__ import annotations

import asyncio
import json
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Any

from aiogram import Bot, F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from curl_cffi import requests as cffi_requests

from app.config import Settings
from app.download_flow import execute_download_flow
from app.stats import StatsManager
from app.tasks import PendingTaskStore
from storage.paths import create_task_work_dir
from telegram.keyboards import download_confirmation_keyboard
from video.metadata import VideoMetadata

logger = logging.getLogger(__name__)

CHANNEL_ID_URL_RE = re.compile(r"/channel/(UC[A-Za-z0-9_-]{20,})")
CHANNEL_ID_HTML_RE = re.compile(
    r'(?:"(?:externalId|channelId|browseId)":"|youtube\.com/channel/|feeds/videos\.xml\?channel_id=)(UC[A-Za-z0-9_-]{20,})'
)
MAX_SUBS_PER_USER = 15
POLL_INTERVAL_SECONDS = 1800  # 30 minutes

ATOM_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}


@dataclass(frozen=True)
class RssVideoEntry:
    video_id: str
    title: str
    url: str
    channel_title: str
    thumbnail: str | None


class SubscriptionsManager:
    def __init__(self, file_path: Path) -> None:
        self._file_path = file_path
        self._lock = asyncio.Lock()
        self._data: dict[str, dict[str, dict[str, Any]]] = {}
        self._load_sync()

    def _load_sync(self) -> None:
        if not self._file_path.exists():
            return
        try:
            self._data = json.loads(self._file_path.read_text(encoding="utf-8"))
        except Exception:
            logger.exception("Failed to load subscriptions from %s", self._file_path)

    def _save_sync(self) -> None:
        try:
            tmp = self._file_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._file_path)
        except Exception:
            logger.exception("Failed to save subscriptions to %s", self._file_path)

    async def list_user_subs(self, user_id: int) -> list[dict[str, Any]]:
        async with self._lock:
            return list((self._data.get(str(user_id)) or {}).values())

    async def add_sub(
        self,
        *,
        user_id: int,
        chat_id: int,
        channel_id: str,
        channel_title: str,
        last_video_id: str | None,
    ) -> tuple[bool, str]:
        async with self._lock:
            uid = str(user_id)
            user_subs = self._data.setdefault(uid, {})
            if channel_id in user_subs:
                return False, "Вы уже подписаны на этот канал."
            if len(user_subs) >= MAX_SUBS_PER_USER:
                return False, f"Достигнут лимит подписок ({MAX_SUBS_PER_USER}). Удалите лишние через /subscriptions."
            user_subs[channel_id] = {
                "channel_id": channel_id,
                "channel_title": channel_title,
                "chat_id": chat_id,
                "auto_download": False,
                "last_video_id": last_video_id,
            }
            self._save_sync()
            return True, "ok"

    async def remove_sub(self, user_id: int, channel_id: str) -> bool:
        async with self._lock:
            user_subs = self._data.get(str(user_id)) or {}
            if channel_id not in user_subs:
                return False
            del user_subs[channel_id]
            self._save_sync()
            return True

    async def toggle_auto_download(self, user_id: int, channel_id: str) -> bool | None:
        async with self._lock:
            sub = (self._data.get(str(user_id)) or {}).get(channel_id)
            if not sub:
                return None
            sub["auto_download"] = not bool(sub.get("auto_download", False))
            self._save_sync()
            return bool(sub["auto_download"])

    async def get_all_by_channel(self) -> dict[str, list[tuple[int, dict[str, Any]]]]:
        async with self._lock:
            grouped: dict[str, list[tuple[int, dict[str, Any]]]] = {}
            for uid_str, channels in self._data.items():
                uid = int(uid_str)
                for cid, sub in channels.items():
                    grouped.setdefault(cid, []).append((uid, dict(sub)))
            return grouped

    async def update_last_video(self, user_id: int, channel_id: str, video_id: str) -> None:
        async with self._lock:
            sub = (self._data.get(str(user_id)) or {}).get(channel_id)
            if sub:
                sub["last_video_id"] = video_id
                self._save_sync()


def _resolve_channel_sync(query: str, proxy_url: str | None) -> tuple[str, str, str | None]:
    """Resolve a YouTube channel URL/@handle/video URL into (channel_id, title, latest_video_id)."""
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    raw = query.strip()
    channel_id: str | None = None

    if raw.startswith("UC") and len(raw) >= 22 and "/" not in raw:
        channel_id = raw
    else:
        if raw.startswith("@"):
            url = f"https://www.youtube.com/{raw}"
        elif raw.startswith("http"):
            url = raw
        else:
            url = f"https://www.youtube.com/@{raw}"

        m = CHANNEL_ID_URL_RE.search(url)
        if m:
            channel_id = m.group(1)
        else:
            session = cffi_requests.Session(impersonate="chrome", proxies=proxies)
            # Bypass EU YouTube cookie consent wall on NL/EU VPN IPs
            session.cookies.set("SOCS", "CAESEwgDEgk0ODE3Nzk3MjQaAmVuIAEaBgiA_LyaBg", domain=".youtube.com")
            resp = session.get(url, timeout=15, allow_redirects=True)
            resp.raise_for_status()
            m_html = CHANNEL_ID_HTML_RE.search(resp.text)
            if not m_html:
                raise ValueError("Не удалось определить ID YouTube-канала по этой ссылке.")
            channel_id = m_html.group(1)

    channel_title, entries = _fetch_rss_sync(channel_id, proxy_url)
    latest_id = entries[0].video_id if entries else None
    return channel_id, channel_title, latest_id


def _fetch_rss_sync(channel_id: str, proxy_url: str | None) -> tuple[str, list[RssVideoEntry]]:
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    session = cffi_requests.Session(impersonate="chrome", proxies=proxies)
    resp = session.get(
        f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}",
        timeout=15,
    )
    resp.raise_for_status()

    root = ET.fromstring(resp.text)
    title_el = root.find("atom:title", ATOM_NS)
    channel_title = (title_el.text or channel_id).strip() if title_el is not None else channel_id

    entries: list[RssVideoEntry] = []
    for entry in root.findall("atom:entry", ATOM_NS)[:5]:
        vid_el = entry.find("yt:videoId", ATOM_NS)
        vtitle_el = entry.find("atom:title", ATOM_NS)
        link_el = entry.find("atom:link", ATOM_NS)
        thumb_el = entry.find("media:group/media:thumbnail", ATOM_NS)
        if vid_el is None or not vid_el.text:
            continue
        vid = vid_el.text.strip()
        vtitle = (vtitle_el.text or "Новое видео").strip() if vtitle_el is not None else "Новое видео"
        vurl = link_el.attrib.get("href") if link_el is not None else f"https://www.youtube.com/watch?v={vid}"
        thumb = thumb_el.attrib.get("url") if thumb_el is not None else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
        entries.append(
            RssVideoEntry(
                video_id=vid,
                title=vtitle,
                url=vurl,
                channel_title=channel_title,
                thumbnail=thumb,
            )
        )
    return channel_title, entries


async def subscriptions_poll_loop(
    bot: Bot,
    settings: Settings,
    subs_manager: SubscriptionsManager,
    store: PendingTaskStore,
    stats: StatsManager,
    download_semaphore: asyncio.Semaphore,
) -> None:
    # Small delay on startup before first poll
    await asyncio.sleep(30)
    while True:
        try:
            grouped = await subs_manager.get_all_by_channel()
            for channel_id, subscribers in grouped.items():
                try:
                    _, entries = await asyncio.to_thread(_fetch_rss_sync, channel_id, settings.proxy_url)
                except Exception as exc:
                    logger.debug("RSS poll failed for %s: %s", channel_id, exc)
                    continue

                if not entries:
                    continue
                latest = entries[0]

                for user_id, sub in subscribers:
                    if sub.get("last_video_id") == latest.video_id:
                        continue
                    await subs_manager.update_last_video(user_id, channel_id, latest.video_id)
                    # Skip notification if last_video_id was None (first initialization)
                    if not sub.get("last_video_id"):
                        continue
                    await _notify_new_video(
                        bot=bot,
                        user_id=user_id,
                        chat_id=int(sub["chat_id"]),
                        entry=latest,
                        auto_download=bool(sub.get("auto_download", False)),
                        settings=settings,
                        store=store,
                        stats=stats,
                        download_semaphore=download_semaphore,
                    )
                await asyncio.sleep(1.5)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unhandled error in subscriptions_poll_loop")

        await asyncio.sleep(POLL_INTERVAL_SECONDS)


async def _notify_new_video(
    *,
    bot: Bot,
    user_id: int,
    chat_id: int,
    entry: RssVideoEntry,
    auto_download: bool,
    settings: Settings,
    store: PendingTaskStore,
    stats: StatsManager,
    download_semaphore: asyncio.Semaphore,
) -> None:
    meta = VideoMetadata(
        title=entry.title,
        thumbnail=entry.thumbnail,
        uploader=entry.channel_title,
        platform="YouTube",
        content_type="youtube_video",
        webpage_url=entry.url,
    )
    task = await store.create(
        user_id=user_id,
        chat_id=chat_id,
        url=entry.url,
        platform="YouTube",
        content_type="youtube_video",
    )
    work_dir = create_task_work_dir(settings, task.task_id)
    await store.update(task.task_id, work_dir=work_dir, metadata=meta, context={"domain": "youtube.com"})

    if auto_download:
        status_msg = await bot.send_message(
            chat_id=chat_id,
            text=f"🔔 <b>Новое видео на {escape(entry.channel_title)}:</b>\n{escape(entry.title)}\n\n⚡ Авто-скачивание 720p...",
            parse_mode=ParseMode.HTML,
        )
        asyncio.create_task(
            execute_download_flow(
                bot=bot,
                task=task,
                target="720",
                status_message=status_msg,
                store=store,
                settings=settings,
                stats=stats,
                download_semaphore=download_semaphore,
            )
        )
        return

    caption = (
        f"🔔 <b>Новое видео на канале {escape(entry.channel_title)}!</b>\n\n"
        f"<b>{escape(entry.title)}</b>\n"
        f"{escape(entry.url)}"
    )
    kb = download_confirmation_keyboard(task.task_id)
    try:
        if entry.thumbnail:
            await bot.send_photo(
                chat_id=chat_id,
                photo=entry.thumbnail,
                caption=caption,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
            return
    except Exception:
        pass
    await bot.send_message(chat_id=chat_id, text=caption, reply_markup=kb, parse_mode=ParseMode.HTML)


def _render_subs_message(subs: list[dict[str, Any]]) -> tuple[str, InlineKeyboardMarkup | None]:
    if not subs:
        return (
            "📡 <b>У вас пока нет подписок на YouTube-каналы.</b>\n\n"
            "Добавьте канал командой:\n"
            "<code>/watch https://www.youtube.com/@handle</code>",
            None,
        )

    lines = ["📡 <b>Ваши подписки на YouTube-каналы:</b>", ""]
    buttons: list[list[InlineKeyboardButton]] = []
    for idx, sub in enumerate(subs, 1):
        auto = "⚡ Авто" if sub.get("auto_download") else "🔔 Уведомление"
        title = sub.get("channel_title") or sub["channel_id"]
        cid = sub["channel_id"]
        lines.append(f"{idx}. <b>{escape(title)}</b> — {auto}")
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"{'🔔' if sub.get('auto_download') else '⚡'} {title[:22]}",
                    callback_data=f"sub_toggle:{cid}",
                ),
                InlineKeyboardButton(
                    text="🗑️",
                    callback_data=f"sub_del:{cid}",
                ),
            ]
        )
    lines.extend(["", "<i>Нажмите ⚡/🔔 чтобы переключать авто-скачивание, или 🗑️ чтобы отписаться.</i>"])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


def create_subscriptions_router(
    settings: Settings,
    subs_manager: SubscriptionsManager,
) -> Router:
    router = Router()

    @router.message(Command("watch"))
    async def watch_command(message: Message) -> None:
        if message.from_user is None:
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.answer(
                "📡 <b>Подписка на YouTube-канал:</b>\n"
                "Отправьте ссылку на канал или его @handle:\n"
                "<code>/watch https://www.youtube.com/@mkbhd</code>\n"
                "<code>/watch @mkbhd</code>"
            )
            return

        query = parts[1].strip()
        wait_msg = await message.answer("🔍 Ищу YouTube-канал...")
        try:
            channel_id, channel_title, latest_id = await asyncio.to_thread(
                _resolve_channel_sync, query, settings.proxy_url
            )
        except Exception as exc:
            logger.warning("Failed to resolve YouTube channel %s: %s", query, exc)
            await wait_msg.edit_text(
                "❌ Не удалось найти YouTube-канал. Проверьте ссылку или укажите <code>@handle</code>."
            )
            return

        ok, reason = await subs_manager.add_sub(
            user_id=message.from_user.id,
            chat_id=message.chat.id,
            channel_id=channel_id,
            channel_title=channel_title,
            last_video_id=latest_id,
        )
        if not ok:
            await wait_msg.edit_text(f"ℹ️ {escape(reason)}")
            return

        await wait_msg.edit_text(
            f"✅ Подписка оформлена на <b>{escape(channel_title)}</b>!\n\n"
            "Бот будет проверять новые видео каждые 30 минут.\n"
            "Управление подписками и авто-скачиванием: /subscriptions"
        )

    @router.message(Command("subscriptions"))
    async def subscriptions_command(message: Message) -> None:
        if message.from_user is None:
            return
        subs = await subs_manager.list_user_subs(message.from_user.id)
        text, kb = _render_subs_message(subs)
        await message.answer(text, reply_markup=kb)

    @router.callback_query(F.data.startswith("sub_toggle:"))
    async def sub_toggle_cb(callback: CallbackQuery) -> None:
        if callback.from_user is None:
            return
        cid = (callback.data or "").split(":", 1)[-1]
        new_val = await subs_manager.toggle_auto_download(callback.from_user.id, cid)
        if new_val is None:
            await callback.answer("Подписка не найдена.", show_alert=True)
            return
        await callback.answer("Авто-скачивание ВКЛ ⚡" if new_val else "Только уведомления 🔔")
        subs = await subs_manager.list_user_subs(callback.from_user.id)
        text, kb = _render_subs_message(subs)
        if callback.message:
            try:
                await callback.message.edit_text(text, reply_markup=kb)
            except TelegramBadRequest:
                pass

    @router.callback_query(F.data.startswith("sub_del:"))
    async def sub_del_cb(callback: CallbackQuery) -> None:
        if callback.from_user is None:
            return
        cid = (callback.data or "").split(":", 1)[-1]
        removed = await subs_manager.remove_sub(callback.from_user.id, cid)
        await callback.answer("Подписка удалена" if removed else "Уже удалена")
        subs = await subs_manager.list_user_subs(callback.from_user.id)
        text, kb = _render_subs_message(subs)
        if callback.message:
            try:
                await callback.message.edit_text(text, reply_markup=kb)
            except TelegramBadRequest:
                pass

    return router
