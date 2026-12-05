"""
Клиент к LLM через OpenAI-совместимый API. По умолчанию — OpenRouter,
где есть бесплатные модели. Провайдер и модель меняются переменными
окружения: AI_API_KEY, AI_BASE_URL, AI_MODEL.

AI_MODEL можно задать списком через запятую: если модель не ответила
(пропала у провайдера, упёрлась в лимит, не успела), запрос уходит следующей.
Бесплатные модели OpenRouter периодически исчезают — так пропала
meta-llama/llama-3.3-70b-instruct:free, стоявшая здесь по умолчанию (её нет
в списке моделей на 01.12.2026), а сбой ИИ был тихим, и этого никто не видел.
Поэтому последней по умолчанию стоит openrouter/free — роутер самого
OpenRouter, который сам выбирает из живых бесплатных моделей.

Без AI_API_KEY ИИ-функции выключены. Сбой при включённом ИИ тихим не бывает:
он пишется в лог как ERROR, а текст ошибки лежит в last_error — бот показывает
его в /review, при вводе трат и в итогах импорта. При старте check_models()
сверяет AI_MODEL со списком моделей провайдера.
"""
import asyncio
import logging
import os
import re
import time

import httpx

logger = logging.getLogger(__name__)

DEFAULT_MODELS = "google/gemma-4-31b-it:free,openrouter/free"

AI_API_KEY = os.environ.get("AI_API_KEY", "")
AI_BASE_URL = os.environ.get("AI_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/")
AI_MODEL = os.environ.get("AI_MODEL", "").strip() or DEFAULT_MODELS
AI_MODELS = [m.strip() for m in AI_MODEL.split(",") if m.strip()] or DEFAULT_MODELS.split(",")

# После сбоя всех моделей ИИ какое-то время не дёргаем: иначе импорт выписки
# на сотни строк ждал бы отказа или таймаута на каждой строке.
COOLDOWN_SECONDS = 120

last_error: str | None = None
"""Почему ИИ не ответил в последний раз; None — последний запрос прошёл."""
_down_until = 0.0

# Ответ 429 «упёрлись в лимит запросов в минуту» — не поломка, а просьба
# подождать. Пакетные вызовы (импорт, разбор группами) ждут и повторяют,
# сколько позволит их wait_on_limit; быстрый ввод не ждёт — человеку
# важнее мгновенный ответ, а категорию можно выбрать кнопкой.
# Так было 04.12.2026: импорт Ozon слал по запросу на строку, провайдер
# с лимитом 30 RPM отказал на 31-м, и 578 групп остались без категории.
RATE_LIMIT_WAIT_DEFAULT = 20.0
RATE_LIMIT_WAIT_MAX = 60.0

# Сколько описаний отдаём модели за один запрос в guess_categories.
# 40 — компромисс: запросов в десятки раз меньше, а ответ (строка «номер: id»
# на описание) ещё не упирается в max_tokens и не путает нумерацию.
BATCH_SIZE = 40
# Сколько пачек спрашиваем одновременно. 4 — заметно быстрее, чем по одной,
# и далеко от лимита бесплатных тарифов (20–30 запросов в минуту): ответ на
# пачку и так идёт десятки секунд. 429 всё равно обрабатывает _chat.
PARALLEL_BATCHES = 4

# Рассуждающие модели иногда пишут ход мысли прямо в ответ
_THINK_RE = re.compile(r"<think>.*?(?:</think>|$)", re.DOTALL | re.IGNORECASE)


def enabled() -> bool:
    return bool(AI_API_KEY)


def _error_text(resp: httpx.Response) -> str:
    """Короткая причина отказа из ответа провайдера — её покажем человеку."""
    try:
        message = resp.json()["error"]["message"]
    except (ValueError, KeyError, TypeError):
        message = resp.text
    return f"HTTP {resp.status_code}: {str(message).strip()[:200]}"


def _retry_after(resp: httpx.Response) -> float:
    """Сколько секунд просит подождать провайдер (заголовок retry-after)."""
    try:
        seconds = float(resp.headers.get("retry-after", ""))
    except ValueError:
        return RATE_LIMIT_WAIT_DEFAULT
    return min(max(seconds, 1.0), RATE_LIMIT_WAIT_MAX)


