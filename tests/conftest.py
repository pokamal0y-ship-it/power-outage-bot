"""Shared pytest fixtures for async SQLite repository and synthetic test images."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
import pytest_asyncio
from PIL import Image

from db.repository import DatabaseRepository


@pytest_asyncio.fixture
async def repo(tmp_path: Path) -> DatabaseRepository:
    """Provide an isolated connected SQLite repository per test."""
    db_file = tmp_path / "test_bot.sqlite3"
    repository = DatabaseRepository(db_file)
    await repository.connect()
    try:
        yield repository
    finally:
        await repository.close()


def make_png_bytes(width: int = 320, height: int = 200, color: tuple[int, int, int] = (240, 240, 240)) -> bytes:
    """Create a valid in-memory PNG image for Vision API tests."""
    img = Image.new("RGB", (width, height), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
