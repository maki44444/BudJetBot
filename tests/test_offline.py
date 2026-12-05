r"""
Офлайн-проверка бота: без сети, без PostgreSQL и без Telegram.
БД, Telegram и ИИ подменяются заглушками; каждый сценарий — место, где
раньше был баг (ревью 01.12.2026). Запуск из корня проекта:

  .venv\Scripts\python.exe -X utf8 tests\test_offline.py
  .venv\Scripts\python.exe -X utf8 tests\check_py311.py

SQL здесь не исполняется — запросы к PostgreSQL проверяются только на живой базе.
"""
import asyncio
import json
import os
import sys
import traceback
import types
from datetime import date, datetime, timedelta
from decimal import Decimal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from cryptography.fernet import Fernet  # noqa: E402

ADMIN = 111
os.environ.update({
    "BOT_TOKEN": "123456:TEST-TOKEN",
    "ADMIN_ID": str(ADMIN),
    "ENCRYPTION_KEY": Fernet.generate_key().decode(),
    "AI_API_KEY": "test-key",
    "SITE_URL": "",
    "BOT_USERNAME": "test_bot",
})
os.environ.pop("AI_MODEL", None)

import httpx  # noqa: E402
import pytz  # noqa: E402
from telegram.ext import ApplicationHandlerStop, CallbackQueryHandler  # noqa: E402

import ai  # noqa: E402
import api  # noqa: E402
import auth  # noqa: E402
import db  # noqa: E402
import smartlimits  # noqa: E402
import bot  # noqa: E402
from bot import (  # noqa: E402
    access, ai_review, common, goals, imports as bimports, limit_alerts, limits,
    reminders, sorting, transactions,
)
from parsers.base import ParsedTransaction  # noqa: E402
import main  # noqa: E402,F401  — импорт точки входа тоже должен проходить

MOSCOW = pytz.timezone("Europe/Moscow")

# ── инфраструктура ────────────────────────────────────────────────────────────

TESTS = []
_patches = []


def test(fn):
    TESTS.append(fn)
    return fn


def patch(obj, name, value):
    _patches.append((obj, name, getattr(obj, name)))
    setattr(obj, name, value)


def unpatch_all():
    while _patches:
        obj, name, value = _patches.pop()
        setattr(obj, name, value)


class Calls:
    """Асинхронная заглушка, которая запоминает вызовы."""
    def __init__(self, ret=None):
        self.args = []
        self.ret = ret

    async def __call__(self, *a, **k):
        self.args.append((a, k))
        return self.ret(*a, **k) if callable(self.ret) else self.ret


class FakeMessage:
    def __init__(self, text=""):
        self.text = text
        self.replies = []

        async def send_action(*a, **k):
            pass
        self.chat = types.SimpleNamespace(send_action=send_action)

    async def reply_text(self, text, reply_markup=None, **k):
        self.replies.append((text, reply_markup))


class FakeQuery:
    def __init__(self, data):
        self.data = data
        self.message = FakeMessage()
        self.answers = []
        self.edits = []

    async def answer(self, *a, **k):
        self.answers.append((a, k))

    async def edit_message_text(self, text, reply_markup=None, **k):
        self.edits.append((text, reply_markup))

    async def edit_message_reply_markup(self, reply_markup=None, **k):
        self.edits.append(("<markup>", reply_markup))


class FakeChat:
    def __init__(self):
        self.sent = []

    async def send_message(self, text, **k):
        self.sent.append(text)


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **k):
        self.sent.append((chat_id, text))


def make_update(uid=ADMIN, text=None, data=None):
    msg = FakeMessage(text or "")
    return types.SimpleNamespace(
        message=msg if data is None else None,
        effective_user=types.SimpleNamespace(id=uid, username="u", first_name="U"),
        callback_query=FakeQuery(data) if data is not None else None,
        effective_chat=FakeChat(),
        effective_message=msg,
    )


def make_context(args=None):
    return types.SimpleNamespace(user_data={}, chat_data={}, args=args or [], bot=FakeBot(), error=None)


def fake_datetime(fixed):
    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)
    return FakeDT


def msk(*a):
    return MOSCOW.localize(datetime(*a))


def mock_http(handler):
    """Подменяет httpx.AsyncClient клиентом с MockTransport; считает запросы."""
    real = httpx.AsyncClient
    counter = {"n": 0}

    def counted(request):
        counter["n"] += 1
        return handler(request)

    def factory(*a, **k):
        k["transport"] = httpx.MockTransport(counted)
        return real(*a, **k)
    patch(httpx, "AsyncClient", factory)
    return counter


