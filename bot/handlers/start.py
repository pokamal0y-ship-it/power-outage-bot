"""Onboarding (/start), manual group selection, and interactive address-to-group wizard."""

from __future__ import annotations

import asyncio
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from loguru import logger

from bot.handlers._helpers import (
    respond_callback_edit,
    safe_answer_callback,
    safe_edit_text,
)
from bot.keyboards.user import (
    city_options_keyboard,
    extra_groups_keyboard,
    group_selection_keyboard,
    main_menu_keyboard,
    onboarding_choice_keyboard,
    schedule_actions_keyboard,
    street_options_keyboard,
)
from bot.texts import format_daily_schedule_multi_message
from db.repository import DatabaseRepository
from models import MAX_EXTRA_GROUPS, VALID_GROUPS, UserRecord
from providers.address_lookup import LoeAddressLookupService

router = Router(name="start")


class AddressLookupStates(StatesGroup):
    """FSM states for resolving a user's outage group from their address."""

    waiting_city = State()
    waiting_street = State()
    waiting_building = State()


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext, db_user: UserRecord) -> None:
    """Greet approved user and ask how they want to select or detect their outage group."""
    await state.clear()
    await message.answer(
        f"👋 <b>Вітаю, {escape(db_user.full_name or 'користувачу')}!</b>\n\n"
        "Я відстежую графіки відключень електроенергії та попереджаю про зміни й майбутні відключення.",
        parse_mode="HTML",
        reply_markup=main_menu_keyboard(is_admin=db_user.is_admin),
    )

    if db_user.group_id:
        addr_note = f" (адреса: <code>{escape(db_user.address_text)}</code>)" if db_user.address_text else ""
        await message.answer(
            f"Ваша поточна група: <b>{escape(db_user.group_id)}</b>{addr_note}.\n\n"
            "Хочете змінити групу або підібрати іншу за адресою?",
            parse_mode="HTML",
            reply_markup=onboarding_choice_keyboard(),
        )
    else:
        await message.answer(
            "🔌 <b>Оберіть вашу групу відключень</b>, щоб я міг показувати актуальний графік "
            "та надсилати сповіщення.\n\n"
            "Ви знаєте номер своєї групи чи бажаєте підібрати її автоматично за адресою?",
            parse_mode="HTML",
            reply_markup=onboarding_choice_keyboard(),
        )


@router.message(F.text == "🔌 Змінити групу")
async def btn_change_group(message: Message, state: FSMContext) -> None:
    """Open group selection / address lookup menu from main reply keyboard."""
    await state.clear()
    await message.answer(
        "🔌 Оберіть спосіб визначення вашої групи відключень:",
        reply_markup=onboarding_choice_keyboard(),
    )


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext, db_user: UserRecord) -> None:
    """Cancel any active FSM wizard."""
    current = await state.get_state()
    await state.clear()
    text = "❌ Дію скасовано." if current else "Немає активної дії для скасування."
    await message.answer(text, reply_markup=main_menu_keyboard(is_admin=db_user.is_admin))


