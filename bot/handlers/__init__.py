"""Bot routers registration package."""

from bot.handlers.admin import router as admin_router
from bot.handlers.schedule import router as schedule_router
from bot.handlers.settings import router as settings_router
from bot.handlers.start import router as start_router

__all__ = [
    "admin_router",
    "schedule_router",
    "settings_router",
    "start_router",
]
