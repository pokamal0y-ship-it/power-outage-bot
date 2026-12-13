"""OpenAI Vision client supporting Structured Outputs (gpt-4o-mini / gpt-4o)."""

from __future__ import annotations

import base64

from loguru import logger
from openai import AsyncOpenAI

from models import VisionScheduleResult
from vision.base import BaseVisionClient, VisionTransportSchema
from vision.prompts import SYSTEM_PROMPT, build_user_prompt


class OpenAIVisionClient(BaseVisionClient):
    """Vision schedule extractor powered by OpenAI Structured Outputs."""

    provider_name = "openai"

    def __init__(self, api_key: str, model_name: str = "gpt-4o-mini") -> None:
        if not api_key:
            raise ValueError("OPENAI_API_KEY is required when VISION_PROVIDER=openai")
        self.model_name = model_name
        self._client = AsyncOpenAI(api_key=api_key)

    async def parse_schedule_image(
        self,
        image_bytes: bytes,
        mime_type: str,
        *,
        caption: str = "",
        reference_date: str = "",
    ) -> VisionScheduleResult:
        """Send base64-encoded image to OpenAI Chat Completions with Pydantic schema."""
        encoded = base64.b64encode(image_bytes).decode("ascii")
        data_url = f"data:{mime_type};base64,{encoded}"
        user_prompt = build_user_prompt(caption=caption, reference_date=reference_date)

        logger.info("Calling OpenAI Vision API model={}", self.model_name)
        completion = await self._client.beta.chat.completions.parse(
            model=self.model_name,
            temperature=0.0,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_prompt},
                        {"type": "image_url", "image_url": {"url": data_url, "detail": "high"}},
                    ],
                },
            ],
            response_format=VisionTransportSchema,
        )

        parsed = completion.choices[0].message.parsed
        if parsed is None:
            raw_content = completion.choices[0].message.content or ""
            if not raw_content.strip():
                raise RuntimeError("OpenAI Vision API returned an empty parsed response")
            parsed = VisionTransportSchema.model_validate_json(raw_content)

        return parsed.to_schedule_result()
