"""Strict validation of Vision API schedule outputs to prevent hallucinations."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from models import VALID_GROUPS, VisionScheduleResult, time_str_to_minutes

TIME_PATTERN = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$|^24:00$")
GROUP_PATTERN = re.compile(r"^[1-6](?:\.[12])?$")


@dataclass(slots=True)
class ValidationReport:
    """Validation outcome for a VisionScheduleResult."""

    is_valid: bool
    errors: list[str] = field(default_factory=list)


class ScheduleValidator:
    """Validates dates, group IDs, time intervals, overlaps, and confidence scores."""

    def __init__(
        self,
        *,
        confidence_threshold: float = 0.8,
        valid_groups: tuple[str, ...] = VALID_GROUPS,
        allow_legacy_integer_groups: bool = True,
        max_past_days: int = 3,
        max_future_days: int = 7,
    ) -> None:
        self.confidence_threshold = confidence_threshold
        self.valid_groups = set(valid_groups)
        self.allow_legacy_integer_groups = allow_legacy_integer_groups
        self.max_past_days = max_past_days
        self.max_future_days = max_future_days

    def validate(
        self,
        result: VisionScheduleResult,
        *,
        reference_date: date | None = None,
    ) -> ValidationReport:
        """Validate a parsed schedule result and return detailed errors if any check fails."""
        errors: list[str] = []

        # 1. Confidence check
        if result.confidence < self.confidence_threshold:
            errors.append(
                f"Low confidence: {result.confidence:.2f} < threshold {self.confidence_threshold:.2f}"
            )

        # 2. Date format & sanity check
        try:
            parsed_date = date.fromisoformat(result.date)
        except ValueError:
            errors.append(f"Invalid date format (expected YYYY-MM-DD): {result.date!r}")
            parsed_date = None

        if parsed_date is not None and reference_date is not None:
            min_date = reference_date - timedelta(days=self.max_past_days)
            max_date = reference_date + timedelta(days=self.max_future_days)
            if not (min_date <= parsed_date <= max_date):
                errors.append(
                    f"Date {parsed_date.isoformat()} is outside plausible window "
                    f"[{min_date.isoformat()}, {max_date.isoformat()}]"
                )

        # 3. Groups presence check (emergency schedules may have empty groups)
        if not result.groups and result.schedule_type != "emergency":
            errors.append("No groups extracted from schedule image")

        # 4. Group names and intervals validation
        for group_id, intervals in result.groups.items():
            if not self._is_valid_group_id(group_id):
                errors.append(f"Invalid group identifier: {group_id!r}")
                continue

            parsed_ranges: list[tuple[int, int]] = []
            for idx, interval in enumerate(intervals):
                if not TIME_PATTERN.match(interval.start):
                    errors.append(
                        f"Group {group_id} interval #{idx}: invalid start time {interval.start!r}"
                    )
                    continue
                if not TIME_PATTERN.match(interval.end):
                    errors.append(
                        f"Group {group_id} interval #{idx}: invalid end time {interval.end!r}"
                    )
                    continue

                start_min = time_str_to_minutes(interval.start)
                end_min = time_str_to_minutes(interval.end)

                if start_min >= end_min:
                    errors.append(
                        f"Group {group_id} interval #{idx}: start ({interval.start}) "
                        f"must be earlier than end ({interval.end})"
                    )
                    continue

                parsed_ranges.append((start_min, end_min))

            # Check overlapping intervals within the same group
            parsed_ranges.sort(key=lambda pair: pair[0])
            for prev, curr in zip(parsed_ranges, parsed_ranges[1:]):
                if curr[0] < prev[1]:
                    errors.append(
                        f"Group {group_id}: overlapping intervals "
                        f"({prev[0]}..{prev[1]} and {curr[0]}..{curr[1]} minutes)"
                    )

        return ValidationReport(is_valid=len(errors) == 0, errors=errors)

    def _is_valid_group_id(self, group_id: str) -> bool:
        if group_id in self.valid_groups:
            return True
        if self.allow_legacy_integer_groups and GROUP_PATTERN.match(group_id):
            return True
        return False
