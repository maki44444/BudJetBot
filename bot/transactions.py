import re
from datetime import datetime
from decimal import Decimal, InvalidOperation

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import ContextTypes

import ai
import db
from . import access, keyboards, common, bank_notify, autocategorize

_LEADING_AMOUNT_RE = re.compile(r"^([+-]?\d+(?:[.,]\d{1,2})?)\s*(.*)$")
_TRAILING_AMOUNT_RE = re.compile(r"^(.+?)\s+([+-]?\d+(?:[.,]\d{1,2})?)$")
_DATE_PREFIX_RE = re.compile(r"^(\d{1,2}\.\d{1,2}(?:\.\d{2,4})?)\s+(.*)$")


def _extract_amount(text: str) -> tuple[str, str] | None:
    """Ищет сумму в сообщении — поддерживает оба порядка: "350 такси" и "такси 350"."""
    match = _LEADING_AMOUNT_RE.match(text)
    if match:
        return match.group(1), match.group(2)
    match = _TRAILING_AMOUNT_RE.match(text)
    if match:
        return match.group(2), match.group(1)
    return None


def _extract_date_prefix(text: str):
    """Ищет дату в начале сообщения (05.07 350 такси — запись задним числом).
    Дату принимаем, только если после неё остаётся распознаваемая сумма —
    иначе "5.07 такси" превратился бы в дату вместо суммы 5.07₽."""
    match = _DATE_PREFIX_RE.match(text)
    if not match:
        return None
    day = common.parse_date_arg(match.group(1), past=True)
    if day is None:
        return None
    rest = match.group(2)
    if not _extract_amount(rest):
        return None
    return day, rest


