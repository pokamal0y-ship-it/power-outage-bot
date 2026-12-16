"""Ukrainian UI texts, status calculators, and schedule message formatters."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from html import escape
from typing import TYPE_CHECKING

from models import (
    DailySchedule,
    DataSourceType,
    EmergencyAlert,
    EmergencyReasonCategory,
    OutageInterval,
    ScheduleType,
    UserRecord,
    time_str_to_minutes,
)

if TYPE_CHECKING:
    from services.diff import GroupScheduleDiff

SOURCE_LABELS: dict[DataSourceType, str] = {
    DataSourceType.WEBSITE: "🌐 Офіційний сайт",
    DataSourceType.TELEGRAM_TEXT: "📨 Telegram-канал (текст)",
    DataSourceType.TELEGRAM_IMAGE: "🖼 Telegram-канал (зображення / Vision API)",
}

SCHEDULE_TYPE_LABELS: dict[ScheduleType, str] = {
    ScheduleType.SCHEDULED: "Плановий (ГПВ)",
    ScheduleType.UPDATED: "Оновлений графік",
    ScheduleType.EMERGENCY: "⚠️ Аварійні / екстрені відключення",
}


def format_date_ua(iso_date: str) -> str:
    """Format YYYY-MM-DD as DD.MM.YYYY."""
    try:
        parsed = date.fromisoformat(iso_date)
        return parsed.strftime("%d.%m.%Y")
    except ValueError:
        return iso_date


def format_duration_ua(total_minutes: int) -> str:
    """Format a duration in minutes into concise Ukrainian hours/minutes text."""
    hours, minutes = divmod(max(0, total_minutes), 60)
    if hours and minutes:
        return f"{hours} год {minutes} хв"
    if hours:
        return f"{hours} год"
    return f"{minutes} хв"


def format_source_line(schedule: DailySchedule) -> str:
    """Format transparent source attribution line."""
    label = SOURCE_LABELS.get(schedule.source, schedule.source.value)
    return f"Джерело: {label} (<code>{escape(schedule.source_name)}</code>)"


def format_interval_line(interval: OutageInterval) -> str:
    """Format a single outage interval with status marker."""
    if interval.status == "possible":
        return f"🟡 {interval.format_range()} <i>(можливе відключення)</i>"
    return f"🔴 {interval.format_range()}"


def format_daily_schedule_message(
    schedule: DailySchedule,
    group_id: str,
    *,
    day_label: str = "",
) -> str:
    """Render a full Ukrainian schedule card for a single day and group."""
    date_str = format_date_ua(schedule.date)
    header_suffix = f" ({day_label})" if day_label else ""
    lines = [f"📅 <b>Графік на {date_str}{header_suffix} — Група {escape(group_id)}</b>"]

    if schedule.schedule_type != ScheduleType.SCHEDULED:
        lines.append(f"Тип: <b>{SCHEDULE_TYPE_LABELS[schedule.schedule_type]}</b>")

    if schedule.unverified_image_only:
        lines.append(
            "\n⚠️ <b>Графік взято з резервного каналу</b>, але автоматичне розпізнавання "
            "мало низьку впевненість або не пройшло перевірку. "
            "Перегляньте оригінальне зображення нижче."
        )
    elif schedule.schedule_type == ScheduleType.EMERGENCY and not schedule.get_group_intervals(group_id):
        lines.append("\n⚠️ <b>Запроваджено аварійні/екстрені відключення.</b> Погодинні графіки тимчасово не діють.")
    else:
        intervals = schedule.get_group_intervals(group_id)
        if not intervals:
            lines.append("\n🟢 <b>Електроенергія є протягом усієї доби!</b> Відключень не заплановано.")
        else:
            lines.append("\n<b>Заплановані відключення:</b>")
            for interval in intervals:
                lines.append(f"  • {format_interval_line(interval)}")

            off_mins = schedule.total_off_minutes(group_id)
            poss_mins = schedule.total_possible_minutes(group_id)
            lines.append(f"\n⏱ Усього без світла: <b>{format_duration_ua(off_mins)}</b>")
            if poss_mins:
                lines.append(f"🟡 Можливі відключення: <b>{format_duration_ua(poss_mins)}</b>")

    if schedule.updated_at_text:
        lines.append(f"\n🕒 <i>Інформація станом на {escape(schedule.updated_at_text)}</i>")
    elif schedule.notes:
        lines.append(f"\nℹ️ <i>{escape(schedule.notes)}</i>")

    lines.append(format_source_line(schedule))
    return "\n".join(lines)


def format_daily_schedule_multi_message(
    schedule: DailySchedule,
    tracked_groups: list[str],
    *,
    primary_group: str | None = None,
    day_label: str = "",
) -> str:
    """Render a compact schedule card for 1 or multiple tracked groups in a single message."""
    if len(tracked_groups) <= 1:
        gid = tracked_groups[0] if tracked_groups else (primary_group or "")
        return format_daily_schedule_message(schedule, gid, day_label=day_label)

    date_str = format_date_ua(schedule.date)
    header_suffix = f" ({day_label})" if day_label else ""
    lines = [f"📅 <b>Графік на {date_str}{header_suffix}</b>"]

    if schedule.schedule_type != ScheduleType.SCHEDULED:
        lines.append(f"Тип: <b>{SCHEDULE_TYPE_LABELS[schedule.schedule_type]}</b>")

    if schedule.unverified_image_only:
        lines.append(
            "\n⚠️ <b>Графік взято з резервного каналу</b>, але автоматичне розпізнавання "
            "не пройшло перевірку. Перегляньте оригінальне зображення нижче."
        )
    else:
        for gid in tracked_groups:
            badge = "⭐" if gid == primary_group else "🔌"
            suffix = " <i>(основна)</i>" if gid == primary_group else ""
            intervals = schedule.get_group_intervals(gid)
            if not intervals:
                lines.append(f"\n{badge} <b>Група {escape(gid)}</b>{suffix}: 🟢 світло є весь день")
            else:
                ranges = ", ".join(
                    f"{i.format_range()}{' (?)' if i.status == 'possible' else ''}"
                    for i in intervals
                )
                off_mins = schedule.total_off_minutes(gid)
                lines.append(
                    f"\n{badge} <b>Група {escape(gid)}</b>{suffix} ({format_duration_ua(off_mins)}):\n"
                    f"  🔴 {ranges}"
                )

    if schedule.updated_at_text:
        lines.append(f"\n🕒 <i>Інформація станом на {escape(schedule.updated_at_text)}</i>")
    elif schedule.notes:
        lines.append(f"\nℹ️ <i>{escape(schedule.notes)}</i>")

    lines.append(format_source_line(schedule))
    return "\n".join(lines)


def format_multi_diff_notification(
    diffs: list[GroupScheduleDiff],
    new_schedule: DailySchedule,
    *,
    primary_group: str | None = None,
    is_tomorrow: bool = False,
) -> str:
    """Combine schedule changes across multiple tracked groups into ONE compact notification."""
    if len(diffs) == 1:
        return format_diff_notification(diffs[0], new_schedule, is_tomorrow=is_tomorrow)

    date_str = format_date_ua(new_schedule.date)
    all_new = all(d.is_new_schedule for d in diffs)
    if is_tomorrow and all_new:
        title = f"📢 <b>Опубліковано графік на завтра ({date_str})</b>"
    elif all_new:
        title = f"📢 <b>Новий графік на {date_str}</b>"
    else:
        title = f"🔄 <b>Оновлення графіка на {date_str}</b>"

    lines = [title]
    if new_schedule.schedule_type == ScheduleType.EMERGENCY:
        lines.append("⚠️ <b>Увага: запроваджено екстрені/аварійні відключення!</b>")

    for diff in diffs:
        badge = "⭐" if diff.group_id == primary_group else "🔌"
        suffix = " <i>(основна)</i>" if diff.group_id == primary_group else ""
        lines.append(f"\n{badge} <b>Група {escape(diff.group_id)}</b>{suffix}:")

        if not diff.is_new_schedule:
            if diff.added:
                added_str = ", ".join(i.format_range() for i in diff.added)
                lines.append(f"  ➕ Додано: {added_str}")
            if diff.removed:
                rem_str = ", ".join(f"<s>{i.format_range()}</s>" for i in diff.removed)
                lines.append(f"  ➖ Скасовано: {rem_str}")

        if not diff.new_intervals:
            lines.append("  🟢 Відключень не заплановано!")
        else:
            ranges = ", ".join(i.format_range() for i in diff.new_intervals)
            off_mins = new_schedule.total_off_minutes(diff.group_id)
            lines.append(f"  📋 Актуально: <b>{ranges}</b> ({format_duration_ua(off_mins)})")

    if new_schedule.updated_at_text:
        lines.append(f"\n🕒 <i>Станом на {escape(new_schedule.updated_at_text)}</i>")
    lines.append(format_source_line(new_schedule))
    return "\n".join(lines)


def format_diff_notification(
    diff: GroupScheduleDiff,
    new_schedule: DailySchedule,
    *,
    is_tomorrow: bool = False,
) -> str:
    """Format an instant Ukrainian notification highlighting schedule changes."""
    date_str = format_date_ua(new_schedule.date)
    if is_tomorrow and diff.is_new_schedule:
        title = f"📢 <b>Опубліковано графік на завтра ({date_str}) — Група {escape(diff.group_id)}</b>"
    elif diff.is_new_schedule:
        title = f"📢 <b>Новий графік на {date_str} — Група {escape(diff.group_id)}</b>"
    else:
        title = f"🔄 <b>Оновлення графіка на {date_str} — Група {escape(diff.group_id)}</b>"

    lines = [title]

    if new_schedule.schedule_type == ScheduleType.EMERGENCY:
        lines.append("⚠️ <b>Увага: запроваджено екстрені/аварійні відключення!</b>")

    if not diff.is_new_schedule:
        if diff.added:
            lines.append("\n➕ <b>Додано відключення:</b>")
            for item in diff.added:
                lines.append(f"  • {format_interval_line(item)}")
        if diff.removed:
            lines.append("\n➖ <b>Скасовано відключення:</b>")
            for item in diff.removed:
                lines.append(f"  • <s>{item.format_range()}</s>")

    lines.append("\n<b>Актуальний графік для вашої групи:</b>")
    if not diff.new_intervals:
        lines.append("  🟢 Відключень не заплановано!")
    else:
        for item in diff.new_intervals:
            lines.append(f"  • {format_interval_line(item)}")
        off_mins = new_schedule.total_off_minutes(diff.group_id)
        lines.append(f"\n⏱ Усього без світла: <b>{format_duration_ua(off_mins)}</b>")

    if new_schedule.updated_at_text:
        lines.append(f"\n🕒 <i>Станом на {escape(new_schedule.updated_at_text)}</i>")
    lines.append(format_source_line(new_schedule))
    return "\n".join(lines)


def format_emergency_alert_message(alert: EmergencyAlert) -> str:
    """Format an instant Ukrainian notification for a sudden/emergency outage with its cause."""
    if alert.is_cancelled:
        lines = [
            "✅ <b>Скасування аварійних / екстрених відключень</b>",
            f"\n<b>Статус:</b> {escape(alert.reason_label)}",
        ]
    elif alert.scope == "address" and alert.reason_category == EmergencyReasonCategory.PLANNED_REPAIR:
        lines = [
            "🛠 <b>Планові / ремонтні роботи за вашою адресою</b>",
            f"🏠 Адреса: <code>{escape(alert.address_label)}</code>",
            f"\n<b>Причина:</b> {escape(alert.reason_label)}",
        ]
    elif alert.scope == "address":
        lines = [
            "🚨 <b>Аварійне відключення за вашою адресою!</b>",
            f"🏠 Адреса: <code>{escape(alert.address_label)}</code>",
            f"\n<b>Причина:</b> {escape(alert.reason_label)}",
        ]
    else:
        lines = [
            "🚨 <b>УВАГА! Екстрене / аварійне відключення електроенергії</b>",
            f"\n<b>Ймовірна причина:</b> {escape(alert.reason_label)}",
        ]

    if alert.started_at:
        lines.append(f"🕒 Зафіксовано: <code>{escape(alert.started_at)}</code>")
    if alert.estimated_restore_at:
        lines.append(f"⏳ Орієнтовне відновлення: <b>{escape(alert.estimated_restore_at)}</b>")
    if alert.details:
        lines.append(f"\n📝 <i>{escape(alert.details)}</i>")
    if alert.source_name:
        lines.append(f"\nДжерело: <code>{escape(alert.source_name)}</code>")
    return "\n".join(lines)


def _format_compact_group_status(
    today_schedule: DailySchedule,
    group_id: str,
    current_minutes: int,
) -> str:
    """One-line live power status for a secondary tracked group."""
    intervals = today_schedule.get_group_intervals(group_id)
    for interval in intervals:
        start_m = time_str_to_minutes(interval.start)
        end_m = time_str_to_minutes(interval.end)
        if start_m <= current_minutes < end_m:
            icon = "🟡" if interval.status == "possible" else "🔴"
            return f"• <b>Група {escape(group_id)}:</b> {icon} немає до {interval.end}"
        if start_m > current_minutes:
            return f"• <b>Група {escape(group_id)}:</b> 🟢 є (вимк. о {interval.start})"
    return f"• <b>Група {escape(group_id)}:</b> 🟢 є до кінця доби"


def format_current_status_message(
    today_schedule: DailySchedule | None,
    tomorrow_schedule: DailySchedule | None,
    group_id: str,
    now: datetime,
    *,
    extra_groups: list[str] | None = None,
    active_emergency: EmergencyAlert | None = None,
    address_accidents: list[EmergencyAlert] | None = None,
) -> str:
    """Compute real-time power state and remaining time until next transition."""
    emergency_banner_lines: list[str] = []
    if address_accidents:
        acc = address_accidents[0]
        restore_note = (
            f"\n⏳ Орієнтовне відновлення: <b>{escape(acc.estimated_restore_at)}</b>"
            if acc.estimated_restore_at
            else ""
        )
        banner_title = (
            "🛠 <b>За вашою адресою тривають планові / ремонтні роботи!</b>"
            if acc.reason_category == EmergencyReasonCategory.PLANNED_REPAIR
            else "🚨 <b>За вашою адресою зафіксовано аварійне відключення!</b>"
        )
        emergency_banner_lines.append(
            f"{banner_title}\n"
            f"Причина: {escape(acc.reason_label)}{restore_note}\n"
            f"<i>{escape(acc.details)}</i>\n"
        )
    elif active_emergency is not None and not active_emergency.is_cancelled:
        emergency_banner_lines.append(
            "🚨 <b>У регіоні повідомляють про екстрені / аварійні відключення!</b>\n"
            f"Причина: {escape(active_emergency.reason_label)}\n"
            f"Джерело: <code>{escape(active_emergency.source_name)}</code>\n"
        )
    banner_prefix = ("\n".join(emergency_banner_lines) + "\n") if emergency_banner_lines else ""

    if today_schedule is None:
        return (
            f"{banner_prefix}"
            f"ℹ️ <b>Статус — Група {escape(group_id)}</b>\n\n"
            "Наразі немає збереженого графіка на сьогодні. Спробуйте трохи пізніше."
        )

    if today_schedule.unverified_image_only:
        return (
            f"{banner_prefix}"
            f"⚠️ <b>Статус — Група {escape(group_id)}</b>\n\n"
            "Графік отримано з резервного Telegram-каналу, але автоматичне розпізнавання не пройшло "
            "перевірку. Скористайтеся командою /schedule, щоб переглянути оригінал зображення.\n\n"
            f"{format_source_line(today_schedule)}"
        )

    if today_schedule.schedule_type == ScheduleType.EMERGENCY:
        return (
            f"{banner_prefix}"
            f"⚠️ <b>Статус — Група {escape(group_id)}</b>\n\n"
            "Зараз діють <b>аварійні / екстрені відключення</b> — точний час увімкнення невідомий.\n\n"
            f"{format_source_line(today_schedule)}"
        )

    current_minutes = now.hour * 60 + now.minute
    intervals = today_schedule.get_group_intervals(group_id)

    active_interval: OutageInterval | None = None
    next_interval: OutageInterval | None = None

    for interval in intervals:
        start_m = time_str_to_minutes(interval.start)
        end_m = time_str_to_minutes(interval.end)
        if start_m <= current_minutes < end_m:
            active_interval = interval
            break
        if start_m > current_minutes and next_interval is None:
            next_interval = interval

    lines: list[str] = []
    if banner_prefix:
        lines.append(banner_prefix.rstrip())
    lines.append(f"⚡ <b>Поточний статус — Група {escape(group_id)}</b>")
    lines.append(f"🕒 Зараз: <b>{now.strftime('%H:%M')}</b> ({now.strftime('%d.%m.%Y')})\n")

    if active_interval is not None:
        end_m = time_str_to_minutes(active_interval.end)
        remaining = end_m - current_minutes
        if active_interval.status == "possible":
            lines.append("🟡 <b>За графіком можливе відключення.</b>")
        else:
            lines.append("🔴 <b>За графіком світла зараз НЕМАЄ.</b>")
        lines.append(f"Поточний інтервал: <b>{active_interval.format_range()}</b>")
        lines.append(f"⏳ До орієнтовної появи світла: <b>{format_duration_ua(remaining)}</b>")
    else:
        lines.append("🟢 <b>За графіком світло зараз Є!</b>")
        if next_interval is not None:
            start_m = time_str_to_minutes(next_interval.start)
            until_off = start_m - current_minutes
            lines.append(
                f"⏳ До наступного відключення ({next_interval.format_range()}): "
                f"<b>{format_duration_ua(until_off)}</b>"
            )
        else:
            # Check tomorrow's first outage if available
            tomorrow_hint = ""
            if tomorrow_schedule and not tomorrow_schedule.unverified_image_only:
                tmr_intervals = tomorrow_schedule.get_group_intervals(group_id)
                if tmr_intervals:
                    first_tmr = tmr_intervals[0]
                    mins_until = (1440 - current_minutes) + time_str_to_minutes(first_tmr.start)
                    tomorrow_hint = (
                        f"\nНаступне відключення завтра о <b>{first_tmr.start}</b> "
                        f"(через <b>{format_duration_ua(mins_until)}</b>)."
                    )
            lines.append(f"До кінця доби відключень більше не заплановано.{tomorrow_hint}")

    if extra_groups:
        lines.append("\n<b>Додаткові групи зараз:</b>")
        for extra_gid in extra_groups:
            lines.append(_format_compact_group_status(today_schedule, extra_gid, current_minutes))

    lines.append(f"\n{format_source_line(today_schedule)}")
    return "\n".join(lines)


def format_user_settings_message(user: UserRecord) -> str:
    """Format user settings summary screen in Ukrainian."""
    group_label = user.group_id or "не обрано"
    extra_line = (
        f"\n➕ Додаткові групи: <b>{escape(', '.join(user.extra_groups))}</b>"
        if user.extra_groups
        else "\n➕ Додаткові групи: <i>немає</i>"
    )
    address_line = f"\n🏠 Адреса: <code>{escape(user.address_text)}</code>" if user.address_text else ""
    before_label = (
        f"за {user.notify_before_minutes} хв" if user.notify_before_minutes > 0 else "вимкнено"
    )
    power_on_label = "увімкнено ✅" if user.notify_power_on else "вимкнено ❌"
    extra_rem_label = "усі групи ✅" if user.notify_extra_reminders else "лише основна (без спаму)"
    quiet_label = (
        f"увімкнено ({user.quiet_start}–{user.quiet_end}) 🌙"
        if user.quiet_hours_enabled
        else "вимкнено"
    )

    return (
        "⚙️ <b>Налаштування сповіщень</b>\n\n"
        f"⭐ Основна група: <b>{escape(group_label)}</b>{extra_line}{address_line}\n"
        f"⏰ Попередження про відключення: <b>{before_label}</b>\n"
        f"💡 Сповіщення про появу світла: <b>{power_on_label}</b>\n"
        f"🔔 Таймер-нагадування для дод. груп: <b>{extra_rem_label}</b>\n"
        f"🌙 «Тихі години»: <b>{quiet_label}</b>"
    )


def format_admin_user_card(user: UserRecord) -> str:
    """Format a user approval request card for admins."""
    username_str = f"@{user.username}" if user.username else "немає"
    return (
        "🆕 <b>Запит на доступ до бота</b>\n\n"
        f"👤 Ім'я: <b>{escape(user.full_name or 'Без імені')}</b>\n"
        f"🔗 Username: {escape(username_str)}\n"
        f"🆔 User ID: <code>{user.user_id}</code>"
    )


def format_date_tomorrow(now: datetime) -> str:
    """Return tomorrow's YYYY-MM-DD date string."""
    return (now.date() + timedelta(days=1)).isoformat()
