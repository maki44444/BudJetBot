"""
Точка входа: запускает Telegram-бот и FastAPI в одном asyncio event loop.
Railway выставляет PORT, uvicorn слушает его — сервис становится web-типом.
"""
import asyncio
import logging
import os

import uvicorn

import db
from api import app as fastapi_app
from bot import build_app, report_ai_status, setup_commands

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
# httpx пишет каждый запрос на уровне INFO, а в URL запросов к Telegram стоит
# токен бота: при long polling это строка с токеном в логе каждые ~10 секунд.
# Заодно этот шум забивал лог, и настоящие ошибки (например, отказ ИИ) тонули.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


async def main():
    database_url = os.environ.get("DATABASE_URL", "")
    if not database_url:
        raise RuntimeError("DATABASE_URL не задан")

    await db.init_db(database_url)
    logger.info("БД инициализирована")

    bot_app = build_app()
    await bot_app.initialize()
    await setup_commands(bot_app)
    await bot_app.start()
    await bot_app.updater.start_polling(drop_pending_updates=True)
    logger.info("Telegram-бот запущен")
    # проверка ИИ-моделей в фоне: список моделей большой, старт ждать не должен
    # (ссылку на задачу держим, иначе её может собрать сборщик мусора)
    ai_check = asyncio.create_task(report_ai_status(bot_app))  # noqa: F841

    port = int(os.environ.get("PORT", "8000"))
    # access_log выключен: в строке запроса /auth/telegram лежат данные входа
    # Telegram с подписью, которые сутки можно предъявить повторно и войти.
    # Ошибки сайта uvicorn всё равно пишет в лог с трейсбеком.
    config = uvicorn.Config(fastapi_app, host="0.0.0.0", port=port, log_level="info", access_log=False)
    server = uvicorn.Server(config)
    logger.info("FastAPI запущен на порту %d", port)

    try:
        await server.serve()
    finally:
        await bot_app.updater.stop()
        await bot_app.stop()
        await bot_app.shutdown()
        await db.close_db()


if __name__ == "__main__":
    asyncio.run(main())
