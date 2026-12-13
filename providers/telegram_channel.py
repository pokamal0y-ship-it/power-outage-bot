"""Telegram channel fallback provider (public web preview + optional Telethon + Vision API)."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta
from typing import Sequence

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
from providers.base import ChannelPost, ChannelReader, ProviderError, ScheduleProvider
from vision.parser import VisionScheduleParser
from vision.security import MAX_IMAGE_DOWNLOAD_BYTES, is_safe_remote_url

SCHEDULE_KEYWORDS = (
    "графік",
    "відключ",
    "світл",
    "гпв",
    "черг",
    "електроенерг",
    "знеструмл",
)

BG_IMAGE_RE = re.compile(r"background-image\s*:\s*url\(['\"]?([^'\")]+)['\"]?\)")
DATE_DDMMYYYY_RE = re.compile(r"(\d{2})\.(\d{2})\.(\d{4})")
TEXT_GROUP_RE = re.compile(r"(?:група|черга)\s*(\d(?:\.\d)?)\s*[:.\-–]?\s*(.+)", re.IGNORECASE)
TEXT_INTERVAL_RE = re.compile(
    r"(?:з\s+)?(\d{1,2}:\d{2})\s*(?:до|по|[-–—])\s*(\d{1,2}:\d{2})",
    re.IGNORECASE,
)

WEB_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "uk-UA,uk;q=0.9,en;q=0.8",
}


def _normalize_hhmm(value: str) -> str:
    h, m = value.strip().split(":")
    return f"{int(h):02d}:{int(m):02d}"


class PublicWebTelegramReader(ChannelReader):
    """Reads public Telegram channels via https://t.me/s/<channel> without user login."""

    def __init__(
        self,
        *,
        timeout: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.timeout = timeout
        self._external_client = client

    async def fetch_recent_posts(self, channel: str, limit: int = 15) -> list[ChannelPost]:
        """Scrape public channel preview page and return newest posts first."""
        clean_channel = channel.lstrip("@").strip("/")
        url = f"https://t.me/s/{clean_channel}"

        owns_client = self._external_client is None
        client = self._external_client or httpx.AsyncClient(
            timeout=self.timeout,
            headers=WEB_HEADERS,
            follow_redirects=True,
        )
        try:
            response = await client.get(url)
            if response.status_code != 200:
                raise ProviderError(
                    f"Telegram web preview returned HTTP {response.status_code} for @{clean_channel}"
                )
            html = response.text
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"Failed to load Telegram web preview for @{clean_channel}: {exc}"
            ) from exc
        finally:
            if owns_client:
                await client.aclose()

        return await asyncio.to_thread(
            self.parse_channel_html,
            clean_channel,
            html,
            limit,
        )

    @staticmethod
    def parse_channel_html(channel: str, html: str, limit: int = 15) -> list[ChannelPost]:
        """Parse Telegram t.me/s/<channel> HTML into structured ChannelPost entries."""
        soup = BeautifulSoup(html, "html.parser")
        wraps = soup.select("div.tgme_widget_message_wrap")
        posts: list[ChannelPost] = []

        for wrap in wraps:
            msg_el = wrap.select_one("div.tgme_widget_message")
            if msg_el is None:
                continue
            post_id = str(msg_el.get("data-post") or "").strip()
            if not post_id:
                continue

            time_el = wrap.select_one("time[datetime]")
            published_at: datetime | None = None
            if time_el and time_el.get("datetime"):
                try:
                    published_at = datetime.fromisoformat(str(time_el["datetime"]))
                except ValueError:
                    published_at = None

            text_el = wrap.select_one("div.tgme_widget_message_text")
            text = ""
            if text_el is not None:
                for br in text_el.find_all("br"):
                    br.replace_with("\n")
                text = text_el.get_text("", strip=False).strip()

            image_urls: list[str] = []
            for photo_el in wrap.select("a.tgme_widget_message_photo_wrap"):
                style = str(photo_el.get("style") or "")
                match = BG_IMAGE_RE.search(style)
                if match:
                    image_urls.append(match.group(1))

            posts.append(
                ChannelPost(
                    channel=channel,
                    message_id=post_id,
                    published_at=published_at,
                    text=text,
                    image_urls=image_urls,
                )
            )

        # Return newest first
        posts.reverse()
        return posts[:limit]

    async def download_image(self, url: str) -> bytes:
        """Download Telegram CDN image bytes with SSRF check and strict size cap."""
        if not is_safe_remote_url(url):
            raise ProviderError(f"Blocked unsafe image URL: {url}")

        owns_client = self._external_client is None
        client = self._external_client or httpx.AsyncClient(
            timeout=self.timeout,
            headers=WEB_HEADERS,
            follow_redirects=False,
        )
        try:
            async with client.stream("GET", url) as response:
                if response.status_code != 200:
                    raise ProviderError(
                        f"Failed to download image ({response.status_code}): {url}"
                    )
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_IMAGE_DOWNLOAD_BYTES:
                        raise ProviderError(
                            f"Image exceeded maximum size ({MAX_IMAGE_DOWNLOAD_BYTES} bytes): {url}"
                        )
                    chunks.append(chunk)
                return b"".join(chunks)
        except httpx.HTTPError as exc:
            raise ProviderError(f"Error downloading image {url}: {exc}") from exc
        finally:
            if owns_client:
                await client.aclose()


