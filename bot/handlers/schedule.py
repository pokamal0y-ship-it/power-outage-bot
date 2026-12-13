"""User handlers for /schedule, /status, and original schedule image viewer."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, FSInputFile, Message
from loguru import logger

from bot.handlers._helpers import safe_answer_callback
from bot.keyboards.user import onboarding_choice_keyboard, schedule_actions_keyboard
from bot.texts import (
    format_current_status_message,
    format_daily_schedule_multi_message,
    format_date_ua,
    format_source_line,
)
from db.repository import DatabaseRepository
from models import EmergencyAlert, UserRecord
from providers.emergency import LoeAccidentsClient

router = Router(name="schedule")


@router.message(Command("schedule"))
@router.message(F.text == "📅 Графік")
async def cmd_schedule(
    message: Message,
    db_user: UserRecord,
    repo: DatabaseRepository,
    tz: ZoneInfo,
) -> None:
    """Display today's (and tomorrow's if published) outage schedule for the user's group."""
    if not db_user.group_id:
        await message.answer(
            "Спочатку оберіть вашу групу відключень:",
            reply_markup=onboarding_choice_keyboard(),
        )
        return

    now = datetime.now(tz)
    today_str = now.date().isoformat()
    tomorrow_str = (now.date() + timedelta(days=1)).isoformat()

    today_schedule = await repo.get_schedule(today_str)
    tomorrow_schedule = await repo.get_schedule(tomorrow_str)

    if today_schedule is None and tomorrow_schedule is None:
        await message.answer(
            "⏳ Графіків ще немає в кеші. Зачекайте кілька хвилин або зверніться до адміністратора."
        )
        return

    blocks: list[str] = []
    image_buttons: list[tuple[str, str]] = []

    if today_schedule is not None:
        blocks.append(
            format_daily_schedule_multi_message(
                today_schedule,
                db_user.tracked_groups,
                primary_group=db_user.group_id,
                day_label="сьогодні",
            )
        )
        if today_schedule.image_path or today_schedule.image_url:
            image_buttons.append((today_str, f"сьогодні {format_date_ua(today_str)}"))

    if tomorrow_schedule is not None:
        blocks.append(
            format_daily_schedule_multi_message(
                tomorrow_schedule,
                db_user.tracked_groups,
                primary_group=db_user.group_id,
                day_label="завтра",
            )
        )
        if tomorrow_schedule.image_path or tomorrow_schedule.image_url:
            image_buttons.append((tomorrow_str, f"завтра {format_date_ua(tomorrow_str)}"))

    await message.answer(
        "\n\n━━━━━━━━━━━━━━━\n\n".join(blocks),
        parse_mode="HTML",
        reply_markup=schedule_actions_keyboard(image_buttons),
    )


@router.message(Command("status"))
@router.message(F.text == "⚡ Статус зараз")
async def cmd_status(
    message: Message,
    db_user: UserRecord,
    repo: DatabaseRepository,
    tz: ZoneInfo,
    accidents_client: LoeAccidentsClient | None = None,
) -> None:
    """Show whether power is currently ON/OFF, active emergencies/accidents, and countdown."""
    if not db_user.group_id:
        await message.answer(
            "Спочатку оберіть вашу групу відключень:",
            reply_markup=onboarding_choice_keyboard(),
        )
        return

    now = datetime.now(tz)
    today_str = now.date().isoformat()
    tomorrow_str = (now.date() + timedelta(days=1)).isoformat()

    today_schedule = await repo.get_schedule(today_str)
    tomorrow_schedule = await repo.get_schedule(tomorrow_str)

    active_emergency: EmergencyAlert | None = None
    raw_emergency = await repo.get_state("active_emergency_json")
    if raw_emergency:
        try:
            candidate = EmergencyAlert.model_validate_json(raw_emergency)
            # Consider regional emergency active for up to 6 hours unless cancelled
            if not candidate.is_cancelled and (now - candidate.detected_at) <= timedelta(hours=6):
                active_emergency = candidate
        except Exception:
            active_emergency = None

    address_accidents: list[EmergencyAlert] = []
    if (
        accidents_client is not None
        and db_user.city_id
        and db_user.street_id
        and db_user.building_name
    ):
        address_accidents = await accidents_client.fetch_address_accidents(
            city_id=db_user.city_id,
            street_id=db_user.street_id,
            building_name=db_user.building_name,
            address_label=db_user.address_text or db_user.building_name,
            now=now,
        )

    text = format_current_status_message(
        today_schedule=today_schedule,
        tomorrow_schedule=tomorrow_schedule,
        group_id=db_user.group_id,
        now=now,
        extra_groups=db_user.extra_groups,
        active_emergency=active_emergency,
        address_accidents=address_accidents,
    )
    await message.answer(text, parse_mode="HTML")


@router.callback_query(F.data.startswith("orig_img:"))
async def cb_show_original_image(
    callback: CallbackQuery,
    repo: DatabaseRepository,
) -> None:
    """Send original schedule image (reusing cached Telegram file_id when available)."""
    schedule_date = (callback.data or "").split(":", 1)[1]
    schedule = await repo.get_schedule(schedule_date)
    if schedule is None or (not schedule.image_path and not schedule.image_url):
        await safe_answer_callback(
            callback,
            "Оригінал зображення недоступний для цієї дати.",
            show_alert=True,
        )
        return

    caption = (
        f"🖼 <b>Оригінал графіка на {format_date_ua(schedule.date)}</b>\n"
        f"{format_source_line(schedule)}"
    )
    if callback.message is None:
        await safe_answer_callback(callback, "Надсилаю оригінал...")
        return

    cache_key = schedule.image_hash or schedule.image_path or schedule.image_url or ""
    cached_file_id = await repo.get_cached_file_id(cache_key)

    async def _send_photo() -> None:
        assert callback.message is not None
        if cached_file_id:
            try:
                await callback.message.answer_photo(
                    photo=cached_file_id,
                    caption=caption,
                    parse_mode="HTML",
                )
                return
            except TelegramBadRequest as exc:
                logger.debug("Cached file_id rejected for {}; falling back to upload: {}", schedule_date, exc)

        sent_msg: Message | None = None
        if schedule.image_path and Path(schedule.image_path).exists():
            sent_msg = await callback.message.answer_photo(
                photo=FSInputFile(schedule.image_path),
                caption=caption,
                parse_mode="HTML",
            )
        elif schedule.image_url:
            sent_msg = await callback.message.answer_photo(
                photo=schedule.image_url,
                caption=caption,
                parse_mode="HTML",
            )

        if sent_msg is not None and getattr(sent_msg, "photo", None):
            await repo.set_cached_file_id(cache_key, sent_msg.photo[-1].file_id)

    try:
        await asyncio.gather(
            safe_answer_callback(callback, "Надсилаю оригінал..."),
            _send_photo(),
        )
    except Exception as exc:
        logger.warning("Failed to send original schedule photo for {}: {}", schedule_date, exc)
        await callback.message.answer("⚠️ Не вдалося надіслати зображення графіка.")
