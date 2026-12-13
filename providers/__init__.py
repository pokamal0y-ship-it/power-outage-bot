"""Schedule provider interfaces and fallback manager exports."""

from providers.address_lookup import AddressMatch, CityOption, LoeAddressLookupService, StreetOption
from providers.base import ChannelPost, ChannelReader, ProviderError, ScheduleProvider
from providers.fallback import FallbackScheduleManager, ProviderHealthStatus
from providers.telegram_channel import (
    PublicWebTelegramReader,
    TelegramChannelProvider,
    TelegramTextScheduleParser,
    TelethonChannelReader,
)
from providers.website import DtekWebsiteProvider, LoeWebsiteProvider, WebsiteProvider

__all__ = [
    "AddressMatch",
    "ChannelPost",
    "ChannelReader",
    "CityOption",
    "DtekWebsiteProvider",
    "FallbackScheduleManager",
    "LoeAddressLookupService",
    "LoeWebsiteProvider",
    "ProviderError",
    "ProviderHealthStatus",
    "PublicWebTelegramReader",
    "ScheduleProvider",
    "StreetOption",
    "TelegramChannelProvider",
    "TelegramTextScheduleParser",
    "TelethonChannelReader",
    "WebsiteProvider",
]
