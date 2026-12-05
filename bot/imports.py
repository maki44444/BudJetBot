"""
Импорт банковских выписок: пользователь присылает файл → выбирает банк →
парсер (parsers/) разбирает его в список операций → каждая строка проверяется:

  1. хэш строки уже есть в БД  → эта операция импортирована раньше, пропуск
  2. есть ровно одна ручная НЕ сверенная запись с той же суммой в ±1 день
     → помечаем её сверенной выпиской, дубликат не создаём
  3. таких ручных записей несколько → откладываем в очередь, спрашиваем
  4. иначе → новая запись с автокатегоризацией

Дубли между строками самой выписки ловит только хэш (шаг 1). Раньше на шаге 2
кандидатами были и импортированные записи, из-за чего две одинаковые покупки
за день схлопывались в одну и вторая молча терялась.
"""
import asyncio
import logging

from telegram import Update
from telegram.ext import ContextTypes

import ai
import db
import parsers
from parsers.dedup import compute_import_hash
from . import access, autocategorize, common, keyboards

logger = logging.getLogger(__name__)

_FALLBACK_CATEGORY = {"expense": "Другое", "income": "Прочий доход"}


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await access.check_access(update, context):
        return
    doc = update.message.document
    context.user_data["pending_import"] = {"file_id": doc.file_id, "filename": doc.file_name}
    await update.message.reply_text(
        f"Файл «{doc.file_name}» — из какого банка выписка?",
        reply_markup=keyboards.import_bank_keyboard(),
    )


async def handle_bank_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    bank_code = query.data.split(":", 1)[1]
    pending = context.user_data.pop("pending_import", None)
    if not pending:
        await query.edit_message_text("Сессия истекла — пришли файл ещё раз.")
        return
    uid = update.effective_user.id
    settings = await db.get_user_settings(uid)
    parser = parsers.get_parser(bank_code, own_phones=db.parse_own_phones(settings.get("own_phones")))
    if not parser:
        await query.edit_message_text("Банк не распознан.")
        return

    await query.edit_message_text(f"Разбираю файл ({parser.display_name})…")
    try:
        tg_file = await context.bot.get_file(pending["file_id"])
        content = bytes(await tg_file.download_as_bytearray())
        # разбор синхронный и небыстрый (pdfplumber на десятках страниц) —
        # уводим в поток, иначе на это время встаёт весь бот
        parsed = await asyncio.to_thread(parser.parse, content, pending["filename"] or "")
    except NotImplementedError as e:
        await query.message.reply_text(str(e))
        return
    except Exception:
        logger.exception("Не удалось разобрать выписку %s для %s", bank_code, uid)
        await query.message.reply_text(
            "Не получилось разобрать файл — возможно, это не выписка "
            f"{parser.display_name}, либо формат отличается от ожидаемого."
        )
        return

    if not parsed:
        await query.message.reply_text("В файле не нашлось ни одной операции.")
        return

    await _process_batch(query.message, context, uid, bank_code, parser.display_name, parsed, pending["filename"])


async def _categorize(uid: int, row, cats: list[dict], guess_cache: dict) -> tuple[dict | None, bool]:
    """Категория для новой строки выписки и признак «отправить в разбор (/sort)».

    Общая для пакетного импорта и для «➕ Это новая запись» в уточнениях:
    раньше второй путь не ставил признак разбора, и такие записи навсегда
    оседали в «Другом», не попадая в /sort."""
    # Переводы между своими счетами не участвуют ни в одной сводке,
    # поэтому категорию для них не угадываем: на реальных выписках это
    # 261 запрос к ИИ из 682 — впустую и прямиком в лимиты бесплатного API
    # Кэш на время разбора файла: догадки ИИ больше не оседают в памяти
    # категорий, а одно и то же описание в выписке встречается десятки
    # раз — без кэша это лишние запросы и упор в лимиты бесплатного API
    guessed, source = None, ""
    if not row.is_transfer:
        key = ((row.raw_description or "").strip().lower(), row.type)
        if key in guess_cache:
            guessed, source = guess_cache[key]
        else:
            guessed, source = await autocategorize.guess_with_source(
                uid, row.raw_description, row.type, cats
            )
            guess_cache[key] = (guessed, source)
    # «Другое» от ИИ — не ответ, а та же неизвестность: такая запись
    # обязана попасть в разбор, иначе тихо осядет в общей куче.
    # То же «Другое» из памяти — осознанный выбор, его не трогаем
    if guessed and source == "ai" and guessed["name"] == _FALLBACK_CATEGORY[row.type]:
        guessed = None
    category = guessed or await db.find_category_by_name(uid, _FALLBACK_CATEGORY[row.type])
    # категорию не угадали — запись пойдёт в разбор группами (/sort)
    return category, not guessed and not row.is_transfer


