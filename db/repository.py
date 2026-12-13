"""Async SQLite repository for users, schedules, Vision cache, and notifications."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite
from loguru import logger

from models import (
    MAX_EXTRA_GROUPS,
    VALID_GROUPS,
    DailySchedule,
    UserRecord,
    UserStatus,
    VisionCacheEntry,
)

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA busy_timeout=5000;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS users (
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
);

CREATE TABLE IF NOT EXISTS schedule_cache (
    schedule_date TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    source_name TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    image_path TEXT,
    image_hash TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vision_cache (
    image_hash TEXT PRIMARY KEY,
    message_id TEXT,
    channel TEXT,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    result_json TEXT NOT NULL,
    confidence REAL NOT NULL,
    is_valid INTEGER NOT NULL DEFAULT 1,
    validation_errors TEXT NOT NULL DEFAULT '',
    image_path TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vision_api_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    image_hash TEXT NOT NULL,
    called_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_vision_api_calls_called_at
    ON vision_api_calls (called_at);

CREATE TABLE IF NOT EXISTS notification_log (
    event_key TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    sent_at TEXT NOT NULL,
    PRIMARY KEY (event_key, user_id)
);

CREATE TABLE IF NOT EXISTS provider_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class DatabaseRepository:
    """Async SQLite data access object using aiosqlite."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._conn: aiosqlite.Connection | None = None
        self._user_cache: dict[int, UserRecord] = {}
        self._schedule_cache: dict[str, DailySchedule] = {}
        self._file_id_cache: dict[str, str] = {}

    async def connect(self) -> None:
        """Open SQLite connection and ensure schema and migrations are initialized."""
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SCHEMA_SQL)
        await self._apply_migrations()
        await self._conn.commit()
        logger.info("Connected to SQLite database at {}", self.db_path)

    async def _apply_migrations(self) -> None:
        """Safely add newer columns to existing SQLite databases without data loss."""
        cursor = await self.conn.execute("PRAGMA table_info(users)")
        columns = {row["name"] for row in await cursor.fetchall()}
        migrations = [
            ("city_id", "ALTER TABLE users ADD COLUMN city_id INTEGER"),
            ("street_id", "ALTER TABLE users ADD COLUMN street_id INTEGER"),
            ("building_name", "ALTER TABLE users ADD COLUMN building_name TEXT"),
            ("extra_groups", "ALTER TABLE users ADD COLUMN extra_groups TEXT NOT NULL DEFAULT ''"),
            (
                "notify_extra_reminders",
                "ALTER TABLE users ADD COLUMN notify_extra_reminders INTEGER NOT NULL DEFAULT 0",
            ),
        ]
        for col_name, alter_sql in migrations:
            if col_name not in columns:
                await self.conn.execute(alter_sql)
                logger.info("Applied SQLite migration: added users.{}", col_name)

    async def close(self) -> None:
        """Close the active SQLite connection."""
        self._user_cache.clear()
        self._schedule_cache.clear()
        self._file_id_cache.clear()
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
            logger.info("Closed SQLite database connection")

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("DatabaseRepository is not connected. Call connect() first.")
        return self._conn

    # ------------------------------------------------------------------
    # Users & Access Control
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_extra_groups(raw: str | None, primary_group: str | None) -> list[str]:
        if not raw:
            return []
        result: list[str] = []
        for item in raw.split(","):
            cleaned = item.strip()
            if cleaned in VALID_GROUPS and cleaned != primary_group and cleaned not in result:
                result.append(cleaned)
        return result[:MAX_EXTRA_GROUPS]

    @staticmethod
    def _row_to_user(row: aiosqlite.Row) -> UserRecord:
        keys = row.keys()
        primary = row["group_id"]
        raw_extra = row["extra_groups"] if "extra_groups" in keys else ""
        return UserRecord(
            user_id=row["user_id"],
            username=row["username"],
            full_name=row["full_name"],
            status=UserStatus(row["status"]),
            is_admin=bool(row["is_admin"]),
            group_id=primary,
            extra_groups=DatabaseRepository._parse_extra_groups(raw_extra, primary),
            address_text=row["address_text"],
            city_id=row["city_id"] if "city_id" in keys else None,
            street_id=row["street_id"] if "street_id" in keys else None,
            building_name=row["building_name"] if "building_name" in keys else None,
            notify_before_minutes=row["notify_before_minutes"],
            notify_power_on=bool(row["notify_power_on"]),
            notify_extra_reminders=(
                bool(row["notify_extra_reminders"]) if "notify_extra_reminders" in keys else False
            ),
            quiet_hours_enabled=bool(row["quiet_hours_enabled"]),
            quiet_start=row["quiet_start"],
            quiet_end=row["quiet_end"],
            admin_notified=bool(row["admin_notified"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def get_user(self, user_id: int) -> UserRecord | None:
        """Fetch a user by Telegram numeric ID (served from in-memory cache when warm)."""
        cached = self._user_cache.get(user_id)
        if cached is not None:
            return cached
        cursor = await self.conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = await cursor.fetchone()
        if row is None:
            return None
        user = self._row_to_user(row)
        self._user_cache[user_id] = user
        return user

    async def ensure_user(
        self,
        user_id: int,
        username: str | None,
        full_name: str,
        is_admin: bool = False,
    ) -> tuple[UserRecord, bool]:
        """Return existing user or create a new record; returns (user, created)."""
        existing = await self.get_user(user_id)
        now = _utc_now_iso()
        if existing is not None:
            new_status = UserStatus.APPROVED if is_admin else existing.status
            new_is_admin = is_admin or existing.is_admin
            if (
                existing.username != username
                or existing.full_name != full_name
                or existing.status != new_status
                or existing.is_admin != new_is_admin
            ):
                await self.conn.execute(
                    """
                    UPDATE users
                    SET username = ?, full_name = ?, status = ?, is_admin = ?, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (
                        username,
                        full_name,
                        new_status.value,
                        int(new_is_admin),
                        now,
                        user_id,
                    ),
                )
                await self.conn.commit()
                updated = existing.model_copy(
                    update={
                        "username": username,
                        "full_name": full_name,
                        "status": new_status,
                        "is_admin": new_is_admin,
                        "updated_at": now,
                    }
                )
                self._user_cache[user_id] = updated
                return updated, False
            return existing, False

        status = UserStatus.APPROVED if is_admin else UserStatus.PENDING
        await self.conn.execute(
            """
            INSERT INTO users (
                user_id, username, full_name, status, is_admin, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, username, full_name, status.value, int(is_admin), now, now),
        )
        await self.conn.commit()
        created_user = UserRecord(
            user_id=user_id,
            username=username,
            full_name=full_name,
            status=status,
            is_admin=is_admin,
            created_at=now,
            updated_at=now,
        )
        self._user_cache[user_id] = created_user
        return created_user, True

    async def ensure_admins(self, admin_ids: list[int]) -> None:
        """Seed all configured admin IDs with approved + admin privileges."""
        for admin_id in admin_ids:
            existing = await self.get_user(admin_id)
            if existing is None:
                await self.ensure_user(
                    user_id=admin_id,
                    username=None,
                    full_name="Administrator",
                    is_admin=True,
                )
            elif not existing.is_admin or existing.status != UserStatus.APPROVED:
                now = _utc_now_iso()
                await self.conn.execute(
                    """
                    UPDATE users
                    SET status = ?, is_admin = 1, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (UserStatus.APPROVED.value, now, admin_id),
                )
                self._user_cache[admin_id] = existing.model_copy(
                    update={
                        "status": UserStatus.APPROVED,
                        "is_admin": True,
                        "updated_at": now,
                    }
                )
        await self.conn.commit()

    async def mark_admin_notified(self, user_id: int) -> None:
        """Record that admins have already received an approval request card for this user."""
        now = _utc_now_iso()
        await self.conn.execute(
            "UPDATE users SET admin_notified = 1, updated_at = ? WHERE user_id = ?",
            (now, user_id),
        )
        await self.conn.commit()
        cached = self._user_cache.get(user_id)
        if cached is not None:
            self._user_cache[user_id] = cached.model_copy(
                update={"admin_notified": True, "updated_at": now}
            )

    async def set_user_status(self, user_id: int, status: UserStatus) -> UserRecord | None:
        """Update a user's access status."""
        existing = await self.get_user(user_id)
        if existing is None:
            return None
        now = _utc_now_iso()
        await self.conn.execute(
            "UPDATE users SET status = ?, updated_at = ? WHERE user_id = ?",
            (status.value, now, user_id),
        )
        await self.conn.commit()
        updated = existing.model_copy(update={"status": status, "updated_at": now})
        self._user_cache[user_id] = updated
        return updated

    async def set_user_group(
        self,
        user_id: int,
        group_id: str,
        address_text: str | None = None,
        *,
        city_id: int | None = None,
        street_id: int | None = None,
        building_name: str | None = None,
    ) -> UserRecord | None:
        """Assign primary outage group and optional structured address to a user."""
        existing = await self.get_user(user_id)
        if existing is None:
            return None
        cleaned_extra = [g for g in existing.extra_groups if g != group_id]
        now = _utc_now_iso()
        await self.conn.execute(
            """
            UPDATE users
            SET group_id = ?, extra_groups = ?, address_text = ?,
                city_id = ?, street_id = ?, building_name = ?, updated_at = ?
            WHERE user_id = ?
            """,
            (
                group_id,
                ",".join(cleaned_extra),
                address_text,
                city_id,
                street_id,
                building_name,
                now,
                user_id,
            ),
        )
        await self.conn.commit()
        updated = existing.model_copy(
            update={
                "group_id": group_id,
                "extra_groups": cleaned_extra,
                "address_text": address_text,
                "city_id": city_id,
                "street_id": street_id,
                "building_name": building_name,
                "updated_at": now,
            }
        )
        self._user_cache[user_id] = updated
        return updated

    async def toggle_extra_group(
        self,
        user_id: int,
        group_id: str,
    ) -> tuple[UserRecord | None, str]:
        """Add or remove a secondary tracked group. Returns (user, status_code)."""
        user = await self.get_user(user_id)
        if user is None or group_id not in VALID_GROUPS:
            return user, "invalid"
        if group_id == user.group_id:
            return user, "is_primary"

        updated_list = list(user.extra_groups)
        if group_id in updated_list:
            updated_list.remove(group_id)
            action = "removed"
        else:
            if len(updated_list) >= MAX_EXTRA_GROUPS:
                return user, "limit_reached"
            updated_list.append(group_id)
            updated_list.sort()
            action = "added"

        now = _utc_now_iso()
        await self.conn.execute(
            "UPDATE users SET extra_groups = ?, updated_at = ? WHERE user_id = ?",
            (",".join(updated_list), now, user_id),
        )
        await self.conn.commit()
        updated = user.model_copy(update={"extra_groups": updated_list, "updated_at": now})
        self._user_cache[user_id] = updated
        return updated, action

    async def clear_extra_groups(self, user_id: int) -> UserRecord | None:
        """Remove all secondary tracked groups for a user."""
        existing = await self.get_user(user_id)
        if existing is None:
            return None
        if not existing.extra_groups:
            return existing
        now = _utc_now_iso()
        await self.conn.execute(
            "UPDATE users SET extra_groups = '', updated_at = ? WHERE user_id = ?",
            (now, user_id),
        )
        await self.conn.commit()
        updated = existing.model_copy(update={"extra_groups": [], "updated_at": now})
        self._user_cache[user_id] = updated
        return updated

    async def update_user_settings(
        self,
        user_id: int,
        *,
        notify_before_minutes: int | None = None,
        notify_power_on: bool | None = None,
        notify_extra_reminders: bool | None = None,
        quiet_hours_enabled: bool | None = None,
        quiet_start: str | None = None,
        quiet_end: str | None = None,
    ) -> UserRecord | None:
        """Update partial notification settings for a user."""
        existing = await self.get_user(user_id)
        if existing is None:
            return None

        fields: list[str] = []
        values: list[Any] = []
        updates: dict[str, Any] = {}
        if notify_before_minutes is not None:
            fields.append("notify_before_minutes = ?")
            values.append(notify_before_minutes)
            updates["notify_before_minutes"] = notify_before_minutes
        if notify_power_on is not None:
            fields.append("notify_power_on = ?")
            values.append(int(notify_power_on))
            updates["notify_power_on"] = notify_power_on
        if notify_extra_reminders is not None:
            fields.append("notify_extra_reminders = ?")
            values.append(int(notify_extra_reminders))
            updates["notify_extra_reminders"] = notify_extra_reminders
        if quiet_hours_enabled is not None:
            fields.append("quiet_hours_enabled = ?")
            values.append(int(quiet_hours_enabled))
            updates["quiet_hours_enabled"] = quiet_hours_enabled
        if quiet_start is not None:
            fields.append("quiet_start = ?")
            values.append(quiet_start)
            updates["quiet_start"] = quiet_start
        if quiet_end is not None:
            fields.append("quiet_end = ?")
            values.append(quiet_end)
            updates["quiet_end"] = quiet_end

        if not fields:
            return existing

        now = _utc_now_iso()
        fields.append("updated_at = ?")
        values.append(now)
        values.append(user_id)
        updates["updated_at"] = now
        sql = f"UPDATE users SET {', '.join(fields)} WHERE user_id = ?"
        await self.conn.execute(sql, tuple(values))
        await self.conn.commit()
        updated = existing.model_copy(update=updates)
        self._user_cache[user_id] = updated
        return updated

    async def list_users_by_status(self, status: UserStatus) -> list[UserRecord]:
        """Return all users matching a specific access status."""
        cursor = await self.conn.execute(
            "SELECT * FROM users WHERE status = ? ORDER BY updated_at DESC",
            (status.value,),
        )
        rows = await cursor.fetchall()
        return [self._row_to_user(row) for row in rows]

    async def list_approved_users(self) -> list[UserRecord]:
        """Return all approved users."""
        return await self.list_users_by_status(UserStatus.APPROVED)

    async def count_users_by_status(self) -> dict[str, int]:
        """Return user counts grouped by status."""
        cursor = await self.conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM users GROUP BY status"
        )
        rows = await cursor.fetchall()
        counts = {status.value: 0 for status in UserStatus}
        for row in rows:
            counts[row["status"]] = row["cnt"]
        return counts

    # ------------------------------------------------------------------
    # Schedule Cache
    # ------------------------------------------------------------------

    async def save_schedule(self, schedule: DailySchedule) -> None:
        """Persist or overwrite the latest DailySchedule for its date."""
        await self.conn.execute(
            """
            INSERT INTO schedule_cache (
                schedule_date, source, source_name, payload_json, image_path, image_hash, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(schedule_date) DO UPDATE SET
                source = excluded.source,
                source_name = excluded.source_name,
                payload_json = excluded.payload_json,
                image_path = excluded.image_path,
                image_hash = excluded.image_hash,
                updated_at = excluded.updated_at
            """,
            (
                schedule.date,
                schedule.source.value,
                schedule.source_name,
                schedule.model_dump_json(),
                schedule.image_path,
                schedule.image_hash,
                _utc_now_iso(),
            ),
        )
        await self.conn.commit()
        self._schedule_cache[schedule.date] = schedule

    async def get_schedule(self, schedule_date: str) -> DailySchedule | None:
        """Retrieve cached DailySchedule for a YYYY-MM-DD date."""
        cached = self._schedule_cache.get(schedule_date)
        if cached is not None:
            return cached
        cursor = await self.conn.execute(
            "SELECT payload_json FROM schedule_cache WHERE schedule_date = ?",
            (schedule_date,),
        )
        row = await cursor.fetchone()
        if not row:
            return None
        schedule = DailySchedule.model_validate_json(row["payload_json"])
        self._schedule_cache[schedule_date] = schedule
        return schedule

    async def get_all_cached_schedules(self) -> dict[str, DailySchedule]:
        """Return all cached schedules indexed by YYYY-MM-DD."""
        cursor = await self.conn.execute(
            "SELECT schedule_date, payload_json FROM schedule_cache ORDER BY schedule_date ASC"
        )
        rows = await cursor.fetchall()
        return {
            row["schedule_date"]: DailySchedule.model_validate_json(row["payload_json"])
            for row in rows
        }

    # ------------------------------------------------------------------
    # Vision Cache & API Call Telemetry
    # ------------------------------------------------------------------

    async def get_vision_cache(self, image_hash: str) -> VisionCacheEntry | None:
        """Look up a previously parsed Vision API result by SHA-256 image hash."""
        cursor = await self.conn.execute(
            "SELECT * FROM vision_cache WHERE image_hash = ?",
            (image_hash,),
        )
        row = await cursor.fetchone()
        if not row:
            return None
        return VisionCacheEntry(
            image_hash=row["image_hash"],
            message_id=row["message_id"],
            channel=row["channel"],
            provider=row["provider"],
            model=row["model"],
            result_json=row["result_json"],
            confidence=row["confidence"],
            is_valid=bool(row["is_valid"]),
            validation_errors=row["validation_errors"],
            image_path=row["image_path"],
            created_at=row["created_at"],
        )

    async def save_vision_cache(self, entry: VisionCacheEntry) -> None:
        """Insert or update a Vision API cache entry."""
        now = entry.created_at or _utc_now_iso()
        await self.conn.execute(
            """
            INSERT INTO vision_cache (
                image_hash, message_id, channel, provider, model,
                result_json, confidence, is_valid, validation_errors,
                image_path, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(image_hash) DO UPDATE SET
                message_id = excluded.message_id,
                channel = excluded.channel,
                provider = excluded.provider,
                model = excluded.model,
                result_json = excluded.result_json,
                confidence = excluded.confidence,
                is_valid = excluded.is_valid,
                validation_errors = excluded.validation_errors,
                image_path = excluded.image_path
            """,
            (
                entry.image_hash,
                entry.message_id,
                entry.channel,
                entry.provider,
                entry.model,
                entry.result_json,
                entry.confidence,
                int(entry.is_valid),
                entry.validation_errors,
                entry.image_path,
                now,
            ),
        )
        await self.conn.commit()

    async def get_latest_vision_cache(self) -> VisionCacheEntry | None:
        """Return the most recently saved Vision API parse entry for admin review."""
        cursor = await self.conn.execute(
            "SELECT * FROM vision_cache ORDER BY created_at DESC LIMIT 1"
        )
        row = await cursor.fetchone()
        if not row:
            return None
        return VisionCacheEntry(
            image_hash=row["image_hash"],
            message_id=row["message_id"],
            channel=row["channel"],
            provider=row["provider"],
            model=row["model"],
            result_json=row["result_json"],
            confidence=row["confidence"],
            is_valid=bool(row["is_valid"]),
            validation_errors=row["validation_errors"],
            image_path=row["image_path"],
            created_at=row["created_at"],
        )

    async def record_vision_api_call(
        self,
        provider: str,
        model: str,
        image_hash: str,
    ) -> None:
        """Log an actual Vision API request (excluding cache hits) for daily quota monitoring."""
        await self.conn.execute(
            """
            INSERT INTO vision_api_calls (provider, model, image_hash, called_at)
            VALUES (?, ?, ?, ?)
            """,
            (provider, model, image_hash, _utc_now_iso()),
        )
        await self.conn.commit()

    async def count_vision_calls_since(self, since_iso: str) -> int:
        """Count Vision API calls made at or after the given ISO timestamp."""
        cursor = await self.conn.execute(
            "SELECT COUNT(*) AS cnt FROM vision_api_calls WHERE called_at >= ?",
            (since_iso,),
        )
        row = await cursor.fetchone()
        return int(row["cnt"]) if row else 0

    # ------------------------------------------------------------------
    # Notification Deduplication Log
    # ------------------------------------------------------------------

    async def was_notification_sent(self, event_key: str, user_id: int) -> bool:
        """Check whether a notification key was already delivered to a user."""
        cursor = await self.conn.execute(
            "SELECT 1 FROM notification_log WHERE event_key = ? AND user_id = ?",
            (event_key, user_id),
        )
        return (await cursor.fetchone()) is not None

    async def record_notification_sent(self, event_key: str, user_id: int) -> None:
        """Record a sent notification key to prevent duplicates across restarts."""
        await self.conn.execute(
            """
            INSERT OR IGNORE INTO notification_log (event_key, user_id, sent_at)
            VALUES (?, ?, ?)
            """,
            (event_key, user_id, _utc_now_iso()),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------
    # Provider State Key-Value Store
    # ------------------------------------------------------------------

    async def set_state(self, key: str, value: str) -> None:
        """Persist an arbitrary runtime state key."""
        await self.conn.execute(
            """
            INSERT INTO provider_state (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (key, value, _utc_now_iso()),
        )
        await self.conn.commit()

    async def get_state(self, key: str, default: str | None = None) -> str | None:
        """Read a runtime state key."""
        cursor = await self.conn.execute(
            "SELECT value FROM provider_state WHERE key = ?",
            (key,),
        )
        row = await cursor.fetchone()
        return row["value"] if row else default

    # ------------------------------------------------------------------
    # Telegram Photo file_id Cache
    # ------------------------------------------------------------------

    async def get_cached_file_id(self, cache_key: str) -> str | None:
        """Return cached Telegram file_id for an uploaded image (memory first, then SQLite)."""
        if not cache_key:
            return None
        cached = self._file_id_cache.get(cache_key)
        if cached:
            return cached
        stored = await self.get_state(f"tg_file_id:{cache_key}")
        if stored:
            self._file_id_cache[cache_key] = stored
        return stored

    async def set_cached_file_id(self, cache_key: str, file_id: str) -> None:
        """Store Telegram file_id in memory and SQLite so images are never re-uploaded."""
        if not cache_key or not file_id:
            return
        self._file_id_cache[cache_key] = file_id
        await self.set_state(f"tg_file_id:{cache_key}", file_id)