async def _chat(
    messages: list[dict], max_tokens: int = 400, timeout: float = 20.0, force: bool = False,
    wait_on_limit: float = 0.0,
) -> str | None:
    """Запрос к моделям из AI_MODEL по очереди. None — ни одна не ответила;
    причина в last_error, вызывающий код делает fallback.
    force=True — спросить даже во время паузы после сбоя (явная просьба человека).
    wait_on_limit — сколько секунд в сумме можно ждать, если все модели
    ответили 429 (лимит запросов в минуту), и потом повторить запрос."""
    global last_error, _down_until
    if not AI_API_KEY:
        return None
    if not force and time.monotonic() < _down_until:
        return None

    while True:
        content, errors, wait = await _try_models(messages, max_tokens, timeout)
        if content is not None:
            if last_error:
                logger.info("ИИ снова отвечает")
            last_error, _down_until = None, 0.0
            return content
        # повторяем только когда упёрлись в лимит ВСЕ модели — иначе это
        # настоящая поломка, и ждать её бессмысленно
        if wait is None or wait > wait_on_limit:
            break
        logger.warning("ИИ: лимит запросов, жду %.0f с и повторяю", wait)
        await asyncio.sleep(wait)
        wait_on_limit -= wait

    last_error = "; ".join(errors)
    _down_until = time.monotonic() + COOLDOWN_SECONDS
    logger.error("ИИ не ответил ни одной моделью: %s", last_error)
    return None


async def _try_models(
    messages: list[dict], max_tokens: int, timeout: float,
) -> tuple[str | None, list[str], float | None]:
    """Один проход по моделям. Возвращает (ответ, ошибки, пауза):
    пауза не None, только если каждая модель ответила 429 — тогда это
    сколько секунд просит подождать провайдер."""
    errors = []
    waits: list[float] = []
    all_limited = True
    async with httpx.AsyncClient(timeout=timeout) as client:
        for model in AI_MODELS:
            try:
                resp = await client.post(
                    f"{AI_BASE_URL}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {AI_API_KEY}",
                        "X-Title": "budget_bot",
                    },
                    json={
                        "model": model,
                        "messages": messages,
                        "max_tokens": max_tokens,
                        "temperature": 0,
                    },
                )
            except httpx.HTTPError as e:
                # у таймаута str(e) пустой — имя класса понятнее
                errors.append(f"{model}: {type(e).__name__} {e}".strip())
                all_limited = False
                continue
            if resp.status_code != 200:
                errors.append(f"{model}: {_error_text(resp)}")
                if resp.status_code == 429:
                    waits.append(_retry_after(resp))
                else:
                    all_limited = False
                continue
            all_limited = False
            try:
                choice = resp.json()["choices"][0]
                content = _THINK_RE.sub("", choice["message"].get("content") or "").strip()
            except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                errors.append(f"{model}: непонятный ответ {resp.text[:200]}")
                continue
            if not content:
                errors.append(f"{model}: пустой ответ (finish_reason={choice.get('finish_reason')})")
                continue
            return content, errors, None
    return None, errors, (min(waits) if all_limited and waits else None)


async def check_models() -> str | None:
    """Есть ли модели из AI_MODEL у провайдера — проверка при старте.

    Возвращает текст для админа, если какой-то модели нет, иначе None.
    Если список моделей получить не удалось, тревогу не поднимаем
    (только строка в лог): не у всех провайдеров есть /models."""
    if not AI_API_KEY:
        return None
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(
                f"{AI_BASE_URL}/models",
                headers={"Authorization": f"Bearer {AI_API_KEY}"},
            )
        resp.raise_for_status()
        available = {m.get("id") for m in resp.json().get("data", [])}
    except Exception as e:
        logger.warning("Не удалось проверить список моделей ИИ: %s", e)
        return None
    if not available:
        return None

    missing = [m for m in AI_MODELS if m not in available]
    if not missing:
        logger.info("ИИ: модели на месте — %s", ", ".join(AI_MODELS))
        return None
    alive = [m for m in AI_MODELS if m in available]
    if alive:
        text = (
            f"ИИ: модели {', '.join(missing)} больше нет у провайдера, "
            f"бот работает через {alive[0]}. Убери пропавшую из AI_MODEL в Railway."
        )
        logger.warning(text)
    else:
        text = (
            f"ИИ не работает: моделей {', '.join(missing)} нет у провайдера. "
            "Автокатегоризация и /review отключены, пока не поменяешь AI_MODEL "
            "в Railway — например, на openrouter/free (живые бесплатные модели: "
            "openrouter.ai/models?max_price=0)"
        )
        logger.error(text)
    return text


async def guess_category(description: str, categories: list[dict]) -> int | None:
    """Угадывает категорию траты/дохода по описанию. Возвращает id категории или None."""
    listing = "\n".join(f"{c['id']} — {c['name']}" for c in categories)
    answer = await _chat(
        [
            {"role": "system", "content": (
                "Ты определяешь категорию личной траты или дохода по короткому описанию. "
                "Отвечай ТОЛЬКО числом — id категории из списка. "
                "Если уверенно определить нельзя, ответь 0."
            )},
            {"role": "user", "content": f"Категории:\n{listing}\n\nОписание: «{description}»"},
        ],
        # с запасом: рассуждающая модель тратит токены на ход мысли,
        # и прежних 10 ей не хватило бы даже на сам ответ
        max_tokens=400,
        timeout=10.0,
    )
    if not answer:
        return None
    match = re.search(r"\d+", answer)
    if not match:
        return None
    cat_id = int(match.group())
    return cat_id if any(c["id"] == cat_id for c in categories) else None


