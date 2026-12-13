"""Image preprocessing, SHA-256 SQLite caching, and validation orchestrator for Vision API."""

from __future__ import annotations

import asyncio
import hashlib
import io
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from loguru import logger
from PIL import Image, UnidentifiedImageError

from db.repository import DatabaseRepository
from models import VisionCacheEntry, VisionScheduleResult
from vision.base import BaseVisionClient
from vision.security import MAX_IMAGE_DOWNLOAD_BYTES, MAX_IMAGE_PIXELS
from vision.validator import ScheduleValidator, ValidationReport

Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS


@dataclass(slots=True)
class VisionParseOutcome:
    """Complete result of preprocessing, caching, parsing, and validating a schedule image."""

    result: VisionScheduleResult
    validation: ValidationReport
    image_hash: str
    image_path: str
    raw_json: str
    from_cache: bool


class VisionScheduleParser:
    """Orchestrates Pillow preprocessing, SHA-256 cache lookup, Vision API calls, and validation."""

    def __init__(
        self,
        client: BaseVisionClient,
        repo: DatabaseRepository,
        validator: ScheduleValidator,
        image_storage_dir: Path,
        *,
        max_dimension: int = 2048,
    ) -> None:
        self.client = client
        self.repo = repo
        self.validator = validator
        self.image_storage_dir = Path(image_storage_dir)
        self.max_dimension = max_dimension
        self.image_storage_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def compute_sha256(data: bytes) -> str:
        """Compute hex SHA-256 digest of raw image bytes."""
        return hashlib.sha256(data).hexdigest()

    def preprocess_image(self, raw_bytes: bytes) -> tuple[bytes, str]:
        """Validate image integrity with Pillow, convert to RGB PNG, and resize if oversized."""
        if len(raw_bytes) > MAX_IMAGE_DOWNLOAD_BYTES:
            raise ValueError(
                f"Image payload exceeds maximum allowed size ({MAX_IMAGE_DOWNLOAD_BYTES} bytes)"
            )
        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                img.verify()
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
            raise ValueError(f"Unsupported or corrupted image payload: {exc}") from exc

        with Image.open(io.BytesIO(raw_bytes)) as img:
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGB")
            elif img.mode == "RGBA":
                background = Image.new("RGB", img.size, (255, 255, 255))
                background.paste(img, mask=img.split()[3])
                img = background

            width, height = img.size
            longest = max(width, height)
            if longest > self.max_dimension:
                scale = self.max_dimension / float(longest)
                new_size = (max(1, int(width * scale)), max(1, int(height * scale)))
                img = img.resize(new_size, Image.Resampling.LANCZOS)
                logger.debug("Resized schedule image from {}x{} to {}x{}", width, height, *new_size)

            output = io.BytesIO()
            img.save(output, format="PNG", optimize=True)
            return output.getvalue(), "image/png"

    def _persist_image(self, image_hash: str, image_bytes: bytes) -> str:
        """Save normalized image on disk for original-image previews and admin verification."""
        target = self.image_storage_dir / f"{image_hash[:24]}.png"
        if not target.exists():
            target.write_bytes(image_bytes)
        return str(target)

    async def parse_image(
        self,
        raw_bytes: bytes,
        *,
        message_id: str | None = None,
        channel: str | None = None,
        caption: str = "",
        reference_date: date | None = None,
    ) -> VisionParseOutcome:
        """Parse an image with SHA-256 deduplication cache and strict post-validation."""
        image_hash = self.compute_sha256(raw_bytes)
        cached = await self.repo.get_vision_cache(image_hash)
        if cached is not None:
            logger.info(
                "Vision cache hit for hash={} (message_id={})",
                image_hash[:12],
                message_id,
            )
            result = VisionScheduleResult.model_validate_json(cached.result_json)
            validation = self.validator.validate(result, reference_date=reference_date)
            image_path = cached.image_path or ""
            if not image_path or not Path(image_path).exists():
                processed_bytes, _ = await asyncio.to_thread(self.preprocess_image, raw_bytes)
                image_path = await asyncio.to_thread(
                    self._persist_image, image_hash, processed_bytes
                )
            return VisionParseOutcome(
                result=result,
                validation=validation,
                image_hash=image_hash,
                image_path=image_path,
                raw_json=cached.result_json,
                from_cache=True,
            )

        processed_bytes, mime_type = await asyncio.to_thread(self.preprocess_image, raw_bytes)
        image_path = await asyncio.to_thread(self._persist_image, image_hash, processed_bytes)

        ref_date_str = reference_date.isoformat() if reference_date else ""
        result = await self.client.parse_schedule_image(
            processed_bytes,
            mime_type,
            caption=caption,
            reference_date=ref_date_str,
        )
        await self.repo.record_vision_api_call(
            provider=self.client.provider_name,
            model=self.client.model_name,
            image_hash=image_hash,
        )

        validation = self.validator.validate(result, reference_date=reference_date)
        raw_json = result.model_dump_json(indent=2)

        await self.repo.save_vision_cache(
            VisionCacheEntry(
                image_hash=image_hash,
                message_id=message_id,
                channel=channel,
                provider=self.client.provider_name,
                model=self.client.model_name,
                result_json=raw_json,
                confidence=result.confidence,
                is_valid=validation.is_valid,
                validation_errors="; ".join(validation.errors),
                image_path=image_path,
            )
        )

        if not validation.is_valid:
            logger.warning(
                "Vision result failed validation for hash={}: {}",
                image_hash[:12],
                validation.errors,
            )
        else:
            logger.info(
                "Vision parsed valid schedule date={} confidence={:.2f} groups={}",
                result.date,
                result.confidence,
                len(result.groups),
            )

        return VisionParseOutcome(
            result=result,
            validation=validation,
            image_hash=image_hash,
            image_path=image_path,
            raw_json=raw_json,
            from_cache=False,
        )
