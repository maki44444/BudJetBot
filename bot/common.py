import time
from datetime import date as Date, datetime, timedelta

import pytz

MOSCOW = pytz.timezone("Europe/Moscow")

# Сколько бот ждёт текстового ответа после кнопки («➕ Пополнить» цели,
# «➕ Новая категория» в /sort). Раньше ожидание не кончалось никогда:
# нажал кнопку, передумал — и через час «350» уходило в копилку цели,
# а «350 такси» становилось названием новой категории.
PENDING_TTL_SECONDS = 600


def set_pending(user_data: dict, key: str, value) -> None:
    """Запоминает, что бот ждёт от пользователя текст (с отметкой времени)."""
    user_data[key] = {"value": value, "at": time.monotonic()}


def get_pending(user_data: dict, key: str):
    """Значение ожидания или None, если его нет или оно устарело."""
    item = user_data.get(key)
    if not isinstance(item, dict) or "at" not in item:
        return None
    if time.monotonic() - item["at"] > PENDING_TTL_SECONDS:
        user_data.pop(key, None)
        return None
    return item["value"]


# Именительный падеж: везде стоит «за ноябрь», «на декабрь». Раньше был
# родительный, и бот писал «За ноября 2026 записей нет».
_MONTHS = [
    "январь", "февраль", "март", "апрель", "май", "июнь",
    "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
]


def fmt_amount(value) -> str:
    return f"{float(value):,.0f}".replace(",", " ")


def today_range() -> tuple[datetime, datetime]:
    return day_range(datetime.now(MOSCOW).date())


def day_range(day: Date) -> tuple[datetime, datetime]:
    start = MOSCOW.localize(datetime(day.year, day.month, day.day))
    return start, start + timedelta(days=1)


def parse_date_arg(text: str, past: bool = False) -> Date | None:
    """Разбирает дату в формате DD.MM или DD.MM.YYYY (без года — текущий год).

    past=True — дата без года относится к прошлому: «30.12», набранное
    в январе, это прошедший декабрь, а не декабрь через год. Нужно для записи
    задним числом и /day; у целей (/goal) срок, наоборот, в будущем."""
    parts = text.strip().split(".")
    today = datetime.now(MOSCOW).date()
    try:
        if len(parts) == 2:
            day = Date(today.year, int(parts[1]), int(parts[0]))
            if past and day > today:
                day = Date(today.year - 1, day.month, day.day)
            return day
        if len(parts) == 3:
            year = int(parts[2])
            if year < 100:
                year += 2000
            return Date(year, int(parts[1]), int(parts[0]))
    except ValueError:
        return None
    return None


def month_range() -> tuple[datetime, datetime]:
    now = datetime.now(MOSCOW)
    return month_range_for(now.year, now.month)


def month_range_for(year: int, month: int) -> tuple[datetime, datetime]:
    start = MOSCOW.localize(datetime(year, month, 1))
    if month == 12:
        end = MOSCOW.localize(datetime(year + 1, 1, 1))
    else:
        end = MOSCOW.localize(datetime(year, month + 1, 1))
    return start, end


def prev_month(year: int, month: int) -> tuple[int, int]:
    return (year - 1, 12) if month == 1 else (year, month - 1)


def month_label() -> str:
    now = datetime.now(MOSCOW)
    return month_label_for(now.year, now.month)


def month_label_for(year: int, month: int) -> str:
    return f"{_MONTHS[month - 1]} {year}"
