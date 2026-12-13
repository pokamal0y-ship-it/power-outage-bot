"""Unit tests for LoeWebsiteProvider HTML/JSON parsing, retry logic, and address code normalization."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from models import DataSourceType
from providers.address_lookup import normalize_cherg_gpv
from providers.base import ProviderError
from providers.website import LoeWebsiteProvider, parse_loe_raw_html

KYIV = ZoneInfo("Europe/Kyiv")

SAMPLE_RAW_HTML = """
<div>
<p><b>Графік погодинних відключень на 09.12.2026</b></p>
<p><b>Інформація станом на 10:03 09.12.2026</b></p>
<p>Група 1.1. Електроенергії немає з 17:30 до 20:00.</p>
<p>Група 2.2. Електроенергії немає з 08:00 до 09:30, з 17:00 до 19:00.</p>
<p>Група 4.1. Електроенергія є.</p>
<p>Група 5.2. Електроенергії немає з 21:00 до 24:00.</p>
</div>
"""


def test_parse_loe_raw_html_extracts_all_groups_and_metadata() -> None:
    now = datetime(2026, 12, 9, 10, 5, tzinfo=KYIV)
    schedule = parse_loe_raw_html(
        SAMPLE_RAW_HTML,
        fetched_at=now,
        image_url="https://api.loe.lviv.ua/media/GPV.png",
    )

    assert schedule is not None
    assert schedule.date == "2026-12-09"
    assert schedule.updated_at_text == "10:03 09.12.2026"
    assert schedule.source == DataSourceType.WEBSITE
    assert len(schedule.groups["2.2"]) == 2
    assert schedule.groups["2.2"][0].format_range() == "08:00–09:30"
    assert schedule.groups["2.2"][1].format_range() == "17:00–19:00"
    assert schedule.groups["4.1"] == []
    assert schedule.groups["5.2"][0].end == "24:00"
    assert schedule.total_off_minutes("2.2") == 210


@pytest.mark.asyncio
async def test_loe_website_provider_retries_500_then_succeeds() -> None:
    now = datetime(2026, 12, 9, 10, 5, tzinfo=KYIV)
    api_url = "https://api.loe.lviv.ua/api/menus?page=1&type=photo-grafic"
    payload = {
        "hydra:member": [
            {
                "id": 9,
                "menuItems": [
                    {
                        "name": "Today",
                        "rawHtml": SAMPLE_RAW_HTML,
                        "imageUrl": "/media/test_GPV.png",
                    }
                ],
            }
        ]
    }

    with respx.mock(assert_all_called=True) as mock_router:
        route = mock_router.get(api_url)
        route.side_effect = [
            httpx.Response(503, text="Service Unavailable"),
            httpx.Response(200, json=payload),
        ]

        async with httpx.AsyncClient() as client:
            provider = LoeWebsiteProvider(
                backoff_base_seconds=0.01,
                max_retries=3,
                client=client,
            )
            result = await provider.fetch_schedules(now)

    assert "2026-12-09" in result.schedules
    assert result.schedules["2026-12-09"].image_url == "https://api.loe.lviv.ua/media/test_GPV.png"


@pytest.mark.asyncio
async def test_loe_website_provider_raises_on_403() -> None:
    now = datetime(2026, 12, 9, 10, 5, tzinfo=KYIV)
    api_url = "https://api.loe.lviv.ua/api/menus?page=1&type=photo-grafic"

    with respx.mock:
        respx.get(api_url).mock(return_value=httpx.Response(403, text="Forbidden"))
        async with httpx.AsyncClient() as client:
            provider = LoeWebsiteProvider(backoff_base_seconds=0.01, max_retries=3, client=client)
            with pytest.raises(ProviderError, match="403"):
                await provider.fetch_schedules(now)


def test_normalize_cherg_gpv_codes() -> None:
    assert normalize_cherg_gpv("21") == "2.1"
    assert normalize_cherg_gpv("62") == "6.2"
    assert normalize_cherg_gpv("3.1") == "3.1"
    assert normalize_cherg_gpv("99") is None
    assert normalize_cherg_gpv(None) is None


@pytest.mark.asyncio
async def test_loe_website_provider_handles_plain_json_list_response() -> None:
    """Regression test: api.loe.lviv.ua may return a top-level JSON list instead of hydra:member dict."""
    now = datetime(2026, 12, 9, 10, 5, tzinfo=KYIV)
    api_url = "https://api.loe.lviv.ua/api/menus?page=1&type=photo-grafic"
    list_payload = [
        {
            "id": 9,
            "menuItems": [
                {
                    "name": "Today",
                    "rawHtml": SAMPLE_RAW_HTML,
                    "imageUrl": "/media/list_GPV.png",
                }
            ],
        }
    ]

    with respx.mock:
        respx.get(api_url).mock(return_value=httpx.Response(200, json=list_payload))
        async with httpx.AsyncClient() as client:
            provider = LoeWebsiteProvider(backoff_base_seconds=0.01, max_retries=2, client=client)
            result = await provider.fetch_schedules(now)

    assert "2026-12-09" in result.schedules
    assert result.schedules["2026-12-09"].groups["2.2"][0].start == "08:00"