class TelethonChannelReader(ChannelReader):
    """Optional Telethon reader for private Telegram channels (enabled via .env)."""

    def __init__(self, api_id: int, api_hash: str, session_name: str) -> None:
        self.api_id = api_id
        self.api_hash = api_hash
        self.session_name = session_name

    async def fetch_recent_posts(self, channel: str, limit: int = 15) -> list[ChannelPost]:
        """Read recent messages and photo bytes via Telethon client."""
        try:
            from telethon import TelegramClient  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ProviderError(
                "Telethon is enabled in .env but the 'telethon' package is not installed. "
                "Install it with: pip install telethon"
            ) from exc

        posts: list[ChannelPost] = []
        async with TelegramClient(self.session_name, self.api_id, self.api_hash) as client:
            async for msg in client.iter_messages(channel, limit=limit):
                image_bytes_list: list[bytes] = []
                if msg.photo:
                    raw = await msg.download_media(bytes)
                    if isinstance(raw, (bytes, bytearray)):
                        image_bytes_list.append(bytes(raw))
                posts.append(
                    ChannelPost(
                        channel=channel.lstrip("@"),
                        message_id=f"{channel.lstrip('@')}/{msg.id}",
                        published_at=msg.date,
                        text=msg.message or "",
                        image_bytes_list=image_bytes_list,
                    )
                )
        return posts

    async def download_image(self, url: str) -> bytes:
        raise NotImplementedError("TelethonChannelReader downloads media bytes inline")


class TelegramTextScheduleParser:
    """Regex parser attempting to extract schedules directly from post text before Vision API."""

    @staticmethod
    def parse(
        post: ChannelPost,
        *,
        reference_now: datetime,
    ) -> DailySchedule | None:
        """Extract DailySchedule from text if at least 2 groups or clear group intervals exist."""
        text = post.text.strip()
        if not text:
            return None

        lower = text.lower()
        target_date = TelegramTextScheduleParser._extract_date(text, reference_now)

        groups: dict[str, list[OutageInterval]] = {}
        for line in text.splitlines():
            line_clean = line.strip()
            match = TEXT_GROUP_RE.search(line_clean)
            if not match:
                continue
            group_id = match.group(1)
            rest = match.group(2)
            if "електроенергія є" in rest.lower() and "немає" not in rest.lower():
                groups[group_id] = []
                continue
            intervals = [
                OutageInterval(
                    start=_normalize_hhmm(start),
                    end=_normalize_hhmm(end),
                    status="possible" if "можлив" in rest.lower() else "off",
                )
                for start, end in TEXT_INTERVAL_RE.findall(rest)
            ]
            if intervals:
                groups[group_id] = intervals

        if not groups:
            return None

        if any(w in lower for w in ("аварійн", "екстрені", "екстрених")):
            schedule_type = ScheduleType.EMERGENCY
        elif any(w in lower for w in ("оновлен", "змін")):
            schedule_type = ScheduleType.UPDATED
        else:
            schedule_type = ScheduleType.SCHEDULED

        return DailySchedule(
            date=target_date,
            schedule_type=schedule_type,
            groups=groups,
            source=DataSourceType.TELEGRAM_TEXT,
            source_name=f"@{post.channel}",
            fetched_at=reference_now,
            message_id=post.message_id,
            confidence=1.0,
            notes=f"Розпізнано з тексту поста @{post.channel}",
        )

    @staticmethod
    def _extract_date(text: str, reference_now: datetime) -> str:
        match = DATE_DDMMYYYY_RE.search(text)
        if match:
            day, month, year = match.groups()
            return f"{year}-{month}-{day}"
        if "на завтра" in text.lower() or "завтра" in text.lower():
            return (reference_now.date() + timedelta(days=1)).isoformat()
        return reference_now.date().isoformat()


