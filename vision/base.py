"""Abstract Vision API client interface and strict structured-output schemas."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Literal

from pydantic import BaseModel, Field

from models import OutageInterval, VisionScheduleResult


class VisionGroupEntry(BaseModel):
    """Explicit group entry for JSON Schema compatibility across Gemini and OpenAI."""

    group: str = Field(..., description="Group/sub-queue identifier, e.g. '1.1', '2.2', '6.2'")
    intervals: list[OutageInterval] = Field(
        default_factory=list,
        description="List of outage intervals for this group (empty list if power is on all day)",
    )


class VisionTransportSchema(BaseModel):
    """Strict structured output schema sent to Vision LLMs (avoids open dict schemas)."""

    date: str = Field(..., description="Target schedule date in YYYY-MM-DD format")
    schedule_type: Literal["scheduled", "emergency", "updated"] = Field(
        ...,
        description="scheduled for regular GPV, updated for revised schedule, emergency for unscheduled/emergency outages",
    )
    groups: list[VisionGroupEntry] = Field(
        default_factory=list,
        description="Parsed schedule entries for every visible group on the image",
    )
    confidence: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description="Overall extraction confidence from 0.0 (unreadable/non-schedule) to 1.0 (crystal clear)",
    )
    notes: str = Field(
        default="",
        description="Short note in Ukrainian (e.g., update timestamp from footer or legibility warnings)",
    )

    def to_schedule_result(self) -> VisionScheduleResult:
        """Convert strict list-based transport schema to dict-keyed VisionScheduleResult."""
        groups_dict: dict[str, list[OutageInterval]] = {}
        for entry in self.groups:
            normalized_group = entry.group.strip()
            groups_dict[normalized_group] = entry.intervals
        return VisionScheduleResult(
            date=self.date.strip(),
            schedule_type=self.schedule_type,
            groups=groups_dict,
            confidence=self.confidence,
            notes=self.notes.strip(),
        )


class BaseVisionClient(ABC):
    """Abstract interface for Vision LLM providers (Gemini, OpenAI, etc.)."""

    provider_name: str = "base"
    model_name: str = "unknown"

    @abstractmethod
    async def parse_schedule_image(
        self,
        image_bytes: bytes,
        mime_type: str,
        *,
        caption: str = "",
        reference_date: str = "",
    ) -> VisionScheduleResult:
        """Analyze an outage schedule image and return a structured VisionScheduleResult."""
