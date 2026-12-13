"""Unit tests for ScheduleDiffEngine, restart-safe deduplication, and quiet hours."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from db.repository import DatabaseRepository
from models import DailySchedule, OutageInterval, ScheduleType, UserRecord
from services.diff import ScheduleDiffEngine
from services.notifications import is_in_quiet_hours

KYIV = ZoneInfo("Europe/Kyiv")


def _make_schedule(
    date_str: str,
    groups: dict[str, list[OutageInterval]],
    schedule_type: ScheduleType = ScheduleType.SCHEDULED,
) -> DailySchedule:
    return DailySchedule(
        date=date_str,
        schedule_type=schedule_type,
        groups=groups,
        fetched_at=datetime(2026, 12, 9, 10, 0, tzinfo=KYIV),
    )


def test_diff_detects_new_schedule_for_tomorrow() -> None:
    tomorrow = _make_schedule(
        "2026-12-10",
        {"2.1": [OutageInterval(start="09:00", end="12:00", status="off")]},
    )
    diff = ScheduleDiffEngine.diff_group(None, tomorrow, "2.1")

    assert diff.is_new_schedule is True
    assert diff.has_changes is True
    assert len(diff.added) == 1
    assert diff.removed == []


def test_diff_detects_added_and_removed_intervals() -> None:
    old = _make_schedule(
        "2026-12-09",
        {
            "2.2": [
                OutageInterval(start="08:00", end="09:30", status="off"),
                OutageInterval(start="17:00", end="19:00", status="off"),
            ]
        },
    )
    updated = _make_schedule(
        "2026-12-09",
        {
            "2.2": [
                OutageInterval(start="08:00", end="09:30", status="off"),
                OutageInterval(start="17:00", end="20:00", status="off"),
            ]
        },
    )

    diff = ScheduleDiffEngine.diff_group(old, updated, "2.2")
    assert diff.is_new_schedule is False
    assert diff.has_changes is True
    assert [i.format_range() for i in diff.removed] == ["17:00–19:00"]
    assert [i.format_range() for i in diff.added] == ["17:00–20:00"]


def test_diff_no_changes_when_identical() -> None:
    intervals = [OutageInterval(start="13:00", end="17:00", status="off")]
    old = _make_schedule("2026-12-09", {"2.1": intervals})
    new = _make_schedule("2026-12-09", {"2.1": list(intervals)})

    diff = ScheduleDiffEngine.diff_group(old, new, "2.1")
    assert diff.has_changes is False
    assert diff.added == []
    assert diff.removed == []


@pytest.mark.asyncio
async def test_fingerprint_deduplication_survives_restart(repo: DatabaseRepository) -> None:
    sched = _make_schedule(
        "2026-12-09",
        {"1.1": [OutageInterval(start="17:30", end="20:00", status="off")]},
    )
    diff1 = ScheduleDiffEngine.diff_group(None, sched, "1.1")
    diff2 = ScheduleDiffEngine.diff_group(None, sched, "1.1")
    assert diff1.fingerprint() == diff2.fingerprint()

    event_key = f"diff:{diff1.date}:{diff1.group_id}:{diff1.fingerprint()}"
    assert await repo.was_notification_sent(event_key, 1001) is False
    await repo.record_notification_sent(event_key, 1001)
    assert await repo.was_notification_sent(event_key, 1001) is True


def test_quiet_hours_overnight_window() -> None:
    user = UserRecord(
        user_id=1,
        quiet_hours_enabled=True,
        quiet_start="23:00",
        quiet_end="07:00",
    )
    assert is_in_quiet_hours(user, datetime(2026, 12, 9, 23, 30, tzinfo=KYIV)) is True
    assert is_in_quiet_hours(user, datetime(2026, 12, 9, 3, 15, tzinfo=KYIV)) is True
    assert is_in_quiet_hours(user, datetime(2026, 12, 9, 7, 0, tzinfo=KYIV)) is False
    assert is_in_quiet_hours(user, datetime(2026, 12, 9, 14, 0, tzinfo=KYIV)) is False


@pytest.mark.asyncio
async def test_multi_group_toggle_cap_and_reminder_scoping(repo: DatabaseRepository) -> None:
    await repo.ensure_user(701, "multi", "Multi User")
    await repo.set_user_group(701, "2.1")

    # Cannot add primary group as extra
    _, status_primary = await repo.toggle_extra_group(701, "2.1")
    assert status_primary == "is_primary"

    # Add up to 3 extra groups (4 total)
    for gid in ("1.1", "4.2", "6.1"):
        u, st = await repo.toggle_extra_group(701, gid)
        assert st == "added"
        assert u is not None

    # 4th extra group is rejected by anti-spam cap
    u_cap, st_cap = await repo.toggle_extra_group(701, "5.2")
    assert st_cap == "limit_reached"
    assert u_cap is not None
    assert u_cap.tracked_groups == ["2.1", "1.1", "4.2", "6.1"]
    # By default timed countdown reminders apply ONLY to primary group
    assert u_cap.reminder_groups == ["2.1"]

    # Opt-in enables reminders for all tracked groups
    u_opt = await repo.update_user_settings(701, notify_extra_reminders=True)
    assert u_opt is not None
    assert u_opt.reminder_groups == ["2.1", "1.1", "4.2", "6.1"]

    # Toggling existing extra group removes it
    u_rem, st_rem = await repo.toggle_extra_group(701, "4.2")
    assert st_rem == "removed"
    assert u_rem is not None
    assert u_rem.extra_groups == ["1.1", "6.1"]


@pytest.mark.asyncio
async def test_batched_multi_group_diff_sends_single_message_and_deduplicates(
    repo: DatabaseRepository,
) -> None:
    from unittest.mock import AsyncMock

    from aiogram import Bot

    from bot.texts import format_current_status_message, format_daily_schedule_multi_message
    from services.notifications import NotificationService

    await repo.ensure_user(702, "batched", "Batched User")
    await repo.set_user_group(702, "2.1")
    user, _ = await repo.toggle_extra_group(702, "4.2")
    assert user is not None

    old = _make_schedule(
        "2026-12-13",
        {
            "2.1": [OutageInterval(start="13:00", end="16:00", status="off")],
            "4.2": [OutageInterval(start="09:00", end="11:00", status="off")],
        },
    )
    new = _make_schedule(
        "2026-12-13",
        {
            "2.1": [OutageInterval(start="13:00", end="17:00", status="off")],
            "4.2": [OutageInterval(start="09:00", end="12:00", status="off")],
        },
    )
    diffs = [
        ScheduleDiffEngine.diff_group(old, new, "2.1"),
        ScheduleDiffEngine.diff_group(old, new, "4.2"),
    ]

    bot = AsyncMock(spec=Bot)
    bot.send_message = AsyncMock()
    svc = NotificationService(bot=bot, repo=repo, admin_ids=[520066708])
    now = datetime(2026, 12, 13, 11, 0, tzinfo=KYIV)

    # First delivery -> strictly ONE combined message containing BOTH groups
    assert await svc.send_schedule_diffs_batched(user, diffs, new, now) is True
    assert bot.send_message.await_count == 1
    sent_text = bot.send_message.call_args.kwargs["text"]
    assert "Група 2.1" in sent_text
    assert "Група 4.2" in sent_text

    # Second identical delivery -> deduplicated (0 extra messages)
    assert await svc.send_schedule_diffs_batched(user, diffs, new, now) is False
    assert bot.send_message.await_count == 1

    # Compact /schedule & /status include both groups
    sched_msg = format_daily_schedule_multi_message(new, user.tracked_groups, primary_group="2.1")
    assert "Група 2.1" in sched_msg and "Група 4.2" in sched_msg
    status_msg = format_current_status_message(new, None, "2.1", now, extra_groups=["4.2"])
    assert "Додаткові групи зараз" in status_msg and "Група 4.2" in status_msg