@router.callback_query(F.data == "open_group_picker")
async def cb_open_group_picker(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    tasks = [safe_answer_callback(callback)]
    if callback.message:
        tasks.append(
            callback.message.answer(
                "🔌 Оберіть спосіб визначення вашої групи відключень:",
                reply_markup=onboarding_choice_keyboard(),
            )
        )
    await asyncio.gather(*tasks)


@router.callback_query(F.data == "grp_mode:manual")
async def cb_manual_group_mode(
    callback: CallbackQuery,
    state: FSMContext,
    db_user: UserRecord,
) -> None:
    await state.clear()
    await respond_callback_edit(
        callback,
        "📋 <b>Оберіть вашу групу (підчергу) відключень:</b>",
        reply_markup=group_selection_keyboard(db_user.group_id),
    )


@router.callback_query(F.data.startswith("set_group:"))
async def cb_set_group(
    callback: CallbackQuery,
    state: FSMContext,
    db_user: UserRecord,
    repo: DatabaseRepository,
    tz: ZoneInfo,
) -> None:
    await state.clear()
    group_id = (callback.data or "").split(":", 1)[1]
    if group_id not in VALID_GROUPS:
        await safe_answer_callback(callback, "Невідома група.", show_alert=True)
        return

    cleaned_extra = [g for g in db_user.extra_groups if g != group_id]
    updated_user = db_user.model_copy(
        update={
            "group_id": group_id,
            "extra_groups": cleaned_extra,
            "address_text": None,
            "city_id": None,
            "street_id": None,
            "building_name": None,
        }
    )

    tasks = [
        repo.set_user_group(db_user.user_id, group_id, address_text=None),
        safe_answer_callback(callback, f"Основну групу {group_id} збережено!"),
    ]
    if callback.message:
        tasks.append(
            safe_edit_text(
                callback.message,
                f"✅ <b>Основну групу {escape(group_id)} збережено!</b>\n\n"
                "Тепер ви отримуватимете сповіщення про зміни графіка та нагадування перед відключеннями.\n"
                "Хочете додати додаткові групи (наприклад, робота чи батьки)? Це можна зробити в /settings або нижче.",
            )
        )
        tasks.append(_send_today_preview(callback.message, repo, updated_user, tz))
    await asyncio.gather(*tasks)


def _extra_groups_prompt_text(user: UserRecord) -> str:
    primary = user.group_id or "не обрано"
    extras = ", ".join(user.extra_groups) if user.extra_groups else "немає"
    return (
        f"➕ <b>Додаткові групи (максимум {MAX_EXTRA_GROUPS})</b>\n\n"
        f"⭐ Основна: <b>{escape(primary)}</b>\n"
        f"✅ Додаткові: <b>{escape(extras)}</b>\n\n"
        "<i>Зміни по всіх обраних групах приходитимуть одним спільним повідомленням без спаму. "
        "Таймер-нагадування (за 15/30/60 хв) за замовчуванням працюють лише для основної групи "
        "(можна змінити в /settings).</i>"
    )


@router.callback_query(F.data == "open_extra_groups")
async def cb_open_extra_groups(
    callback: CallbackQuery,
    state: FSMContext,
    db_user: UserRecord,
) -> None:
    await state.clear()
    if not db_user.group_id:
        await safe_answer_callback(callback, "Спочатку оберіть основну групу!", show_alert=True)
        return
    await respond_callback_edit(
        callback,
        _extra_groups_prompt_text(db_user),
        reply_markup=extra_groups_keyboard(db_user.group_id, db_user.extra_groups),
    )


@router.callback_query(F.data.startswith("toggle_extra:"))
async def cb_toggle_extra_group(
    callback: CallbackQuery,
    db_user: UserRecord,
    repo: DatabaseRepository,
) -> None:
    group_id = (callback.data or "").split(":", 1)[1]
    if group_id not in VALID_GROUPS:
        await safe_answer_callback(callback, "Некоректна група.", show_alert=True)
        return
    if group_id == db_user.group_id:
        await safe_answer_callback(callback, "Це ваша основна група ⭐", show_alert=False)
        return

    updated_list = list(db_user.extra_groups)
    if group_id in updated_list:
        updated_list.remove(group_id)
        msg = f"Прибрано групу {group_id}"
    else:
        if len(updated_list) >= MAX_EXTRA_GROUPS:
            await safe_answer_callback(
                callback,
                f"Можна додати максимум {MAX_EXTRA_GROUPS} додаткові групи.",
                show_alert=True,
            )
            return
        updated_list.append(group_id)
        updated_list.sort()
        msg = f"Додано групу {group_id} ✅"

    updated = db_user.model_copy(update={"extra_groups": updated_list})
    tasks = [
        repo.toggle_extra_group(db_user.user_id, group_id),
        safe_answer_callback(callback, msg),
    ]
    if callback.message:
        tasks.append(
            safe_edit_text(
                callback.message,
                _extra_groups_prompt_text(updated),
                reply_markup=extra_groups_keyboard(updated.group_id, updated.extra_groups),
            )
        )
    await asyncio.gather(*tasks)


@router.callback_query(F.data == "clear_extra_groups")
async def cb_clear_extra_groups(
    callback: CallbackQuery,
    db_user: UserRecord,
    repo: DatabaseRepository,
) -> None:
    if not db_user.extra_groups:
        await safe_answer_callback(callback, "Додаткових груп уже немає")
        return

    updated = db_user.model_copy(update={"extra_groups": []})
    tasks = [
        repo.clear_extra_groups(db_user.user_id),
        safe_answer_callback(callback, "Додаткові групи очищено"),
    ]
    if callback.message:
        tasks.append(
            safe_edit_text(
                callback.message,
                _extra_groups_prompt_text(updated),
                reply_markup=extra_groups_keyboard(updated.group_id, updated.extra_groups),
            )
        )
    await asyncio.gather(*tasks)


@router.callback_query(F.data == "done_extra_groups")
async def cb_done_extra_groups(
    callback: CallbackQuery,
    db_user: UserRecord,
    repo: DatabaseRepository,
    tz: ZoneInfo,
) -> None:
    tracked = ", ".join(db_user.tracked_groups)
    tasks = [safe_answer_callback(callback, "Збережено ✅")]
    if callback.message:
        tasks.append(
            safe_edit_text(
                callback.message,
                f"✅ <b>Список груп збережено!</b>\n"
                f"Відстежувані групи: <b>{escape(tracked)}</b>.",
            )
        )
        tasks.append(_send_today_preview(callback.message, repo, db_user, tz))
    await asyncio.gather(*tasks)


@router.callback_query(F.data == "grp_mode:address")
async def cb_address_group_mode(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(AddressLookupStates.waiting_city)
    await respond_callback_edit(
        callback,
        "🔍 <b>Підбір групи за адресою (Львівобленерго)</b>\n\n"
        "Крок 1/3. Введіть назву населеного пункту (наприклад: <code>Львів</code>, <code>Дрогобич</code>, <code>Стрий</code>).\n"
        "<i>Щоб скасувати, надішліть /cancel.</i>",
    )


@router.message(AddressLookupStates.waiting_city)
async def fsm_receive_city(
    message: Message,
    state: FSMContext,
    address_lookup: LoeAddressLookupService,
    db_user: UserRecord,
) -> None:
    query = (message.text or "").strip()
    if len(query) < 2 or len(query) > 100:
        await message.answer("Введіть від 2 до 100 символів назви населеного пункту:")
        return

    try:
        cities = await address_lookup.search_cities(query)
    except Exception as exc:
        logger.warning("Address lookup city search failed: {}", exc)
        await state.clear()
        await message.answer(
            "⚠️ Сервіс пошуку адрес Львівобленерго тимчасово недоступний.\n"
            "Оберіть вашу групу вручну:",
            reply_markup=group_selection_keyboard(db_user.group_id),
        )
        return

    if not cities:
        await message.answer(
            "😕 Населений пункт не знайдено. Перевірте написання українською та спробуйте ще раз "
            "(або надішліть /cancel)."
        )
        return

    await state.update_data(city_options={str(c.city_id): c.name for c in cities})
    await message.answer(
        "📍 Оберіть ваш населений пункт зі списку:",
        reply_markup=city_options_keyboard(cities),
    )


@router.callback_query(F.data.startswith("addr_city:"))
async def cb_select_city(callback: CallbackQuery, state: FSMContext) -> None:
    city_id_str = (callback.data or "").split(":", 1)[1]
    if not city_id_str.isdigit():
        await safe_answer_callback(callback, "Некоректний ідентифікатор міста.", show_alert=True)
        return
    data = await state.get_data()
    city_options: dict[str, str] = data.get("city_options", {})
    city_name = city_options.get(city_id_str, f"ID {city_id_str}")

    await state.update_data(city_id=int(city_id_str), city_name=city_name)
    await state.set_state(AddressLookupStates.waiting_street)
    await respond_callback_edit(
        callback,
        f"📍 Населений пункт: <b>{escape(city_name)}</b>\n\n"
        "Крок 2/3. Введіть назву або частину назви вулиці (наприклад: <code>Стрийська</code> або <code>Франка</code>):",
    )


@router.message(AddressLookupStates.waiting_street)
async def fsm_receive_street(
    message: Message,
    state: FSMContext,
    address_lookup: LoeAddressLookupService,
    db_user: UserRecord,
) -> None:
    query = (message.text or "").strip()
    if len(query) < 2 or len(query) > 100:
        await message.answer("Введіть від 2 до 100 символів назви вулиці:")
        return

    data = await state.get_data()
    city_id = data.get("city_id")
    if not city_id:
        await state.clear()
        await message.answer("Сесія пошуку завершилась. Почніть знову через /start.")
        return

    try:
        streets = await address_lookup.search_streets(int(city_id), query)
    except Exception as exc:
        logger.warning("Address lookup street search failed: {}", exc)
        await state.clear()
        await message.answer(
            "⚠️ Не вдалося завантажити список вулиць. Оберіть групу вручну:",
            reply_markup=group_selection_keyboard(db_user.group_id),
        )
        return

    if not streets:
        await message.answer(
            "😕 Вулицю не знайдено. Спробуйте ввести лише корінь назви без «вул.» (наприклад: <code>Шевченка</code>)."
        )
        return

    await state.update_data(street_options={str(s.street_id): s.name for s in streets})
    await message.answer(
        "🛣 Оберіть вашу вулицю зі списку:",
        reply_markup=street_options_keyboard(streets),
    )


@router.callback_query(F.data.startswith("addr_street:"))
async def cb_select_street(callback: CallbackQuery, state: FSMContext) -> None:
    street_id_str = (callback.data or "").split(":", 1)[1]
    if not street_id_str.isdigit():
        await safe_answer_callback(callback, "Некоректний ідентифікатор вулиці.", show_alert=True)
        return
    data = await state.get_data()
    street_options: dict[str, str] = data.get("street_options", {})
    street_name = street_options.get(street_id_str, f"ID {street_id_str}")
    city_name = data.get("city_name", "")

    await state.update_data(street_id=int(street_id_str), street_name=street_name)
    await state.set_state(AddressLookupStates.waiting_building)
    await respond_callback_edit(
        callback,
        f"📍 <b>{escape(city_name)}, {escape(street_name)}</b>\n\n"
        "Крок 3/3. Введіть номер будинку (наприклад: <code>12</code> або <code>14А</code>):",
    )


@router.message(AddressLookupStates.waiting_building)
async def fsm_receive_building(
    message: Message,
    state: FSMContext,
    address_lookup: LoeAddressLookupService,
    db_user: UserRecord,
    repo: DatabaseRepository,
    tz: ZoneInfo,
) -> None:
    building = (message.text or "").strip()
    if not building or len(building) > 25:
        await message.answer("Введіть коректний номер будинку (до 25 символів):")
        return

    data = await state.get_data()
    city_id = data.get("city_id")
    city_name = data.get("city_name", "")
    street_id = data.get("street_id")
    street_name = data.get("street_name", "")

    if not city_id or not street_id:
        await state.clear()
        await message.answer("Сесія пошуку завершилась. Почніть знову через /start.")
        return

    try:
        match = await address_lookup.lookup_group(
            city_id=int(city_id),
            city_name=str(city_name),
            street_id=int(street_id),
            street_name=str(street_name),
            building_name=building,
        )
    except Exception as exc:
        logger.warning("Address lookup building query failed: {}", exc)
        await state.clear()
        await message.answer(
            "⚠️ Не вдалося перевірити адресу через API Львівобленерго.\n"
            "Оберіть вашу групу вручну:",
            reply_markup=group_selection_keyboard(db_user.group_id),
        )
        return

    if match is None:
        await message.answer(
            "😕 Для цього номера будинку групу не знайдено.\n"
            "Спробуйте інший формат номера (наприклад без літери/дробу) або оберіть групу вручну:",
            reply_markup=group_selection_keyboard(db_user.group_id),
        )
        return

    await state.clear()
    updated_user = await repo.set_user_group(
        db_user.user_id,
        match.group_id,
        address_text=match.address_label,
        city_id=int(city_id),
        street_id=int(street_id),
        building_name=building,
    )
    await message.answer(
        f"✅ <b>Групу успішно визначено!</b>\n\n"
        f"🏠 Адреса: <code>{escape(match.address_label)}</code>\n"
        f"⭐ Основна група: <b>{escape(match.group_id)}</b>\n\n"
        "Сповіщення про графіки та локальні аварійні відключення за цією адресою активовано.\n"
        "Додати ще до 3 груп і налаштувати сповіщення можна через /settings.",
        parse_mode="HTML",
        reply_markup=main_menu_keyboard(is_admin=db_user.is_admin),
    )
    if updated_user is not None:
        await _send_today_preview(message, repo, updated_user, tz)


async def _send_today_preview(
    message: Message,
    repo: DatabaseRepository,
    user: UserRecord,
    tz: ZoneInfo,
) -> None:
    """Show today's cached schedule immediately after group selection if available."""
    today_str = datetime.now(tz).date().isoformat()
    today_schedule = await repo.get_schedule(today_str)
    if today_schedule is None or not user.tracked_groups:
        return

    images = [(today_str, "сьогодні")] if (today_schedule.image_path or today_schedule.image_url) else []
    await message.answer(
        format_daily_schedule_multi_message(
            today_schedule,
            user.tracked_groups,
            primary_group=user.group_id,
            day_label="сьогодні",
        ),
        parse_mode="HTML",
        reply_markup=schedule_actions_keyboard(images),
    )