async def handle_quick_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Пытается распознать сообщение как быстрый ввод траты/дохода — обычный текст
    "350 такси" либо пересланное банковское уведомление. Возвращает True, если распознал."""
    text = (update.message.text or "").strip()

    occurred_date = None
    bank_hit = bank_notify.try_parse(text)
    if bank_hit:
        amount = bank_hit["amount"]
        type_ = bank_hit["type"]
        description = bank_hit["description"]
    else:
        date_prefix = _extract_date_prefix(text)
        if date_prefix:
            occurred_date, text = date_prefix

        extracted = _extract_amount(text)
        if not extracted:
            return False
        raw_amount, description = extracted
        is_income = raw_amount.startswith("+")
        try:
            amount = Decimal(raw_amount.lstrip("+-").replace(",", "."))
        except InvalidOperation:
            return False
        if amount <= 0:
            return False
        type_ = "income" if is_income else "expense"

    uid = update.effective_user.id
    categories = await db.get_categories(uid, type_)
    if not categories:
        await update.message.reply_text(
            "Нет категорий для этого типа. Добавь: /addcategory 🎮 Хобби"
        )
        return True

    pending = {
        "amount": amount,
        "type": type_,
        "description": description.strip() or None,
        "occurred_date": occurred_date,
    }

    # Автокатегоризация: сначала память прошлых выборов, потом ИИ (если настроен)
    if pending["description"] and ai.enabled():
        await update.message.chat.send_action(ChatAction.TYPING)
    category, source = await autocategorize.guess_with_source(
        uid, pending["description"], type_, categories
    )
    if category:
        # Догадку ИИ в память не пишем — там только решения человека, как и
        # при импорте: иначе ошибка ИИ закреплялась бы и тянула похожие записи.
        # Если человек поправит категорию кнопкой 🔁, это запомнится.
        tx_id = await _save_pending(uid, pending, category["id"], remember=source != "ai")
        await update.message.reply_text(
            _saved_text(pending, category),
            reply_markup=await _saved_markup(uid, pending, tx_id, changeable=True),
        )
        return True

    token = _stash_pending(context, pending)
    # тип берём из type_: у пересланного пуша банка is_income не вычисляется,
    # и здесь раньше падало с UnboundLocalError — бот молчал в ответ на пуш
    kind = "доход" if type_ == "income" else "трата"
    date_note = f" за {occurred_date.strftime('%d.%m.%Y')}" if occurred_date else ""
    text = f"{common.fmt_amount(amount)}₽ ({kind}){date_note} — выбери категорию:"
    if pending["description"] and ai.enabled() and ai.last_error:
        # без этой строки отказ ИИ не виден: просто «почему-то» снова кнопки
        text += "\n⚠️ ИИ сейчас не отвечает, поэтому категорию не угадал."
        if uid == access.ADMIN_ID:
            text += f"\nПричина: {ai.last_error[:300]}"
    await update.message.reply_text(
        text, reply_markup=keyboards.category_keyboard(categories, token),
    )
    return True


_MAX_PENDING = 20  # сколько записей без категории помним одновременно


def _stash_pending(context: ContextTypes.DEFAULT_TYPE, pending: dict) -> int:
    """Кладёт запись в ожидание выбора категории и возвращает её номер.

    Ждать может сразу несколько записей: набрал сумму, не выбрал категорию,
    набрал следующую. Раньше ожидание было одно на всех, и кнопка под первым
    сообщением сохраняла вторую сумму с категорией, выбранной для первой."""
    store = context.user_data.setdefault("pending_txs", {})
    token = context.user_data.get("pending_seq", 0) + 1
    context.user_data["pending_seq"] = token
    store[token] = pending
    for old in sorted(store)[:-_MAX_PENDING]:
        del store[old]
    return token


async def _save_pending(uid: int, pending: dict, category_id: int, remember: bool = True) -> int:
    """Пишет транзакцию в БД; remember — запомнить фразу→категорию для будущих угадываний."""
    occurred_date = pending.get("occurred_date")
    if occurred_date:
        occurred_at = common.MOSCOW.localize(
            datetime.combine(occurred_date, datetime.now(common.MOSCOW).time())
        )
    else:
        occurred_at = datetime.now(common.MOSCOW)
    tx_id = await db.add_transaction(
        uid, category_id, pending["type"], pending["amount"], pending["description"], occurred_at,
    )
    if remember and pending["description"]:
        await db.remember_category(uid, pending["description"], category_id)
    return tx_id


def _saved_text(pending: dict, category: dict) -> str:
    sign = "+" if pending["type"] == "income" else "-"
    occurred_date = pending.get("occurred_date")
    date_note = f" ({occurred_date.strftime('%d.%m.%Y')})" if occurred_date else ""
    return f"✅ {sign}{common.fmt_amount(pending['amount'])}₽ — {category['icon']} {category['name']}{date_note}"


async def _saved_markup(uid: int, pending: dict, tx_id: int, changeable: bool):
    rows = []
    if changeable:
        rows.append([InlineKeyboardButton("🔁 Изменить категорию", callback_data=f"chg:{tx_id}")])
    if pending["type"] == "expense":
        settings = await db.get_user_settings(uid)
        if pending["amount"] >= settings["oneoff_threshold"]:
            rows.append([InlineKeyboardButton(
                "⚡ Разовая — не учитывать в прогнозе", callback_data=f"oneoff:{tx_id}",
            )])
    return InlineKeyboardMarkup(rows) if rows else None


def _own_category(category: dict | None, uid: int) -> bool:
    """Категория общая или своя: id из callback_data подделывается,
    и чужая категория не должна попадать в записи пользователя."""
    return bool(category) and category["telegram_id"] in (None, uid)


async def handle_category_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    parts = query.data.split(":")  # cat:<номер записи>:<id категории>
    pending = None
    if len(parts) == 3:
        pending = context.user_data.get("pending_txs", {}).pop(int(parts[1]), None)
    if not pending:
        await query.edit_message_text("Сессия истекла, начни заново — просто напиши сумму.")
        return
    uid = update.effective_user.id
    category = await db.get_category(int(parts[2]))
    if not _own_category(category, uid):
        await query.edit_message_text("Категория не найдена.")
        return
    tx_id = await _save_pending(uid, pending, category["id"])
    await query.edit_message_text(
        _saved_text(pending, category),
        reply_markup=await _saved_markup(uid, pending, tx_id, changeable=False),
    )


async def handle_change_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Кнопка «Изменить категорию» под автоматически сохранённой записью."""
    query = update.callback_query
    await query.answer()
    tx_id = int(query.data.split(":", 1)[1])
    uid = update.effective_user.id
    tx = await db.get_transaction(uid, tx_id)
    if not tx:
        await query.edit_message_text("Запись не найдена — возможно, удалена.")
        return
    categories = await db.get_categories(uid, tx["type"])
    await query.edit_message_reply_markup(keyboards.change_category_keyboard(categories, tx_id))