def chat_ok(content, finish="stop"):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": finish}]})


def not_found(model):
    return httpx.Response(404, json={"error": {"message": f"No endpoints found for {model}.", "code": 404}})


CATS = [
    {"id": 1, "telegram_id": None, "name": "Продукты", "icon": "🛒", "type": "expense"},
    {"id": 2, "telegram_id": None, "name": "Транспорт", "icon": "🚕", "type": "expense"},
    {"id": 12, "telegram_id": None, "name": "Другое", "icon": "🔧", "type": "expense"},
]


def cat_by_id(cid):
    return next((c for c in CATS if c["id"] == cid), None)


SBER_PUSH = "Счёт карты MIR-7738 23:07 Покупка 197р ЯндексСамокаты Баланс: 117.73р"

# ── ИИ ────────────────────────────────────────────────────────────────────────


@test
async def ai_falls_back_to_next_model():
    patch(ai, "AI_MODELS", ["dead/model:free", "openrouter/free"])

    def handler(req):
        model = json.loads(req.content)["model"]
        return not_found(model) if model == "dead/model:free" else chat_ok("<think>может 99?</think> 2")
    counter = mock_http(handler)
    got = await ai.guess_category("Яндекс Go", CATS)
    assert got == 2, got                      # ход мысли вырезан, число из ответа
    assert counter["n"] == 2, counter          # сначала мёртвая, потом живая
    assert ai.last_error is None


@test
async def ai_failure_is_visible_and_pauses():
    patch(ai, "AI_MODELS", ["a:free", "b:free"])

    def handler(req):
        model = json.loads(req.content)["model"]
        if model == "a:free":
            return not_found(model)
        raise httpx.ReadTimeout("", request=req)
    counter = mock_http(handler)
    assert await ai.guess_category("кофе", CATS) is None
    assert "HTTP 404" in ai.last_error and "No endpoints found" in ai.last_error, ai.last_error
    assert "ReadTimeout" in ai.last_error, ai.last_error
    n = counter["n"]
    assert await ai.guess_category("кофе", CATS) is None
    assert counter["n"] == n, "во время паузы ИИ не должен дёргаться"
    assert await ai.monthly_review("ноябрь", "данные") is None   # force — спрашивает всё равно
    assert counter["n"] == n + 2


@test
async def ai_empty_answer_is_an_error():
    patch(ai, "AI_MODELS", ["r:free"])
    mock_http(lambda req: chat_ok("", finish="length"))
    assert await ai.guess_category("кофе", CATS) is None
    assert "пустой ответ" in ai.last_error and "length" in ai.last_error


@test
async def ai_default_model_is_alive_list():
    assert "meta-llama/llama-3.3-70b-instruct:free" not in ai.DEFAULT_MODELS
    assert ai.AI_MODELS == ["google/gemma-4-31b-it:free", "openrouter/free"], ai.AI_MODELS


@test
async def ai_check_models():
    listing = {"data": [{"id": "openrouter/free"}, {"id": "google/gemma-4-31b-it:free"}]}
    mock_http(lambda req: httpx.Response(200, json=listing))
    patch(ai, "AI_MODELS", ["meta-llama/llama-3.3-70b-instruct:free"])
    text = await ai.check_models()
    assert text and text.startswith("ИИ не работает"), text
    ai.AI_MODELS = ["gone:free", "openrouter/free"]
    text = await ai.check_models()
    assert text and "работает через openrouter/free" in text, text
    ai.AI_MODELS = ["openrouter/free"]
    assert await ai.check_models() is None


@test
async def ai_check_models_quiet_when_list_unavailable():
    mock_http(lambda req: httpx.Response(500, text="oops"))
    assert await ai.check_models() is None


@test
async def startup_report_goes_to_admin():
    patch(ai, "check_models", Calls("ИИ не работает: ..."))
    app = types.SimpleNamespace(bot=FakeBot())
    await bot.report_ai_status(app)
    assert app.bot.sent == [(ADMIN, "⚠️ ИИ не работает: ...")], app.bot.sent

# ── быстрый ввод ──────────────────────────────────────────────────────────────


