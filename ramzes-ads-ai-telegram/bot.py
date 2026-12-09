import asyncio
import json
import hashlib
import logging
import os
from datetime import date, timedelta
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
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
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "https://ramzes-ads-ai-telegram.onrender.com/telegram/webhook").strip()
WEBHOOK_SECRET = hashlib.sha256((BOT_TOKEN + ":ramzes-ads-ai-webhook").encode()).hexdigest() if BOT_TOKEN else ""
ALLOWED_USER_IDS = {int(x) for x in os.getenv("ALLOWED_TELEGRAM_USER_IDS", "347239773").split(",") if x.strip().isdigit()}

telegram_app: Application | None = None
polling_task: asyncio.Task | None = None

MENU = InlineKeyboardMarkup([
    [InlineKeyboardButton("📊 Статистика", callback_data="stats"), InlineKeyboardButton("📢 Кампании", callback_data="campaigns")],
    [InlineKeyboardButton("🗂 История всех кампаний", callback_data="history")],
    [InlineKeyboardButton("📷 Загрузить фото", callback_data="photo_help"), InlineKeyboardButton("👥 Клиенты и обращения", callback_data="leads_help")],
    [InlineKeyboardButton("🔎 Конкуренты", callback_data="competitors_help"), InlineKeyboardButton("🧠 ИИ-маркетолог", callback_data="marketing_help")],
    [InlineKeyboardButton("💰 Бюджет", callback_data="budget_help"), InlineKeyboardButton("⚙️ Статус подключения", callback_data="status")],
])


def allowed(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id in ALLOWED_USER_IDS)


async def api_post(path: str):
    if not AGENT_API_KEY:
        raise RuntimeError("Не настроен ключ связи с рекламным API")
    headers = {"X-Agent-Key": AGENT_API_KEY}
    async with httpx.AsyncClient(timeout=40) as client:
        response = await client.post(f"{AGENT_API_URL}{path}", headers=headers)
        if response.is_error:
            try:
                payload = response.json()
                detail = payload.get("detail") if isinstance(payload, dict) else None
            except ValueError:
                detail = None
            raise RuntimeError(f"API вернул HTTP {response.status_code}: {str(detail or response.text)[:800]}")
        return response.json()