async def handle_change_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    _, tx_id, category_id = query.data.split(":")
    tx_id, category_id = int(tx_id), int(category_id)
    uid = update.effective_user.id
    tx = await db.get_transaction(uid, tx_id)
    category = await db.get_category(category_id)
    if not tx or not _own_category(category, uid):
        await query.edit_message_text("Запись или категория не найдена.")
        return
    await db.update_transaction_category(uid, tx_id, category_id)
    # исправление — самый ценный сигнал для памяти: запоминаем сразу
    if tx["description"]:
        await db.remember_category(uid, tx["description"], category_id)
    sign = "+" if tx["type"] == "income" else "-"
    text = f"✅ {sign}{common.fmt_amount(tx['amount'])}₽ — {category['icon']} {category['name']}"

    # То же описание могло разъехаться по разным категориям (ИИ угадывал
    # по-разному) — предлагаем поправить всё разом, а не по одной записи
    same, same_total = await db.count_same_description(
        uid, tx["description"] or "", tx["type"], category_id
    )
    if same:
        await query.edit_message_text(
            f"{text}\n\nЕщё {same} записей «{tx['description']}» "
            f"на {common.fmt_amount(same_total)}₽ лежат в других категориях.",
            reply_markup=keyboards.apply_to_same_keyboard(tx_id, category_id),
        )
        return
    await query.edit_message_text(text)


