"""Inline keyboards for the admin dashboard and whitelist access requests."""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from models import UserRecord, UserStatus


def access_request_keyboard(user_id: int) -> InlineKeyboardMarkup:
    """Approve/Reject inline buttons attached to a new user's request card."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Надати доступ",
                    callback_data=f"adm_approve:{user_id}",
                ),
                InlineKeyboardButton(
                    text="❌ Відхилити",
                    callback_data=f"adm_reject:{user_id}",
                ),
            ]
        ]
    )


def admin_main_keyboard(counts: dict[str, int]) -> InlineKeyboardMarkup:
    """Main /admin panel menu keyboard."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"⏳ Очікують ({counts.get('pending', 0)})",
                    callback_data="adm_users:pending",
                ),
                InlineKeyboardButton(
                    text=f"✅ Схвалені ({counts.get('approved', 0)})",
                    callback_data="adm_users:approved",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"🚫 Відкликані ({counts.get('revoked', 0)})",
                    callback_data="adm_users:revoked",
                ),
                InlineKeyboardButton(
                    text=f"❌ Відхилені ({counts.get('rejected', 0)})",
                    callback_data="adm_users:rejected",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="📡 Стан джерел і Vision API",
                    callback_data="adm_health",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔄 Примусова перевірка",
                    callback_data="adm_force_check",
                ),
                InlineKeyboardButton(
                    text="🖼 Останній Vision JSON",
                    callback_data="adm_last_vision",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="📣 Розсилка користувачам",
                    callback_data="adm_broadcast",
                )
            ],
        ]
    )


def admin_user_list_keyboard(
    users: list[UserRecord],
    status: UserStatus,
) -> InlineKeyboardMarkup:
    """Per-user grant/revoke buttons for a filtered status list."""
    rows: list[list[InlineKeyboardButton]] = []
    for user in users[:15]:
        label_name = user.full_name or f"ID {user.user_id}"
        if user.username:
            label_name = f"{label_name} (@{user.username})"
        short = label_name[:28]

        if status == UserStatus.APPROVED:
            if user.is_admin:
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=f"🛡 {short} (адмін)",
                            callback_data="adm_noop",
                        )
                    ]
                )
            else:
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=f"🚫 Відкликати: {short}",
                            callback_data=f"adm_revoke:{user.user_id}",
                        )
                    ]
                )
        elif status == UserStatus.PENDING:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"✅ {short}",
                        callback_data=f"adm_approve:{user.user_id}",
                    ),
                    InlineKeyboardButton(
                        text="❌ Відхилити",
                        callback_data=f"adm_reject:{user.user_id}",
                    ),
                ]
            )
        else:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"✅ Надати доступ: {short}",
                        callback_data=f"adm_approve:{user.user_id}",
                    )
                ]
            )

    rows.append([InlineKeyboardButton(text="⬅️ Назад в адмін-панель", callback_data="adm_home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_back_keyboard() -> InlineKeyboardMarkup:
    """Simple back button to return to the /admin menu."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад в адмін-панель", callback_data="adm_home")]
        ]
    )


def admin_force_check_keyboard() -> InlineKeyboardMarkup:
    """Action buttons shown after a manual force check completes."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Перевірити ще раз", callback_data="adm_force_check")],
            [InlineKeyboardButton(text="⬅️ Назад в адмін-панель", callback_data="adm_home")],
        ]
    )
