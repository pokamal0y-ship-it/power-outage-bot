"""User settings handlers (/settings: warning lead time, power-on toggle, quiet hours)."""

from __future__ import annotations

import asyncio

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from bot.handlers._helpers import safe_answer_callback, safe_edit_text
from bot.keyboards.user import settings_keyboard
from bot.texts import format_user_settings_message
from db.repository import DatabaseRepository
from models import UserRecord

router = Router(name="settings")


@router.message(Command("settings"))
@router.message(F.text == "⚙️ Налаштування")
async def cmd_settings(message: Message, db_user: UserRecord) -> None:
    """Open user notification settings panel."""
    await message.answer(
        format_user_settings_message(db_user),
        parse_mode="HTML",
        reply_markup=settings_keyboard(db_user),
    )


@router.callback_query(F.data.startswith("set_before:"))
async def cb_set_notify_before(
    callback: CallbackQuery,
    db_user: UserRecord,
    repo: DatabaseRepository,
) -> None:
    raw_minutes = (callback.data or "").split(":", 1)[1]
    if raw_minutes not in {"0", "15", "30", "60"}:
        await safe_answer_callback(callback, "Некоректне значення.", show_alert=True)
        return

    minutes = int(raw_minutes)
    label = f"за {raw_minutes} хв" if raw_minutes != "0" else "вимкнено"
    if db_user.notify_before_minutes == minutes:
        await safe_answer_callback(callback, f"Уже встановлено: {label}")
        return

    updated = db_user.model_copy(update={"notify_before_minutes": minutes})
    tasks = [
        repo.update_user_settings(db_user.user_id, notify_before_minutes=minutes),
        safe_answer_callback(callback, f"Попередження: {label}"),
    ]
    if callback.message:
        tasks.append(
            safe_edit_text(
                callback.message,
                format_user_settings_message(updated),
                reply_markup=settings_keyboard(updated),
            )
        )
    await asyncio.gather(*tasks)


@router.callback_query(F.data == "toggle_power_on")
async def cb_toggle_power_on(
    callback: CallbackQuery,
    db_user: UserRecord,
    repo: DatabaseRepository,
) -> None:
    new_value = not db_user.notify_power_on
    updated = db_user.model_copy(update={"notify_power_on": new_value})
    toast = (
        "Сповіщення про появу світла увімкнено"
        if new_value
        else "Сповіщення про появу світла вимкнено"
    )
    tasks = [
        repo.update_user_settings(db_user.user_id, notify_power_on=new_value),
        safe_answer_callback(callback, toast),
    ]
    if callback.message:
        tasks.append(
            safe_edit_text(
                callback.message,
                format_user_settings_message(updated),
                reply_markup=settings_keyboard(updated),
            )
        )
    await asyncio.gather(*tasks)


@router.callback_query(F.data == "toggle_extra_reminders")
async def cb_toggle_extra_reminders(
    callback: CallbackQuery,
    db_user: UserRecord,
    repo: DatabaseRepository,
) -> None:
    new_value = not db_user.notify_extra_reminders
    updated = db_user.model_copy(update={"notify_extra_reminders": new_value})
    toast = (
        "Таймер-нагадування увімкнено для всіх груп ✅"
        if new_value
        else "Таймер-нагадування лише для основної групи"
    )
    tasks = [
        repo.update_user_settings(db_user.user_id, notify_extra_reminders=new_value),
        safe_answer_callback(callback, toast),
    ]
    if callback.message:
        tasks.append(
            safe_edit_text(
                callback.message,
                format_user_settings_message(updated),
                reply_markup=settings_keyboard(updated),
            )
        )
    await asyncio.gather(*tasks)


@router.callback_query(F.data == "toggle_quiet_hours")
async def cb_toggle_quiet_hours(
    callback: CallbackQuery,
    db_user: UserRecord,
    repo: DatabaseRepository,
) -> None:
    new_value = not db_user.quiet_hours_enabled
    updated = db_user.model_copy(update={"quiet_hours_enabled": new_value})
    toast = (
        f"Тихі години увімкнено ({updated.quiet_start}–{updated.quiet_end})"
        if new_value
        else "Тихі години вимкнено"
    )
    tasks = [
        repo.update_user_settings(db_user.user_id, quiet_hours_enabled=new_value),
        safe_answer_callback(callback, toast),
    ]
    if callback.message:
        tasks.append(
            safe_edit_text(
                callback.message,
                format_user_settings_message(updated),
                reply_markup=settings_keyboard(updated),
            )
        )
    await asyncio.gather(*tasks)


@router.callback_query(F.data.startswith("set_quiet:"))
async def cb_set_quiet_preset(
    callback: CallbackQuery,
    db_user: UserRecord,
    repo: DatabaseRepository,
) -> None:
    preset = (callback.data or "").split(":", 1)[1]
    if "-" not in preset:
        await safe_answer_callback(callback, "Некоректний інтервал.", show_alert=True)
        return
    start_str, end_str = preset.split("-", 1)
    if (
        db_user.quiet_hours_enabled
        and db_user.quiet_start == start_str
        and db_user.quiet_end == end_str
    ):
        await safe_answer_callback(callback, f"Уже встановлено: {start_str}–{end_str}")
        return

    updated = db_user.model_copy(
        update={
            "quiet_hours_enabled": True,
            "quiet_start": start_str,
            "quiet_end": end_str,
        }
    )
    tasks = [
        repo.update_user_settings(
            db_user.user_id,
            quiet_hours_enabled=True,
            quiet_start=start_str,
            quiet_end=end_str,
        ),
        safe_answer_callback(callback, f"Тихі години: {start_str}–{end_str}"),
    ]
    if callback.message:
        tasks.append(
            safe_edit_text(
                callback.message,
                format_user_settings_message(updated),
                reply_markup=settings_keyboard(updated),
            )
        )
    await asyncio.gather(*tasks)