def stub_entry_db(recall=None, ai_guess=None, ai_error=None):
    patch(db, "get_categories", Calls(CATS))
    patch(db, "recall_category", Calls(recall))
    patch(db, "get_category", Calls(lambda cid: cat_by_id(cid)))
    patch(db, "get_user_settings", Calls({"oneoff_threshold": Decimal(10000)}))
    add = Calls(lambda *a, **k: 500 + len(add.args))
    patch(db, "add_transaction", add)
    remember = Calls()
    patch(db, "remember_category", remember)
    patch(ai, "enabled", lambda: True)
    patch(ai, "guess_category", Calls(ai_guess))
    ai.last_error = ai_error
    return add, remember


@test
async def bank_push_without_guess_does_not_crash():
    stub_entry_db(ai_error="HTTP 404: No endpoints found for x")
    upd, ctx = make_update(text=SBER_PUSH), make_context()
    assert await transactions.handle_quick_entry(upd, ctx) is True
    text, markup = upd.message.replies[-1]
    assert "197₽ (трата)" in text, text
    assert "ИИ сейчас не отвечает" in text and "Причина: HTTP 404" in text, text
    assert markup.inline_keyboard[0][0].callback_data == "cat:1:1"


@test
async def each_keyboard_saves_its_own_entry():
    add, _ = stub_entry_db()
    ctx = make_context()
    for text in ("350 такси", "500 кофе"):
        await transactions.handle_quick_entry(make_update(text=text), ctx)
    # нажали «Транспорт» под ПЕРВЫМ сообщением, уже набрав второе
    q1 = make_update(data="cat:1:2")
    await transactions.handle_category_choice(q1, ctx)
    assert add.args[-1][0][3] == Decimal("350"), add.args   # сохранилась первая сумма
    assert add.args[-1][0][1] == 2
    q2 = make_update(data="cat:2:1")
    await transactions.handle_category_choice(q2, ctx)
    assert add.args[-1][0][3] == Decimal("500")
    q3 = make_update(data="cat:1:2")                         # повторное нажатие
    await transactions.handle_category_choice(q3, ctx)
    assert "Сессия истекла" in q3.callback_query.edits[-1][0]
    assert len(add.args) == 2


@test
async def ai_guess_is_not_remembered_memory_is():
    add, remember = stub_entry_db(ai_guess=2)
    await transactions.handle_quick_entry(make_update(text="350 такси"), make_context())
    assert len(add.args) == 1 and add.args[0][0][1] == 2
    assert remember.args == [], "догадка ИИ попала в память"
    add, remember = stub_entry_db(recall=cat_by_id(2))
    await transactions.handle_quick_entry(make_update(text="350 такси"), make_context())
    assert len(remember.args) == 1, "выбор из памяти должен подкрепляться"


@test
async def foreign_category_is_rejected():
    add, _ = stub_entry_db()
    patch(db, "get_category", Calls({"id": 99, "telegram_id": 999, "name": "Чужая", "icon": "x"}))
    ctx = make_context()
    await transactions.handle_quick_entry(make_update(text="350 такси"), ctx)
    q = make_update(data="cat:1:99")
    await transactions.handle_category_choice(q, ctx)
    assert q.callback_query.edits[-1][0] == "Категория не найдена."
    assert add.args == []


@test
async def day_view_excludes_transfers():
    rows = [
        {"id": 1, "type": "expense", "amount": Decimal(1000), "description": "Перевод в Ozon Bank",
         "category_name": "Другое", "category_icon": "🔧", "is_transfer": True},
        {"id": 2, "type": "expense", "amount": Decimal(300), "description": "кофе",
         "category_name": "Кафе", "category_icon": "☕", "is_transfer": False},
        {"id": 3, "type": "income", "amount": Decimal(5000), "description": "Альфа-банк",
         "category_name": "Прочий доход", "category_icon": "💰", "is_transfer": True},
    ]
    patch(db, "get_transactions_between", Calls(rows))
    upd = make_update(text="Сегодня")
    await transactions._reply_day(upd, ADMIN, date(2026, 12, 1), "Сегодня")
    text = upd.message.replies[-1][0]
    assert "Расходы: 300₽" in text, text
    assert "Доходы" not in text, text
    assert text.count("🔁 перевод себе") == 2 and "в итоги не входят" in text, text


