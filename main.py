"""Application entrypoint wiring database, Vision API, providers, scheduler, and aiogram bot."""

from __future__ import annotations

import asyncio
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand
from loguru import logger

from bot.handlers import admin_router, schedule_router, settings_router, start_router
from bot.middlewares.access_control import AccessControlMiddleware
from bot.middlewares.rate_limit import RateLimitMiddleware
from config import Settings
from db.repository import DatabaseRepository
from providers.address_lookup import LoeAddressLookupService
from providers.base import ChannelReader, ScheduleProvider
from providers.emergency import (
    LoeAccidentsClient,
    TelegramEmergencyDetector,
)
from providers.fallback import FallbackScheduleManager
from providers.telegram_channel import (
    PublicWebTelegramReader,
    TelegramChannelProvider,
    TelethonChannelReader,
)
from providers.website import DtekWebsiteProvider, LoeWebsiteProvider
from services.notifications import NotificationService
from services.scheduler import ScheduleMonitorService
from vision.base import BaseVisionClient
from vision.gemini import GeminiVisionClient
from vision.openai_client import OpenAIVisionClient
from vision.parser import VisionScheduleParser
from vision.validator import ScheduleValidator


def configure_logging(level: str) -> None:
    """Configure loguru with structured English technical logs."""
    logger.remove()
    logger.add(
        sys.stderr,
        level=level.upper(),
        format=(
            "<green>{time:YYYY-MM-DD HH:mm:ss}</green> | "
            "<level>{level: <8}</level> | "
            "<cyan>{name}</cyan>:<cyan>{line}</cyan> - <level>{message}</level>"
        ),
    )


def build_vision_client(settings: Settings) -> BaseVisionClient | None:
    """Instantiate configured Vision API client (Gemini default, OpenAI optional)."""
    if settings.vision_provider == "gemini":
        if not settings.gemini_api_key:
            logger.warning("GEMINI_API_KEY is not set; image schedule recognition will be disabled")
            return None
        return GeminiVisionClient(
            api_key=settings.gemini_api_key,
            model_name=settings.gemini_model,
        )

    if settings.vision_provider == "openai":
        if not settings.openai_api_key:
            logger.warning("OPENAI_API_KEY is not set; image schedule recognition will be disabled")
            return None
        return OpenAIVisionClient(
            api_key=settings.openai_api_key,
            model_name=settings.openai_model,
        )

    return None


def build_primary_provider(settings: Settings) -> ScheduleProvider:
    """Build primary official website provider based on OPERATOR setting."""
    if settings.operator == "dtek":
        return DtekWebsiteProvider(
            website_url=settings.primary_website_url,
            timeout=settings.http_timeout_seconds,
            max_retries=settings.http_max_retries,
        )
    return LoeWebsiteProvider(
        api_base_url=settings.loe_api_base_url,
        website_url=settings.primary_website_url,
        timeout=settings.http_timeout_seconds,
        max_retries=settings.http_max_retries,
    )


def build_channel_reader(settings: Settings) -> ChannelReader:
    """Use public Telegram web preview by default, or Telethon if explicitly enabled."""
    if settings.telethon_enabled:
        if not settings.telethon_api_id or not settings.telethon_api_hash:
            raise ValueError(
                "TELETHON_API_ID and TELETHON_API_HASH must be set when TELETHON_ENABLED=true"
            )
        logger.info("Using TelethonChannelReader for backup Telegram channels")
        return TelethonChannelReader(
            api_id=settings.telethon_api_id,
            api_hash=settings.telethon_api_hash,
            session_name=settings.telethon_session_name,
        )
    return PublicWebTelegramReader(timeout=settings.http_timeout_seconds)


async def set_bot_commands(bot: Bot) -> None:
    """Register Ukrainian slash command menu in Telegram client."""
    commands = [
        BotCommand(command="start", description="Вибір групи або адреси"),
        BotCommand(command="schedule", description="Графік відключень на сьогодні й завтра"),
        BotCommand(command="status", description="Чи є світло зараз за графіком"),
        BotCommand(command="settings", description="Налаштування сповіщень і тихих годин"),
        BotCommand(command="admin", description="Адмін-панель (для адміністраторів)"),
    ]
    await bot.set_my_commands(commands)