async def handle_apply_same(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«Исправить все такие» — одна категория всем записям с этим описанием."""
    query = update.callback_query
    await query.answer()
    _, tx_id, category_id = query.data.split(":")
    uid = update.effective_user.id
    tx = await db.get_transaction(uid, int(tx_id))
    category = await db.get_category(int(category_id))
    if not tx or not _own_category(category, uid):
        await query.edit_message_text("Запись или категория не найдена.")
        return
    count, total = await db.apply_category_to_description(
        uid, tx["description"] or "", tx["type"], int(category_id)
    )
    await query.edit_message_text(
        f"✅ «{tx['description']}» → {category['icon']} {category['name']}\n"
        f"Исправлено записей: {count} на {common.fmt_amount(total)}₽"
    )


async def _reply_day(update: Update, uid: int, day, label: str):
    start, end = common.day_range(day)
    txs = await db.get_transactions_between(uid, start, end)
    if not txs:
        await update.message.reply_text(
            f"{label}: трат и доходов не было.", reply_markup=keyboards.main_keyboard()
        )
        return
    lines = [f"{label}:"]
    total_expense = Decimal(0)
    total_income = Decimal(0)
    transfers = 0
    for t in txs:
        icon = t["category_icon"] or "💰"
        name = t["category_name"] or "Без категории"
        sign = "+" if t["type"] == "income" else "-"
        desc = f" ({t['description']})" if t["description"] else ""
        if t["is_transfer"]:
            # перевод между своими счетами: виден, но в итоги дня не идёт —
            # как и везде (месяц, лимиты, сайт); раньше он раздувал «Расходы»
            transfers += 1
            lines.append(f"  {sign}{common.fmt_amount(t['amount'])}₽ 🔁 перевод себе{desc}")
            continue
        lines.append(f"  {sign}{common.fmt_amount(t['amount'])}₽ {icon} {name}{desc}")
        if t["type"] == "income":
            total_income += t["amount"]
        else:
            total_expense += t["amount"]
    lines.append(f"\nРасходы: {common.fmt_amount(total_expense)}₽")
    if total_income:
        lines.append(f"Доходы: {common.fmt_amount(total_income)}₽")
    if transfers:
        lines.append("🔁 Переводы между своими счетами в итоги не входят.")
    lines.append("\nНажми на запись, чтобы удалить её:")
    await update.message.reply_text(
        "\n".join(lines),
        reply_markup=keyboards.day_delete_keyboard(txs, common.fmt_amount),
    )


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await access.check_access(update, context):
        return
    today = datetime.now(common.MOSCOW).date()
    await _reply_day(update, update.effective_user.id, today, "Сегодня")


async def cmd_day(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await access.check_access(update, context):
        return
    if not context.args:
        await update.message.reply_text("Использование: /day 05.07 или /day 05.07.2026")
        return
    day = common.parse_date_arg(context.args[0], past=True)
    if day is None:
        await update.message.reply_text("Не понял дату. Формат: DD.MM или DD.MM.YYYY")
        return
    await _reply_day(update, update.effective_user.id, day, day.strftime("%d.%m.%Y"))


async def cmd_month(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await access.check_access(update, context):
        return
    uid = update.effective_user.id
    start, end = common.month_range()
    breakdown = await db.get_category_breakdown(uid, start, end, "expense")
    income = await db.get_category_breakdown(uid, start, end, "income")

    lines = [f"Расходы за {common.month_label()}:"]
    total = Decimal(0)
    if not breakdown:
        lines.append("  пока пусто")
    for row in breakdown:
        lines.append(f"  {row['icon']} {row['name']} — {common.fmt_amount(row['total'])}₽")
        total += row["total"]
    lines.append(f"\nИтого расходов: {common.fmt_amount(total)}₽")
    if income:
        total_income = sum((row["total"] for row in income), Decimal(0))
        lines.append(f"Доходы: {common.fmt_amount(total_income)}₽")

    progress = await db.get_budget_progress(uid, start, end)
    if progress:
        lines.append("\nЛимиты:")
        for p in progress:
            pct = int(p["spent"] / p["budget"] * 100) if p["budget"] else 0
            marker = "🔴" if pct >= 100 else "🟡" if pct >= 80 else "🟢"
            lines.append(
                f"  {marker} {p['icon']} {p['name']}: "
                f"{common.fmt_amount(p['spent'])} / {common.fmt_amount(p['budget'])}₽ ({pct}%)"
            )
    await update.message.reply_text(
        "\n".join(lines),
        reply_markup=keyboards.site_keyboard() or keyboards.main_keyboard(),
    )


async def cmd_undo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await access.check_access(update, context):
        return
    uid = update.effective_user.id
    tx = await db.get_last_manual_transaction(uid)
    if not tx:
        await update.message.reply_text(
            "Нечего отменять — ручных записей нет.", reply_markup=keyboards.main_keyboard()
        )
        return
    category = await db.get_category(tx["category_id"]) if tx["category_id"] else None
    label = f"{category['icon']} {category['name']}" if category else "без категории"
    sign = "+" if tx["type"] == "income" else "-"
    desc = f" ({tx['description']})" if tx["description"] else ""
    await update.message.reply_text(
        f"Удалить последнюю запись: {sign}{common.fmt_amount(tx['amount'])}₽ — {label}{desc}?",
        reply_markup=keyboards.confirm_keyboard(f"undo:{tx['id']}"),
    )


async def handle_delete_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    tx_id = int(query.data.split(":", 1)[1])
    uid = update.effective_user.id
    tx = await db.get_transaction(uid, tx_id)
    if not tx:
        await query.message.reply_text("Запись не найдена — возможно, уже удалена.")
        return
    label = f"{tx['category_icon']} {tx['category_name']}" if tx["category_name"] else "без категории"
    sign = "+" if tx["type"] == "income" else "-"
    desc = f" ({tx['description']})" if tx["description"] else ""
    day = tx["occurred_at"].astimezone(common.MOSCOW).strftime("%d.%m.%Y")
    await query.message.reply_text(
        f"Удалить запись за {day}: {sign}{common.fmt_amount(tx['amount'])}₽ — {label}{desc}?",
        reply_markup=keyboards.confirm_keyboard(f"undo:{tx['id']}"),
    )


async def handle_undo_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    tx_id = int(query.data.split(":", 1)[1])
    uid = update.effective_user.id
    deleted = await db.delete_transaction(uid, tx_id)
    await query.edit_message_text("Запись удалена." if deleted else "Уже удалено или не найдено.")


async def handle_oneoff(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    tx_id = int(query.data.split(":", 1)[1])
    uid = update.effective_user.id
    marked = await db.set_transaction_oneoff(uid, tx_id, True)
    if not marked:
        await query.edit_message_text(query.message.text + "\nЗапись не найдена — возможно, удалена.")
        return
    await query.edit_message_text(
        query.message.text + "\n⚡ Помечена как разовая — не учитывается в прогнозе"
    )


async def handle_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await query.edit_message_text("Отменено.")