@test
async def backdated_entry_in_january_goes_to_last_year():
    patch(common, "datetime", fake_datetime(msk(2027, 1, 5, 10, 0)))
    assert common.parse_date_arg("30.12", past=True) == date(2026, 12, 30)
    assert common.parse_date_arg("30.12") == date(2027, 12, 30)            # цели — в будущее
    assert common.parse_date_arg("05.01", past=True) == date(2027, 1, 5)   # сегодня — не будущее
    assert common.parse_date_arg("30.12.2027", past=True) == date(2027, 12, 30)  # год указан явно
    assert transactions._extract_date_prefix("30.12 350 такси") == (date(2026, 12, 30), "350 такси")


@test
async def pending_text_expires():
    clock = {"t": 1000.0}
    # подменяем часы только внутри common — не трогая time.monotonic цикла asyncio
    patch(common, "time", types.SimpleNamespace(monotonic=lambda: clock["t"]))
    ud = {}
    common.set_pending(ud, "pending_goal", 7)
    clock["t"] += 300
    assert common.get_pending(ud, "pending_goal") == 7
    clock["t"] += 301
    assert common.get_pending(ud, "pending_goal") is None and "pending_goal" not in ud

    # через route_text: устаревшее ожидание цели не перехватывает «350»
    patch(access, "check_access", Calls(True))
    quick, goal_text = Calls(True), Calls()
    patch(transactions, "handle_quick_entry", quick)
    patch(goals, "handle_goal_amount_text", goal_text)
    ctx = make_context()
    common.set_pending(ctx.user_data, "pending_goal", 7)
    clock["t"] += 601
    await bot.route_text(make_update(text="350"), ctx)
    assert len(quick.args) == 1 and goal_text.args == []
    common.set_pending(ctx.user_data, "pending_goal", 7)       # свежее — уходит в цель
    await bot.route_text(make_update(text="350"), ctx)
    assert len(goal_text.args) == 1


@test
async def nan_amounts_are_rejected():
    patch(access, "check_access", Calls(True))
    contribute = Calls()
    patch(db, "add_goal_contribution", contribute)
    ctx = make_context()
    common.set_pending(ctx.user_data, "pending_goal", 7)
    upd = make_update(text="nan")
    await goals.handle_goal_amount_text(upd, ctx)
    assert "Не понял сумму" in upd.message.replies[-1][0] and contribute.args == []
    patch(db, "find_category_by_name", Calls(cat_by_id(1)))
    upd = make_update(text="/limit Продукты inf")
    await limits.cmd_limit(upd, make_context(args=["Продукты", "inf"]))
    assert "должна быть числом" in upd.message.replies[-1][0]

# ── доступ и ошибки ───────────────────────────────────────────────────────────


@test
async def revoked_user_cannot_press_buttons():
    patch(db, "is_allowed", Calls(False))
    upd = make_update(uid=222, data="delq:5")
    try:
        await access.guard_callbacks(upd, make_context())
    except ApplicationHandlerStop:
        assert upd.callback_query.answers[-1][1].get("show_alert") is True
    else:
        raise AssertionError("кнопка прошла без доступа")
    assert await access.guard_callbacks(make_update(uid=ADMIN, data="delq:5"), make_context()) is None


@test
async def app_wiring():
    app = bot.build_app()
    guard = [h for h in app.handlers.get(-1, []) if isinstance(h, CallbackQueryHandler)]
    assert guard and guard[0].callback is access.guard_callbacks
    assert bot.on_error in app.error_handlers
    jobs = {j.callback.__name__ for j in app.job_queue.jobs()}
    assert {"evening_reminder", "check_limits", "recalc_auto_limits", "monthly_review_job"} <= jobs, jobs


@test
async def handler_error_reaches_user():
    class U:
        pass
    patch(bot, "Update", U)
    upd = U()
    upd.effective_chat = FakeChat()
    ctx = make_context()
    ctx.error = RuntimeError("boom")
    await bot.on_error(upd, ctx)
    assert upd.effective_chat.sent and "Что-то пошло не так" in upd.effective_chat.sent[0]

# ── планировщики ──────────────────────────────────────────────────────────────


@test
async def reminder_reaches_admin():
    cands = Calls([ADMIN])
    patch(db, "get_reminder_candidates", cands)
    patch(db, "has_transactions_between", Calls(False))
    patch(db, "has_no_spend_checkin", Calls(False))
    ctx = make_context()
    await reminders.evening_reminder(ctx)
    assert cands.args[0][0] == (ADMIN,), cands.args
    assert ctx.bot.sent and ctx.bot.sent[0][0] == ADMIN


