"""Emergency/unplanned outage detectors (regional Telegram alerts + local LOE pw_accidents API)."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta
from typing import Any, Sequence

import httpx
from loguru import logger

from models import EmergencyAlert, EmergencyReasonCategory
from providers.base import ChannelPost, ChannelReader, ProviderError

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/ld+json, application/json",
    "Accept-Language": "uk-UA,uk;q=0.9",
}

POWER_CONTEXT_KEYWORDS = (
    "світл",
    "електроенерг",
    "електропостач",
    "знеструмл",
    "відключ",
    "вимкнен",
    "гпв",
    "гав",
    "сгав",
    "укренерго",
    "львівобленерго",
    "енергосистем",
    "енергооб",
    "підстанц",
)

EMERGENCY_TRIGGER_KEYWORDS = (
    "екстрені",
    "екстрених",
    "екстрене",
    "аварійні відключ",
    "аварійних відключ",
    "аварійне відключ",
    "аварійні вимкн",
    "аварійних вимкн",
    "графіки не діють",
    "гпв не діють",
    "скасовано графіки",
    "введено гав",
    "застосовано гав",
    "запроваджено гав",
    "введено сгав",
    "застосовано сгав",
    "спеціальні графіки аварійних",
    "графіки аварійних відключень",
    "раптово зникло світло",
    "частково без світла",
    "залишилися без світла",
    "залишились без світла",
    "знеструмлено",
    "знеструмлені",
    "обрив ліні",
    "аварія на підстанц",
)

CANCELLATION_KEYWORDS = (
    "відмінено аварійн",
    "скасовано аварійн",
    "відмінено екстрені",
    "скасовано екстрені",
    "відмінено гав",
    "скасовано гав",
    "повернулися до графік",
    "повернулись до графік",
    "повертаються до гпв",
    "повертаємось до гпв",
)

ATTACK_KEYWORDS = (
    "масован",
    "ракетн",
    "обстріл",
    "атак",
    "шахед",
    "дрон",
    "бпла",
    "приліт",
    "ворож",
    "пошкодження енергоінфраструктур",
    "пошкодження енергооб",
)

WEATHER_KEYWORDS = (
    "негода",
    "негоди",
    "погодн",
    "бурев",
    "шквальн",
    "порив",
    "вітер",
    "вітру",
    "гроз",
    "блискав",
    "обледен",
    "ожелед",
    "снігопад",
    "обрив",
    "дерево впало",
)

GRID_KEYWORDS = (
    "укренерго",
    "гав",
    "сгав",
    "перевантаж",
    "дефіцит",
    "балансування",
    "енергосистем",
    "екстрені відключ",
    "екстрених відключ",
)

EQUIPMENT_KEYWORDS = (
    "підстанц",
    "трансформат",
    "кабел",
    "інцидент",
    "інцідент",
    "пошкодження мереж",
    "пошкодження ліні",
    "аварія",
    "аварійн",
)

REPAIR_KEYWORDS = (
    "ремонтн",
    "ремонт",
    "технічні роботи",
    "технічне обслуговування",
    "техничне обслуговування",
    "невідкладні роботи",
    "планові роботи",
    "усунення дефект",
    "розчищення траси",
    "для безпеки робіт",
    "обслуговування ктп",
)

REASON_LABELS: dict[EmergencyReasonCategory, str] = {
    EmergencyReasonCategory.MASS_ATTACK: "🚀 Масована атака / обстріл енергоінфраструктури",
    EmergencyReasonCategory.WEATHER: "⛈ Погодні умови / негода (вітер, гроза, обрив ліній)",
    EmergencyReasonCategory.GRID_EMERGENCY: "⚡ Аварійні / екстрені відключення в енергосистемі (ГАВ / Укренерго)",
    EmergencyReasonCategory.EQUIPMENT_FAILURE: "🔧 Аварія на підстанції або пошкодження електромережі",
    EmergencyReasonCategory.PLANNED_REPAIR: "🛠 Невідкладні / ремонтні роботи на лінії",
    EmergencyReasonCategory.UNKNOWN: "⚠️ Раптове / екстрене відключення (причина уточнюється)",
}

BUILDING_SPLIT_RE = re.compile(r"[,;/]+")


def classify_emergency_reason(text: str) -> tuple[EmergencyReasonCategory, str]:
    """Classify the Ukrainian cause of an unplanned outage from alert text or accident comment."""
    lower = text.lower()
    if any(kw in lower for kw in ATTACK_KEYWORDS):
        cat = EmergencyReasonCategory.MASS_ATTACK
    elif any(kw in lower for kw in WEATHER_KEYWORDS):
        cat = EmergencyReasonCategory.WEATHER
    elif any(kw in lower for kw in GRID_KEYWORDS):
        cat = EmergencyReasonCategory.GRID_EMERGENCY
    elif any(kw in lower for kw in REPAIR_KEYWORDS):
        cat = EmergencyReasonCategory.PLANNED_REPAIR
    elif any(kw in lower for kw in EQUIPMENT_KEYWORDS):
        cat = EmergencyReasonCategory.EQUIPMENT_FAILURE
    else:
        cat = EmergencyReasonCategory.UNKNOWN
    return cat, REASON_LABELS[cat]


def _clean_excerpt(text: str, max_len: int = 420) -> str:
    """Remove boilerplate channel footer lines and trim excerpt."""
    lines = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and "підписатися" not in line.lower()
    ]
    joined = "\n".join(lines).strip()
    if len(joined) > max_len:
        return joined[: max_len - 1].rstrip() + "…"
    return joined


def _format_iso_local(raw: str | None) -> str:
    if not raw:
        return ""
    try:
        dt = datetime.fromisoformat(raw)
        return dt.strftime("%H:%M %d.%m.%Y")
    except ValueError:
        return raw


def _building_matches(target_building: str, building_names_field: str) -> bool:
    """Check whether a user's building number appears in LOE accident's buildingNames string."""
    target = target_building.strip().lower().replace(" ", "")
    if not target or not building_names_field:
        return False
    tokens = [
        token.strip().lower().replace(" ", "")
        for token in BUILDING_SPLIT_RE.split(building_names_field)
        if token.strip()
    ]
    return target in tokens


def _is_scheduled_gpv_accident(item: dict[str, Any]) -> bool:
    """Return True if a pw_accidents row is a regular scheduled hourly outage (ГПВ), not an emergency.

    In LOE's API (poweron.loe.lviv.ua):
      switchSubReason == 1 -> Графік аварійних відключень (ГАВ)
      switchSubReason == 2 -> Графік погодинних відключень (ГПВ)
      switchSubReason == 3 -> Спеціальний графік аварійних відключень (СГАВ)
    """
    if item.get("switchSubReason") == 2:
        return True
    koment_lower = str(item.get("koment") or "").strip().lower()
    if "гпв" in koment_lower and not any(
        kw in koment_lower for kw in ("гав", "сгав", "аварійн", "екстрені", "екстрене")
    ):
        return True
    return False


def _build_accident_alert_id(
    *,
    city_id: int,
    street_id: int,
    building_name: str,
    started_at: str,
    reason_category: EmergencyReasonCategory,
    koment: str,
    fallback_date: str,
) -> str:
    """Build a deterministic alert_id independent of LOE's rotating auto-increment row id."""
    norm_building = building_name.strip().lower().replace(" ", "")
    norm_koment = " ".join(koment.strip().lower().split())
    started_key = started_at or fallback_date
    fingerprint_src = "|".join(
        [
            str(city_id),
            str(street_id),
            norm_building,
            started_key,
            reason_category.value,
            norm_koment,
        ]
    )
    digest = hashlib.sha256(fingerprint_src.encode("utf-8")).hexdigest()[:20]
    return f"loe_acc:{digest}"


