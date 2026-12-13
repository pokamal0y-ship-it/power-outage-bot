"""Admin panel handlers (/admin, /approve, /revoke, /force_check, /broadcast, Vision telemetry)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import BaseFilter, Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardMarkup, Message
from loguru import logger

from bot.handlers._helpers import (
    respond_callback_edit,
    safe_answer_callback,
    safe_edit_text,
)
from bot.keyboards.admin import (
    admin_back_keyboard,
    admin_force_check_keyboard,
    admin_main_keyboard,
    admin_user_list_keyboard,
)
from bot.keyboards.user import main_menu_keyboard, onboarding_choice_keyboard
from config import Settings
from db.repository import DatabaseRepository
from models import UserRecord, UserStatus
from providers.fallback import FallbackScheduleManager
from services.notifications import NotificationService
from services.scheduler import ScheduleMonitorService

router = Router(name="admin")


class AdminOnlyFilter(BaseFilter):
    """Allow handler execution strictly for administrators."""

    async def __call__(
        self,
        event: Message | CallbackQuery,
        db_user: UserRecord | None = None,
        settings: Settings | None = None,
    ) -> bool:
        if db_user is not None:
            return db_user.is_admin
        tg_user = getattr(event, "from_user", None)
        return bool(tg_user and settings and tg_user.id in settings.admin_ids)


router.message.filter(AdminOnlyFilter())
router.callback_query.filter(AdminOnlyFilter())


class BroadcastStates(StatesGroup):
    """FSM state for interactive admin broadcast."""

    waiting_text = State()


STATUS_TITLES: dict[UserStatus, str] = {
    UserStatus.PENDING: "⏳ Користувачі в очікуванні",
    UserStatus.APPROVED: "✅ Схвалені користувачі",
    UserStatus.REVOKED: "🚫 Користувачі з відкликаним доступом",
    UserStatus.REJECTED: "❌ Відхилені заявки",
}


async def _render_admin_home(repo: DatabaseRepository) -> tuple[str, dict[str, int]]:
    counts = await repo.count_users_by_status()
    text = (
        "🛡 <b>Адмін-панель моніторингу відключень</b>\n\n"
        f"⏳ Очікують: <b>{counts.get('pending', 0)}</b>\n"
        f"✅ Схвалені: <b>{counts.get('approved', 0)}</b>\n"
        f"🚫 Відкликані: <b>{counts.get('revoked', 0)}</b>\n"
        f"❌ Відхилені: <b>{counts.get('rejected', 0)}</b>\n\n"
        "Швидкі команди:\n"
        "• <code>/approve &lt;user_id&gt;</code> — надати доступ\n"
        "• <code>/revoke &lt;user_id&gt;</code> — відкликати доступ\n"
        "• <code>/force_check</code> — примусова перевірка джерел\n"
        "• <code>/broadcast &lt;текст&gt;</code> — розсилка всім схваленим"
    )
    return text, counts


async def _notify_approved_user(bot: Bot, updated: UserRecord) -> None:
    try:
        await bot.send_message(
            chat_id=updated.user_id,
            text=(
                "🎉 <b>Ваш доступ до бота схвалено!</b>\n\n"
                "Тепер оберіть вашу групу відключень або підберіть її за адресою:"
            ),
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(is_admin=updated.is_admin),
        )
        await bot.send_message(
            chat_id=updated.user_id,
            text="🔌 Як бажаєте налаштувати вашу групу?",
            reply_markup=onboarding_choice_keyboard(),
        )
    except TelegramAPIError as exc:
        logger.warning("Failed to notify approved user {}: {}", updated.user_id, exc)


async def _approve_user_in_db(
    repo: DatabaseRepository,
    target_user_id: int,
) -> tuple[UserRecord | None, str]:
    target = await repo.get_user(target_user_id)
    if target is None:
        return None, f"Користувача з ID <code>{target_user_id}</code> не знайдено в базі."

    updated = await repo.set_user_status(target_user_id, UserStatus.APPROVED)
    assert updated is not None
    logger.info("Admin approved user {}", target_user_id)
    return (
        updated,
        f"✅ Доступ для користувача <b>{escape(updated.full_name or str(target_user_id))}</b> "
        f"(<code>{target_user_id}</code>) надано.",
    )


async def _approve_user_action(
    bot: Bot,
    repo: DatabaseRepository,
    target_user_id: int,
) -> tuple[bool, str]:
    updated, result_text = await _approve_user_in_db(repo, target_user_id)
    if updated is None:
        return False, result_text
    await _notify_approved_user(bot, updated)
    return True, result_text


async def _notify_revoked_user(bot: Bot, target_user_id: int) -> None:
    try:
        await bot.send_message(
            chat_id=target_user_id,
            text="🚫 Ваш доступ до бота було відкликано адміністратором.",
        )
    except TelegramAPIError:
        pass


async def _revoke_user_in_db(
    repo: DatabaseRepository,
    target_user_id: int,
    admin_ids: list[int],
) -> tuple[bool, str]:
    if target_user_id in admin_ids:
        return False, "⚠️ Неможливо відкликати доступ у головного адміністратора з ADMIN_IDS."

    target = await repo.get_user(target_user_id)
    if target is None:
        return False, f"Користувача з ID <code>{target_user_id}</code> не знайдено."

    await repo.set_user_status(target_user_id, UserStatus.REVOKED)
    logger.info("Admin revoked user {}", target_user_id)
    return True, f"🚫 Доступ для користувача <code>{target_user_id}</code> відкликано."


async def _revoke_user_action(
    bot: Bot,
    repo: DatabaseRepository,
    target_user_id: int,
    admin_ids: list[int],
) -> tuple[bool, str]:
    ok, result_text = await _revoke_user_in_db(repo, target_user_id, admin_ids)
    if ok:
        await _notify_revoked_user(bot, target_user_id)
    return ok, result_text


@router.message(Command("admin"))
@router.message(F.text == "🛡 Адмін-панель")
async def cmd_admin(message: Message, state: FSMContext, repo: DatabaseRepository) -> None:
    await state.clear()
    text, counts = await _render_admin_home(repo)
    await message.answer(text, parse_mode="HTML", reply_markup=admin_main_keyboard(counts))


@router.callback_query(F.data == "adm_home")
async def cb_admin_home(
    callback: CallbackQuery,
    state: FSMContext,
    repo: DatabaseRepository,
) -> None:
    await state.clear()
    text, counts = await _render_admin_home(repo)
    await respond_callback_edit(
        callback,
        text,
        reply_markup=admin_main_keyboard(counts),
        fallback_send=True,
    )


@router.callback_query(F.data == "adm_noop")
async def cb_admin_noop(callback: CallbackQuery) -> None:
    await _safe_answer_callback(callback, "Адміністратор має постійний доступ.")


@router.callback_query(F.data.startswith("adm_users:"))
async def cb_admin_users_list(callback: CallbackQuery, repo: DatabaseRepository) -> None:
    raw_status = (callback.data or "").split(":", 1)[1]
    try:
        status = UserStatus(raw_status)
    except ValueError:
        await _safe_answer_callback(callback, "Невідомий статус.", show_alert=True)
        return

    users = await repo.list_users_by_status(status)
    title = STATUS_TITLES[status]
    if not users:
        text = f"<b>{title}</b>\n\nСписок порожній."
    else:
        lines = [f"<b>{title} ({len(users)})</b>\n"]
        for u in users[:15]:
            uname = f" @{u.username}" if u.username else ""
            grp = f" | гр. {u.group_id}" if u.group_id else ""
            lines.append(f"• <b>{escape(u.full_name or 'Без імені')}</b>{escape(uname)} (<code>{u.user_id}</code>){grp}")
        text = "\n".join(lines)

    await respond_callback_edit(
        callback,
        text,
        reply_markup=admin_user_list_keyboard(users, status),
        fallback_send=True,
    )


@router.callback_query(F.data.startswith("adm_approve:"))
async def cb_admin_approve(
    callback: CallbackQuery,
    bot: Bot,
    repo: DatabaseRepository,
) -> None:
    raw_id = (callback.data or "").split(":", 1)[1]
    if not raw_id.isdigit():
        await _safe_answer_callback(callback, "Некоректний ID користувача.", show_alert=True)
        return
    target_id = int(raw_id)
    updated, result_text = await _approve_user_in_db(repo, target_id)
    ok = updated is not None
    tasks = [
        respond_callback_edit(
            callback,
            result_text,
            answer_text="Доступ надано ✅" if ok else "Помилка",
            show_alert=not ok,
            reply_markup=admin_back_keyboard(),
            fallback_send=True,
        )
    ]
    if updated is not None:
        tasks.append(_notify_approved_user(bot, updated))
    await asyncio.gather(*tasks)


@router.callback_query(F.data.startswith("adm_reject:"))
async def cb_admin_reject(
    callback: CallbackQuery,
    bot: Bot,
    repo: DatabaseRepository,
) -> None:
    raw_id = (callback.data or "").split(":", 1)[1]
    if not raw_id.isdigit():
        await _safe_answer_callback(callback, "Некоректний ID користувача.", show_alert=True)
        return
    target_id = int(raw_id)
    await repo.set_user_status(target_id, UserStatus.REJECTED)
    logger.info("Admin rejected user {}", target_id)

    async def _notify_rejected() -> None:
        try:
            await bot.send_message(
                chat_id=target_id,
                text="❌ Ваш запит на доступ до бота було відхилено адміністратором.",
            )
        except TelegramAPIError:
            pass

    await asyncio.gather(
        respond_callback_edit(
            callback,
            f"❌ Запит користувача <code>{target_id}</code> відхилено.",
            answer_text="Заявку відхилено ❌",
            reply_markup=admin_back_keyboard(),
            fallback_send=True,
        ),
        _notify_rejected(),
    )


@router.callback_query(F.data.startswith("adm_revoke:"))
async def cb_admin_revoke(
    callback: CallbackQuery,
    bot: Bot,
    repo: DatabaseRepository,
    settings: Settings,
) -> None:
    raw_id = (callback.data or "").split(":", 1)[1]
    if not raw_id.isdigit():
        await _safe_answer_callback(callback, "Некоректний ID користувача.", show_alert=True)
        return
    target_id = int(raw_id)
    ok, result_text = await _revoke_user_in_db(repo, target_id, settings.admin_ids)
    tasks = [
        respond_callback_edit(
            callback,
            result_text,
            answer_text="Доступ відкликано" if ok else "Помилка",
            show_alert=not ok,
            reply_markup=admin_back_keyboard(),
            fallback_send=True,
        )
    ]
    if ok:
        tasks.append(_notify_revoked_user(bot, target_id))
    await asyncio.gather(*tasks)


@router.message(Command("approve"))
async def cmd_approve(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repo: DatabaseRepository,
) -> None:
    if not command.args or not command.args.strip().isdigit():
        await message.answer("Використання: <code>/approve &lt;user_id&gt;</code>", parse_mode="HTML")
        return
    _, result_text = await _approve_user_action(bot, repo, int(command.args.strip()))
    await message.answer(result_text, parse_mode="HTML")


@router.message(Command("revoke"))
async def cmd_revoke(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repo: DatabaseRepository,
    settings: Settings,
) -> None:
    if not command.args or not command.args.strip().isdigit():
        await message.answer("Використання: <code>/revoke &lt;user_id&gt;</code>", parse_mode="HTML")
        return
    _, result_text = await _revoke_user_action(
        bot, repo, int(command.args.strip()), settings.admin_ids
    )
    await message.answer(result_text, parse_mode="HTML")


@router.callback_query(F.data == "adm_health")
async def cb_admin_health(
    callback: CallbackQuery,
    fallback_manager: FallbackScheduleManager,
    repo: DatabaseRepository,
    settings: Settings,
    tz: ZoneInfo,
) -> None:
    health = fallback_manager.get_health_status()
    start_of_today_utc = (
        datetime.now(tz)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .astimezone(timezone.utc)
        .isoformat()
    )
    vision_calls_today = await repo.count_vision_calls_since(start_of_today_utc)
    mode_label = (
        "🌐 Основний сайт" if health.active_mode == "website" else "📨 Резервний Telegram-канал"
    )
    vision_model = (
        settings.gemini_model if settings.vision_provider == "gemini" else settings.openai_model
    )
    last_check = health.last_check_at or "ще не виконувалась"
    last_error = health.last_error or "немає"

    text = (
        "📡 <b>Стан джерел і Vision API</b>\n\n"
        f"• Активний режим: <b>{mode_label}</b>\n"
        f"• Активне джерело: <code>{escape(health.active_source_name)}</code>\n"
        f"• Остання перевірка: <code>{escape(last_check)}</code>\n"
        f"• Помилки основного сайту (поспіль / усього): "
        f"<b>{health.consecutive_primary_errors} / {health.total_primary_errors}</b>\n"
        f"• Остання помилка: <code>{escape(last_error[:300])}</code>\n\n"
        f"🤖 <b>Vision API:</b>\n"
        f"• Провайдер: <code>{escape(settings.vision_provider)}</code> (<code>{escape(vision_model)}</code>)\n"
        f"• Викликів за сьогодні: <b>{vision_calls_today}</b>"
    )
    await respond_callback_edit(
        callback,
        text,
        reply_markup=admin_back_keyboard(),
        fallback_send=True,
    )


async def _safe_answer_callback(
    callback: CallbackQuery,
    text: str | None = None,
    *,
    show_alert: bool = False,
) -> None:
    """Answer callback query without aborting handler if Telegram query expired."""
    await safe_answer_callback(callback, text, show_alert=show_alert)


async def _safe_edit_or_send(
    message: Message,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message:
    """Edit message text safely, falling back to sending a new message if uneditable."""
    return await safe_edit_text(
        message,
        text,
        reply_markup=reply_markup,
        fallback_send=True,
    )


@router.message(Command("force_check"))
async def cmd_force_check(message: Message, monitor: ScheduleMonitorService) -> None:
    status_text = (
        "⏳ Перевірка джерел уже триває, очікую результат..."
        if monitor.is_checking
        else "🔄 Запускаю примусову перевірку джерел..."
    )
    status_msg = await message.answer(status_text)
    summary = await monitor.check_schedules()
    await _safe_edit_or_send(
        status_msg,
        _format_check_summary(summary),
        reply_markup=admin_force_check_keyboard(),
    )


@router.callback_query(F.data == "adm_force_check")
async def cb_admin_force_check(
    callback: CallbackQuery,
    monitor: ScheduleMonitorService,
) -> None:
    if callback.message is None:
        await _safe_answer_callback(callback, "Перевіряю джерела...")
        return

    progress_text = (
        "⏳ Перевірка джерел уже виконується, очікую завершення..."
        if monitor.is_checking
        else "🔄 Виконується примусова перевірка джерел..."
    )
    target_msg = await respond_callback_edit(
        callback,
        progress_text,
        answer_text="Перевіряю джерела...",
        fallback_send=True,
    )
    assert target_msg is not None
    summary = await monitor.check_schedules()
    await _safe_edit_or_send(
        target_msg,
        _format_check_summary(summary),
        reply_markup=admin_force_check_keyboard(),
    )


def _format_check_summary(summary) -> str:
    time_line = f"\n• Час перевірки: <code>{escape(summary.checked_at)}</code>" if summary.checked_at else ""
    if not summary.success:
        return (
            "❌ <b>Примусова перевірка завершилася з помилкою</b>\n\n"
            f"• Деталі: <code>{escape(summary.error or 'невідома помилка')}</code>"
            f"{time_line}"
        )
    dates_str = ", ".join(summary.dates_fetched) or "немає"
    changes_label = "виявлено зміни 🔄" if summary.changes_detected else "змін немає ✅"
    return (
        "✅ <b>Примусова перевірка завершена</b>\n\n"
        f"• Джерело: <code>{escape(summary.source_name)}</code>\n"
        f"• Отримано дати: <code>{escape(dates_str)}</code>\n"
        f"• Стан графіка: <b>{changes_label}</b>\n"
        f"• Надіслано сповіщень користувачам: <b>{summary.notifications_sent}</b>"
        f"{time_line}"
    )


@router.callback_query(F.data == "adm_last_vision")
async def cb_admin_last_vision(callback: CallbackQuery, repo: DatabaseRepository) -> None:
    entry = await repo.get_latest_vision_cache()
    if entry is None:
        await _safe_answer_callback(callback, "Кеш Vision API ще порожній.", show_alert=True)
        return

    if callback.message is None:
        await _safe_answer_callback(callback)
        return

    status_badge = "✅ Валідний" if entry.is_valid else "⚠️ Не пройшов валідацію"
    caption = (
        "🖼 <b>Останній результат Vision API</b>\n\n"
        f"• Статус: <b>{status_badge}</b>\n"
        f"• Провайдер: <code>{escape(entry.provider)}/{escape(entry.model)}</code>\n"
        f"• Канал / пост: <code>{escape(entry.message_id or entry.channel or '—')}</code>\n"
        f"• Confidence: <b>{entry.confidence:.2f}</b>\n"
        f"• SHA-256: <code>{entry.image_hash[:16]}...</code>"
    )
    if entry.validation_errors:
        caption += f"\n• Помилки валідації: <code>{escape(entry.validation_errors[:250])}</code>"

    cached_file_id = await repo.get_cached_file_id(entry.image_hash)

    async def _send_preview() -> None:
        assert callback.message is not None
        if cached_file_id:
            await callback.message.answer_photo(
                photo=cached_file_id,
                caption=caption[:1024],
                parse_mode="HTML",
            )
        elif entry.image_path and Path(entry.image_path).exists():
            sent = await callback.message.answer_photo(
                photo=FSInputFile(entry.image_path),
                caption=caption[:1024],
                parse_mode="HTML",
            )
            if sent is not None and getattr(sent, "photo", None):
                await repo.set_cached_file_id(entry.image_hash, sent.photo[-1].file_id)
        else:
            await callback.message.answer(caption, parse_mode="HTML")

    json_preview = entry.result_json[:3600]
    await asyncio.gather(
        _safe_answer_callback(callback),
        _send_preview(),
    )
    await callback.message.answer(
        f"<b>JSON-результат:</b>\n<pre>{escape(json_preview)}</pre>",
        parse_mode="HTML",
        reply_markup=admin_back_keyboard(),
    )


@router.message(Command("broadcast"))
async def cmd_broadcast(
    message: Message,
    command: CommandObject,
    state: FSMContext,
    notifications: NotificationService,
) -> None:
    if command.args and command.args.strip():
        delivered, failed = await notifications.broadcast_to_approved(command.args.strip())
        await message.answer(
            f"📣 <b>Розсилку завершено.</b>\nДоставлено: <b>{delivered}</b>, помилок: <b>{failed}</b>.",
            parse_mode="HTML",
        )
        return

    await state.set_state(BroadcastStates.waiting_text)
    await message.answer(
        "📣 Введіть текст повідомлення для розсилки всім схваленим користувачам.\n"
        "<i>Для скасування надішліть /cancel.</i>",
        parse_mode="HTML",
    )


@router.callback_query(F.data == "adm_broadcast")
async def cb_admin_broadcast(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(BroadcastStates.waiting_text)
    await respond_callback_edit(
        callback,
        "📣 Надішліть текст оголошення, яке отримають усі схвалені користувачі.\n"
        "<i>Для скасування надішліть /cancel.</i>",
        reply_markup=admin_back_keyboard(),
        fallback_send=True,
    )


@router.message(BroadcastStates.waiting_text)
async def fsm_broadcast_send(
    message: Message,
    state: FSMContext,
    notifications: NotificationService,
) -> None:
    text = (message.text or "").strip()
    if not text:
        await message.answer("Надішліть текстове повідомлення для розсилки або /cancel.")
        return

    await state.clear()
    delivered, failed = await notifications.broadcast_to_approved(text)
    await message.answer(
        f"📣 <b>Розсилку завершено!</b>\nДоставлено: <b>{delivered}</b>, помилок: <b>{failed}</b>.",
        parse_mode="HTML",
    )