@test
async def oneoff_is_not_extrapolated_in_limit_alerts():
    now = msk(2026, 12, 5, 12, 0)
    patch(limit_alerts, "datetime", fake_datetime(now))
    patch(common, "datetime", fake_datetime(now))
    patch(db, "get_users_with_budgets", Calls([{"telegram_id": ADMIN, "is_allowed": False}]))
    patch(db, "was_limit_alert_sent", Calls(False))
    patch(db, "mark_limit_alert_sent", Calls())
    row = {"category_id": 3, "name": "Путешествия", "icon": "✈️", "budget": Decimal(20000),
           "spent": Decimal(8000), "spent_oneoff": Decimal(8000)}
    patch(db, "get_budget_progress", Calls([row]))
    ctx = make_context()
    await limit_alerts.check_limits(ctx)
    assert ctx.bot.sent == [], f"разовый билет дал ложный прогноз: {ctx.bot.sent}"
    row["spent_oneoff"] = Decimal(0)                 # обычные траты — прогноз нужен
    await limit_alerts.check_limits(ctx)
    assert ctx.bot.sent and "при текущем темпе" in ctx.bot.sent[0][1]


@test
async def rate_window_start_cases():
    ws = date(2026, 9, 2)
    every_day = [ws + timedelta(d) for d in range(15)] + [date(2026, 11, 20) + timedelta(d) for d in range(11)]
    assert smartlimits.rate_window_start(every_day, ws) == date(2026, 11, 20)      # перерыв отрезан
    sparse = [ws + timedelta(d) for d in range(0, 90, 7)]
    assert smartlimits.rate_window_start(sparse, ws) == ws                       # раз в неделю — не перерыв
    assert smartlimits.rate_window_start([ws + timedelta(14)], ws) == ws          # ровно 14 — ещё не перерыв
    assert smartlimits.rate_window_start([ws + timedelta(20)], ws) == ws + timedelta(20)
    assert smartlimits.rate_window_start([], ws) == ws


class FakeConn:
    """Отвечает на запросы get_spend_rates по тексту SQL."""
    def __init__(self, first_at, days, total):
        self.first_at, self.days, self.total = first_at, days, total
        self.rows_start = None

    async def fetchval(self, sql, *args):
        assert "MIN(occurred_at)" in sql
        return self.first_at

    async def fetch(self, sql, *args):
        if "DISTINCT" in sql:
            since = args[1]
            return [{"day": d} for d in self.days if MOSCOW.localize(datetime(d.year, d.month, d.day)) >= since]
        self.rows_start = args[1]
        return [{"category_id": 1, "name": "Продукты", "icon": "🛒", "total": self.total}]


class FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        pool = self

        class Ctx:
            async def __aenter__(self):
                return pool.conn

            async def __aexit__(self, *a):
                return False
        return Ctx()


@test
async def spend_rates_skip_the_break():
    now = msk(2026, 12, 1, 10, 0)
    patch(db, "datetime", fake_datetime(now))
    days = ([date(2026, 8, 1) + timedelta(d) for d in range(47)]          # 01.08–16.09
            + [date(2026, 11, 20) + timedelta(d) for d in range(11)])     # вернулся 20.11
    conn = FakeConn(msk(2026, 8, 1, 9, 0).astimezone(pytz.utc), days, Decimal(11400))
    patch(db, "_pool", FakePool(conn))
    rates = await db.get_spend_rates(ADMIN)
    assert conn.rows_start == msk(2026, 11, 20, 0, 0), conn.rows_start
    wd = rates[0]["window_days"]
    assert abs(wd - (11 + 10 / 24)) < 1e-6, wd
    est = rates[0]["monthly_est"]
    assert abs(est - 11400 * 30.44 / wd) < 1e-6
    # для сравнения: старая формула делила бы на 90 дней — втрое меньше
    assert est > 11400 * 30.44 / 90 * 2.5


@test
async def spend_rates_young_and_continuous():
    now = msk(2026, 12, 1, 10, 0)
    patch(db, "datetime", fake_datetime(now))
    conn = FakeConn(msk(2026, 11, 21, 9, 0), [date(2026, 11, 21) + timedelta(d) for d in range(11)], Decimal(1000))
    patch(db, "_pool", FakePool(conn))
    await db.get_spend_rates(ADMIN)
    assert conn.rows_start == msk(2026, 11, 21, 0, 0)            # молодой учёт — с первой записи
    conn = FakeConn(msk(2026, 1, 1, 9, 0), [date(2026, 9, 2) + timedelta(d) for d in range(0, 91, 3)], Decimal(1000))
    patch(db, "_pool", FakePool(conn))
    rates = await db.get_spend_rates(ADMIN)
    assert conn.rows_start == msk(2026, 9, 2, 0, 0)               # непрерывный — полные 90 дней
    assert 90 < rates[0]["window_days"] < 91