class TelegramEmergencyDetector:
    """Detects sudden regional emergency outage announcements and causes from Telegram channels."""

    def __init__(
        self,
        channels: Sequence[str],
        reader: ChannelReader,
        *,
        max_age_hours: int = 4,
        posts_per_channel: int = 10,
    ) -> None:
        self.channels = [ch.lstrip("@") for ch in channels]
        self.reader = reader
        self.max_age_hours = max_age_hours
        self.posts_per_channel = posts_per_channel

    def analyze_post(self, post: ChannelPost, now: datetime) -> EmergencyAlert | None:
        """Inspect a single Telegram post and return an EmergencyAlert if it signals an emergency."""
        text = post.text.strip()
        if len(text) < 12:
            return None

        if post.published_at is not None:
            pub = post.published_at
            if pub.tzinfo is None and now.tzinfo is not None:
                pub = pub.replace(tzinfo=now.tzinfo)
            elif pub.tzinfo is not None and now.tzinfo is None:
                pub = pub.replace(tzinfo=None)
            if now - pub > timedelta(hours=self.max_age_hours):
                return None

        lower = text.lower()
        if not any(kw in lower for kw in POWER_CONTEXT_KEYWORDS):
            return None

        is_cancelled = any(kw in lower for kw in CANCELLATION_KEYWORDS)
        is_emergency = is_cancelled or any(kw in lower for kw in EMERGENCY_TRIGGER_KEYWORDS)
        if not is_emergency:
            return None

        reason_cat, reason_label = classify_emergency_reason(text)
        if is_cancelled:
            reason_label = "✅ Аварійні / екстрені відключення скасовано (повернення до ГПВ)"

        started_at = (
            post.published_at.astimezone(now.tzinfo).strftime("%H:%M %d.%m.%Y")
            if (post.published_at and now.tzinfo)
            else ""
        )

        return EmergencyAlert(
            alert_id=f"tg_emg:{post.message_id}",
            scope="regional",
            is_cancelled=is_cancelled,
            reason_category=reason_cat,
            reason_label=reason_label,
            details=_clean_excerpt(text),
            source_name=f"@{post.channel}",
            started_at=started_at,
            detected_at=now,
        )

    async def scan_regional_alerts(self, now: datetime) -> list[EmergencyAlert]:
        """Scan configured channels for recent regional emergency outage announcements."""
        alerts: list[EmergencyAlert] = []
        seen_ids: set[str] = set()

        for channel in self.channels:
            try:
                posts = await self.reader.fetch_recent_posts(channel, limit=self.posts_per_channel)
            except ProviderError as exc:
                logger.debug("Emergency scan could not read @{}: {}", channel, exc)
                continue

            for post in posts:
                alert = self.analyze_post(post, now)
                if alert is not None and alert.alert_id not in seen_ids:
                    seen_ids.add(alert.alert_id)
                    alerts.append(alert)
                    # Stop at the newest emergency alert per channel to avoid flooding old posts
                    break

        return alerts