async def reset_vk_tokens(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        await update.effective_message.reply_text("Доступ закрыт.")
        return
    if not context.args or context.args[0] != "CONFIRM_DELETE_ALL_TOKENS":
        await update.effective_message.reply_text(
            "Команда отзовёт ВСЕ access/refresh token для приложения RAMZES ADS AI и VK-аккаунта 16187096. "
            "Другие интеграции с этой же парой client_id + user_id могут потерять доступ. "
            "Для выполнения отправь: /reset_vk_tokens CONFIRM_DELETE_ALL_TOKENS"
        )
        return
    try:
        result = await api_post("/api/vk/tokens/delete")
        await update.effective_message.reply_text(
            "VK подтвердил выполнение запроса на удаление токенов.\n"
            f"Аккаунт: {result.get('user_id', '16187096')}\n"
            "Теперь можно запросить новый токен через проверку подключения."
        )
    except Exception as exc:
        await update.effective_message.reply_text(f"Не удалось удалить токены: {exc}")


async def api_get(path: str, params: dict | None = None):
    if not AGENT_API_KEY:
        raise RuntimeError("Не настроен ключ связи с рекламным API")
    headers = {"X-Agent-Key": AGENT_API_KEY}
    async with httpx.AsyncClient(timeout=40) as client:
        response = await client.get(f"{AGENT_API_URL}{path}", params=params, headers=headers)
        if response.is_error:
            # Surface safe backend diagnostics instead of only "502 Bad Gateway".
            try:
                payload = response.json()
                detail = payload.get("detail") if isinstance(payload, dict) else None
            except ValueError:
                detail = None
            detail = str(detail or response.text or f"HTTP {response.status_code}")
            detail = detail.replace(BOT_TOKEN, "[скрыто]") if BOT_TOKEN else detail
            raise RuntimeError(f"API вернул HTTP {response.status_code}: {detail[:1200]}")
        return response.json()


def status_label(value):
    if isinstance(value, dict):
        return value.get("status") or value.get("state") or json.dumps(value, ensure_ascii=False)
    return value or "не указан"


def short_json(value, limit=180):
    if value in (None, {}, [], ""):
        return "нет данных"
    result = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return result if len(result) <= limit else result[:limit - 1] + "…"


def campaign_keyboard(items):
    rows = []
    for item in items[:20]:
        campaign_id = item.get("id")
        if not campaign_id:
            continue
        name = str(item.get("name") or f"Кампания {campaign_id}")
        status = str(status_label(item.get("status") or item.get("vkads_status")))
        icon = "🟢" if status == "active" else ("⏸" if status == "blocked" else "⚪")
        label = f"{icon} {name[:30]} · {campaign_id}"
        rows.append([InlineKeyboardButton(label[:60], callback_data=f"campaign:{campaign_id}")])
    rows.append([InlineKeyboardButton("⬅️ Главное меню", callback_data="main_menu")])
    return InlineKeyboardMarkup(rows)


def format_campaign_detail(data):
    campaign = data.get("campaign") or {}
    groups = data.get("ad_groups") or []
    banners = data.get("banners") or []
    lines = [
        f"📢 {campaign.get('name') or 'Кампания'}",
        f"ID: {campaign.get('id', '—')}",
        f"Статус: {status_label(campaign.get('status'))}",
    ]
    if campaign.get("vkads_status"):
        lines.append(f"Статус показа VK: {short_json(campaign.get('vkads_status'))}")
    if campaign.get("date_start") or campaign.get("date_end"):
        lines.append(f"Период: {campaign.get('date_start') or '—'} — {campaign.get('date_end') or '—'}")
    if campaign.get("budget_limit_day") is not None:
        lines.append(f"Дневной лимит: {campaign.get('budget_limit_day')}")
    if campaign.get("budget_limit") is not None:
        lines.append(f"Общий лимит: {campaign.get('budget_limit')}")

    lines.append(f"\n📁 Группы объявлений: {len(groups)}")
    for group in groups[:20]:
        lines.append(
            f"• {group.get('name') or 'Без названия'} (ID {group.get('id', '—')})"
            f"\n  Статус группы: {status_label(group.get('status'))}"
        )
        if group.get("issues"):
            lines.append(f"  Причины остановки: {short_json(group.get('issues'), 220)}")
        if group.get("targetings"):
            lines.append(f"  Аудитория: {short_json(group.get('targetings'), 260)}")
        if group.get("budget_limit_day") is not None:
            lines.append(f"  Дневной лимит группы: {group.get('budget_limit_day')}")

    lines.append(f"\n🖼 Объявления: {len(banners)}")
    for banner in banners[:20]:
        textblocks = banner.get("textblocks") or {}
        title = ""
        text = ""
        if isinstance(textblocks, dict):
            primary = textblocks.get("primary") or {}
            if isinstance(primary, dict):
                title = primary.get("title") or ""
                text = primary.get("text") or ""
        lines.append(
            f"• {banner.get('name') or title or 'Объявление'} (ID {banner.get('id', '—')})"
            f"\n  Статус: {status_label(banner.get('status'))}; модерация: {status_label(banner.get('moderation_status'))}; показ: {status_label(banner.get('delivery'))}"
        )
        if title:
            lines.append(f"  Заголовок: {title[:180]}")
        if text:
            lines.append(f"  Текст: {text[:240]}")
        if banner.get("issues"):
            lines.append(f"  Причины: {short_json(banner.get('issues'), 200)}")
        if banner.get("content"):
            lines.append(f"  Креатив: {short_json(banner.get('content'), 180)}")

    limits = data.get("limits") or {}
    if limits.get("groups_truncated") or limits.get("banners_truncated"):
        lines.append("\n⚠️ Показан неполный список объектов: достигнут защитный лимит выгрузки.")
    result = "\n".join(lines)
    return result if len(result) <= 3900 else result[:3870] + "\n… (часть данных скрыта, полный ответ доступен через API)"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    log.info("START handler entered: user_id=%s", update.effective_user.id if update.effective_user else None)
    if not allowed(update):
        await update.effective_message.reply_text("Доступ закрыт. Этот бот предназначен для владельца рекламного кабинета.")
        return
    await update.effective_message.reply_text(
        "RAMZES ADS AI\n\nУправление рекламой, статистика и контроль обращений.\nЗапуск рекламы и изменение бюджета доступны только после отдельного подтверждения.",
        reply_markup=MENU,
    )


async def menu_action(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not allowed(update):
        await query.edit_message_text("Доступ закрыт.")
        return
    action = query.data

    if action == "main_menu":
        await query.edit_message_text("RAMZES ADS AI\nВыбери раздел:", reply_markup=MENU)
        return

    if action == "campaigns":
        try:
            data = await api_get("/api/vk/campaigns", {"limit": 100, "offset": 0})
            items = data.get("items", []) if isinstance(data, dict) else []
            count = data.get("count", len(items)) if isinstance(data, dict) else len(items)
            if not items:
                await query.edit_message_text("VK Ads не вернул кампании.", reply_markup=MENU)
                return
            await query.edit_message_text(
                f"📢 Кампании VK Ads: {count}\nВыбери кампанию, чтобы открыть группы, объявления, креативы и статусы:",
                reply_markup=campaign_keyboard(items),
            )
        except Exception as exc:
            await query.edit_message_text(f"Не удалось получить кампании: {exc}", reply_markup=MENU)
        return

    if action.startswith("campaign:"):
        campaign_id = action.split(":", 1)[1]
        try:
            data = await api_get(f"/api/vk/campaigns/{campaign_id}")
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("📊 Статистика кампании", callback_data=f"cstats:{campaign_id}")],
                [InlineKeyboardButton("📁 Статистика групп", callback_data=f"gstats:{campaign_id}")],
                [InlineKeyboardButton("🖼 Статистика объявлений", callback_data=f"bstats:{campaign_id}")],
                [InlineKeyboardButton("⬅️ К списку кампаний", callback_data="campaigns")],
                [InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")],
            ])
            await query.edit_message_text(format_campaign_detail(data), reply_markup=keyboard)
        except Exception as exc:
            await query.edit_message_text(f"Не удалось открыть кампанию {campaign_id}: {exc}", reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ К списку кампаний", callback_data="campaigns")]
            ]))
        return

    if action.startswith("cstats:"):
        campaign_id = action.split(":", 1)[1]
        try:
            end = date.today()
            start_date = end - timedelta(days=6)
            data = await api_get("/api/vk/statistics", {
                "level": "ad_plans", "ids": campaign_id,
                "date_from": start_date.isoformat(), "date_to": end.isoformat()
            })
            text = f"📊 Кампания {campaign_id}\nСтатистика за 7 дней ({start_date} — {end}):\n{short_json(data, 3200)}"
            await query.edit_message_text(text[:3900], reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ К кампании", callback_data=f"campaign:{campaign_id}")],
                [InlineKeyboardButton("📢 К списку кампаний", callback_data="campaigns")],
            ]))
        except Exception as exc:
            await query.edit_message_text(f"Не удалось получить статистику: {exc}", reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ К кампании", callback_data=f"campaign:{campaign_id}")]
            ]))
        return

    if action.startswith("gstats:") or action.startswith("bstats:"):
        campaign_id = action.split(":", 1)[1]
        level = "ad_groups" if action.startswith("gstats:") else "banners"
        title = "группам объявлений" if level == "ad_groups" else "объявлениям"
        try:
            detail = await api_get(f"/api/vk/campaigns/{campaign_id}")
            collection_key = "ad_groups" if level == "ad_groups" else "banners"
            object_ids = [
                str(item.get("id")) for item in (detail.get(collection_key) or [])
                if item.get("id")
            ]
            if not object_ids:
                result_text = f"По этой кампании пока нет объектов для статистики."
            else:
                end = date.today()
                start_date = end - timedelta(days=6)
                data = await api_get("/api/vk/statistics", {
                    "level": level, "ids": ",".join(object_ids[:100]),
                    "date_from": start_date.isoformat(), "date_to": end.isoformat()
                })
                result_text = (
                    f"📊 Статистика по {title} кампании {campaign_id} "
                    f"за 7 дней ({start_date} — {end}):\\n{short_json(data, 3000)}"
                )
            await query.edit_message_text(result_text[:3900], reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ К кампании", callback_data=f"campaign:{campaign_id}")],
                [InlineKeyboardButton("📢 К списку кампаний", callback_data="campaigns")],
            ]))
        except Exception as exc:
            await query.edit_message_text(f"Не удалось получить статистику по {title}: {exc}", reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ К кампании", callback_data=f"campaign:{campaign_id}")]
            ]))
        return


    if action == "history":
        try:
            data = await api_get("/api/vk/statistics/history")
            campaigns = data.get("campaigns") or []
            labels = {
                "shows": "показы", "impressions": "показы",
                "clicks": "клики", "spent": "расход", "spent_rub": "расход",
                "goals": "цели", "conversions": "конверсии",
                "ctr": "CTR", "cpc": "CPC", "cpm": "CPM",
            }
            lines = [
                "🗂 ИСТОРИЧЕСКАЯ СТАТИСТИКА VK ADS",
                f"Период: {data.get('date_from') or '—'} — {data.get('date_to') or '—'}",
                f"Кампаний: {data.get('campaign_count', len(campaigns))} · запросов к VK: {data.get('chunks', 0)}",
                "",
            ]
            if not campaigns:
                lines.append("VK не вернул кампании или статистику.")
            for campaign in campaigns:
                totals = campaign.get("totals") or {}
                lines.append(f"• {campaign.get('name') or campaign.get('id')} (ID {campaign.get('id')})")
                lines.append(f"  Статус: {status_label(campaign.get('status'))}; строк статистики: {campaign.get('rows', 0)}")
                if totals:
                    for key, value in totals.items():
                        label = labels.get(key, key)
                        if isinstance(value, float):
                            value = round(value, 2)
                        lines.append(f"  {label}: {value}")
                else:
                    lines.append("  Статистика: нет данных за выбранный период")
                lines.append("")
            lines.append("Показатели приведены по данным VK; отсутствующие значения не заменялись нулями.")
            result_text = "\\n".join(lines)
            await query.edit_message_text(result_text[:3900], reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Обновить отчёт", callback_data="history")],
                [InlineKeyboardButton("📢 К списку кампаний", callback_data="campaigns")],
                [InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")],
            ]))
        except Exception as exc:
            await query.edit_message_text(f"Не удалось получить историческую статистику: {exc}", reply_markup=MENU)
        return

    if action == "status":
        try:
            data = await api_get("/api/status")
            await query.edit_message_text("Подключение к рекламному API:\n" + short_json(data, 3200), reply_markup=MENU)
        except Exception as exc:
            await query.edit_message_text(f"Не удалось проверить API: {exc}", reply_markup=MENU)
        return

    if action == "stats":
        try:
            end = date.today()
            start_date = end - timedelta(days=6)
            data = await api_get("/api/vk/statistics", {"date_from": start_date.isoformat(), "date_to": end.isoformat()})
            await query.edit_message_text(
                f"📊 Статистика по кампаниям за 7 дней ({start_date} — {end}):\n{short_json(data, 3200)}",
                reply_markup=MENU,
            )
        except Exception as exc:
            await query.edit_message_text(f"Не удалось получить статистику: {exc}", reply_markup=MENU)
        return

    messages = {
        "photo_help": "Приём и постоянное хранение фото подключим следующим этапом. Пока не отправляй сюда рабочие фото: сохранение в надёжное хранилище ещё не настроено.",
        "leads_help": "Учёт обращений, записей и оплаченных клиентов подключим отдельным этапом. Рекламные клики сами по себе не подтверждают факт записи или оплаты.",
        "competitors_help": "Раздел анализа конкурентов будет использовать только публично доступные данные. Бюджеты и конверсии конкурентов по открытым данным достоверно не определить.",
        "marketing_help": "ИИ-маркетолог будет анализировать креативы, аудитории и результаты. Рекомендации не запускают рекламу автоматически.",
        "budget_help": "Здесь будут расходы, лимиты и прогноз. Изменение бюджета потребует отдельного подтверждения.",
    }
    await query.edit_message_text(messages.get(action, "Раздел готовится."), reply_markup=MENU)