async def run() -> None:
    """Bootstrap and run the Telegram bot and background schedule monitor."""
    settings = Settings()
    configure_logging(settings.log_level)
    logger.info(
        "Starting Power Outage Monitor Bot (operator={}, vision_provider={}, tz={})",
        settings.operator,
        settings.vision_provider,
        settings.timezone,
    )

    repo = DatabaseRepository(settings.db_path)
    await repo.connect()
    await repo.ensure_admins(settings.admin_ids)

    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    notifications = NotificationService(bot=bot, repo=repo, admin_ids=settings.admin_ids)

    vision_client = build_vision_client(settings)
    vision_parser: VisionScheduleParser | None = None
    if vision_client is not None:
        validator = ScheduleValidator(confidence_threshold=settings.vision_confidence_threshold)
        vision_parser = VisionScheduleParser(
            client=vision_client,
            repo=repo,
            validator=validator,
            image_storage_dir=settings.image_storage_dir,
            max_dimension=settings.vision_max_image_dimension,
        )

    primary_provider = build_primary_provider(settings)
    channel_reader = build_channel_reader(settings)
    telegram_provider = TelegramChannelProvider(
        channels=settings.backup_telegram_channels,
        reader=channel_reader,
        vision_parser=vision_parser,
        image_only_channels=settings.image_only_telegram_channels,
    )

    async def on_fallback_activated(alert_text: str) -> None:
        await notifications.notify_admins(f"⚠️ <b>Перехід на резервне джерело</b>\n\n{alert_text}")

    async def on_primary_recovered(alert_text: str) -> None:
        await notifications.notify_admins(f"✅ <b>Відновлення основного сайту</b>\n\n{alert_text}")

    fallback_manager = FallbackScheduleManager(
        primary=primary_provider,
        fallback=telegram_provider,
        repo=repo,
        on_fallback_activated=on_fallback_activated,
        on_primary_recovered=on_primary_recovered,
    )
    await fallback_manager.restore_state()

    emergency_detector = TelegramEmergencyDetector(
        channels=settings.backup_telegram_channels,
        reader=channel_reader,
    )
    accidents_client = (
        LoeAccidentsClient(
            api_base_url=settings.loe_power_api_base_url,
            timeout=settings.http_timeout_seconds,
        )
        if settings.operator == "loe"
        else None
    )

    monitor = ScheduleMonitorService(
        fallback_manager=fallback_manager,
        repo=repo,
        notifications=notifications,
        tz=settings.tz,
        poll_interval_minutes=settings.poll_interval_minutes,
        emergency_detector=emergency_detector,
        accidents_client=accidents_client,
    )
    address_lookup = LoeAddressLookupService(
        api_base_url=settings.loe_power_api_base_url,
        timeout=settings.http_timeout_seconds,
    )

    dp = Dispatcher(storage=MemoryStorage())
    rate_limit_middleware = RateLimitMiddleware(
        max_events=12,
        window_seconds=10.0,
        admin_ids=settings.admin_ids,
    )
    access_middleware = AccessControlMiddleware(
        repo=repo,
        admin_ids=settings.admin_ids,
        notifications=notifications,
    )
    dp.message.outer_middleware(rate_limit_middleware)
    dp.callback_query.outer_middleware(rate_limit_middleware)
    dp.message.outer_middleware(access_middleware)
    dp.callback_query.outer_middleware(access_middleware)

    dp.include_router(admin_router)
    dp.include_router(start_router)
    dp.include_router(schedule_router)
    dp.include_router(settings_router)

    # Inject dependencies into aiogram handler kwargs
    dp["settings"] = settings
    dp["repo"] = repo
    dp["notifications"] = notifications
    dp["fallback_manager"] = fallback_manager
    dp["monitor"] = monitor
    dp["address_lookup"] = address_lookup
    dp["accidents_client"] = accidents_client
    dp["tz"] = settings.tz

    try:
        await set_bot_commands(bot)
        # Initial background poll so cache is warm immediately after startup
        asyncio.create_task(monitor.check_schedules())
        monitor.start()
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        monitor.stop()
        await bot.session.close()
        await repo.close()
        logger.info("Bot shutdown complete")


if __name__ == "__main__":
    asyncio.run(run())