class LoeAccidentsClient:
    """Queries Lvivoblenergo live accidents API (power-api.loe.lviv.ua/api/pw_accidents)."""

    def __init__(
        self,
        api_base_url: str = "https://power-api.loe.lviv.ua/api",
        *,
        timeout: float = 12.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_base_url = api_base_url.rstrip("/")
        self.timeout = timeout
        self._external_client = client

    async def fetch_address_accidents(
        self,
        *,
        city_id: int,
        street_id: int,
        building_name: str,
        address_label: str,
        now: datetime,
    ) -> list[EmergencyAlert]:
        """Return active unplanned/accident outages affecting a specific address."""
        url = f"{self.api_base_url}/pw_accidents"
        params = {"page": "1", "city.id": str(city_id), "street.id": str(street_id)}

        owns_client = self._external_client is None
        client = self._external_client or httpx.AsyncClient(
            timeout=self.timeout,
            headers=DEFAULT_HEADERS,
        )
        try:
            response = await client.get(url, params=params)
            if response.status_code != 200:
                logger.debug("pw_accidents returned HTTP {} for city={} street={}", response.status_code, city_id, street_id)
                return []
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.debug("pw_accidents lookup failed: {}", exc)
            return []
        finally:
            if owns_client:
                await client.aclose()

        if isinstance(payload, list):
            members = [item for item in payload if isinstance(item, dict)]
        elif isinstance(payload, dict):
            raw_members = payload.get("hydra:member", [])
            members = [item for item in raw_members if isinstance(item, dict)] if isinstance(raw_members, list) else []
        else:
            members = []
        alerts: list[EmergencyAlert] = []
        seen_alert_ids: set[str] = set()
        fallback_date = now.strftime("%d.%m.%Y")
        for item in members:
            if _is_scheduled_gpv_accident(item):
                continue

            building_names = str(item.get("buildingNames") or "")
            if building_name and building_names and not _building_matches(building_name, building_names):
                continue

            koment = str(item.get("koment") or "").strip()
            switch_sub_reason = item.get("switchSubReason")
            type_off = item.get("typeOff")

            if switch_sub_reason in (1, 3):
                reason_cat = EmergencyReasonCategory.GRID_EMERGENCY
                reason_label = REASON_LABELS[reason_cat]
                default_details = (
                    "Застосовано спеціальний графік аварійних відключень (СГАВ)."
                    if switch_sub_reason == 3
                    else "Застосовано графік аварійних відключень (ГАВ)."
                )
            elif type_off == 0:
                reason_cat, reason_label = classify_emergency_reason(koment)
                if reason_cat == EmergencyReasonCategory.UNKNOWN:
                    reason_cat = EmergencyReasonCategory.PLANNED_REPAIR
                    reason_label = REASON_LABELS[reason_cat]
                default_details = "Зафіксовано планові / ремонтні роботи за вашою адресою."
            else:
                reason_cat, reason_label = classify_emergency_reason(koment or "інцидент")
                default_details = "Зафіксовано аварійне знеструмлення за вашою адресою."

            details = f"Коментар оператора: {koment}" if koment else default_details
            started_at = _format_iso_local(item.get("dateEvent"))
            alert_id = _build_accident_alert_id(
                city_id=city_id,
                street_id=street_id,
                building_name=building_name,
                started_at=started_at,
                reason_category=reason_cat,
                koment=koment,
                fallback_date=fallback_date,
            )
            if alert_id in seen_alert_ids:
                continue
            seen_alert_ids.add(alert_id)

            alerts.append(
                EmergencyAlert(
                    alert_id=alert_id,
                    scope="address",
                    is_cancelled=False,
                    reason_category=reason_cat,
                    reason_label=reason_label,
                    details=details,
                    source_name="poweron.loe.lviv.ua (Аварійні відключення)",
                    started_at=started_at,
                    estimated_restore_at=_format_iso_local(item.get("datePlanIn")),
                    address_label=address_label,
                    detected_at=now,
                )
            )
        return alerts
