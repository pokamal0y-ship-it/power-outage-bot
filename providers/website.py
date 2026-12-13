"""Official website providers with exponential-backoff retries."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from typing import Any
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup
from loguru import logger

from models import (
    DailySchedule,
    DataSourceType,
    OutageInterval,
    ScheduleFetchResult,
    ScheduleType,
)
from providers.base import ProviderError, ScheduleProvider

DATE_DDMMYYYY_RE = re.compile(r"(\d{2})\.(\d{2})\.(\d{4})")
UPDATED_AT_RE = re.compile(r"Інформація\s+станом\s+на\s+([0-9:.\s]+)", re.IGNORECASE)
GROUP_LINE_RE = re.compile(r"Група\s+(\d(?:\.\d)?)\s*[.:]\s*(.*)", re.IGNORECASE)
INTERVAL_RE = re.compile(
    r"з\s+(\d{1,2}:\d{2})\s+(?:до|по)\s+(\d{1,2}:\d{2})",
    re.IGNORECASE,
)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/ld+json, application/json, text/html;q=0.9,*/*;q=0.8",
    "Accept-Language": "uk-UA,uk;q=0.9,en;q=0.8",
}


def _normalize_hhmm(raw: str) -> str:
    hours, minutes = raw.strip().split(":")
    return f"{int(hours):02d}:{int(minutes):02d}"


def parse_loe_raw_html(
    raw_html: str,
    *,
    fetched_at: datetime,
    source_name: str = "poweron.loe.lviv.ua",
    image_url: str | None = None,
) -> DailySchedule | None:
    """Parse Lvivoblenergo rawHtml payload from /api/menus?type=photo-grafic into DailySchedule."""
    if not raw_html or not raw_html.strip():
        return None

    soup = BeautifulSoup(raw_html, "html.parser")
    paragraphs = [p.get_text(" ", strip=True) for p in soup.find_all(["p", "div", "li"])]
    lines: list[str] = []
    seen: set[str] = set()
    for text in paragraphs:
        if not text:
            continue
        for subline in text.splitlines():
            cleaned = " ".join(subline.split())
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                lines.append(cleaned)

    full_text = "\n".join(lines)
    if not full_text:
        return None

    # Extract target date from header (prefer first line containing "Графік ... на DD.MM.YYYY")
    target_date: str | None = None
    for line in lines:
        if "графік" in line.lower():
            match = DATE_DDMMYYYY_RE.search(line)
            if match:
                day, month, year = match.groups()
                target_date = f"{year}-{month}-{day}"
                break
    if target_date is None:
        match = DATE_DDMMYYYY_RE.search(full_text)
        if match:
            day, month, year = match.groups()
            target_date = f"{year}-{month}-{day}"

    if target_date is None:
        return None

    updated_match = UPDATED_AT_RE.search(full_text)
    updated_at_text = updated_match.group(1).strip() if updated_match else ""

    lower_text = full_text.lower()
    if any(word in lower_text for word in ("аварійн", "екстрені", "екстрених")):
        schedule_type = ScheduleType.EMERGENCY
    else:
        schedule_type = ScheduleType.SCHEDULED

    groups: dict[str, list[OutageInterval]] = {}
    for line in lines:
        group_match = GROUP_LINE_RE.search(line)
        if not group_match:
            continue
        group_id = group_match.group(1)
        body = group_match.group(2)
        body_lower = body.lower()

        if "електроенергія є" in body_lower and "немає" not in body_lower:
            groups[group_id] = []
            continue

        intervals: list[OutageInterval] = []
        for start_raw, end_raw in INTERVAL_RE.findall(body):
            intervals.append(
                OutageInterval(
                    start=_normalize_hhmm(start_raw),
                    end=_normalize_hhmm(end_raw),
                    status="off",
                )
            )
        groups[group_id] = intervals

    if not groups and schedule_type != ScheduleType.EMERGENCY:
        return None

    return DailySchedule(
        date=target_date,
        schedule_type=schedule_type,
        groups=groups,
        source=DataSourceType.WEBSITE,
        source_name=source_name,
        updated_at_text=updated_at_text,
        fetched_at=fetched_at,
        image_url=image_url,
        confidence=1.0,
        notes=f"Інформація станом на {updated_at_text}" if updated_at_text else "",
    )


class LoeWebsiteProvider(ScheduleProvider):
    """Primary provider fetching Lvivoblenergo schedules from api.loe.lviv.ua."""

    name = "website:loe"

    def __init__(
        self,
        api_base_url: str = "https://api.loe.lviv.ua/api",
        website_url: str = "https://poweron.loe.lviv.ua/",
        *,
        timeout: float = 15.0,
        max_retries: int = 3,
        backoff_base_seconds: float = 1.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_base_url = api_base_url.rstrip("/")
        self.website_url = website_url
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_base_seconds = backoff_base_seconds
        self._external_client = client

    async def _request_json_with_retry(self, url: str) -> dict[str, Any] | list[Any]:
        last_exc: Exception | None = None
        owns_client = self._external_client is None
        client = self._external_client or httpx.AsyncClient(
            timeout=self.timeout,
            headers=DEFAULT_HEADERS,
            follow_redirects=True,
        )

        try:
            for attempt in range(1, self.max_retries + 1):
                try:
                    response = await client.get(url)
                    if response.status_code == 403:
                        raise ProviderError(
                            f"Website API returned HTTP 403 Forbidden for {url}"
                        )
                    if response.status_code >= 500 or response.status_code == 429:
                        raise ProviderError(
                            f"Website API returned HTTP {response.status_code} for {url}"
                        )
                    if response.status_code != 200:
                        raise ProviderError(
                            f"Unexpected HTTP {response.status_code} from {url}"
                        )
                    return response.json()
                except ProviderError as exc:
                    last_exc = exc
                    # Do not sleep-retry on immediate 403 unless configured
                    if "403" in str(exc):
                        break
                except (httpx.HTTPError, ValueError) as exc:
                    last_exc = exc

                if attempt < self.max_retries:
                    delay = self.backoff_base_seconds * (2 ** (attempt - 1))
                    logger.warning(
                        "LoeWebsiteProvider attempt {}/{} failed ({}); retrying in {:.1f}s",
                        attempt,
                        self.max_retries,
                        last_exc,
                        delay,
                    )
                    await asyncio.sleep(delay)

            raise ProviderError(
                f"Failed to fetch schedule from {url} after {self.max_retries} attempts: {last_exc}"
            )
        finally:
            if owns_client:
                await client.aclose()

    async def fetch_schedules(self, reference_now: datetime) -> ScheduleFetchResult:
        """Fetch Today and Tomorrow schedules from Lvivoblenergo API."""
        url = f"{self.api_base_url}/menus?page=1&type=photo-grafic"
        payload = await self._request_json_with_retry(url)

        if isinstance(payload, list):
            members = payload
        elif isinstance(payload, dict):
            members = payload.get("hydra:member")
        else:
            members = None

        if not isinstance(members, list) or not members:
            raise ProviderError(
                "Lvivoblenergo API returned unexpected JSON structure (empty or non-collection response)"
            )

        api_origin = self.api_base_url.removesuffix("/api")
        schedules: dict[str, DailySchedule] = {}

        for menu in members:
            items = menu.get("menuItems") or []
            for item in items:
                item_name = str(item.get("name") or "").strip().lower()
                if item_name not in ("today", "tomorrow"):
                    continue
                raw_html = item.get("rawHtml") or item.get("rawMobileHtml") or ""
                if not raw_html.strip():
                    continue
                rel_image = item.get("imageUrl") or item.get("slug") or ""
                full_image_url = urljoin(f"{api_origin}/", rel_image.lstrip("/")) if rel_image else None

                daily = await asyncio.to_thread(
                    parse_loe_raw_html,
                    raw_html,
                    fetched_at=reference_now,
                    source_name="poweron.loe.lviv.ua",
                    image_url=full_image_url,
                )
                if daily is not None:
                    schedules[daily.date] = daily

        if not schedules:
            raise ProviderError(
                "Lvivoblenergo API responded 200 OK but no valid schedules could be parsed (layout changed?)"
            )

        logger.info(
            "LoeWebsiteProvider fetched {} schedule(s): {}",
            len(schedules),
            sorted(schedules.keys()),
        )
        return ScheduleFetchResult(
            schedules=schedules,
            source=DataSourceType.WEBSITE,
            source_name="poweron.loe.lviv.ua",
            fetched_at=reference_now,
        )


class DtekWebsiteProvider(ScheduleProvider):
    """Extensible DTEK website provider stub (gracefully triggers Telegram/Vision fallback if blocked)."""

    name = "website:dtek"

    def __init__(
        self,
        website_url: str,
        *,
        timeout: float = 15.0,
        max_retries: int = 2,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.website_url = website_url
        self.timeout = timeout
        self.max_retries = max_retries
        self._external_client = client

    async def fetch_schedules(self, reference_now: datetime) -> ScheduleFetchResult:
        """Attempt to fetch DTEK schedule page; raises ProviderError on anti-bot/changed markup."""
        owns_client = self._external_client is None
        client = self._external_client or httpx.AsyncClient(
            timeout=self.timeout,
            headers=DEFAULT_HEADERS,
            follow_redirects=True,
        )
        try:
            response = await client.get(self.website_url)
            if response.status_code in (403, 503) or response.status_code >= 500:
                raise ProviderError(
                    f"DTEK website blocked or unavailable (HTTP {response.status_code})"
                )
            # DTEK pages typically render schedules dynamically or protect JSON with Cloudflare;
            # raise ProviderError so FallbackScheduleManager switches to Telegram + Vision API.
            raise ProviderError(
                "DTEK website requires dynamic JS/anti-bot bypass; delegating to Telegram fallback"
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"DTEK website request error: {exc}") from exc
        finally:
            if owns_client:
                await client.aclose()


# Alias preserving the requested class name in architecture spec
WebsiteProvider = LoeWebsiteProvider