async def _prefetch_guesses(uid, new_rows, categories_cache, guess_cache) -> bool:
    """Заранее угадывает категории для всех новых строк выписки — память,
    потом ИИ пачками — и складывает в guess_cache, откуда их берёт _categorize.
    Возвращает True, если ИИ хоть раз не ответил."""
    ai_failed = False
    by_type: dict[str, dict[str, str]] = {}
    for row, _ in new_rows:
        if row.type not in categories_cache:
            categories_cache[row.type] = await db.get_categories(uid, row.type)
        desc = (row.raw_description or "").strip()
        if row.is_transfer or not desc:
            continue
        # ключ кэша — описание в нижнем регистре, как в _categorize
        by_type.setdefault(row.type, {}).setdefault(desc.lower(), desc)
    for type_, keys in by_type.items():
        guesses, failed = await autocategorize.guess_many(
            uid, list(keys.values()), type_, categories_cache[type_]
        )
        ai_failed = ai_failed or failed
        for key, desc in keys.items():
            guess_cache[(key, type_)] = guesses.get(desc, (None, ""))
    return ai_failed


async def _process_batch(message, context, uid, bank_code, bank_label, parsed, filename):
    batch_id = await db.create_import_batch(uid, bank_code, filename)
    categories_cache: dict[str, list[dict]] = {}
    guess_cache: dict[tuple[str, str], tuple[dict | None, str]] = {}
    imported = reconciled = duplicate = transfers = ai_placed = 0
    review_queue = []
    new_rows = []

    # Первый проход — без ИИ: отсеять повторы и сверить с ручными записями.
    # Категории спрашиваются потом одним заходом на все новые строки, пачками:
    # по запросу на строку импорт упирался в лимит провайдера (04.12.2026:
    # 30 запросов в минуту, и 578 групп из выписки Ozon остались без категории).
    for seq, row in enumerate(parsed):
        import_hash = compute_import_hash(
            bank_code, row.occurred_at, row.amount, row.raw_description,
            row.external_id, row.type,
        )
        if await db.import_hash_exists(uid, import_hash):
            duplicate += 1
            continue

        candidates = await db.find_reconcile_candidates(uid, row.type, row.amount, row.occurred_at)

        if len(candidates) == 1:
            await db.reconcile_transaction(
                uid, candidates[0]["id"], bank_code, row.raw_description, import_hash,
            )
            reconciled += 1
        elif len(candidates) > 1:
            review_queue.append({
                "seq": seq, "row": row, "candidates": candidates,
                "bank": bank_code, "batch_id": batch_id, "hash": import_hash,
            })
        else:
            new_rows.append((row, import_hash))

    ai_failed = await _prefetch_guesses(uid, new_rows, categories_cache, guess_cache)

    for row, import_hash in new_rows:
        category, needs_category = await _categorize(
            uid, row, categories_cache[row.type], guess_cache
        )
        tx_id = await db.add_imported_transaction(
            uid, category["id"] if category else None, row.type, row.amount,
            row.raw_description, row.occurred_at, bank_code, row.raw_description,
            batch_id, import_hash, row.is_transfer, needs_category=needs_category,
        )
        if tx_id:
            imported += 1
            if row.is_transfer:
                transfers += 1
            elif not needs_category:
                key = ((row.raw_description or "").strip().lower(), row.type)
                if guess_cache.get(key, (None, ""))[1] == "ai":
                    ai_placed += 1
            # Догадку ИИ в память НЕ пишем. Память — это решения человека;
            # запись туда машинных догадок давала самоподкрепление: одна
            # ошибка закреплялась, копила uses и начинала перетягивать
            # на себя всё похожее (так каршеринг и самокаты уехали
            # в «Продукты» на 51 и 14 записей).
        else:
            duplicate += 1

    await db.finalize_import_batch(
        batch_id, len(parsed), imported, reconciled, duplicate, len(review_queue)
    )

    lines = [f"Импорт из {bank_label} завершён — строк в файле: {len(parsed)}."]
    if imported:
        lines.append(f"✅ Новых записей: {imported}")
    if transfers:
        lines.append(f"🔁 Из них переводов между своими счетами: {transfers} (в тратах не учтены)")
    if reconciled:
        lines.append(f"🔗 Сверено с ручными записями: {reconciled}")
    if duplicate:
        lines.append(f"♻️ Уже было импортировано раньше: {duplicate}")
    if review_queue:
        lines.append(f"❓ Похоже на дубли, нужно уточнить: {len(review_queue)}")
    if ai_placed:
        # ИИ теперь ставит самую вероятную категорию, а не только уверенную —
        # человек должен знать, что часть решений машинная и где их поправить
        lines.append(f"🤖 ИИ сам разложил по категориям: {ai_placed} — "
                     "если где-то ошибся, поправь в истории на сайте")
    groups = await db.count_category_groups(uid)
    if groups:
        lines.append(f"\n🗂 Без категории: {groups} групп — разобрать: /sort")
    if ai.enabled() and (ai_failed or ai.last_error):
        # иначе непонятно, почему «Без категории» вдруг сотни записей
        lines.append("⚠️ ИИ не ответил — категории угаданы только по памяти.")
        if uid == access.ADMIN_ID:
            lines.append(f"Причина: {ai.last_error[:300]}")
    await message.reply_text("\n".join(lines), reply_markup=keyboards.main_keyboard())

    if review_queue:
        context.chat_data["import_review"] = review_queue
        await _present_review_item(message, context)


