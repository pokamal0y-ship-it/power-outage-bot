"""Shared async helpers for low-latency inline button responses."""

from __future__ import annotations

import asyncio

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from loguru import logger


async def safe_answer_callback(
    callback: CallbackQuery,
    text: str | None = None,
    *,
    show_alert: bool = False,
) -> None:
    """Answer callback query without aborting handler if Telegram query expired."""
    try:
        await callback.answer(text, show_alert=show_alert)
    except TelegramAPIError as exc:
        logger.debug("Ignoring callback.answer error: {}", exc)


async def safe_edit_text(
    message: Message,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    fallback_send: bool = False,
) -> Message:
    """Edit message text safely, ignoring unchanged-content errors."""
    try:
        edited = await message.edit_text(
            text,
            parse_mode="HTML",
            reply_markup=reply_markup,
        )
        return edited if isinstance(edited, Message) else message
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return message
        if fallback_send:
            logger.debug("edit_text failed ({}); sending fresh message instead", exc)
            return await message.answer(text, parse_mode="HTML", reply_markup=reply_markup)
        raise
    except TelegramAPIError as exc:
        if fallback_send:
            logger.warning("Failed to edit message ({}); sending fresh message", exc)
            return await message.answer(text, parse_mode="HTML", reply_markup=reply_markup)
        raise


async def respond_callback_edit(
    callback: CallbackQuery,
    text: str,
    *,
    answer_text: str | None = None,
    show_alert: bool = False,
    reply_markup: InlineKeyboardMarkup | None = None,
    fallback_send: bool = False,
) -> Message | None:
    """Send callback.answer and edit_text concurrently to cut latency to 1 RTT."""
    if callback.message is None:
        await safe_answer_callback(callback, answer_text, show_alert=show_alert)
        return None
    _, result_msg = await asyncio.gather(
        safe_answer_callback(callback, answer_text, show_alert=show_alert),
        safe_edit_text(
            callback.message,
            text,
            reply_markup=reply_markup,
            fallback_send=fallback_send,
        ),
    )
    return result_msg
