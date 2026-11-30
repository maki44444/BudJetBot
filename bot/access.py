import os

from telegram import Update
from telegram.ext import ApplicationHandlerStop, ContextTypes

import db

ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))


async def is_allowed_user(user_id: int) -> bool:
    """Админ из ADMIN_ID или пользователь из whitelist."""
    if ADMIN_ID and user_id == ADMIN_ID:
        return True
    return await db.is_allowed(user_id)


async def check_access(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    await db.ensure_user(user.id, user.username, user.first_name)
    if await is_allowed_user(user.id):
        return True
    await update.message.reply_text("У тебя нет доступа к боту.")
    return False


async def guard_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Проверка доступа для нажатий инлайн-кнопок (группа -1, до всех хендлеров).

    Сообщения и команды проверяет check_access, а кнопки раньше не проверял
    никто: после /revoke под старыми сообщениями можно было и дальше удалять
    записи, менять категории и пополнять цели."""
    if await is_allowed_user(update.effective_user.id):
        return
    await update.callback_query.answer("У тебя нет доступа к боту.", show_alert=True)
    raise ApplicationHandlerStop


async def resolve_uid(arg: str) -> tuple[int | None, str | None]:
    """Принимает @username или числовой ID. Возвращает (user_id, error)."""
    clean = arg.lstrip("@")
    if clean.lstrip("-").isdigit():
        return int(clean), None
    uid = await db.get_user_by_username(clean)
    if uid is None:
        return None, f"Пользователь @{clean} ещё не писал боту. Попроси его написать /start."
    return uid, None