class TelegramChannelProvider(ScheduleProvider):
    """Fallback provider scanning priority Telegram channels (text regex first, Vision API second)."""

    name = "telegram:fallback"

    def __init__(
        self,
        channels: Sequence[str],
        reader: ChannelReader,
        vision_parser: VisionScheduleParser | None = None,
        *,
        image_only_channels: Sequence[str] = ("lvivoblenergo",),
        posts_per_channel: int = 12,
        max_post_age_hours: int = 36,
    ) -> None:
        self.channels = [ch.lstrip("@") for ch in channels]
        self.reader = reader
        self.vision_parser = vision_parser
        self.image_only_channels = {ch.lstrip("@").lower() for ch in image_only_channels}
        self.posts_per_channel = posts_per_channel
        self.max_post_age_hours = max_post_age_hours

    def _is_relevant_post(self, post: ChannelPost) -> bool:
        """Filter out unrelated news while permitting image-only posts on dedicated utility channels."""
        has_media = bool(post.image_urls or post.image_bytes_list)
        lower_text = post.text.lower().strip()
        has_keyword = any(kw in lower_text for kw in SCHEDULE_KEYWORDS)

        if has_keyword:
            return True
        if post.channel.lower() in self.image_only_channels and has_media and not lower_text:
            return True
        return False

    def _is_post_fresh(self, post: ChannelPost, reference_now: datetime) -> bool:
        if post.published_at is None:
            return True
        pub = post.published_at
        if pub.tzinfo is None and reference_now.tzinfo is not None:
            pub = pub.replace(tzinfo=reference_now.tzinfo)
        elif pub.tzinfo is not None and reference_now.tzinfo is None:
            pub = pub.replace(tzinfo=None)
        age = reference_now - pub
        return age <= timedelta(hours=self.max_post_age_hours)

    async def fetch_schedules(self, reference_now: datetime) -> ScheduleFetchResult:
        """Scan configured backup channels in priority order until today/tomorrow schedules are found."""
        today_str = reference_now.date().isoformat()
        tomorrow_str = (reference_now.date() + timedelta(days=1)).isoformat()
        valid_target_dates = {today_str, tomorrow_str}

        schedules: dict[str, DailySchedule] = {}
        last_source_type = DataSourceType.TELEGRAM_TEXT
        last_source_name = ""
        errors: list[str] = []

        for channel in self.channels:
            try:
                posts = await self.reader.fetch_recent_posts(channel, limit=self.posts_per_channel)
            except ProviderError as exc:
                logger.warning("Failed to read backup channel @{}: {}", channel, exc)
                errors.append(str(exc))
                continue

            for post in posts:
                if not self._is_post_fresh(post, reference_now):
                    continue
                if not self._is_relevant_post(post):
                    continue

                # 1. Always attempt zero-cost regex text parsing first
                text_schedule = TelegramTextScheduleParser.parse(post, reference_now=reference_now)
                if text_schedule is not None and text_schedule.date in valid_target_dates:
                    if text_schedule.date not in schedules:
                        schedules[text_schedule.date] = text_schedule
                        last_source_type = DataSourceType.TELEGRAM_TEXT
                        last_source_name = f"@{channel}"
                    if today_str in schedules and tomorrow_str in schedules:
                        break
                    continue

                # 2. Fall back to VisionScheduleParser for image-based schedules
                if self.vision_parser is None:
                    continue
                image_bytes = await self._load_first_image(post)
                if image_bytes is None:
                    continue

                try:
                    outcome = await self.vision_parser.parse_image(
                        image_bytes,
                        message_id=post.message_id,
                        channel=channel,
                        caption=post.text,
                        reference_date=reference_now.date(),
                    )
                except Exception as exc:
                    logger.warning(
                        "VisionScheduleParser error on post {}: {}", post.message_id, exc
                    )
                    continue

                # Ignore non-schedule photos (e.g. promotional banners with 0 confidence & no groups)
                if outcome.result.confidence == 0.0 and not outcome.result.groups:
                    continue

                target_date = outcome.result.date
                if target_date not in valid_target_dates:
                    # If validation failed due to unreadable date, bind to inferred caption date
                    if not outcome.validation.is_valid:
                        target_date = TelegramTextScheduleParser._extract_date(
                            post.text, reference_now
                        )
                    else:
                        continue

                if target_date in schedules:
                    continue

                unverified = not outcome.validation.is_valid
                notes = outcome.result.notes
                if unverified and outcome.validation.errors:
                    validation_note = "; ".join(outcome.validation.errors)
                    notes = f"{notes} | Перевірка: {validation_note}".strip(" |")

                schedules[target_date] = DailySchedule(
                    date=target_date,
                    schedule_type=ScheduleType(outcome.result.schedule_type),
                    groups={} if unverified else outcome.result.groups,
                    source=DataSourceType.TELEGRAM_IMAGE,
                    source_name=f"@{channel}",
                    fetched_at=reference_now,
                    image_path=outcome.image_path,
                    image_url=post.image_urls[0] if post.image_urls else None,
                    image_hash=outcome.image_hash,
                    message_id=post.message_id,
                    confidence=outcome.result.confidence,
                    notes=notes,
                    unverified_image_only=unverified,
                    raw_vision_json=outcome.raw_json,
                )
                last_source_type = DataSourceType.TELEGRAM_IMAGE
                last_source_name = f"@{channel}"

                if today_str in schedules and tomorrow_str in schedules:
                    break

            # Stop scanning lower-priority channels once we have today's schedule
            if today_str in schedules:
                break

        if not schedules:
            detail = "; ".join(errors) if errors else "no fresh schedules found in backup channels"
            raise ProviderError(f"Telegram fallback provider failed: {detail}")

        return ScheduleFetchResult(
            schedules=schedules,
            source=last_source_type,
            source_name=last_source_name or f"@{self.channels[0]}",
            fetched_at=reference_now,
        )

    async def _load_first_image(self, post: ChannelPost) -> bytes | None:
        if post.image_bytes_list:
            return post.image_bytes_list[0]
        if post.image_urls:
            try:
                return await self.reader.download_image(post.image_urls[0])
            except ProviderError as exc:
                logger.warning("Could not download photo for {}: {}", post.message_id, exc)
        return None
