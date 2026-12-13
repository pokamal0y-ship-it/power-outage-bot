"""Unit tests for .env loading in Settings (comma-separated and JSON lists)."""

from __future__ import annotations

from pathlib import Path

from config import Settings


def test_settings_loads_comma_separated_dotenv(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "BOT_TOKEN=123456789:ABCDEF_test_token_value",
                "ADMIN_IDS=520066708, 111222333",
                "BACKUP_TELEGRAM_CHANNELS=https://t.me/lvivych_news, @lvivoblenergo",
                "IMAGE_ONLY_TELEGRAM_CHANNELS=lvivoblenergo",
                "TELETHON_API_ID=",
                "VISION_PROVIDER=gemini",
                "GEMINI_API_KEY=AIzaSyTestKeyFromGoogleAIStudio",
            ]
        ),
        encoding="utf-8",
    )

    settings = Settings(_env_file=env_file)

    assert settings.admin_ids == [520066708, 111222333]
    assert settings.backup_telegram_channels == ["lvivych_news", "lvivoblenergo"]
    assert settings.image_only_telegram_channels == ["lvivoblenergo"]
    assert settings.telethon_api_id is None
    assert settings.gemini_api_key == "AIzaSyTestKeyFromGoogleAIStudio"
