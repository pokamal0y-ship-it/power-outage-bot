"""Interactive address-to-group lookup service powered by api.loe.lviv.ua."""

from __future__ import annotations

import time
from dataclasses import dataclass

import httpx
from loguru import logger

from models import VALID_GROUPS

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/ld+json, application/json",
    "Accept-Language": "uk-UA,uk;q=0.9",
}


@dataclass(slots=True)
class CityOption:
    """City/settlement option returned by Lvivoblenergo API."""

    city_id: int
    name: str
    otg_name: str = ""


@dataclass(slots=True)
class StreetOption:
    """Street option within a city returned by Lvivoblenergo API."""

    street_id: int
    name: str


@dataclass(slots=True)
class AddressMatch:
    """Resolved outage group for a physical address."""

    group_id: str
    address_label: str


def normalize_cherg_gpv(raw_value: str | int | None) -> str | None:
    """Convert LOE chergGpv codes like '21' or '2.1' into canonical group IDs ('2.1')."""
    if raw_value is None:
        return None
    text = str(raw_value).strip()
    if text in VALID_GROUPS:
        return text
    if len(text) == 2 and text.isdigit():
        candidate = f"{text[0]}.{text[1]}"
        if candidate in VALID_GROUPS:
            return candidate
    return None


class LoeAddressLookupService:
    """Searches cities, streets, and buildings on api.loe.lviv.ua to detect a user's group."""

    def __init__(
        self,
        api_base_url: str = "https://power-api.loe.lviv.ua/api",
        *,
        timeout: float = 15.0,
        cache_ttl_seconds: int = 3600,
    ) -> None:
        self.api_base_url = api_base_url.rstrip("/")
        self.timeout = timeout
        self.cache_ttl_seconds = cache_ttl_seconds
        self._cities_cache: list[CityOption] = []
        self._cities_cached_at: float = 0.0

    async def _get_json(self, path: str, params: dict[str, str | int] | None = None) -> dict | list:
        url = f"{self.api_base_url}/{path.lstrip('/')}"
        async with httpx.AsyncClient(timeout=self.timeout, headers=DEFAULT_HEADERS) as client:
            response = await client.get(url, params=params)
            response.raise_for_status()
            return response.json()

    @staticmethod
    def _extract_members(payload: dict | list) -> list[dict]:
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        if isinstance(payload, dict):
            raw = payload.get("hydra:member", [])
            return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []
        return []

    async def _load_all_cities(self) -> list[CityOption]:
        now = time.monotonic()
        if self._cities_cache and (now - self._cities_cached_at) < self.cache_ttl_seconds:
            return self._cities_cache

        payload = await self._get_json("pw_cities", params={"pagination": "false"})
        members = self._extract_members(payload)
        cities: list[CityOption] = []
        for item in members:
            city_id = item.get("id")
            name = str(item.get("name") or "").strip()
            otg = item.get("otg") or {}
            otg_name = str(otg.get("name") or "").strip() if isinstance(otg, dict) else ""
            if city_id is not None and name:
                cities.append(CityOption(city_id=int(city_id), name=name, otg_name=otg_name))

        self._cities_cache = cities
        self._cities_cached_at = now
        logger.debug("Loaded {} cities from Lvivoblenergo API", len(cities))
        return cities

    async def search_cities(self, query: str, limit: int = 8) -> list[CityOption]:
        """Search cities by substring (prioritizing exact and prefix matches)."""
        cleaned = query.strip().lower()
        if not cleaned:
            return []
        cities = await self._load_all_cities()
        exact: list[CityOption] = []
        prefix: list[CityOption] = []
        contains: list[CityOption] = []
        for city in cities:
            lower_name = city.name.lower()
            if lower_name == cleaned:
                exact.append(city)
            elif lower_name.startswith(cleaned):
                prefix.append(city)
            elif cleaned in lower_name:
                contains.append(city)
        return (exact + prefix + contains)[:limit]

    async def search_streets(self, city_id: int, query: str, limit: int = 8) -> list[StreetOption]:
        """Search streets in a given city by substring."""
        cleaned = query.strip().lower()
        if not cleaned:
            return []
        payload = await self._get_json(
            "pw_streets",
            params={"pagination": "false", "city.id": city_id},
        )
        members = self._extract_members(payload)
        exact: list[StreetOption] = []
        prefix: list[StreetOption] = []
        contains: list[StreetOption] = []
        for item in members:
            street_id = item.get("id")
            name = str(item.get("name") or "").strip()
            if street_id is None or not name:
                continue
            option = StreetOption(street_id=int(street_id), name=name)
            lower_name = name.lower()
            if lower_name == cleaned:
                exact.append(option)
            elif lower_name.startswith(cleaned):
                prefix.append(option)
            elif cleaned in lower_name:
                contains.append(option)
        return (exact + prefix + contains)[:limit]

    async def lookup_group(
        self,
        city_id: int,
        city_name: str,
        street_id: int,
        street_name: str,
        building_name: str,
    ) -> AddressMatch | None:
        """Resolve the outage group for a specific city, street, and building number."""
        building = building_name.strip()
        payload = await self._get_json(
            "pw_accounts",
            params={
                "pagination": "false",
                "city.id": city_id,
                "street.id": street_id,
                "building.name": building,
            },
        )
        members = self._extract_members(payload)
        for item in members:
            group_id = normalize_cherg_gpv(item.get("chergGpv"))
            if group_id:
                return AddressMatch(
                    group_id=group_id,
                    address_label=f"{city_name}, {street_name}, {building}",
                )
        return None
