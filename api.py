import logging
import os
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytz
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

import auth
import db
import smartlimits

logger = logging.getLogger(__name__)

MOSCOW = pytz.timezone("Europe/Moscow")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))
BOT_USERNAME = os.environ.get("BOT_USERNAME", "")

WEB_DIR = Path(__file__).parent / "web"

# Автодокументация (/docs, /redoc, /openapi.json) была открыта всем без входа
# и показывала устройство API. Сайту она не нужна.
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


# ── Аутентификация ────────────────────────────────────────────────────────────

async def get_current_user(request: Request) -> int:
    uid = auth.read_session(request.cookies.get("session"))
    if uid is None:
        raise HTTPException(status_code=401, detail="Не авторизован")
    if not (ADMIN_ID and uid == ADMIN_ID) and not await db.is_allowed(uid):
        raise HTTPException(status_code=403, detail="Нет доступа")
    return uid


@app.get("/auth/telegram")
async def auth_telegram(request: Request):
    params = dict(request.query_params)
    uid = auth.verify_login_widget(params)
    if uid is None:
        raise HTTPException(status_code=401, detail="Невалидные данные Telegram")
    allowed = (ADMIN_ID and uid == ADMIN_ID) or await db.is_allowed(uid)
    if not allowed:
        return HTMLResponse(
            "<h3>Нет доступа</h3><p>Напиши боту в Telegram и попроси доступ у администратора.</p>",
            status_code=403,
        )
    await db.ensure_user(uid, params.get("username"), params.get("first_name"))
    response = RedirectResponse("/", status_code=302)
    response.set_cookie(
        "session", auth.issue_session(uid),
        max_age=auth.SESSION_TTL, httponly=True, secure=True, samesite="lax",
    )
    return response


@app.post("/auth/logout")
async def auth_logout():
    response = JSONResponse({"ok": True})
    response.delete_cookie("session")
    return response


# ── Страницы и статика ────────────────────────────────────────────────────────

# no-cache = браузер сверяет версию с сервером на каждый запрос (304, если не менялось).
# Без этого после деплоя браузер может держать старый app.js при новом index.html —
# и Vue падает в пустую страницу из-за рассинхрона.
_NO_CACHE = {"Cache-Control": "no-cache"}


@app.get("/")
async def index(request: Request):
    uid = auth.read_session(request.cookies.get("session"))
    if uid is None:
        return RedirectResponse("/login", status_code=302)
    return FileResponse(WEB_DIR / "index.html", headers=_NO_CACHE)


@app.get("/login")
async def login_page():
    html = (WEB_DIR / "login.html").read_text(encoding="utf-8")
    html = html.replace("__BOT_USERNAME__", BOT_USERNAME)
    return HTMLResponse(html, headers=_NO_CACHE)


@app.get("/app.js")
async def app_js():
    return FileResponse(WEB_DIR / "app.js", media_type="application/javascript", headers=_NO_CACHE)


@app.get("/style.css")
async def style_css():
    return FileResponse(WEB_DIR / "style.css", media_type="text/css", headers=_NO_CACHE)


# ── Периоды ───────────────────────────────────────────────────────────────────

def _month_range(month: str | None) -> tuple[datetime, datetime, str]:
    """month в формате YYYY-MM (по умолчанию — текущий). Возвращает (start, end, label)."""
    now = datetime.now(MOSCOW)
    if month:
        try:
            year, mon = int(month[:4]), int(month[5:7])
            datetime(year, mon, 1)
        except ValueError:
            raise HTTPException(status_code=400, detail="month должен быть в формате YYYY-MM")
    else:
        year, mon = now.year, now.month
    start = MOSCOW.localize(datetime(year, mon, 1))
    if mon == 12:
        end = MOSCOW.localize(datetime(year + 1, 1, 1))
    else:
        end = MOSCOW.localize(datetime(year, mon + 1, 1))
    return start, end, f"{year:04d}-{mon:02d}"


# ── API ───────────────────────────────────────────────────────────────────────

