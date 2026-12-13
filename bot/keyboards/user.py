"""Inline and reply keyboards for regular bot users."""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup

from models import MAX_EXTRA_GROUPS, VALID_GROUPS, UserRecord
from providers.address_lookup import CityOption, StreetOption


def main_menu_keyboard(is_admin: bool = False) -> ReplyKeyboardMarkup:
    """Persistent main reply keyboard with core Ukrainian actions."""
    rows = [
        [KeyboardButton(text="📅 Графік"), KeyboardButton(text="⚡ Статус зараз")],
        [KeyboardButton(text="⚙️ Налаштування"), KeyboardButton(text="🔌 Змінити групу")],
    ]
    if is_admin:
        rows.append([KeyboardButton(text="🛡 Адмін-панель")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def onboarding_choice_keyboard() -> InlineKeyboardMarkup:
    """Initial prompt asking user whether to pick a group manually, by address, or add extra groups."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔍 Підібрати основну групу за адресою",
                    callback_data="grp_mode:address",
                )
            ],
            [
                InlineKeyboardButton(
                    text="📋 Обрати основну групу вручну (1.1 – 6.2)",
                    callback_data="grp_mode:manual",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"➕ Додаткові групи (до {MAX_EXTRA_GROUPS})",
                    callback_data="open_extra_groups",
                )
            ],
        ]
    )


def extra_groups_keyboard(
    primary_group: str | None,
    extra_groups: list[str],
) -> InlineKeyboardMarkup:
    """Interactive toggle grid for adding/removing up to MAX_EXTRA_GROUPS secondary groups."""
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    extra_set = set(extra_groups)

    for group_id in VALID_GROUPS:
        if group_id == primary_group:
            label = f"⭐ {group_id}"
        elif group_id in extra_set:
            label = f"✅ {group_id}"
        else:
            label = f"⬜ {group_id}"
        row.append(
            InlineKeyboardButton(
                text=label,
                callback_data=f"toggle_extra:{group_id}",
            )
        )
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    footer: list[InlineKeyboardButton] = []
    if extra_groups:
        footer.append(
            InlineKeyboardButton(text="🗑 Очистити", callback_data="clear_extra_groups")
        )
    footer.append(InlineKeyboardButton(text="✔️ Готово", callback_data="done_extra_groups"))
    rows.append(footer)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def group_selection_keyboard(current_group: str | None = None) -> InlineKeyboardMarkup:
    """4x3 grid of Lvivoblenergo/standard outage sub-groups (1.1 through 6.2)."""
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for group_id in VALID_GROUPS:
        prefix = "✅ " if group_id == current_group else ""
        row.append(
            InlineKeyboardButton(
                text=f"{prefix}Група {group_id}",
                callback_data=f"set_group:{group_id}",
            )
        )
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    rows.append(
        [
            InlineKeyboardButton(
                text="🔍 Підібрати за адресою",
                callback_data="grp_mode:address",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def city_options_keyboard(cities: list[CityOption]) -> InlineKeyboardMarkup:
    """Inline list of matched cities during address lookup."""
    rows: list[list[InlineKeyboardButton]] = []
    for city in cities:
        label = f"{city.name} ({city.otg_name})" if city.otg_name else city.name
        rows.append(
            [
                InlineKeyboardButton(
                    text=label[:60],
                    callback_data=f"addr_city:{city.city_id}",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text="📋 Обрати групу вручну", callback_data="grp_mode:manual")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def street_options_keyboard(streets: list[StreetOption]) -> InlineKeyboardMarkup:
    """Inline list of matched streets during address lookup."""
    rows: list[list[InlineKeyboardButton]] = []
    for street in streets:
        rows.append(
            [
                InlineKeyboardButton(
                    text=street.name[:60],
                    callback_data=f"addr_street:{street.street_id}",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text="📋 Обрати групу вручну", callback_data="grp_mode:manual")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def schedule_actions_keyboard(
    schedule_dates_with_images: list[tuple[str, str]],
) -> InlineKeyboardMarkup | None:
    """Inline keyboard with 'Show original schedule image' button(s)."""
    if not schedule_dates_with_images:
        return None
    rows: list[list[InlineKeyboardButton]] = []
    for iso_date, label in schedule_dates_with_images:
        text = (
            "🖼 Показати оригінал графіка"
            if len(schedule_dates_with_images) == 1
            else f"🖼 Оригінал графіка ({label})"
        )
        rows.append([InlineKeyboardButton(text=text, callback_data=f"orig_img:{iso_date}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def settings_keyboard(user: UserRecord) -> InlineKeyboardMarkup:
    """Interactive inline keyboard for /settings."""
    def _opt(minutes: int, label: str) -> InlineKeyboardButton:
        mark = "✅ " if user.notify_before_minutes == minutes else ""
        return InlineKeyboardButton(text=f"{mark}{label}", callback_data=f"set_before:{minutes}")

    power_on_text = (
        "💡 Поява світла: Увімк ✅" if user.notify_power_on else "💡 Поява світла: Вимк ❌"
    )
    extra_rem_text = (
        "🔔 Нагадування дод. груп: Усі ✅"
        if user.notify_extra_reminders
        else "🔔 Нагадування дод. груп: Лише основна"
    )
    quiet_text = (
        f"🌙 Тихі години ({user.quiet_start}–{user.quiet_end}): Увімк ✅"
        if user.quiet_hours_enabled
        else "🌙 Тихі години: Вимк ❌"
    )

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⭐ Змінити основну групу / адресу",
                    callback_data="open_group_picker",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"➕ Додаткові групи ({len(user.extra_groups)}/{MAX_EXTRA_GROUPS})",
                    callback_data="open_extra_groups",
                )
            ],
            [_opt(15, "15 хв"), _opt(30, "30 хв"), _opt(60, "60 хв"), _opt(0, "Вимк")],
            [InlineKeyboardButton(text=power_on_text, callback_data="toggle_power_on")],
            [InlineKeyboardButton(text=extra_rem_text, callback_data="toggle_extra_reminders")],
            [InlineKeyboardButton(text=quiet_text, callback_data="toggle_quiet_hours")],
            [
                InlineKeyboardButton(text="23:00–07:00", callback_data="set_quiet:23:00-07:00"),
                InlineKeyboardButton(text="22:00–08:00", callback_data="set_quiet:22:00-08:00"),
                InlineKeyboardButton(text="00:00–06:00", callback_data="set_quiet:00:00-06:00"),
            ],
        ]
    )
