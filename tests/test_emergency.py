"""Unit tests for emergency outage detection, cause classification, LOE pw_accidents, and alerts."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import aiosqlite
import httpx
import pytest
import respx
from aiogram import Bot

from db.repository import DatabaseRepository
from models import EmergencyAlert, EmergencyReasonCategory, UserRecord
from providers.base import ChannelPost, ChannelReader
from providers.emergency import (
    LoeAccidentsClient,
    TelegramEmergencyDetector,
    classify_emergency_reason,
)
from services.notifications import NotificationService

KYIV = ZoneInfo("Europe/Kyiv")


def test_classify_emergency_reasons() -> None:
    assert (
        classify_emergency_reason("Через масовану ракетну атаку по Україні введено екстрені відключення")[0]
        == EmergencyReasonCategory.MASS_ATTACK
    )
    assert (
        classify_emergency_reason("Через негоду та сильний вітер стався обрив ліній, частина сіл без світла")[0]
        == EmergencyReasonCategory.WEATHER
    )
    assert (
        classify_emergency_reason("За вказівкою НЕК Укренерго застосовано ГАВ, графіки не діють")[0]
        == EmergencyReasonCategory.GRID_EMERGENCY
    )
    assert (
        classify_emergency_reason("Інцидент на підстанції")[0]
        == EmergencyReasonCategory.EQUIPMENT_FAILURE
    )
    assert (
        classify_emergency_reason("Невідкладні ремонтні роботи на лінії")[0]
        == EmergencyReasonCategory.PLANNED_REPAIR
    )


class _FakeReader(ChannelReader):
    def __init__(self, posts: list[ChannelPost]) -> None:
        self.posts = posts

    async def fetch_recent_posts(self, channel: str, limit: int = 15) -> list[ChannelPost]:
        return self.posts

    async def download_image(self, url: str) -> bytes:
        return b""


@pytest.mark.asyncio
async def test_telegram_emergency_detector_catches_sudden_outage_and_ignores_unrelated_news() -> None:
    now = datetime(2026, 12, 12, 17, 20, tzinfo=KYIV)
    unrelated_weather = ChannelPost(
        channel="lvivych_news",
        message_id="lvivych_news/1",
        published_at=now - timedelta(minutes=10),
        text="🌧 Синоптики попереджають про сильний вітер і снігопад завтра у Львові.",
    )
    real_emergency = ChannelPost(
        channel="lvivych_news",
        message_id="lvivych_news/2",
        published_at=now - timedelta(minutes=5),
        text="🚨 У Львові та області введено екстрені відключення світла через масовану ракетну атаку. Графіки ГПВ тимчасово не діють!",
    )
    stale_emergency = ChannelPost(
        channel="lvivych_news",
        message_id="lvivych_news/0",
        published_at=now - timedelta(hours=10),
        text="Аварійні відключення світла через буревій.",
    )

    detector = TelegramEmergencyDetector(
        channels=["lvivych_news"],
        reader=_FakeReader([unrelated_weather, real_emergency, stale_emergency]),
        max_age_hours=4,
    )
    alerts = await detector.scan_regional_alerts(now)

    assert len(alerts) == 1
    assert alerts[0].alert_id == "tg_emg:lvivych_news/2"
    assert alerts[0].reason_category == EmergencyReasonCategory.MASS_ATTACK
    assert alerts[0].is_cancelled is False


@pytest.mark.asyncio
async def test_telegram_emergency_detector_recognizes_cancellation() -> None:
    now = datetime(2026, 12, 12, 18, 0, tzinfo=KYIV)
    cancel_post = ChannelPost(
        channel="lvivoblenergo",
        message_id="lvivoblenergo/3099",
        published_at=now - timedelta(minutes=2),
        text="✅ Відмінено аварійні відключення електроенергії. Повертаємось до ГПВ.",
    )
    detector = TelegramEmergencyDetector(channels=["lvivoblenergo"], reader=_FakeReader([cancel_post]))
    alerts = await detector.scan_regional_alerts(now)

    assert len(alerts) == 1
    assert alerts[0].is_cancelled is True


@pytest.mark.asyncio
async def test_loe_accidents_client_matches_building_number() -> None:
    now = datetime(2026, 12, 12, 17, 15, tzinfo=KYIV)
    payload = {
        "hydra:member": [
            {
                "id": 289212079,
                "dateEvent": "2026-12-12T17:02:48+02:00",
                "datePlanIn": "2026-12-12T18:02:48+02:00",
                "koment": "Інцидент",
                "buildingNames": "114, 116А",
            }
        ]
    }
    url = "https://power-api.loe.lviv.ua/api/pw_accidents"

    with respx.mock:
        respx.get(url).mock(return_value=httpx.Response(200, json=payload))
        async with httpx.AsyncClient() as client:
            acc = LoeAccidentsClient(client=client)

            matched = await acc.fetch_address_accidents(
                city_id=693,
                street_id=36112,
                building_name="114",
                address_label="Львів, Червоної Калини, 114",
                now=now,
            )
            assert len(matched) == 1
            assert matched[0].alert_id.startswith("loe_acc:")
            assert matched[0].reason_category == EmergencyReasonCategory.EQUIPMENT_FAILURE
            assert matched[0].estimated_restore_at == "18:02 12.12.2026"

            not_matched = await acc.fetch_address_accidents(
                city_id=693,
                street_id=36112,
                building_name="99",
                address_label="Львів, Червоної Калини, 99",
                now=now,
            )
            assert not_matched == []


@pytest.mark.asyncio
async def test_critical_emergency_alert_bypasses_quiet_hours_and_deduplicates(
    repo: DatabaseRepository,
) -> None:
    user = UserRecord(
        user_id=505,
        quiet_hours_enabled=True,
        quiet_start="23:00",
        quiet_end="07:00",
    )
    night_time = datetime(2026, 12, 12, 2, 30, tzinfo=KYIV)
    alert = EmergencyAlert(
        alert_id="tg_emg:lvivych_news/999",
        scope="regional",
        reason_category=EmergencyReasonCategory.MASS_ATTACK,
        reason_label="🚀 Масована атака",
        details="Екстрені відключення через атаку",
        source_name="@lvivych_news",
        detected_at=night_time,
    )

    bot = AsyncMock(spec=Bot)
    bot.send_message = AsyncMock()
    svc = NotificationService(bot=bot, repo=repo, admin_ids=[520066708])

    assert await svc.send_emergency_alert(user, alert, night_time) is True
    # Second call with same alert_id must be deduplicated
    assert await svc.send_emergency_alert(user, alert, night_time) is False
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_loe_accidents_skips_scheduled_gpv_outages() -> None:
    """Scheduled GPV rows (switchSubReason=2 or 'Застосування ГПВ') must not trigger emergency alerts."""
    now = datetime(2026, 12, 16, 9, 22, tzinfo=KYIV)
    payload = {
        "hydra:member": [
            {
                "id": 292172227,
                "dateEvent": "2026-12-16T06:08:00+02:00",
                "datePlanIn": "2026-12-16T09:30:00+02:00",
                "koment": "Застосування ГПВ",
                "switchSubReason": 2,
                "typeOff": 1,
                "buildingNames": "14, 16",
            },
            {
                "id": 292172228,
                "dateEvent": "2026-12-16T06:08:00+02:00",
                "datePlanIn": "2026-12-16T09:30:00+02:00",
                "koment": "Застосування ГПВ",
                "buildingNames": "14",
            },
        ]
    }
    url = "https://power-api.loe.lviv.ua/api/pw_accidents"

    with respx.mock:
        respx.get(url).mock(return_value=httpx.Response(200, json=payload))
        async with httpx.AsyncClient() as client:
            acc = LoeAccidentsClient(client=client)
            alerts = await acc.fetch_address_accidents(
                city_id=693,
                street_id=12911,
                building_name="14",
                address_label="Львів, Грінченка Б., 14",
                now=now,
            )
            assert alerts == []


@pytest.mark.asyncio
async def test_loe_accidents_deduplicates_rotating_ids_and_duplicate_rows(
    repo: DatabaseRepository,
) -> None:
    """LOE re-creates pw_accidents row IDs every ~5-8 min; bot must only send ONE notification."""
    t0 = datetime(2026, 12, 16, 9, 14, tzinfo=KYIV)
    t1 = datetime(2026, 12, 16, 9, 22, tzinfo=KYIV)
    t2 = datetime(2026, 12, 16, 11, 30, tzinfo=KYIV)  # > 60 min later, still same outage

    payload_first = {
        "hydra:member": [
            {
                "id": 292172228,
                "dateEvent": "2026-12-16T09:05:10+02:00",
                "datePlanIn": "2026-12-16T12:00:00+02:00",
                "koment": "Інцидент",
                "switchSubReason": 0,
                "typeOff": 1,
                "buildingNames": "14",
            },
            # Duplicate row in the same API response with slightly different seconds
            {
                "id": 292172229,
                "dateEvent": "2026-12-16T09:05:45+02:00",
                "datePlanIn": "2026-12-16T12:00:00+02:00",
                "koment": "Інцидент",
                "switchSubReason": 0,
                "typeOff": 1,
                "buildingNames": "12, 14, 16",
            },
        ]
    }
    payload_rotated = {
        "hydra:member": [
            {
                "id": 292180259,  # Rotated auto-increment ID after LOE backend sync
                "dateEvent": "2026-12-16T09:05:10+02:00",
                "datePlanIn": "2026-12-16T12:30:00+02:00",  # Extended restore ETA
                "koment": "Інцидент",
                "switchSubReason": 0,
                "typeOff": 1,
                "buildingNames": "14",
            }
        ]
    }
    url = "https://power-api.loe.lviv.ua/api/pw_accidents"
    user = UserRecord(user_id=777, address_text="Львів, Грінченка Б., 14")
    bot = AsyncMock(spec=Bot)
    bot.send_message = AsyncMock()
    svc = NotificationService(bot=bot, repo=repo, admin_ids=[520066708])

    with respx.mock:
        route = respx.get(url)
        route.side_effect = [
            httpx.Response(200, json=payload_first),
            httpx.Response(200, json=payload_rotated),
            httpx.Response(200, json=payload_rotated),
        ]
        async with httpx.AsyncClient() as client:
            acc = LoeAccidentsClient(client=client)

            alerts_0 = await acc.fetch_address_accidents(
                city_id=693,
                street_id=12911,
                building_name="14",
                address_label="Львів, Грінченка Б., 14",
                now=t0,
            )
            # Duplicate rows within the same response collapse to 1
            assert len(alerts_0) == 1
            assert await svc.send_emergency_alert(user, alerts_0[0], t0) is True

            alerts_1 = await acc.fetch_address_accidents(
                city_id=693,
                street_id=12911,
                building_name="14",
                address_label="Львів, Грінченка Б., 14",
                now=t1,
            )
            assert len(alerts_1) == 1
            assert alerts_1[0].alert_id == alerts_0[0].alert_id
            assert await svc.send_emergency_alert(user, alerts_1[0], t1) is False

            # Even >2 hours later, the exact same outage with a rotated LOE ID stays deduplicated
            alerts_2 = await acc.fetch_address_accidents(
                city_id=693,
                street_id=12911,
                building_name="14",
                address_label="Львів, Грінченка Б., 14",
                now=t2,
            )
            assert await svc.send_emergency_alert(user, alerts_2[0], t2) is False

    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_loe_accidents_classifies_gav_and_planned_repairs_and_respects_quiet_hours(
    repo: DatabaseRepository,
) -> None:
    """switchSubReason=1/3 -> GRID_EMERGENCY; typeOff=0 -> PLANNED_REPAIR respecting quiet hours."""
    night = datetime(2026, 12, 16, 2, 0, tzinfo=KYIV)
    payload = {
        "hydra:member": [
            {
                "id": 1001,
                "dateEvent": "2026-12-16T01:55:00+02:00",
                "datePlanIn": "2026-12-16T06:00:00+02:00",
                "koment": "Розчищення траси ПЛ",
                "switchSubReason": 0,
                "typeOff": 0,
                "buildingNames": "14",
            },
            {
                "id": 1002,
                "dateEvent": "2026-12-16T01:58:00+02:00",
                "datePlanIn": "2026-12-16T05:00:00+02:00",
                "koment": "",
                "switchSubReason": 1,
                "typeOff": 1,
                "buildingNames": "14",
            },
        ]
    }
    url = "https://power-api.loe.lviv.ua/api/pw_accidents"
    user = UserRecord(
        user_id=888,
        address_text="Львів, Грінченка Б., 14",
        quiet_hours_enabled=True,
        quiet_start="23:00",
        quiet_end="07:00",
    )
    bot = AsyncMock(spec=Bot)
    bot.send_message = AsyncMock()
    svc = NotificationService(bot=bot, repo=repo, admin_ids=[520066708])

    with respx.mock:
        respx.get(url).mock(return_value=httpx.Response(200, json=payload))
        async with httpx.AsyncClient() as client:
            acc = LoeAccidentsClient(client=client)
            alerts = await acc.fetch_address_accidents(
                city_id=693,
                street_id=12911,
                building_name="14",
                address_label="Львів, Грінченка Б., 14",
                now=night,
            )

    assert len(alerts) == 2
    assert alerts[0].reason_category == EmergencyReasonCategory.PLANNED_REPAIR
    assert alerts[1].reason_category == EmergencyReasonCategory.GRID_EMERGENCY

    # Planned repair respects quiet hours; real GAV grid emergency bypasses quiet hours
    assert await svc.send_emergency_alert(user, alerts[0], night) is False
    assert await svc.send_emergency_alert(user, alerts[1], night) is True
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_emergency_cooldown_prevents_flood_while_allowing_cancellations(
    repo: DatabaseRepository,
) -> None:
    """Cross-channel regional reposts and shifted address timestamps are throttled, cancellations pass."""
    t0 = datetime(2026, 12, 16, 10, 0, tzinfo=KYIV)
    user = UserRecord(user_id=909, address_text="Львів, Грінченка Б., 14")
    bot = AsyncMock(spec=Bot)
    bot.send_message = AsyncMock()
    svc = NotificationService(bot=bot, repo=repo, admin_ids=[520066708])

    # 1. Address alert flood with slightly shifted started_at / different alert_id within 60 min
    addr_1 = EmergencyAlert(
        alert_id="loe_acc:aaaa1111",
        scope="address",
        reason_category=EmergencyReasonCategory.EQUIPMENT_FAILURE,
        reason_label="🔧 Аварія",
        address_label="Львів, Грінченка Б., 14",
        detected_at=t0,
    )
    addr_2 = EmergencyAlert(
        alert_id="loe_acc:bbbb2222",
        scope="address",
        reason_category=EmergencyReasonCategory.EQUIPMENT_FAILURE,
        reason_label="🔧 Аварія",
        address_label="Львів, Грінченка Б., 14",
        detected_at=t0 + timedelta(minutes=8),
    )
    addr_later = EmergencyAlert(
        alert_id="loe_acc:cccc3333",
        scope="address",
        reason_category=EmergencyReasonCategory.EQUIPMENT_FAILURE,
        reason_label="🔧 Аварія",
        address_label="Львів, Грінченка Б., 14",
        detected_at=t0 + timedelta(minutes=65),
    )
    assert await svc.send_emergency_alert(user, addr_1, t0) is True
    assert await svc.send_emergency_alert(user, addr_2, t0 + timedelta(minutes=8)) is False
    assert await svc.send_emergency_alert(user, addr_later, t0 + timedelta(minutes=65)) is True

    # 2. Regional repost from second channel within 30 min is suppressed, but cancellation goes through
    reg_ch1 = EmergencyAlert(
        alert_id="tg_emg:lvivoblenergo/100",
        scope="regional",
        reason_category=EmergencyReasonCategory.GRID_EMERGENCY,
        reason_label="⚡ ГАВ",
        source_name="@lvivoblenergo",
        detected_at=t0,
    )
    reg_ch2 = EmergencyAlert(
        alert_id="tg_emg:lvivych_news/500",
        scope="regional",
        reason_category=EmergencyReasonCategory.GRID_EMERGENCY,
        reason_label="⚡ ГАВ",
        source_name="@lvivych_news",
        detected_at=t0 + timedelta(minutes=5),
    )
    reg_cancel = EmergencyAlert(
        alert_id="tg_emg:lvivoblenergo/101",
        scope="regional",
        is_cancelled=True,
        reason_category=EmergencyReasonCategory.GRID_EMERGENCY,
        reason_label="✅ Скасовано",
        source_name="@lvivoblenergo",
        detected_at=t0 + timedelta(minutes=10),
    )
    assert await svc.send_emergency_alert(user, reg_ch1, t0) is True
    assert await svc.send_emergency_alert(user, reg_ch2, t0 + timedelta(minutes=5)) is False
    assert await svc.send_emergency_alert(user, reg_cancel, t0 + timedelta(minutes=10)) is True
    assert bot.send_message.await_count == 4


@pytest.mark.asyncio
async def test_sqlite_migration_adds_address_columns_to_existing_db(tmp_path: Path) -> None:
    """Verify existing GCP databases without city_id/street_id/building_name migrate safely."""
    db_file = tmp_path / "legacy.sqlite3"
    async with aiosqlite.connect(str(db_file)) as conn:
        await conn.execute(
            """
            CREATE TABLE users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                is_admin INTEGER NOT NULL DEFAULT 0,
                group_id TEXT,
                address_text TEXT,
                notify_before_minutes INTEGER NOT NULL DEFAULT 30,
                notify_power_on INTEGER NOT NULL DEFAULT 1,
                quiet_hours_enabled INTEGER NOT NULL DEFAULT 0,
                quiet_start TEXT NOT NULL DEFAULT '23:00',
                quiet_end TEXT NOT NULL DEFAULT '07:00',
                admin_notified INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        await conn.execute(
            "INSERT INTO users (user_id, full_name, status, created_at, updated_at) "
            "VALUES (42, 'Legacy', 'approved', '2026-12-09', '2026-12-09')"
        )
        await conn.commit()

    repo = DatabaseRepository(db_file)
    await repo.connect()
    try:
        user = await repo.get_user(42)
        assert user is not None
        assert user.city_id is None
        updated = await repo.set_user_group(
            42, "3.1", address_text="Львів, Стрийська, 1", city_id=693, street_id=12445, building_name="1"
        )
        assert updated is not None
        assert updated.city_id == 693
        assert updated.street_id == 12445
        assert updated.building_name == "1"
    finally:
        await repo.close()
