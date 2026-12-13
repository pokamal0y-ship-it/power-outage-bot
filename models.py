"""Core domain models shared across providers, Vision API, database, and bot."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field

VALID_GROUPS: tuple[str, ...] = (
    "1.1",
    "1.2",
    "2.1",
    "2.2",
    "3.1",
    "3.2",
    "4.1",
    "4.2",
    "5.1",
    "5.2",
    "6.1",
    "6.2",
)


class UserStatus(StrEnum):
    """Access control status for a Telegram user."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    REVOKED = "revoked"


class DataSourceType(StrEnum):
    """Origin of schedule data for user transparency and monitoring."""

    WEBSITE = "website"
    TELEGRAM_TEXT = "telegram_text"
    TELEGRAM_IMAGE = "telegram_image"


class ScheduleType(StrEnum):
    """Type of outage schedule."""

    SCHEDULED = "scheduled"
    EMERGENCY = "emergency"
    UPDATED = "updated"


class EmergencyReasonCategory(StrEnum):
    """Classified root cause of an unplanned or emergency power outage."""

    MASS_ATTACK = "mass_attack"
    WEATHER = "weather"
    GRID_EMERGENCY = "grid_emergency"
    EQUIPMENT_FAILURE = "equipment_failure"
    PLANNED_REPAIR = "planned_repair"
    UNKNOWN = "unknown"


class EmergencyAlert(BaseModel):
    """Real-time unplanned/emergency outage alert with classified cause."""

    alert_id: str
    scope: Literal["regional", "address"] = "regional"
    is_cancelled: bool = False
    reason_category: EmergencyReasonCategory = EmergencyReasonCategory.UNKNOWN
    reason_label: str = "Екстрене / аварійне відключення (причина уточнюється)"
    details: str = ""
    source_name: str = ""
    started_at: str = ""
    estimated_restore_at: str = ""
    address_label: str = ""
    detected_at: datetime


class OutageInterval(BaseModel):
    """Single power outage interval within a 24-hour day."""

    start: str = Field(..., description="Start time in HH:MM format (00:00-23:59)")
    end: str = Field(..., description="End time in HH:MM format (00:01-24:00)")
    status: Literal["off", "possible"] = "off"

    def duration_minutes(self) -> int:
        """Return interval duration in minutes."""
        return time_str_to_minutes(self.end) - time_str_to_minutes(self.start)

    def format_range(self) -> str:
        """Format interval as HH:MM-HH:MM."""
        return f"{self.start}–{self.end}"


class VisionScheduleResult(BaseModel):
    """Strict schema returned by Vision API schedule extraction."""

    date: str = Field(..., description="Target schedule date in YYYY-MM-DD format")
    schedule_type: Literal["scheduled", "emergency", "updated"] = "scheduled"
    groups: dict[str, list[OutageInterval]] = Field(default_factory=dict)
    confidence: float = Field(..., ge=0.0, le=1.0)
    notes: str = ""


class DailySchedule(BaseModel):
    """Normalized outage schedule for a single date across all groups."""

    date: str = Field(..., description="Schedule date in YYYY-MM-DD format")
    schedule_type: ScheduleType = ScheduleType.SCHEDULED
    groups: dict[str, list[OutageInterval]] = Field(default_factory=dict)
    source: DataSourceType = DataSourceType.WEBSITE
    source_name: str = "poweron.loe.lviv.ua"
    updated_at_text: str = ""
    fetched_at: datetime
    image_path: str | None = None
    image_url: str | None = None
    image_hash: str | None = None
    message_id: str | None = None
    confidence: float = 1.0
    notes: str = ""
    unverified_image_only: bool = False
    raw_vision_json: str | None = None

    def get_group_intervals(self, group: str) -> list[OutageInterval]:
        """Return sorted outage intervals for a specific group."""
        intervals = self.groups.get(group, [])
        return sorted(intervals, key=lambda item: time_str_to_minutes(item.start))

    def total_off_minutes(self, group: str) -> int:
        """Return total confirmed outage duration in minutes for a group."""
        return sum(
            interval.duration_minutes()
            for interval in self.get_group_intervals(group)
            if interval.status == "off"
        )

    def total_possible_minutes(self, group: str) -> int:
        """Return total possible outage duration in minutes for a group."""
        return sum(
            interval.duration_minutes()
            for interval in self.get_group_intervals(group)
            if interval.status == "possible"
        )


class ScheduleFetchResult(BaseModel):
    """Result returned by a ScheduleProvider (may include today and tomorrow)."""

    schedules: dict[str, DailySchedule] = Field(
        default_factory=dict,
        description="Mapping of YYYY-MM-DD date string to DailySchedule",
    )
    source: DataSourceType
    source_name: str
    fetched_at: datetime


MAX_EXTRA_GROUPS = 3


class UserRecord(BaseModel):
    """Persistent Telegram user profile and notification preferences."""

    user_id: int
    username: str | None = None
    full_name: str = ""
    status: UserStatus = UserStatus.PENDING
    is_admin: bool = False
    group_id: str | None = None
    extra_groups: list[str] = Field(default_factory=list)
    address_text: str | None = None
    city_id: int | None = None
    street_id: int | None = None
    building_name: str | None = None
    notify_before_minutes: int = 30  # 0 = disabled, 15, 30, 60
    notify_power_on: bool = True
    notify_extra_reminders: bool = False
    quiet_hours_enabled: bool = False
    quiet_start: str = "23:00"
    quiet_end: str = "07:00"
    admin_notified: bool = False
    created_at: str = ""
    updated_at: str = ""

    @property
    def tracked_groups(self) -> list[str]:
        """Return ordered unique list of all tracked groups (primary group first)."""
        result: list[str] = []
        if self.group_id:
            result.append(self.group_id)
        for grp in self.extra_groups:
            if grp and grp not in result:
                result.append(grp)
        return result

    @property
    def reminder_groups(self) -> list[str]:
        """Return groups eligible for timed countdown & power-on reminders."""
        if self.notify_extra_reminders:
            return self.tracked_groups
        return [self.group_id] if self.group_id else []


class VisionCacheEntry(BaseModel):
    """Cached Vision API response keyed by SHA-256 image hash."""

    image_hash: str
    message_id: str | None = None
    channel: str | None = None
    provider: str
    model: str
    result_json: str
    confidence: float
    is_valid: bool
    validation_errors: str = ""
    image_path: str | None = None
    created_at: str = ""


def time_str_to_minutes(time_str: str) -> int:
    """Convert HH:MM (including 24:00) into minutes since midnight."""
    hours_str, mins_str = time_str.strip().split(":")
    hours = int(hours_str)
    minutes = int(mins_str)
    if hours == 24 and minutes == 0:
        return 1440
    if not (0 <= hours <= 23 and 0 <= minutes <= 59):
        raise ValueError(f"Invalid time string: {time_str}")
    return hours * 60 + minutes


def minutes_to_time_str(total_minutes: int) -> str:
    """Convert minutes since midnight (0..1440) into HH:MM."""
    if total_minutes == 1440:
        return "24:00"
    hours, minutes = divmod(total_minutes, 60)
    return f"{hours:02d}:{minutes:02d}"
