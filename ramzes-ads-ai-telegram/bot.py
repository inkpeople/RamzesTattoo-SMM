import asyncio
import logging
import os
from datetime import date, timedelta
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
# HTTP client request URLs contain Telegram bot tokens; never emit them in logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("ramzes_ads_ai_bot")

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
AGENT_API_URL = os.getenv("AGENT_API_URL", "https://ramzes-ads-ai.onrender.com").rstrip("/")
AGENT_API_KEY = os.getenv("RAMZES_AGENT_API_KEY", "").strip()
ALLOWED_USER_IDS = {int(x) for x in os.getenv("ALLOWED_TELEGRAM_USER_IDS", "347239773").split(",") if x.strip().isdigit()}

telegram_app: Application | None = None
polling_task: asyncio.Task | None = None

MENU = InlineKeyboardMarkup([
    [InlineKeyboardButton("📊 Статистика", callback_data="stats"), InlineKeyboardButton("📢 Кампании", callback_data="campaigns")],
    [InlineKeyboardButton("📷 Загрузить фото", callback_data="photo_help"), InlineKeyboardButton("👥 Клиенты и обращения", callback_data="leads_help")],
    [InlineKeyboardButton("🔎 Конкуренты", callback_data="competitors_help"), InlineKeyboardButton("🧠 ИИ-маркетолог", callback_data="marketing_help")],
    [InlineKeyboardButton("💰 Бюджет", callback_data="budget_help"), InlineKeyboardButton("⚙️ Статус подключения", callback_data="status")],
])


def allowed(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id in ALLOWED_USER_IDS)


async def api_get(path: str, params: dict | None = None):
    if not AGENT_API_KEY:
        raise RuntimeError("Не настроен ключ связи с рекламным API")
    headers = {"X-Agent-Key": AGENT_API_KEY}
    async with httpx.AsyncClient(timeout=25) as client:
        response = await client.get(f"{AGENT_API_URL}{path}", params=params, headers=headers)
        response.raise_for_status()
        return response.json()


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        await update.effective_message.reply_text("Доступ закрыт. Этот бот предназначен для владельца рекламного кабинета.")
        return
    await update.effective_message.reply_text(
        "RAMZES ADS AI\n\nУправление рекламой, статистика и контроль обращений.\nЗапуск рекламы и изменение бюджета будут доступны только после отдельного подтверждения.",
        reply_markup=MENU,
    )


async def menu_action(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not allowed(update):
        await query.edit_message_text("Доступ закрыт.")
        return
    action = query.data
    if action == "status":
        try:
            data = await api_get("/api/status")
            await query.edit_message_text("Подключение к рекламному API:\n" + str(data)[:3500], reply_markup=MENU)
        except Exception as exc:
            await query.edit_message_text(f"Не удалось проверить API: {exc}", reply_markup=MENU)
    elif action == "campaigns":
        try:
            data = await api_get("/api/vk/campaigns")
            await query.edit_message_text("Кампании VK Ads:\n" + str(data)[:3500], reply_markup=MENU)
        except Exception as exc:
            await query.edit_message_text(f"Не удалось получить кампании: {exc}", reply_markup=MENU)
    elif action == "stats":
        try:
            end = date.today()
            start_date = end - timedelta(days=6)
            data = await api_get("/api/vk/statistics", {"date_from": start_date.isoformat(), "date_to": end.isoformat()})
            await query.edit_message_text(f"Статистика за 7 дней ({start_date} — {end}):\n{str(data)[:3200]}", reply_markup=MENU)
        except Exception as exc:
            await query.edit_message_text(f"Не удалось получить статистику: {exc}", reply_markup=MENU)
    else:
        messages = {
            "photo_help": "Приём и постоянное хранение фото подключим следующим этапом. Пока не отправляй сюда рабочие фото: сохранение в надёжное хранилище ещё не настроено.",
            "leads_help": "Учёт обращений, записей и оплаченных клиентов подключим отдельным этапом. Рекламные клики сами по себе не подтверждают факт записи или оплаты.",
            "competitors_help": "Раздел анализа конкурентов будет использовать только публично доступные данные. Бюджеты и конверсии конкурентов по открытым данным достоверно не определить.",
            "marketing_help": "ИИ-маркетолог будет анализировать креативы, аудитории и результаты. Рекомендации не запускают рекламу автоматически.",
            "budget_help": "Здесь будут расходы, лимиты и прогноз. Изменение бюджета потребует отдельного подтверждения.",
        }
        await query.edit_message_text(messages.get(action, "Раздел готовится."), reply_markup=MENU)


async def reject_unconfigured_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    await update.effective_message.reply_text(
        "Фото пока не сохранено: постоянное хранилище ещё не подключено. Не хочу создавать впечатление, что файл уже добавлен в рекламный кабинет."
    )


async def post_init(application: Application):
    await application.initialize()
    await application.start()
    await application.updater.start_polling(drop_pending_updates=True)


async def post_shutdown(application: Application):
    if application.updater and application.updater.running:
        await application.updater.stop()
    if application.running:
        await application.stop()
    await application.shutdown()


@asynccontextmanager
async def lifespan(_: FastAPI):
    global telegram_app, polling_task
    if BOT_TOKEN:
        telegram_app = Application.builder().token(BOT_TOKEN).build()
        telegram_app.add_handler(CommandHandler("start", start))
        telegram_app.add_handler(CallbackQueryHandler(menu_action))
        telegram_app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, reject_unconfigured_media))
        await telegram_app.initialize()
        await telegram_app.start()
        await telegram_app.updater.start_polling(drop_pending_updates=True)
        log.info("Telegram polling started")
    else:
        log.warning("TELEGRAM_BOT_TOKEN is not configured; health endpoint remains available")
    yield
    if telegram_app:
        if telegram_app.updater and telegram_app.updater.running:
            await telegram_app.updater.stop()
        if telegram_app.running:
            await telegram_app.stop()
        await telegram_app.shutdown()


app = FastAPI(title="RAMZES ADS AI Telegram", version="0.1.0", lifespan=lifespan)


@app.get("/health")
async def health():
    return {
        "service": "ramzes-ads-ai-telegram",
        "status": "ok",
        "telegram_configured": bool(BOT_TOKEN),
        "agent_api_configured": bool(AGENT_API_KEY),
    }
