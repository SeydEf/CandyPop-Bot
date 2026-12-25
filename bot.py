from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import ErrorEvent

from config import BOT_NAME, BOT_TOKEN, PROXY_URL
from db.database import close_db, init_db
from handlers import (
    admin,
    admin_broadcast,
    admin_channel_posts,
    admin_control,
    admin_create_sub,
    admin_sub_manage,
    admin_winback,
    buy,
    guide,
    pricing,
    profile,
    referral,
    start,
    subscriptions,
    test_sub,
    wallet,
)
from middlewares.banned_check import BannedCheckMiddleware
from middlewares.channel_check import ChannelCheckMiddleware
from services.alert_scheduler import start_alert_scheduler
from services.backup_scheduler import start_backup_scheduler
from services.inbound_monitor import start_inbound_monitor_scheduler
from services.ip_checker_scheduler import start_ip_checker_scheduler
from services.xui_api import close_client

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


async def global_error_handler(event: ErrorEvent) -> bool:
    if isinstance(
        event.exception, TelegramBadRequest
    ) and "message is not modified" in str(event.exception):
        logger.debug("Suppressed TelegramBadRequest: message is not modified.")
        if event.update and event.update.callback_query:
            try:
                await event.update.callback_query.answer()
            except Exception:
                pass
        return True
    return False


async def on_startup(bot: Bot) -> None:
    await init_db()
    from db.models import get_pricing_display_config
    from keyboards.reply_kb import set_pricing_button_hidden_cache

    pricing_cfg = await get_pricing_display_config()
    set_pricing_button_hidden_cache(pricing_cfg.get("hide_button", False))

    me = await bot.get_me()
    logger.info("Bot started: @%s (%s)", me.username, me.full_name)
    asyncio.create_task(start_alert_scheduler(bot))
    asyncio.create_task(start_ip_checker_scheduler(bot))
    asyncio.create_task(start_inbound_monitor_scheduler(bot))
    asyncio.create_task(start_backup_scheduler(bot))

    try:
        from services.bank_sms_server import start_bank_sms_server

        await start_bank_sms_server(bot)
    except Exception as e:
        logger.error("Failed to start Bank SMS server: %s", e)


async def on_shutdown(bot: Bot) -> None:
    try:
        from services.bank_sms_server import stop_bank_sms_server

        await stop_bank_sms_server()
    except Exception as e:
        logger.error("Error stopping Bank SMS server: %s", e)

    await close_db()
    await close_client()
    logger.info("Bot shut down gracefully.")


async def main() -> None:
    if not BOT_TOKEN:
        logger.error("BOT_TOKEN is not set! Check your .env file.")
        return

    session = AiohttpSession(proxy=PROXY_URL) if PROXY_URL else None

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        session=session,
    )
    dp = Dispatcher()

    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    dp.error.register(global_error_handler)

    dp.message.outer_middleware(BannedCheckMiddleware())
    dp.callback_query.outer_middleware(BannedCheckMiddleware())
    dp.message.outer_middleware(ChannelCheckMiddleware())
    dp.callback_query.outer_middleware(ChannelCheckMiddleware())

    dp.include_routers(
        start.router,
        guide.router,
        profile.router,
        pricing.router,
        buy.router,
        subscriptions.router,
        wallet.router,
        referral.router,
        test_sub.router,
        admin.router,
        admin_control.router,
        admin_sub_manage.router,
        admin_create_sub.router,
        admin_broadcast.router,
        admin_channel_posts.router,
        admin_winback.router,
    )

    logger.info(f"Starting {BOT_NAME} Bot...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