# ── импорт ────────────────────────────────────────────────────────────────────


def make_row(desc="SOME SHOP", transfer=False):
    return ParsedTransaction(msk(2026, 11, 20, 12, 0), Decimal("350"), "expense", desc, "X1", transfer)


@test
async def import_categorize_rules():
    patch(db, "find_category_by_name", Calls(cat_by_id(12)))
    patch(ai, "enabled", lambda: True)
    guess = Calls(2)
    patch(ai, "guess_category", guess)
    patch(db, "recall_category", Calls(None))
    cat, needs = await bimports._categorize(ADMIN, make_row(transfer=True), CATS, {})
    assert cat["name"] == "Другое" and needs is False and guess.args == []   # перевод — без ИИ
    cat, needs = await bimports._categorize(ADMIN, make_row(), CATS, {})
    assert cat["id"] == 2 and needs is False
    guess.ret = 12                                                           # ИИ сказал «Другое»
    cat, needs = await bimports._categorize(ADMIN, make_row("OTHER"), CATS, {})
    assert cat["name"] == "Другое" and needs is True
    patch(db, "recall_category", Calls(cat_by_id(12)))                      # «Другое» из памяти
    cat, needs = await bimports._categorize(ADMIN, make_row("MINE"), CATS, {})
    assert needs is False


@test
async def import_review_new_record_goes_to_sort():
    patch(db, "get_categories", Calls(CATS))
    patch(db, "recall_category", Calls(None))
    patch(ai, "enabled", lambda: False)
    patch(db, "find_category_by_name", Calls(cat_by_id(12)))
    add = Calls(77)
    patch(db, "add_imported_transaction", add)
    ctx = make_context()
    ctx.chat_data["import_review"] = [{"seq": 3, "row": make_row(), "candidates": [], "bank": "sber",
                                       "batch_id": 9, "hash": "h"}]
    await bimports.handle_review_choice(make_update(data="impnew:9:3"), ctx)
    assert add.args and add.args[0][1].get("needs_category") is True, add.args


@test
async def import_summary_mentions_ai_failure():
    patch(db, "create_import_batch", Calls(9))
    patch(db, "import_hash_exists", Calls(False))
    patch(db, "find_reconcile_candidates", Calls([]))
    patch(db, "get_categories", Calls(CATS))
    patch(db, "recall_category", Calls(None))
    patch(db, "find_category_by_name", Calls(cat_by_id(12)))
    patch(db, "add_imported_transaction", Calls(1))
    patch(db, "finalize_import_batch", Calls())
    patch(db, "count_category_groups", Calls(1))
    patch(ai, "enabled", lambda: True)

    async def failing_guess(*a, **k):
        ai.last_error = "HTTP 404: No endpoints found"
        return {}, True
    patch(ai, "guess_categories", failing_guess)
    msg = FakeMessage()
    await bimports._process_batch(msg, make_context(), ADMIN, "sber", "Сбербанк", [make_row()], "f.pdf")
    text = msg.replies[0][0]
    assert "ИИ не ответил" in text and "Причина: HTTP 404" in text and "/sort" in text, text

def rate_limited(retry_after="0"):
    return httpx.Response(429, headers={"retry-after": retry_after},
                          json={"error": {"message": "Rate limit reached: Limit 30, Used 30"}})


@test
async def ai_429_waits_only_for_batches():
    """04.12.2026: лимит 30 RPM — пакетный запрос ждёт и повторяет,
    быстрый ввод не ждёт вовсе."""
    slept = []

    async def fake_sleep(sec):
        slept.append(sec)
    patch(ai.asyncio, "sleep", fake_sleep)
    state = {"n": 0}

    def handler(request):
        state["n"] += 1
        return rate_limited() if state["n"] <= 2 else chat_ok("1: 2")   # обе модели 429, потом ок
    mock_http(handler)
    got, failed = await ai.guess_categories(["Яндекс Go"], CATS)
    assert got == {"Яндекс Go": 2} and not failed and slept, (got, failed, slept)
    assert ai.last_error is None

    state["n"] = 0
    slept.clear()
    assert await ai.guess_category("кофе", CATS) is None      # быстрый ввод — без ожидания
    assert not slept and "HTTP 429" in ai.last_error, ai.last_error


