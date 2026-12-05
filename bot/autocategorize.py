"""Общая автокатегоризация: сначала память прошлых выборов пользователя,
потом ИИ (если настроен). Используется быстрым вводом и импортом выписок."""
import ai
import db


async def guess_with_source(
    uid: int, description: str | None, type_: str, categories: list[dict]
) -> tuple[dict | None, str]:
    """Категория плюс откуда она взялась: 'memory', 'ai' или '' если не угадали.

    Источник важен при импорте: «Другое» от ИИ — это не ответ, а та же
    неизвестность, и такую запись надо отправить в разбор. А то же «Другое»
    из памяти — осознанный выбор пользователя, его трогать нельзя."""
    if not description:
        return None, ""
    category = await db.recall_category(uid, description, type_)
    if category is not None:
        return category, "memory"
    if not ai.enabled():
        return None, ""
    guessed_id = await ai.guess_category(description, categories)
    if not guessed_id:
        return None, ""
    return next((c for c in categories if c["id"] == guessed_id), None), "ai"


async def guess(uid: int, description: str | None, type_: str, categories: list[dict]) -> dict | None:
    """Возвращает угаданную категорию или None, если ни память, ни ИИ не дали ответа."""
    category, _ = await guess_with_source(uid, description, type_, categories)
    return category


async def guess_many(
    uid: int, descriptions: list[str], type_: str, categories: list[dict],
    force: bool = False, on_progress=None,
) -> tuple[dict[str, tuple[dict | None, str]], bool]:
    """То же, что guess_with_source, но для многих описаний сразу.

    Память спрашивается по каждому описанию, а всё, что она не знает,
    уходит в ИИ пачками (ai.guess_categories) — так импорт на сотни строк
    укладывается в лимит провайдера. Возвращает ({описание: (категория,
    источник)}, был ли сбой ИИ)."""
    result: dict[str, tuple[dict | None, str]] = {}
    unknown = []
    for desc in dict.fromkeys(d for d in descriptions if d):
        category = await db.recall_category(uid, desc, type_)
        if category is not None:
            result[desc] = (category, "memory")
        else:
            result[desc] = (None, "")
            unknown.append(desc)
    failed = False
    if unknown and ai.enabled():
        guessed, failed = await ai.guess_categories(
            unknown, categories, force=force, on_progress=on_progress,
        )
        by_id = {c["id"]: c for c in categories}
        for desc, cat_id in guessed.items():
            result[desc] = (by_id[cat_id], "ai")
    return result, failed
