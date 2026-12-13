"""Schedule Diff Engine for detecting interval changes and new daily schedules."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from models import DailySchedule, OutageInterval, ScheduleType


def _interval_key(interval: OutageInterval) -> tuple[str, str, str]:
    return (interval.start, interval.end, interval.status)


@dataclass(slots=True)
class GroupScheduleDiff:
    """Difference between previous and updated schedules for a single group on a date."""

    date: str
    group_id: str
    is_new_schedule: bool
    schedule_type_changed: bool
    old_schedule_type: ScheduleType | None
    new_schedule_type: ScheduleType
    old_intervals: list[OutageInterval] = field(default_factory=list)
    new_intervals: list[OutageInterval] = field(default_factory=list)
    added: list[OutageInterval] = field(default_factory=list)
    removed: list[OutageInterval] = field(default_factory=list)

    @property
    def has_changes(self) -> bool:
        """Return True if schedule is newly published, type changed, or intervals differ."""
        return (
            self.is_new_schedule
            or self.schedule_type_changed
            or bool(self.added)
            or bool(self.removed)
        )

    def fingerprint(self) -> str:
        """Deterministic SHA-256 fingerprint for restart-safe notification deduplication."""
        payload = {
            "date": self.date,
            "group_id": self.group_id,
            "schedule_type": self.new_schedule_type.value,
            "intervals": [
                {"start": i.start, "end": i.end, "status": i.status} for i in self.new_intervals
            ],
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()[:20]


class ScheduleDiffEngine:
    """Computes per-group schedule changes between cached and newly fetched DailySchedule objects."""

    @staticmethod
    def diff_group(
        old_schedule: DailySchedule | None,
        new_schedule: DailySchedule,
        group_id: str,
    ) -> GroupScheduleDiff:
        """Compute diff for one specific group."""
        new_intervals = new_schedule.get_group_intervals(group_id)

        if old_schedule is None or old_schedule.unverified_image_only:
            return GroupScheduleDiff(
                date=new_schedule.date,
                group_id=group_id,
                is_new_schedule=True,
                schedule_type_changed=False,
                old_schedule_type=old_schedule.schedule_type if old_schedule else None,
                new_schedule_type=new_schedule.schedule_type,
                old_intervals=[],
                new_intervals=new_intervals,
                added=list(new_intervals),
                removed=[],
            )

        old_intervals = old_schedule.get_group_intervals(group_id)
        old_map = {_interval_key(item): item for item in old_intervals}
        new_map = {_interval_key(item): item for item in new_intervals}

        added = [item for key, item in new_map.items() if key not in old_map]
        removed = [item for key, item in old_map.items() if key not in new_map]

        return GroupScheduleDiff(
            date=new_schedule.date,
            group_id=group_id,
            is_new_schedule=False,
            schedule_type_changed=old_schedule.schedule_type != new_schedule.schedule_type,
            old_schedule_type=old_schedule.schedule_type,
            new_schedule_type=new_schedule.schedule_type,
            old_intervals=old_intervals,
            new_intervals=new_intervals,
            added=added,
            removed=removed,
        )

    @classmethod
    def diff_all_groups(
        cls,
        old_schedule: DailySchedule | None,
        new_schedule: DailySchedule,
    ) -> dict[str, GroupScheduleDiff]:
        """Compute diffs for every group present in either the old or new schedule."""
        all_groups = set(new_schedule.groups.keys())
        if old_schedule is not None:
            all_groups.update(old_schedule.groups.keys())

        diffs: dict[str, GroupScheduleDiff] = {}
        for group_id in sorted(all_groups):
            diff = cls.diff_group(old_schedule, new_schedule, group_id)
            if diff.has_changes:
                diffs[group_id] = diff
        return diffs
