"""Tests for inline-button latency optimizations: caching, concurrent responses, and file_id reuse."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendPhoto
from aiogram.types import CallbackQuery, FSInputFile, Message

from bot.handlers.schedule import cb_show_original_image
from bot.handlers.settings import cb_set_notify_before, cb_toggle_power_on
from db.repository import DatabaseRepository
from models import DailySchedule, DataSourceType, UserStatus
from tests.conftest import make_png_bytes


@pytest.mark.asyncio
async def test_sqlite_pragmas_and_in_memory_user_cache_consistency(
    repo: DatabaseRepository,
) -> None:
    cur = await repo.conn.execute("PRAGMA synchronous")
    sync_row = await cur.fetchone()
    # SQLite NORMAL synchronous mode == 1
    assert sync_row is not None and sync_row[0] == 1

    cur = await repo.conn.execute("PRAGMA busy_timeout")
    timeout_row = await cur.fetchone()
    assert timeout_row is not None and timeout_row[0] == 5000

    user, created = await repo.ensure_user(777, "tester", "Test User")
    assert created is True
    assert 777 in repo._user_cache

    updated = await repo.set_user_status(777, UserStatus.APPROVED)
    assert updated is not None and updated.status == UserStatus.APPROVED
    assert repo._user_cache[777].status == UserStatus.APPROVED

    updated = await repo.set_user_group(777, "1.1")
    assert updated is not None and updated.group_id == "1.1"
    updated, status = await repo.toggle_extra_group(777, "2.1")
    assert status == "added" and updated is not None and updated.extra_groups == ["2.1"]

    # Re-open fresh repo on same DB to prove cache mutations were actually persisted to SQLite
    fresh = DatabaseRepository(repo.db_path)
    await fresh.connect()
    try:
        persisted = await fresh.get_user(777)
        assert persisted is not None
        assert persisted.status == UserStatus.APPROVED
        assert persisted.group_id == "1.1"
        assert persisted.extra_groups == ["2.1"]
    finally:
        await fresh.close()


@pytest.mark.asyncio
async def test_settings_callback_runs_concurrently_and_skips_noop_click(
    repo: DatabaseRepository,
) -> None:
    user, _ = await repo.ensure_user(888, "alice", "Alice")
    await repo.set_user_status(888, UserStatus.APPROVED)
    user = await repo.get_user(888)
    assert user is not None

    # 1. Clicking already selected 30 min preset -> skips edit_text completely
    noop_cb = AsyncMock(spec=CallbackQuery)
    noop_cb.data = "set_before:30"
    noop_cb.answer = AsyncMock()
    noop_cb.message = AsyncMock(spec=Message)
    noop_cb.message.edit_text = AsyncMock()

    await cb_set_notify_before(noop_cb, user, repo)
    noop_cb.answer.assert_awaited_once()
    noop_cb.message.edit_text.assert_not_awaited()

    # 2. Clicking a new value (15 min) -> answer and edit_text run concurrently
    started: list[str] = []
    answer_gate = asyncio.Event()
    edit_gate = asyncio.Event()

    async def slow_answer(*args, **kwargs):
        started.append("answer")
        answer_gate.set()
        await asyncio.wait_for(edit_gate.wait(), timeout=1.0)

    async def slow_edit(*args, **kwargs):
        started.append("edit")
        edit_gate.set()
        await asyncio.wait_for(answer_gate.wait(), timeout=1.0)
        return cb.message

    cb = AsyncMock(spec=CallbackQuery)
    cb.data = "set_before:15"
    cb.answer = AsyncMock(side_effect=slow_answer)
    cb.message = AsyncMock(spec=Message)
    cb.message.edit_text = AsyncMock(side_effect=slow_edit)

    await cb_set_notify_before(cb, user, repo)
    assert set(started) == {"answer", "edit"}
    updated = await repo.get_user(888)
    assert updated is not None and updated.notify_before_minutes == 15

    # 3. Toggle power-on updates cache and DB
    toggle_cb = AsyncMock(spec=CallbackQuery)
    toggle_cb.data = "toggle_power_on"
    toggle_cb.answer = AsyncMock()
    toggle_cb.message = AsyncMock(spec=Message)
    toggle_cb.message.edit_text = AsyncMock(return_value=toggle_cb.message)

    await cb_toggle_power_on(toggle_cb, updated, repo)
    toggled = await repo.get_user(888)
    assert toggled is not None and toggled.notify_power_on is False


@pytest.mark.asyncio
async def test_original_image_callback_caches_and_reuses_telegram_file_id(
    repo: DatabaseRepository,
    tmp_path: Path,
) -> None:
    img_path = tmp_path / "schedule.png"
    img_path.write_bytes(make_png_bytes())

    schedule = DailySchedule(
        date="2026-12-13",
        source=DataSourceType.TELEGRAM_IMAGE,
        source_name="@lvivoblenergo",
        fetched_at=datetime.now(timezone.utc),
        image_path=str(img_path),
        image_hash="abc123hash",
    )
    await repo.save_schedule(schedule)

    # First click uploads FSInputFile and caches returned file_id
    cb1 = AsyncMock(spec=CallbackQuery)
    cb1.data = "orig_img:2026-12-13"
    cb1.answer = AsyncMock()
    cb1.message = AsyncMock(spec=Message)
    cb1.message.answer_photo = AsyncMock(
        return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="AgACAgIAA_cached_1")])
    )

    await cb_show_original_image(cb1, repo)
    assert isinstance(cb1.message.answer_photo.call_args.kwargs["photo"], FSInputFile)
    assert await repo.get_cached_file_id("abc123hash") == "AgACAgIAA_cached_1"

    # Second click reuses cached Telegram file_id without re-uploading from disk
    cb2 = AsyncMock(spec=CallbackQuery)
    cb2.data = "orig_img:2026-12-13"
    cb2.answer = AsyncMock()
    cb2.message = AsyncMock(spec=Message)
    cb2.message.answer_photo = AsyncMock()

    await cb_show_original_image(cb2, repo)
    assert cb2.message.answer_photo.call_args.kwargs["photo"] == "AgACAgIAA_cached_1"

    # Third click: if Telegram rejects stale file_id, falls back to FSInputFile and refreshes cache
    calls = []

    async def fail_cached_then_upload(**kwargs):
        calls.append(kwargs["photo"])
        if isinstance(kwargs["photo"], str):
            raise TelegramBadRequest(
                method=SendPhoto(chat_id=1, photo=kwargs["photo"]),
                message="Bad Request: wrong file identifier",
            )
        return SimpleNamespace(photo=[SimpleNamespace(file_id="AgACAgIAA_fresh_2")])

    cb3 = AsyncMock(spec=CallbackQuery)
    cb3.data = "orig_img:2026-12-13"
    cb3.answer = AsyncMock()
    cb3.message = AsyncMock(spec=Message)
    cb3.message.answer_photo = AsyncMock(side_effect=fail_cached_then_upload)

    await cb_show_original_image(cb3, repo)
    assert calls[0] == "AgACAgIAA_cached_1"
    assert isinstance(calls[1], FSInputFile)
    assert await repo.get_cached_file_id("abc123hash") == "AgACAgIAA_fresh_2"