@test
async def ai_404_is_not_retried():
    slept = []

    async def fake_sleep(sec):
        slept.append(sec)
    patch(ai.asyncio, "sleep", fake_sleep)
    counter = mock_http(lambda r: not_found("x"))
    got, failed = await ai.guess_categories(["a"], CATS)
    assert got == {} and failed and not slept and counter["n"] == len(ai.AI_MODELS)


@test
async def ai_batches_descriptions():
    asked = []

    def handler(request):
        body = json.loads(request.content)
        lines = body["messages"][1]["content"].split("Описания:\n")[1].splitlines()
        asked.append(len(lines))
        # каждому описанию — «Продукты», кроме тех, где модель не уверена (0),
        # и мусорной строки, которая не должна ничего сломать
        answer = "\n".join(f"{i}: {0 if i == 2 else 1}" for i in range(1, len(lines) + 1))
        return chat_ok("Вот ответ:\n" + answer + "\n99: 1\n3: 777")
    counter = mock_http(handler)
    descs = [f"shop {i}" for i in range(85)]
    got, failed = await ai.guess_categories(descs, CATS)
    assert counter["n"] == 3 and asked == [40, 40, 5], asked
    assert not failed and len(got) == 82 and "shop 1" not in got and got["shop 0"] == 1, got


@test
async def ai_batches_run_in_parallel_with_progress():
    """05.12.2026: пачки шли по одной, и разбор ~600 групп тянулся минутами."""
    state = {"now": 0, "peak": 0}

    async def fake_chat(messages, **k):
        state["now"] += 1
        state["peak"] = max(state["peak"], state["now"])
        await asyncio.sleep(0.01)
        state["now"] -= 1
        lines = messages[1]["content"].split("Описания:\n")[1].splitlines()
        return "\n".join(f"{i}: 1" for i in range(1, len(lines) + 1))
    patch(ai, "_chat", fake_chat)
    progress = []

    async def on_progress(done, total):
        progress.append((done, total))
    descs = [f"shop {i}" for i in range(10 * ai.BATCH_SIZE)]
    got, failed = await ai.guess_categories(descs, CATS, on_progress=on_progress)
    assert len(got) == len(descs) and not failed
    assert 1 < state["peak"] <= ai.PARALLEL_BATCHES, state
    assert progress[-1] == (10, 10) and len(progress) == 10, progress


@test
async def import_asks_ai_in_batches():
    patch(db, "create_import_batch", Calls(9))
    patch(db, "import_hash_exists", Calls(False))
    patch(db, "find_reconcile_candidates", Calls([]))
    patch(db, "get_categories", Calls(CATS))
    patch(db, "recall_category", Calls(lambda uid, d, t: cat_by_id(1) if d == "MEM" else None))
    patch(db, "find_category_by_name", Calls(cat_by_id(12)))
    add = Calls(1)
    patch(db, "add_imported_transaction", add)
    patch(db, "finalize_import_batch", Calls())
    patch(db, "count_category_groups", Calls(0))
    patch(ai, "enabled", lambda: True)
    single = Calls(None)
    patch(ai, "guess_category", single)
    batch = Calls(lambda descs, cats, **k: ({d: 2 for d in descs if d.startswith("TAXI")}, False))
    patch(ai, "guess_categories", batch)
    rows = ([make_row(f"TAXI {i}") for i in range(30)] + [make_row("taxi 0"), make_row("MEM"),
            make_row("???"), make_row("перевод", transfer=True)])
    msg = FakeMessage()
    await bimports._process_batch(msg, make_context(), ADMIN, "ozon", "Ozon Банк", rows, "f.pdf")
    assert len(batch.args) == 1 and not single.args, (batch.args, single.args)
    asked = batch.args[0][0][0]
    assert "MEM" not in asked and "перевод" not in asked and len(asked) == 31, asked   # «taxi 0» = «TAXI 0»
    by_desc = {a[0][4]: (a[0][1], a[1]["needs_category"]) for a in add.args}
    assert by_desc["TAXI 5"] == (2, False) and by_desc["taxi 0"] == (2, False)
    assert by_desc["MEM"] == (1, False) and by_desc["???"] == (12, True), by_desc
    assert "ИИ не ответил" not in msg.replies[0][0]