async def _present_review_item(message, context: ContextTypes.DEFAULT_TYPE):
    queue = context.chat_data.get("import_review") or []
    if not queue:
        context.chat_data.pop("import_review", None)
        return
    item = queue[0]
    row, candidates = item["row"], item["candidates"]
    sign = "+" if row.type == "income" else "-"
    lines = [
        "Не могу понять, добавлять ли эту запись из выписки — похоже, уже есть похожая:",
        f"{sign}{common.fmt_amount(row.amount)}₽ {row.raw_description} "
        f"({row.occurred_at.astimezone(common.MOSCOW).strftime('%d.%m.%Y')})",
        "",
        "Похожие записи у тебя уже есть:",
    ]
    options = []
    for c in candidates:
        day = c["occurred_at"].astimezone(common.MOSCOW).strftime("%d.%m.%Y")
        desc = f" {c['description']}" if c["description"] else ""
        label = f"{day}{desc}"[:60]
        lines.append(f"  • {label}")
        options.append((label, c["id"]))
    await message.reply_text(
        "\n".join(lines),
        reply_markup=keyboards.import_review_keyboard(item["batch_id"], item["seq"], options),
    )


async def handle_review_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    parts = query.data.split(":")
    action, batch_id, seq = parts[0], int(parts[1]), int(parts[2])
    queue = context.chat_data.get("import_review") or []

    # кнопка относится к строке, которая уже обработана: двойное нажатие,
    # тап по старому сообщению или вовсе по прошлому импорту. Без этой проверки
    # решение применилось бы к текущей голове очереди, то есть к чужой строке.
    if not queue or queue[0]["batch_id"] != batch_id or queue[0]["seq"] != seq:
        await query.answer("Эта кнопка уже неактуальна", show_alert=True)
        return
    await query.answer()

    item = queue.pop(0)
    row = item["row"]
    uid = update.effective_user.id

    if action == "impuse":
        tx_id = int(parts[3])
        await db.reconcile_transaction(uid, tx_id, item["bank"], row.raw_description, item["hash"])
        await query.edit_message_text("Сверено с существующей записью.")
    elif action == "impnew":
        categories = await db.get_categories(uid, row.type)
        category, needs_category = await _categorize(uid, row, categories, {})
        new_id = await db.add_imported_transaction(
            uid, category["id"] if category else None, row.type, row.amount,
            row.raw_description, row.occurred_at, item["bank"], row.raw_description,
            item["batch_id"], item["hash"], row.is_transfer, needs_category=needs_category,
        )
        await query.edit_message_text(
            "Добавлено как новая запись." if new_id
            else "Такая операция уже импортирована — ничего не добавил."
        )
    else:  # impskip
        await query.edit_message_text("Пропущено.")

    if queue:
        await _present_review_item(query.message, context)
    else:
        context.chat_data.pop("import_review", None)