_LINE_RE = re.compile(r"(\d+)\s*[:=\-—–.)]\s*(\d+)")


async def guess_categories(
    descriptions: list[str], categories: list[dict], wait_on_limit: float = 90.0,
    force: bool = False, on_progress=None,
) -> tuple[dict[str, int], bool]:
    """Категории сразу для многих описаний — пачками по BATCH_SIZE.

    Нужна импорту и разбору группами: по запросу на описание сотни строк
    выписки упираются в лимит провайдера (у бесплатных тарифов 20–30
    запросов в минуту). Возвращает ({описание: id категории}, был ли сбой):
    описание, по которому ИИ ответил 0, в словарь не попадает.

    ИИ просим ставить самую вероятную категорию, а не только уверенную
    (05.12.2026): с «0 при сомнении» после импорта в /sort оставались сотни
    групп, и перебирать их руками было хуже, чем поправить редкую ошибку
    в истории на сайте. «Не знаю» — только для описаний без зацепок.

    Пачки идут параллельно, до PARALLEL_BATCHES одновременно (05.12.2026):
    по очереди каждая ждала ответа рассуждающей модели до полутора минут,
    и разбор ~600 групп растягивался на десяток минут.
    on_progress(готово, всего) — асинхронный колбэк после каждой пачки.
    force=True — явная просьба человека (кнопка в /sort): первая волна пачек
    спрашивается даже во время паузы после сбоя."""
    result: dict[str, int] = {}
    valid = {c["id"] for c in categories}
    listing = "\n".join(f"{c['id']} — {c['name']}" for c in categories)
    chunks = [descriptions[i:i + BATCH_SIZE] for i in range(0, len(descriptions), BATCH_SIZE)]
    semaphore = asyncio.Semaphore(PARALLEL_BATCHES)
    failed = False
    done = 0

    async def one(index: int, chunk: list[str]):
        nonlocal failed, done
        numbered = "\n".join(f"{i}. {d}" for i, d in enumerate(chunk, 1))
        async with semaphore:
            answer = await _chat(
                [
                    {"role": "system", "content": (
                        "Ты определяешь категории личных трат или доходов по описаниям "
                        "операций из банковской выписки. На каждое описание ответь одной "
                        "строкой вида «номер: id», где id — категория из списка. "
                        "Выбирай самую вероятную категорию, даже если не уверен полностью: "
                        "по названию магазина, сервиса или типу операции почти всегда "
                        "можно догадаться (каршеринг и такси — транспорт, маркетплейсы — "
                        "покупки и т.п.). Ставь 0 только когда по описанию понять "
                        "невозможно в принципе — например, перевод человеку, где есть "
                        "лишь имя. Ничего кроме этих строк."
                    )},
                    {"role": "user", "content": f"Категории:\n{listing}\n\nОписания:\n{numbered}"},
                ],
                # ~10 токенов на строку ответа плюс запас на ход мысли
                max_tokens=600 + 15 * len(chunk),
                timeout=90.0,
                wait_on_limit=wait_on_limit,
                force=force and index < PARALLEL_BATCHES,
            )
        if answer is None:
            failed = True
        else:
            for line in answer.splitlines():
                m = _LINE_RE.search(line)
                if not m:
                    continue
                idx, cat_id = int(m.group(1)), int(m.group(2))
                if 1 <= idx <= len(chunk) and cat_id in valid:
                    result.setdefault(chunk[idx - 1], cat_id)
        done += 1
        if on_progress:
            try:
                await on_progress(done, len(chunks))
            except Exception:
                logger.warning("Не удалось показать прогресс разбора", exc_info=True)

    await asyncio.gather(*(one(i, c) for i, c in enumerate(chunks)))
    return result, failed


async def monthly_review(period_label: str, data: str) -> str | None:
    """Короткий человеческий разбор месяца по подготовленным агрегатам из БД."""
    return await _chat(
        [
            {"role": "system", "content": (
                "Ты — аналитик личного бюджета. По данным ниже напиши короткий разбор: "
                "3–5 наблюдений, каждое в одну-две фразы и с конкретными цифрами из данных. "
                "Пиши по-русски, дружелюбно и по делу. Не выдумывай цифры, которых нет в данных. "
                "Никаких общих финансовых советов («ведите бюджет», «откладывайте 10%»). "
                "Без Markdown-разметки — простой текст, каждое наблюдение с новой строки, можно эмодзи."
            )},
            {"role": "user", "content": f"Данные за {period_label}:\n\n{data}"},
        ],
        # русский текст «дорогой» по токенам: 600 впритык на пять наблюдений,
        # а рассуждающей модели не хватило бы и на одно
        max_tokens=1200,
        timeout=30.0,
        force=True,
    )
