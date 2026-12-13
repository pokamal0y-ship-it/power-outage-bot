"""Google Gemini Vision client using the official google-genai SDK."""

from __future__ import annotations

from google import genai
from google.genai import types
from loguru import logger

from models import VisionScheduleResult
from vision.base import BaseVisionClient, VisionTransportSchema
from vision.prompts import SYSTEM_PROMPT, build_user_prompt


class GeminiVisionClient(BaseVisionClient):
    """Vision schedule extractor powered by Gemini Structured Outputs (google-genai)."""

    provider_name = "gemini"

    def __init__(self, api_key: str, model_name: str = "gemini-3.5-flash-lite") -> None:
        if not api_key:
            raise ValueError("GEMINI_API_KEY is required when VISION_PROVIDER=gemini")
        self.model_name = model_name
        self._client = genai.Client(api_key=api_key)

    async def parse_schedule_image(
        self,
        image_bytes: bytes,
        mime_type: str,
        *,
        caption: str = "",
        reference_date: str = "",
    ) -> VisionScheduleResult:
        """Send image to Gemini with Pydantic response_schema and return normalized result."""
        user_prompt = build_user_prompt(caption=caption, reference_date=reference_date)
        image_part = types.Part.from_bytes(data=image_bytes, mime_type=mime_type)

        logger.info("Calling Gemini Vision API model={}", self.model_name)
        response = await self._client.aio.models.generate_content(
            model=self.model_name,
            contents=[image_part, user_prompt],
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                response_mime_type="application/json",
                response_schema=VisionTransportSchema,
                temperature=0.0,
            ),
        )

        if getattr(response, "parsed", None) is not None and isinstance(
            response.parsed, VisionTransportSchema
        ):
            return response.parsed.to_schedule_result()

        raw_text = response.text or ""
        if not raw_text.strip():
            raise RuntimeError("Gemini Vision API returned an empty response")

        transport = VisionTransportSchema.model_validate_json(raw_text)
        return transport.to_schedule_result()