@test
async def sort_ai_assigns_without_memory():
    groups = [
        {"description": "TAXI", "type": "expense"},
        {"description": "STRANGE", "type": "expense"},
        {"description": "UNKNOWN", "type": "expense"},
    ]
    patch(db, "get_category_groups", Calls(groups))
    patch(db, "get_categories", Calls(CATS))
    patch(db, "recall_category", Calls(None))
    patch(ai, "enabled", lambda: True)
    patch(ai, "guess_categories", Calls(({"TAXI": 2, "STRANGE": 12}, False)))
    assign = Calls((3, Decimal("150")))
    patch(db, "assign_category_to_group", assign)
    patch(db, "count_category_groups", Calls(2))
    text = await sorting.ai_sort_groups(ADMIN)
    assert len(assign.args) == 1, assign.args                       # «Другое» от ИИ не применяем
    a, k = assign.args[0]
    assert a[1:4] == ("TAXI", "expense", 2) and k["remember"] is False, assign.args
    assert "Разложено групп: 1" in text and "/sort" in text, text


@test
async def sort_ai_button_runs_in_background():
    started = []
    ctx = make_context()
    ctx.application = types.SimpleNamespace(create_task=lambda coro: started.append(coro) or coro.close())
    ctx.user_data["sort_group"] = {"description": "X", "type": "expense", "token": 1}
    upd = make_update(data="srtai")
    await sorting.handle_ai_sort(upd, ctx)
    assert started and "sort_group" not in ctx.user_data and ctx.user_data["sort_ai_running"]
    upd2 = make_update(data="srtai")
    await sorting.handle_ai_sort(upd2, ctx)                          # повторное нажатие
    assert len(started) == 1 and upd2.callback_query.answers[0][1].get("show_alert")

# ── ИИ-разбор ─────────────────────────────────────────────────────────────────


@test
async def review_shows_the_reason():
    patch(access, "check_access", Calls(True))
    patch(ai, "enabled", lambda: True)
    patch(ai_review, "_collect_data", Calls("данные"))
    patch(ai, "monthly_review", Calls(None))
    ai.last_error = "HTTP 404: No endpoints found for meta-llama/llama-3.3-70b-instruct:free."
    upd = make_update(text="/review")
    await ai_review.cmd_review(upd, make_context())
    text = upd.message.replies[-1][0]
    assert "Причина: HTTP 404" in text and "AI_MODEL" in text, text


@test
async def monthly_job_tells_when_review_failed():
    patch(ai, "enabled", lambda: True)
    patch(db, "get_allowed_users", Calls([]))
    patch(ai_review, "_collect_data", Calls("данные"))
    patch(ai, "monthly_review", Calls(None))
    ctx = make_context()
    await ai_review.monthly_review_job(ctx)
    assert ctx.bot.sent and ctx.bot.sent[0][0] == ADMIN and "не получился" in ctx.bot.sent[0][1]

# ── сайт ──────────────────────────────────────────────────────────────────────


@test
def site_smoke():
    from fastapi.testclient import TestClient
    client = TestClient(api.app)
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404, path
    assert client.get("/api/summary").status_code == 401
    assert client.get("/login").status_code == 200
    patch(db, "get_spend_rates", Calls([{"category_id": 1, "name": "Продукты", "icon": "🛒",
                                          "total": Decimal(5000), "monthly_est": 15000.0, "window_days": 11.4}]))
    patch(db, "get_tracking_days", Calls(200.0))
    patch(db, "get_budgets", Calls([]))
    client.cookies.set("session", auth.issue_session(ADMIN))
    r = client.get("/api/limits/suggest")
    assert r.status_code == 200, r.text
    assert r.json()["tracking_days"] == 11, r.json()
    forged = '{"uid": %d, "exp": 9999999999}' % ADMIN
    client.cookies.set("session", forged)
    assert client.get("/api/limits/suggest").status_code == 401     # подделка куки не проходит


# ── запуск ────────────────────────────────────────────────────────────────────

def run():
    failed = 0
    for fn in TESTS:
        try:
            result = fn()
            if asyncio.iscoroutine(result):
                asyncio.run(result)
            print("OK   ", fn.__name__)
        except Exception:
            failed += 1
            print("FAIL ", fn.__name__)
            traceback.print_exc()
        finally:
            unpatch_all()
            ai.last_error = None
            ai._down_until = 0.0
    print(f"\nпройдено {len(TESTS) - failed} из {len(TESTS)}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    run()