@app.get("/api/summary")
async def api_summary(month: str | None = None, uid: int = Depends(get_current_user)):
    start, end, label = _month_range(month)
    # Прошлый месяц — для сравнения
    prev_year, prev_mon = (start.year - 1, 12) if start.month == 1 else (start.year, start.month - 1)
    prev_start, prev_end, prev_label = _month_range(f"{prev_year:04d}-{prev_mon:02d}")

    totals = await db.get_totals(uid, start, end)
    expense_breakdown = await db.get_category_breakdown(uid, start, end, "expense")
    income_breakdown = await db.get_category_breakdown(uid, start, end, "income")
    budgets = await db.get_budget_progress(uid, start, end)
    prev_totals = await db.get_totals(uid, prev_start, prev_end)
    prev_expense = await db.get_category_breakdown(uid, prev_start, prev_end, "expense")
    top_expenses = await db.get_top_expenses(uid, start, end, 5)
    daily_expenses = await db.get_daily_totals(uid, start, end)

    # Прогноз до конца месяца — только для текущего месяца.
    # Разовые траты не экстраполируются: прогноз = темп обычных трат × дни + разовые как есть.
    now = datetime.now(MOSCOW)
    forecast = None
    if (start.year, start.month) == (now.year, now.month) and totals["expense"]:
        days_in_month = (end - start).days
        days_elapsed = now.day
        oneoff = float(totals["expense_oneoff"])
        regular = float(totals["expense"]) - oneoff
        forecast = {
            "days_elapsed": days_elapsed,
            "days_in_month": days_in_month,
            "expense_forecast": regular / days_elapsed * days_in_month + oneoff,
        }

    return {
        "forecast": forecast,
        "month": label,
        "totals": totals,
        "expense_breakdown": expense_breakdown,
        "income_breakdown": income_breakdown,
        "budgets": budgets,
        "prev": {
            "month": prev_label,
            "totals": prev_totals,
            "expense_by_category": {str(r["category_id"]): r["total"] for r in prev_expense},
        },
        "top_expenses": top_expenses,
        "daily_expenses": daily_expenses,
    }


@app.get("/api/daily")
async def api_daily(days: int = Query(7, ge=1, le=90), uid: int = Depends(get_current_user)):
    """Расходы по дням за последние N дней (скользящее окно от сегодня, МСК)."""
    now = datetime.now(MOSCOW)
    end = MOSCOW.localize(datetime(now.year, now.month, now.day)) + timedelta(days=1)
    start = end - timedelta(days=days)
    return {"items": await db.get_daily_totals(uid, start, end)}


@app.get("/api/transactions")
async def api_transactions(
    month: str | None = None,
    category_id: int | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    uid: int = Depends(get_current_user),
):
    start, end, label = _month_range(month)
    items, total = await db.get_transactions_page(uid, start, end, category_id, limit, offset)
    return {"month": label, "total": total, "items": items}


class TxPatch(BaseModel):
    category_id: int | None = None
    is_oneoff: bool | None = None
    is_transfer: bool | None = None
    apply_to_same: bool = False
    """Поставить категорию всем записям с тем же описанием, а не только этой."""


@app.patch("/api/transactions/{tx_id}")
async def api_update_transaction(tx_id: int, body: TxPatch, uid: int = Depends(get_current_user)):
    if body.category_id is None and body.is_oneoff is None and body.is_transfer is None:
        raise HTTPException(status_code=400, detail="Нечего менять")
    same_count, same_total = 0, 0
    if body.category_id is not None:
        category = await db.get_category(body.category_id)
        if category is None or (category["telegram_id"] not in (None, uid)):
            raise HTTPException(status_code=400, detail="Категория не найдена")
        tx = await db.get_transaction(uid, tx_id)
        if not tx:
            raise HTTPException(status_code=404, detail="Запись не найдена")
        if body.apply_to_same:
            # одно и то же описание могло разъехаться по категориям — правим разом
            same_count, same_total = await db.apply_category_to_description(
                uid, tx["description"] or "", tx["type"], body.category_id
            )
        else:
            if not await db.update_transaction_category(uid, tx_id, body.category_id):
                raise HTTPException(status_code=404, detail="Запись не найдена")
            if tx["description"]:
                await db.remember_category(uid, tx["description"], body.category_id)
            # сообщаем фронту, сколько таких же записей осталось в других
            # категориях — он предложит исправить их одной кнопкой
            same_count, same_total = await db.count_same_description(
                uid, tx["description"] or "", tx["type"], body.category_id
            )
    if body.is_oneoff is not None:
        if not await db.set_transaction_oneoff(uid, tx_id, body.is_oneoff):
            raise HTTPException(status_code=404, detail="Запись не найдена")
    if body.is_transfer is not None:
        if not await db.set_transaction_transfer(uid, tx_id, body.is_transfer):
            raise HTTPException(status_code=404, detail="Запись не найдена")
    return {"ok": True, "same_count": same_count, "same_total": str(same_total)}