async def telegram_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.error("Telegram handler error: %r", context.error)


async def reject_unconfigured_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    await update.effective_message.reply_text(
        "Фото пока не сохранено: постоянное хранилище ещё не подключено. Не хочу создавать впечатление, что файл уже добавлен в рекламный кабинет."
    )


@asynccontextmanager
async def lifespan(_: FastAPI):
    global telegram_app
    if BOT_TOKEN:
        telegram_app = Application.builder().token(BOT_TOKEN).build()
        telegram_app.add_handler(CommandHandler("start", start))
        telegram_app.add_handler(CommandHandler("reset_vk_tokens", reset_vk_tokens))
        telegram_app.add_handler(CallbackQueryHandler(menu_action))
        telegram_app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, reject_unconfigured_media))
        telegram_app.add_error_handler(telegram_error_handler)
        await telegram_app.initialize()
        await telegram_app.start()
        await telegram_app.bot.set_webhook(
            url=WEBHOOK_URL,
            secret_token=WEBHOOK_SECRET,
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=True,
        )
        log.info("Telegram webhook registered")
    else:
        log.warning("TELEGRAM_BOT_TOKEN is not configured; health endpoint remains available")
    yield
    if telegram_app:
        if telegram_app.running:
            await telegram_app.stop()
        await telegram_app.shutdown()


app = FastAPI(title="RAMZES ADS AI Telegram", version="0.2.0", lifespan=lifespan)


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request, x_telegram_bot_api_secret_token: str | None = Header(default=None)):
    if not BOT_TOKEN or not telegram_app:
        raise HTTPException(status_code=503, detail="Telegram bot is not initialized")
    if x_telegram_bot_api_secret_token != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Invalid webhook secret")
    try:
        payload = await request.json()
        update = Update.de_json(payload, telegram_app.bot)
        log.info("Webhook update received: update_id=%s user_id=%s has_message=%s", update.update_id, update.effective_user.id if update.effective_user else None, bool(update.effective_message))
        await telegram_app.process_update(update)
    except Exception:
        log.exception("Failed to process Telegram webhook update")
        raise HTTPException(status_code=500, detail="Update processing failed")
    return {"ok": True}


@app.get("/health")
async def health():
    return {
        "service": "ramzes-ads-ai-telegram",
        "status": "ok",
        "telegram_configured": bool(BOT_TOKEN),
        "agent_api_configured": bool(AGENT_API_KEY),
    }
