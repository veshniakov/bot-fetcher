from __future__ import annotations

import asyncio
import logging
import os

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.types import BotCommand

from app.config import load_settings
from app.group_router import GroupSettingsManager, create_group_router
from app.inline_router import create_inline_router
from app.router import create_router
from app.stats import StatsManager
from app.subscriptions import (
    SubscriptionsManager,
    create_subscriptions_router,
    subscriptions_poll_loop,
)
from app.tasks import PendingTaskStore
from app.user_settings import UserSettingsManager
from storage.cleanup import cleanup_old_work_files, cleanup_pending_tasks_loop
from storage.paths import ensure_data_dirs
from utils.instagram_patch import apply_instagram_patches
from utils.logging import setup_logging

logger = logging.getLogger(__name__)


async def main() -> None:
    settings = load_settings()
    setup_logging(settings.log_level)

    if settings.proxy_url:
        os.environ["http_proxy"] = settings.proxy_url
        os.environ["https_proxy"] = settings.proxy_url
        os.environ["HTTP_PROXY"] = settings.proxy_url
        os.environ["HTTPS_PROXY"] = settings.proxy_url
        os.environ["no_proxy"] = (
            "telegram-bot-api,bgutil-provider,localhost,127.0.0.1,172.16.0.0/12,192.168.0.0/16"
        )
        os.environ["NO_PROXY"] = os.environ["no_proxy"]
        logger.info("Configured outbound proxy: %s", settings.proxy_url)

    if not settings.bot_token:
        raise RuntimeError("BOT_TOKEN is required")

    ensure_data_dirs(settings)
    cleanup_old_work_files(settings)
    apply_instagram_patches()

    session = None
    if settings.telegram_api_base_url:
        api_server = TelegramAPIServer.from_base(
            settings.telegram_api_base_url,
            is_local=settings.telegram_local_mode,
        )
        session = AiohttpSession(
            api=api_server,
            timeout=settings.telegram_request_timeout_seconds,
        )
        logger.info(
            "Using custom Telegram Bot API server: %s local=%s",
            settings.telegram_api_base_url,
            settings.telegram_local_mode,
        )

    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        session=session,
    )
    dispatcher = Dispatcher()
    store = PendingTaskStore()
    download_semaphore = asyncio.Semaphore(settings.max_concurrent_downloads)
    data_root = settings.workdir.parent
    stats_manager = StatsManager(data_root / "stats.json")
    user_settings = UserSettingsManager(data_root / "user_settings.json")
    group_settings = GroupSettingsManager(data_root / "group_settings.json")
    subs_manager = SubscriptionsManager(data_root / "subscriptions.json")

    dispatcher.include_router(create_subscriptions_router(settings, subs_manager))
    dispatcher.include_router(
        create_group_router(settings, store, download_semaphore, stats_manager, group_settings)
    )
    dispatcher.include_router(create_inline_router(settings, download_semaphore, stats_manager))
    dispatcher.include_router(
        create_router(settings, store, download_semaphore, stats_manager, user_settings)
    )

    cleanup_task = asyncio.create_task(cleanup_pending_tasks_loop(settings, store))
    subs_task = asyncio.create_task(
        subscriptions_poll_loop(
            bot, settings, subs_manager, store, stats_manager, download_semaphore
        )
    )

    try:
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Начать работу"),
                BotCommand(command="help", description="Помощь и возможности"),
                BotCommand(command="mode", description="Режим скачивания (Обычный/Быстрый)"),
                BotCommand(command="watch", description="Подписаться на YouTube-канал"),
                BotCommand(command="subscriptions", description="Мои YouTube-подписки"),
                BotCommand(command="groupmode", description="Настройки для группового чата"),
                BotCommand(command="id", description="Показать ID пользователя и чата"),
                BotCommand(command="stats", description="Статистика (только админ)"),
            ]
        )
        logger.info("Bot started in long polling mode")
        await dispatcher.start_polling(
            bot,
            allowed_updates=dispatcher.resolve_used_update_types(),
        )
    finally:
        for bg in (cleanup_task, subs_task):
            bg.cancel()
            try:
                await bg
            except asyncio.CancelledError:
                pass
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