@app.delete("/api/transactions/{tx_id}")
async def api_delete_transaction(tx_id: int, uid: int = Depends(get_current_user)):
    deleted = await db.delete_transaction(uid, tx_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Запись не найдена")
    return {"ok": True}


@app.get("/api/categories")
async def api_categories(uid: int = Depends(get_current_user)):
    return {
        "expense": await db.get_categories(uid, "expense"),
        "income": await db.get_categories(uid, "income"),
    }


@app.get("/api/settings")
async def api_get_settings(uid: int = Depends(get_current_user)):
    return await db.get_user_settings(uid)


class SettingsPatch(BaseModel):
    oneoff_threshold: float | None = None
    reminder_enabled: bool | None = None
    own_phones: str | None = None


@app.patch("/api/settings")
async def api_patch_settings(body: SettingsPatch, uid: int = Depends(get_current_user)):
    if body.oneoff_threshold is None and body.reminder_enabled is None and body.own_phones is None:
        raise HTTPException(status_code=400, detail="Нечего менять")
    if body.oneoff_threshold is not None and body.oneoff_threshold <= 0:
        raise HTTPException(status_code=400, detail="Порог должен быть больше нуля")
    await db.update_user_settings(
        uid,
        oneoff_threshold=Decimal(str(body.oneoff_threshold)) if body.oneoff_threshold is not None else None,
        reminder_enabled=body.reminder_enabled,
        own_phones=body.own_phones,
    )
    return {"ok": True}


class LimitBody(BaseModel):
    category_id: int
    amount: float


@app.post("/api/limits")
async def api_set_limit(body: LimitBody, uid: int = Depends(get_current_user)):
    category = await db.get_category(body.category_id)
    if category is None or (category["telegram_id"] not in (None, uid)):
        raise HTTPException(status_code=400, detail="Категория не найдена")
    if body.amount < 0:
        raise HTTPException(status_code=400, detail="Сумма должна быть 0 или больше")
    if body.amount == 0:
        await db.delete_budget(uid, body.category_id)
    else:
        # ручное изменение всегда переводит лимит в ручной режим
        await db.set_budget(uid, body.category_id, Decimal(str(body.amount)), mode="manual")
    return {"ok": True}


@app.get("/api/limits/suggest")
async def api_suggest_limits(uid: int = Depends(get_current_user)):
    rates = await db.get_spend_rates(uid)
    tracking_days = await db.get_tracking_days(uid)
    if rates:
        # после перерыва темп считается только по свежему отрезку учёта —
        # предупреждение «оценки приблизительные» должно это учитывать
        tracking_days = min(tracking_days, rates[0]["window_days"])
    suggestions = smartlimits.suggest_limits(rates)
    current = {b["category_id"]: b for b in await db.get_budgets(uid)}
    items = []
    for s in suggestions:
        cur = current.get(s["category_id"])
        items.append({
            "category_id": s["category_id"],
            "name": s["name"],
            "icon": s["icon"],
            "suggested": s["suggested"],
            "current": float(cur["amount"]) if cur else None,
            "mode": cur["mode"] if cur else None,
        })
    return {"items": items, "tracking_days": int(tracking_days)}


class ApplyLimitsBody(BaseModel):
    items: list[LimitBody]


@app.post("/api/limits/apply")
async def api_apply_limits(body: ApplyLimitsBody, uid: int = Depends(get_current_user)):
    applied = 0
    for item in body.items:
        if item.amount <= 0:
            continue
        category = await db.get_category(item.category_id)
        if category is None or (category["telegram_id"] not in (None, uid)):
            continue
        await db.set_budget(uid, item.category_id, Decimal(str(item.amount)), mode="auto")
        applied += 1
    return {"ok": True, "applied": applied}


class LimitModeBody(BaseModel):
    category_id: int
    mode: str


@app.patch("/api/limits")
async def api_set_limit_mode(body: LimitModeBody, uid: int = Depends(get_current_user)):
    if body.mode not in ("manual", "auto"):
        raise HTTPException(status_code=400, detail="Режим: manual или auto")
    if not await db.set_budget_mode(uid, body.category_id, body.mode):
        raise HTTPException(status_code=404, detail="Лимит не найден")
    return {"ok": True}


# ── Цели накопления (виртуальная копилка — не влияет на транзакции/лимиты) ────

@app.get("/api/goals")
async def api_goals(include_archived: bool = False, uid: int = Depends(get_current_user)):
    return {"items": await db.get_goals(uid, include_archived=include_archived)}


class GoalCreateBody(BaseModel):
    name: str
    icon: str = "🎯"
    target_amount: float
    target_date: str | None = None  # YYYY-MM-DD


@app.post("/api/goals")
async def api_create_goal(body: GoalCreateBody, uid: int = Depends(get_current_user)):
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Укажи название цели")
    if body.target_amount <= 0:
        raise HTTPException(status_code=400, detail="Сумма должна быть больше нуля")
    target_date = None
    if body.target_date:
        try:
            target_date = date.fromisoformat(body.target_date)
        except ValueError:
            raise HTTPException(status_code=400, detail="Неверный формат даты")
    icon = body.icon.strip() or "🎯"
    goal = await db.create_goal(uid, name, Decimal(str(body.target_amount)), target_date, icon)
    if goal is None:
        raise HTTPException(status_code=400, detail="Цель с таким названием уже есть")
    return {"ok": True, "id": goal["id"]}


class GoalPatch(BaseModel):
    icon: str | None = None
    target_amount: float | None = None
    target_date: str | None = None  # "" — снять срок; непустая строка — задать; поле отсутствует — не менять
    is_archived: bool | None = None


@app.patch("/api/goals/{goal_id}")
async def api_update_goal(goal_id: int, body: GoalPatch, uid: int = Depends(get_current_user)):
    if body.target_amount is not None and body.target_amount <= 0:
        raise HTTPException(status_code=400, detail="Сумма должна быть больше нуля")
    kwargs = {}
    if body.icon is not None:
        kwargs["icon"] = body.icon.strip() or "🎯"
    if body.target_amount is not None:
        kwargs["target_amount"] = Decimal(str(body.target_amount))
    if body.target_date is not None:
        try:
            kwargs["target_date"] = date.fromisoformat(body.target_date) if body.target_date else None
        except ValueError:
            raise HTTPException(status_code=400, detail="Неверный формат даты")
    if body.is_archived is not None:
        kwargs["is_archived"] = body.is_archived
    if not kwargs:
        raise HTTPException(status_code=400, detail="Нечего менять")
    if not await db.update_goal(uid, goal_id, **kwargs):
        raise HTTPException(status_code=404, detail="Цель не найдена")
    return {"ok": True}


@app.delete("/api/goals/{goal_id}")
async def api_delete_goal(goal_id: int, uid: int = Depends(get_current_user)):
    if not await db.delete_goal(uid, goal_id):
        raise HTTPException(status_code=404, detail="Цель не найдена")
    return {"ok": True}


class GoalContributeBody(BaseModel):
    amount: float


@app.post("/api/goals/{goal_id}/contribute")
async def api_contribute_goal(goal_id: int, body: GoalContributeBody, uid: int = Depends(get_current_user)):
    if body.amount == 0:
        raise HTTPException(status_code=400, detail="Сумма не может быть нулевой")
    result = await db.add_goal_contribution(uid, goal_id, Decimal(str(body.amount)))
    if result is None:
        raise HTTPException(
            status_code=400,
            detail="Цель не найдена или нельзя снять больше, чем накоплено",
        )
    return {"ok": True, "goal": result}
