import asyncio
import json
import hashlib
import logging
import os
from datetime import date, timedelta
from contextlib import asynccontextmanager

import httpx
from telegram.error import BadRequest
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
    [InlineKeyboardButton("📥 Заявки VK Ads", callback_data="leads_help"), InlineKeyboardButton("🧾 Лид-формы", callback_data="lead_forms")],
    [InlineKeyboardButton("💬 Сообщения сообщества", callback_data="community_help")],
    [InlineKeyboardButton("🧠 Анализ обращений", callback_data="community_analyze")],
    [InlineKeyboardButton("📷 Загрузить фото", callback_data="photo_help")],
    [InlineKeyboardButton("🎓 Консультант по рекламе", callback_data="consultant_help")],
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


STATUS_RU = {
    "active": "активна", "blocked": "заблокирована", "deleted": "удалена",
    "archived": "в архиве", "paused": "приостановлена", "stopped": "остановлена",
    "not_active": "не активна", "not_delivering": "не показывается",
    "allowed": "одобрено", "rejected": "отклонено", "pending": "на проверке",
    "moderation": "на модерации", "draft": "черновик", "running": "идёт",
    "finished": "завершена", "limited": "ограничена",
}
ISSUE_RU = {
    "ARCHIVED": "Объект удалён или архивирован в VK.",
    "AD_PLAN_STOPPED": "Кампания остановлена.",
    "OUT_OF_DATE_END": "Срок размещения завершён.",
    "BUDGET_EXHAUSTED": "Исчерпан бюджет.",
    "MODERATION_REJECTED": "Объявление отклонено модерацией.",
}



def short_json(data, limit=3200):
    """Render API status as compact, readable JSON for Telegram."""
    try:
        rendered = json.dumps(data, ensure_ascii=False, indent=2, default=str)
    except (TypeError, ValueError):
        rendered = str(data)
    if len(rendered) > limit:
        rendered = rendered[:limit - 24] + "\n… (ответ сокращён)"
    return rendered

def classify_community_message(text):
    """Conservative first-pass triage based only on the latest message text."""
    value = (text or "").lower().replace("ё", "е")
    if not value.strip():
        return ("НУЖЕН ПРОСМОТР", "Нет текста: возможно вложение или фото", 1)
    spam_terms = ("маркетинговое агентство", "привлекаем клиентов", "оформлением групп", "создам обложку",
                  "распродажа", "тату картриджи", "качественные иглы", "отправить тестовые заявки",
                  "заработок", "криптовалют", "ставки", "перейдите по ссылке")
    if any(term in value for term in spam_terms) or "http://" in value or "https://" in value:
        return ("СПАМ / ПРЕДЛОЖЕНИЕ", "Похоже на рекламу, рассылку или внешнее предложение", 0)
    refusal_terms = ("передумал", "передумала", "не актуально", "неактуально", "не ждите", "отмен")
    if any(term in value for term in refusal_terms):
        return ("ОТКАЗ / ОТМЕНА", "Клиент сообщает об отказе или отмене", 0)
    booking_terms = ("запис", "сеанс", "перенести", "перенос", "дата", "время", "свободн", "подтвержда", "в силе")
    price_terms = ("сколько стоит", "цена", "стоимость", "прайс", "сколько будет", "бюджет")
    intent_terms = ("хочу тату", "хочу сделать", "хочу набить", "можно запис", "интересует тату", "эскиз", "идея тату")
    if any(term in value for term in booking_terms):
        return ("ЗАПИСЬ / СЕАНС", "Есть признаки обсуждения записи или действующего сеанса", 3)
    if any(term in value for term in price_terms):
        return ("ВОПРОС О ЦЕНЕ", "Клиент спрашивает о стоимости", 3)
    if any(term in value for term in intent_terms):
        return ("ПОТЕНЦИАЛЬНЫЙ КЛИЕНТ", "Есть явный интерес к татуировке", 3)
    question_terms = ("здравствуйте", "привет", "подскаж", "можно ли", "как", "где", "когда", "добрый день")
    if "?" in value or any(term in value for term in question_terms):
        return ("ВОПРОС КЛИЕНТА", "Похоже на вопрос; нужно открыть переписку", 2)
    if any(term in value for term in ("спасибо", "ок", "оке", "понял", "хорошо", "🙌", "🙏")):
        return ("ОБЫЧНЫЙ ОТВЕТ", "Короткая реакция; контекста недостаточно", 1)
    return ("НУЖЕН ПРОСМОТР", "Недостаточно признаков для уверенной классификации", 1)


def conversation_preview(item, profiles):
    conv = item.get("conversation") or {}
    last = conv.get("last_message") or item.get("last_message") or {}
    peer = conv.get("peer") or {}
    sender_id = str(last.get("from_id") or peer.get("id") or "")
    profile = profiles.get(sender_id) or {}
    name = " ".join(x for x in [profile.get("first_name"), profile.get("last_name")] if x).strip()
    if not name:
        name = (conv.get("chat_settings") or {}).get("title") or f"Диалог {peer.get('id', '—')}"
    message = str(last.get("text") or "").replace("\\n", " ").strip()
    timestamp = last.get("date")
    if isinstance(timestamp, (int, float)):
        from datetime import datetime
        timestamp = datetime.fromtimestamp(timestamp).strftime("%d.%m.%Y %H:%M")
    return name, message, timestamp



def classify_community_history(messages):
    """Conservative triage based on incoming client messages only.

    VK history rows are newest-first (rev=0); out=1 are community/master replies
    and must not be used as evidence of client intent.
    """
    rows = [m for m in (messages or []) if isinstance(m, dict)]
    if not rows:
        return ("НУЖЕН ПРОСМОТР", "История недоступна или пуста", 1, "")

    has_direction = any("out" in m for m in rows)
    if not has_direction:
        return ("НУЖЕН ПРОСМОТР", "VK не передал направление сообщений (out); нельзя надёжно отделить клиента от мастера", 1,
                str(rows[0].get("text") or "").strip())
    incoming = [m for m in rows if str(m.get("out")) in ("0", "False", "false")]
    if not incoming:
        return ("НУЖЕН ПРОСМОТР", "Не удалось определить сообщения клиента по полю out", 1,
                str(rows[0].get("text") or "").strip())

    latest_row = incoming[0]
    latest = str(latest_row.get("text") or "").strip()
    if not latest:
        return ("НУЖЕН ПРОСМОТР", "Последнее сообщение клиента содержит вложение или не имеет текста", 1, "")

    current = latest.lower().replace("ё", "е")
    client_texts = [str(m.get("text") or "").strip() for m in incoming if str(m.get("text") or "").strip()]
    joined = " ".join(client_texts).lower().replace("ё", "е")

    spam_terms = (
        "маркетинговое агентство", "привлекаем клиентов", "привлечение новых клиентов",
        "не обязательно каждый день снимать видео", "оформлением групп",
        "создам обложку", "распродажа", "тату картриджи", "качественные иглы",
        "отправить тестовые заявки", "представляю компанию", "предлагаем услуги",
        "занимаюсь продвижением", "разработка сайтов", "смм", "smm",
        "рекламное агентство", "маркетинговые услуги", "продвижение вашего бизнеса"
    )
    if any(term in joined for term in spam_terms) or "http://" in current or "https://" in current:
        return ("СПАМ / ПРЕДЛОЖЕНИЕ", "В сообщениях клиента обнаружено коммерческое предложение или внешняя ссылка", 0, latest)

    refusal_terms = ("передумал", "передумала", "не актуально", "неактуально", "не ждите", "отмен", "пока отложить")
    if any(term in current for term in refusal_terms):
        return ("ОТКАЗ / ОТЛОЖЕНО", "Последнее сообщение клиента сообщает об отказе или переносе решения", 0, latest)

    # A direct booking/appointment statement has priority over generic acknowledgements.
    booking_now = ("хочу записаться", "можно записаться", "запишите меня", "давайте запишемся",
                   "перенести сеанс", "перенести запись", "подтверждаю запись", "в силе")
    booking_context = ("запись", "сеанс", "тату", "эскиз", "дата", "время", "мастер")
    if any(term in current for term in booking_now):
        return ("ЗАПИСЬ / СЕАНС", "Клиент прямо обсуждает запись или подтверждает договорённость", 3, latest)

    intent_terms = ("хочу тату", "хочу сделать тату", "хочу набить", "интересует тату", "хочу татуировку",
                    "можно сделать тату", "ищу тату мастера")
    if any(term in current for term in intent_terms):
        return ("ПОТЕНЦИАЛЬНЫЙ КЛИЕНТ", "В последнем сообщении клиента явно выражен интерес к татуировке", 3, latest)

    price_phrases = ("сколько стоит", "сколько будет стоить", "какая цена", "какова стоимость",
                     "можно узнать стоимость", "подскажите цену", "прайс")
    if any(term in current for term in price_phrases) or (
        "стоимость" in current and ("?" in current or "сколько" in current or "подскаж" in current)
    ):
        return ("ВОПРОС О ЦЕНЕ", "Последнее сообщение клиента содержит прямой вопрос о стоимости", 2, latest)

    acknowledgements = ("спасибо", "ок", "оке", "понял", "поняла", "хорошо", "ладно", "🙌", "🙏", "👍")
    compact = current.strip(" .,!…")
    if compact in acknowledgements or (len(compact) <= 18 and any(term in compact for term in acknowledgements)):
        return ("ДИАЛОГ ЗАВЕРШЁН", "Последнее сообщение — благодарность или короткое подтверждение; нового запроса не видно", 0, latest)

    if "?" in current or any(term in current for term in ("подскаж", "можно ли", "как", "где", "когда", "добрый день")):
        return ("ВОПРОС КЛИЕНТА", "Последнее сообщение клиента содержит вопрос; смысл требует проверки", 1, latest)

    # Mentions of price/booking elsewhere in the history are not enough:
    # they may belong to the master's replies or an old, closed topic.
    return ("НУЖЕН ПРОСМОТР", "В последнем сообщении нет однозначного намерения; автоматический вывод ненадёжен", 1, latest)


def conversation_peer_id(item):
    conv = item.get("conversation") or {}
    peer = conv.get("peer") or {}
    value = peer.get("id") or item.get("peer_id")
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def conversation_age(timestamp):
    if not isinstance(timestamp, (int, float)):
        return "давность неизвестна"
    from datetime import datetime, timezone
    days = max(0, (datetime.now(timezone.utc).timestamp() - float(timestamp)) / 86400)
    if days <= 30:
        return "актуальное · до 30 дней"
    if days <= 180:
        return "старое · 1–6 месяцев"
    return "архивное · более 6 месяцев"

def format_vk_lead(item):
    contact = item.get("contact_info") or {}
    name = " ".join(x for x in [contact.get("first_name")] if x) or "Имя не указано"
    lines = [
        f"👤 {name}",
        f"📞 {contact.get('phone') or 'Телефон не указан'}",
    ]
    if contact.get("email"):
        lines.append(f"✉️ {contact['email']}")
    if contact.get("city"):
        lines.append(f"📍 {contact['city']}")
    lines.append(f"🕒 {item.get('created_at') or 'Дата не указана'}")
    lines.append(f"Форма: {item.get('form_name') or item.get('form_id') or 'не указана'}")
    if item.get("ad_plan_id"):
        lines.append(f"Кампания: {item['ad_plan_id']}")
    if item.get("ad_group_id"):
        lines.append(f"Группа: {item['ad_group_id']}")
    if item.get("banner_id"):
        lines.append(f"Объявление: {item['banner_id']}")
    for answer in item.get("answers") or []:
        if not isinstance(answer, dict):
            continue
        question = answer.get("question") or answer.get("question_text") or answer.get("name") or "Ответ"
        value = answer.get("answer") or answer.get("value") or answer.get("text")
        if value not in (None, ""):
            lines.append(f"• {question}: {value}")
    return "\n".join(lines)


def status_label(value):
    if isinstance(value, dict):
        value = value.get("status") or value.get("state") or "не указан"
    if value is None or value == "":
        return "не указан"
    raw = str(value)
    return STATUS_RU.get(raw.lower(), raw.replace("_", " ").lower())


def campaign_keyboard(items):
    """Build a compact campaign selector from VK Ads campaign objects."""
    rows = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        campaign_id = (
            item.get("id")
            or item.get("campaign_id")
            or item.get("ad_plan_id")
        )
        if campaign_id is None:
            continue
        name = item.get("name") or item.get("title") or f"Кампания {campaign_id}"
        status = status_label(item.get("status") or item.get("state"))
        label = f"{str(name).strip()} · {status}"
        if len(label) > 58:
            label = label[:55] + "..."
        rows.append([InlineKeyboardButton(label, callback_data=f"campaign:{campaign_id}")])
    rows.append([InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")])
    return InlineKeyboardMarkup(rows)


def issue_text(value):
    if not value:
        return None
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return str(value)
    messages = []
    for issue in value:
        if isinstance(issue, dict):
            code = str(issue.get("code") or "")
            msg = ISSUE_RU.get(code, issue.get("message") or code or "Причина не указана")
            if msg not in messages:
                messages.append(msg)
        elif str(issue) not in messages:
            messages.append(str(issue))
    return "; ".join(messages) if messages else None


def audience_summary(targetings):
    if not isinstance(targetings, dict):
        return None
    parts = []
    age = targetings.get("age")
    if isinstance(age, dict):
        ages = age.get("age_list") or []
        if ages:
            valid = [int(x) for x in ages if isinstance(x, (int, float))]
            if valid:
                parts.append(f"возраст {min(valid)}–{max(valid)}")
    sex = targetings.get("sex")
    if sex in (1, "1"):
        parts.append("мужчины")
    elif sex in (2, "2"):
        parts.append("женщины")
    elif sex in (0, "0"):
        parts.append("любой пол")
    geo = targetings.get("geo") or targetings.get("geo_regions")
    if geo:
        parts.append("география задана")
    return ", ".join(parts) if parts else "настройки аудитории заданы"


def _metric_value(base, key):
    aliases = {
        "shows": ("shows", "impressions"),
        "clicks": ("clicks",),
        "goals": ("goals", "conversions"),
        "spent": ("spent", "spent_rub"),
        "ctr": ("ctr",),
        "cpc": ("cpc",),
        "cpm": ("cpm",),
    }
    if not isinstance(base, dict):
        return None
    for candidate in aliases.get(key, (key,)):
        if candidate in base and base[candidate] not in (None, ""):
            return base[candidate]
    return None


def _fmt_metric(value, decimals=0):
    if value is None:
        return "нет данных"
    try:
        number = float(value)
        rendered = f"{number:,.{decimals}f}".replace(",", " ").replace(".", ",")
        return rendered
    except (TypeError, ValueError):
        return str(value)


def _is_positive_metric(value):
    """Safely test VK metric values, which may arrive as numbers or numeric strings."""
    try:
        return float(value or 0) > 0
    except (TypeError, ValueError):
        return False


def format_statistics(data, title, period):
    data = data if isinstance(data, dict) else {}
    items = data.get("items") or []
    if not isinstance(items, list):
        items = []
    lines = [f"📊 {title}", f"Период: {period}", ""]
    totals = {"shows": 0.0, "clicks": 0.0, "goals": 0.0, "spent": 0.0}
    seen = {key: False for key in totals}
    campaign_count = 0
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict):
            continue
        total = item.get("total") or {}
        base = total.get("base") if isinstance(total, dict) else None
        if not isinstance(base, dict):
            base = item.get("base") or {}
        if not isinstance(base, dict):
            base = {}
        campaign_id = item.get("id") or item.get("ad_plan_id") or item.get("campaign_id")
        campaign_name = item.get("name") or (f"Кампания №{campaign_id}" if campaign_id else f"Кампания {index}")
        campaign_count += 1
        values = {key: _metric_value(base, key) for key in totals}
        for key, value in values.items():
            if value is None:
                continue
            try:
                totals[key] += float(value)
                seen[key] = True
            except (TypeError, ValueError):
                pass
        lines.append(f"▪️ {campaign_name}" + (f" · ID {campaign_id}" if campaign_id else ""))
        lines.append(f"   Показы: {_fmt_metric(values['shows'])} · Переходы: {_fmt_metric(values['clicks'])}")
        lines.append(f"   Целевые действия: {_fmt_metric(values['goals'])} · Расход: {_fmt_metric(values['spent'], 2)} ₽")
        rows = item.get("rows") or []
        if rows and isinstance(rows, list):
            active_days = 0
            for row in rows:
                row_base = row.get("base") or {} if isinstance(row, dict) else {}
                if any(_is_positive_metric(_metric_value(row_base, k)) for k in ("shows", "clicks", "goals", "spent")):
                    active_days += 1
            if active_days:
                lines.append(f"   Дни с активностью: {active_days}")
        lines.append("")
    if not campaign_count:
        return "\n".join(lines + ["VK не вернул статистику по кампаниям за выбранный период."])
    lines.extend([
        "ИТОГО ПО КАМПАНИЯМ",
        f"Кампаний в отчёте: {campaign_count}",
        f"Показы: {_fmt_metric(totals['shows'] if seen['shows'] else None)}",
        f"Переходы: {_fmt_metric(totals['clicks'] if seen['clicks'] else None)}",
        f"Целевые действия: {_fmt_metric(totals['goals'] if seen['goals'] else None)}",
        f"Расход: {_fmt_metric(totals['spent'] if seen['spent'] else None, 2)} ₽",
        "",
    ])
    if not any(seen.values()):
        lines.append("Вывод: VK вернул кампании, но не вернул числовые метрики за этот период. Это не подтверждает нулевые показы или расходы.")
    else:
        ctr = (totals["clicks"] / totals["shows"] * 100) if seen["clicks"] and seen["shows"] and totals["shows"] else None
        lines.append(f"CTR по суммарным данным: {_fmt_metric(ctr, 2)}%")
        lines.append("Вывод: отсутствующие метрики отмечены как «нет данных» и не подменяются нулями.")
    return "\n".join(lines)

def format_campaign_detail(data):
    campaign = data.get("campaign") or {}
    groups = data.get("ad_groups") or []
    banners = data.get("banners") or []
    vk_status = campaign.get("vkads_status") or {}
    lines = [
        f"📢 {campaign.get('name') or 'Кампания'}",
        f"ID: {campaign.get('id', '—')}",
        f"Статус: {status_label(campaign.get('status'))}",
    ]
    if isinstance(vk_status, dict):
        major = vk_status.get("major_status") or vk_status.get("status")
        if major:
            lines.append(f"Статус VK: {status_label(major)}")
        codes = vk_status.get("codes") or []
        explanations = [ISSUE_RU.get(code, code.replace("_", " ").lower()) for code in codes]
        if explanations:
            lines.append("Причина: " + "; ".join(explanations))
    elif vk_status:
        lines.append(f"Статус VK: {status_label(vk_status)}")
    if campaign.get("date_start") or campaign.get("date_end"):
        lines.append(f"Период: {campaign.get('date_start') or '—'} — {campaign.get('date_end') or '—'}")
    if campaign.get("budget_limit_day") is not None:
        lines.append(f"Лимит в день: {campaign.get('budget_limit_day')} ₽")
    if campaign.get("budget_limit") is not None:
        lines.append(f"Общий лимит: {campaign.get('budget_limit')} ₽")

    lines.append(f"\n📁 ГРУППЫ ОБЪЯВЛЕНИЙ — {len(groups)}")
    for idx, group in enumerate(groups, 1):
        lines.append(f"\n{idx}. {group.get('name') or 'Без названия'}")
        lines.append(f"   ID: {group.get('id', '—')} · Статус: {status_label(group.get('status'))}")
        reason = issue_text(group.get("issues"))
        if reason:
            lines.append(f"   Причина: {reason}")
        audience = audience_summary(group.get("targetings"))
        if audience:
            lines.append(f"   Аудитория: {audience}")
        if group.get("budget_limit_day") is not None:
            lines.append(f"   Лимит группы: {group.get('budget_limit_day')} ₽")

    lines.append(f"\n🖼 ОБЪЯВЛЕНИЯ — {len(banners)}")
    for idx, banner in enumerate(banners, 1):
        textblocks = banner.get("textblocks") or {}
        primary = textblocks.get("primary") or {} if isinstance(textblocks, dict) else {}
        title = primary.get("title") if isinstance(primary, dict) else None
        ad_name = banner.get("name") or title or f"Объявление {idx}"
        lines.append(f"\n{idx}. {ad_name}")
        lines.append(f"   ID: {banner.get('id', '—')}")
        lines.append(
            f"   Статус: {status_label(banner.get('status'))} · "
            f"Модерация: {status_label(banner.get('moderation_status'))} · "
            f"Показ: {status_label(banner.get('delivery'))}"
        )
        reason = issue_text(banner.get("issues"))
        if reason:
            lines.append(f"   Причина: {reason}")
        if title and title != ad_name:
            lines.append(f"   Заголовок: {str(title)[:140]}")
        ad_text = primary.get("text") if isinstance(primary, dict) else None
        if ad_text:
            lines.append(f"   Текст: {str(ad_text)[:180]}")
        content = banner.get("content") or {}
        if isinstance(content, dict):
            image = content.get("icon_256x256") or {}
            media_type = image.get("type") if isinstance(image, dict) else None
            if media_type:
                lines.append(f"   Креатив: {status_label(media_type)}")

    limits = data.get("limits") or {}
    if limits.get("groups_truncated") or limits.get("banners_truncated"):
        lines.append("\n⚠️ Показан не весь список: достигнут лимит выгрузки.")
    return "\n".join(lines)


def split_telegram_text(text, limit=3800):
    chunks, current = [], ""
    for line in text.splitlines():
        candidate = line if not current else current + "\n" + line
        if len(candidate) > limit and current:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks or ["Нет данных."]

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    log.info("START handler entered: user_id=%s", update.effective_user.id if update.effective_user else None)
    if not allowed(update):
        await update.effective_message.reply_text("Доступ закрыт. Этот бот предназначен для владельца рекламного кабинета.")
        return
    await update.effective_message.reply_text(
        "RAMZES ADS AI\n\nУправление рекламой, статистика и контроль обращений.\nЗапуск рекламы и изменение бюджета доступны только после отдельного подтверждения.",
        reply_markup=MENU,
    )


def consultant_reply(question: str) -> str:
    """Conservative first-version VK Ads consultant for RAMZES tattoo campaigns."""
    q = (question or "").lower().replace("ё", "е")
    intro = "🎓 КОНСУЛЬТАНТ RAMZES ADS AI\n"
    if any(x in q for x in ("бюджет", "сколько денег", "сколько влож", "расход")):
        return intro + (
            "Не стоит сразу отдавать большой бюджет одной кампании. Сначала тестируем связки «аудитория × креатив × предложение» и отдельно учитываем реальные обращения.\n\n"
            "Для расчёта пришли месячный лимит, средний чек, сколько новых клиентов можешь принять и что считаешь заявкой. Без этих данных конкретную сумму называть нельзя."
        )
    if any(x in q for x in ("аудитор", "таргет", "возраст", "географ", "интерес")):
        return intro + (
            "Для локальной тату-рекламы не стоит смешивать всех в одну аудиторию. Проверяем совершеннолетнюю аудиторию, географию Новосибирска и несколько отдельных сегментов. Интересы — гипотезы, их нужно сравнивать с широкой аудиторией.\n\n"
            "Напиши стиль тату и насколько далеко клиент готов ехать — предложу структуру групп."
        )
    if any(x in q for x in ("фото", "креатив", "картин", "видео", "баннер")):
        return intro + (
            "Креатив должен показывать саму работу крупно и без визуального шума. Тестируем сильные работы отдельно, а не сваливаем портфолио в один коллаж. В тексте нужны стиль, город и понятный следующий шаг. Используем только твои работы.\n\n"
            "Опиши работу (стиль, часть тела, размер, число сеансов) — помогу выбрать рекламный угол и написать текст."
        )
    if any(x in q for x in ("цель", "заявк", "сообщен", "лид", "переход")):
        return intro + (
            "Цель зависит от фактического пути записи. Если клиент пишет в сообщения сообщества — оптимизируемся под соответствующее действие; если заполняет лид-форму — под отправку формы. Клики не равны заявкам, а заявки не равны оплаченным сеансам.\n\n"
            "Где сейчас удобнее принимать заявки: сообщения VK, лид-форма или внешний сайт/мессенджер?"
        )
    if any(x in q for x in ("не работает", "нет заяв", "дорого", "результат", "клики")):
        return intro + (
            "Проверяем воронку по этапам:\n"
            "1) мало показов — доставка, аудитория или ставка;\n"
            "2) показы есть, кликов мало — креатив и предложение;\n"
            "3) клики есть, обращений нет — точка перехода и соответствие объявления;\n"
            "4) обращения есть, записей нет — цена, ответы и скорость обработки.\n\n"
            "Пришли период, показы, клики, расход и число реальных обращений. Без цифр причину определить нельзя."
        )
    if any(x in q for x in ("конкур", "другие мастера", "рынок")):
        return intro + (
            "По открытым объявлениям можно сравнить позиционирование, визуал, офферы и форматы. Бюджеты, заявки и продажи конкурентов нельзя достоверно узнать из публичной рекламы. Это будут гипотезы, а не доказательство эффективности.\n\n"
            "Уточни стиль и географию для сравнения."
        )
    return intro + (
        "Помогу разобрать цель кампании, аудиторию, географию, бюджет, креативы и результаты. Напиши, что именно настраиваешь или какую проблему видишь. "
        "Для анализа конкретной кампании укажи её ID и период. Я не буду выдавать предположения за проверенные данные кабинета."
    )


async def fallback_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Route ordinary text to the advisor only after entering consultant mode."""
    if not allowed(update):
        await update.effective_message.reply_text("Доступ закрыт.")
        return
    if context.user_data.get("consultant_mode"):
        await update.effective_message.reply_text(
            consultant_reply(update.effective_message.text or ""),
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🎓 Продолжить консультацию", callback_data="consultant_help")],
                [InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")],
            ]),
        )
        return
    await update.effective_message.reply_text(
        "Я на связи. Используй кнопки меню ниже — команда /start для продолжения работы не нужна.",
        reply_markup=MENU,
    )


async def safe_edit_message_text(query, *args, **kwargs):
    """Treat Telegram's identical-message response as a harmless no-op."""
    try:
        return await query.message.edit_text(*args, **kwargs)
    except BadRequest as exc:
        if "message is not modified" in str(exc).lower():
            log.info("Telegram message edit skipped: content and markup are unchanged")
            return None
        raise


async def run_commercial_community_audit(message):
    """Read-only audit of commercial signals across incoming messages in VK histories."""
    try:
        await message.edit_text("💰 Собираю коммерческие сигналы из историй VK…")
        first = await api_get("/api/vk/community/conversations", {"filter": "unanswered", "count": 50, "offset": 0})
        total = int(first.get("count") or 0)
        items = list(first.get("items") or [])
        profiles = {str(p.get("id")): p for p in (first.get("profiles") or []) if isinstance(p, dict)}
        offset = len(items)
        while offset < total:
            page = await api_get("/api/vk/community/conversations", {"filter": "unanswered", "count": 50, "offset": offset})
            page_items = page.get("items") or []
            if not page_items:
                break
            items.extend(page_items)
            for p in page.get("profiles") or []:
                if isinstance(p, dict):
                    profiles[str(p.get("id"))] = p
            offset += len(page_items)

        candidates = []
        errors = 0
        for start in range(0, len(items), 20):
            batch = items[start:start + 20]
            peer_ids = list(dict.fromkeys(pid for pid in (conversation_peer_id(x) for x in batch) if pid is not None))
            payload = await api_get("/api/vk/community/history-batch", {"peer_ids": ",".join(map(str, peer_ids))}) if peer_ids else {"items": {}}
            histories = payload.get("items") or {}
            for item in batch:
                peer_id = conversation_peer_id(item)
                hd = histories.get(str(peer_id)) or {}
                rows = hd.get("items") or []
                if hd.get("error") or not rows:
                    errors += 1
                    continue
                incoming = [m for m in rows if isinstance(m, dict) and str(m.get("out")) in ("0", "False", "false")]
                if not incoming:
                    continue
                latest = incoming[0]
                latest_text = str(latest.get("text") or "").strip()
                current = latest_text.lower().replace("ё", "е")
                refusal = any(x in current for x in ("передумал", "передумала", "не актуально", "неактуально", "отмен", "пока отложить"))
                ack = current.strip(" .,!…") in ("спасибо", "ок", "оке", "понял", "поняла", "хорошо", "ладно", "🙌", "🙏", "👍")
                spam = any(x in " ".join(str(m.get("text") or "").lower() for m in incoming) for x in
                           ("маркетинговое агентство", "привлекаем клиентов", "тату картриджи", "качественные иглы", "рекламное агентство", "предлагаем услуги"))
                if spam or refusal or ack:
                    continue
                all_texts = [str(m.get("text") or "").strip() for m in incoming if str(m.get("text") or "").strip()]
                intent_terms = ("хочу тату", "хочу сделать тату", "хочу набить", "ищу тату мастера", "интересует тату", "можно сделать тату")
                booking_terms = ("хочу записаться", "можно записаться", "запишите меня", "давайте запишемся", "перенести сеанс", "подтверждаю запись", "свободная дата", "свободное время")
                price_terms = ("сколько стоит", "сколько будет стоить", "какая цена", "какова стоимость", "подскажите цену", "прайс", "стоимость тату")
                evidence = []
                kind = None
                for text_value in all_texts:
                    low = text_value.lower().replace("ё", "е")
                    if any(term in low for term in booking_terms):
                        kind = "ЗАПИСЬ / СЕАНС"
                    elif any(term in low for term in intent_terms) and kind != "ЗАПИСЬ / СЕАНС":
                        kind = "ЯВНЫЙ ИНТЕРЕС"
                    elif any(term in low for term in price_terms) and kind not in ("ЗАПИСЬ / СЕАНС", "ЯВНЫЙ ИНТЕРЕС"):
                        kind = "ВОПРОС О ЦЕНЕ"
                    if any(term in low for term in booking_terms + intent_terms + price_terms):
                        evidence.append(text_value.replace("\\n", " ")[:180])
                if not kind:
                    continue
                conv = item.get("conversation") or {}
                last = conv.get("last_message") or item.get("last_message") or {}
                stamp = last.get("date")
                from datetime import datetime, timezone
                age_days = max(0, (datetime.now(timezone.utc).timestamp() - float(stamp)) / 86400) if isinstance(stamp, (int, float)) else None
                sender = str(latest.get("from_id") or (conv.get("peer") or {}).get("id") or "")
                profile = profiles.get(sender) or {}
                name = " ".join(x for x in (profile.get("first_name"), profile.get("last_name")) if x).strip() or f"Диалог {peer_id}"
                date_text = datetime.fromtimestamp(float(stamp), timezone.utc).strftime("%d.%m.%Y") if isinstance(stamp, (int, float)) else "дата неизвестна"
                status = "АКТУАЛЬНО" if age_days is not None and age_days <= 30 else ("СТАРОЕ" if age_days is not None and age_days <= 180 else "АРХИВ")
                candidates.append({"name": name, "kind": kind, "date": date_text, "age": age_days, "status": status,
                                   "latest": latest_text or "последнее сообщение без текста", "evidence": evidence[-2:]})

        rank = {"АКТУАЛЬНО": 0, "СТАРОЕ": 1, "АРХИВ": 2}
        candidates.sort(key=lambda x: (rank[x["status"]], x["age"] if x["age"] is not None else 99999))
        current = [x for x in candidates if x["status"] == "АКТУАЛЬНО"]
        older = [x for x in candidates if x["status"] != "АКТУАЛЬНО"]
        lines = [
            "💰 КОММЕРЧЕСКИЙ АУДИТ RAMZES",
            f"Проверено диалогов: {len(items)} · найдено коммерческих сигналов: {len(candidates)}",
            f"Истории с ошибкой/без данных: {errors}",
            "",
            f"🟢 Актуальные сигналы · до 30 дней: {len(current)}",
        ]
        for x in current[:12]:
            lines.append(f"• {x['name']} · {x['kind']} · {x['date']}")
            lines.append(f"  Последнее: {(x['latest'] or '—')[:140]}")
            for ev in x["evidence"][-1:]:
                lines.append(f"  Контекст: {ev[:140]}")
        lines.extend(["", f"🗂 Старые сигналы · старше 30 дней: {len(older)}"])
        for x in older[:18]:
            lines.append(f"• {x['name']} · {x['kind']} · {x['date']} · {x['status']}")
            if x["evidence"]:
                lines.append(f"  Сигнал: {x['evidence'][-1][:150]}")
        if not candidates:
            lines.append("Явных коммерческих сигналов в доступных текстах не обнаружено.")
        lines.extend(["", "Важно: это поиск фраз в последних 30 входящих сообщениях каждого диалога, а не подтверждённые покупки. Старые сигналы не считаются текущими лидами. Только чтение: сообщения не отправлялись и не помечались прочитанными."])
        report = "\n".join(lines)
        if len(report) > 3900:
            report = report[:3850] + "\n… отчёт сокращён."
        await message.edit_text(report, reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 Повторить коммерческий аудит", callback_data="community_commercial_audit")],
            [InlineKeyboardButton("🧠 Полный анализ обращений", callback_data="community_analyze")],
            [InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")],
        ]))
    except Exception as exc:
        log.exception("VK commercial audit failed")
        try:
            await message.edit_text(f"Не удалось завершить коммерческий аудит: {str(exc)[:700]}", reply_markup=MENU)
        except Exception:
            pass


async def run_full_community_analysis(message):
    """Analyze every unanswered VK community conversation in read-only batches."""
    try:
        await message.edit_text("🧠 Загружаю список неотвеченных диалогов RAMZES…")
        first = await api_get("/api/vk/community/conversations", {"filter": "unanswered", "count": 50, "offset": 0})
        total = int(first.get("count") or 0)
        items = list(first.get("items") or [])
        profiles = {
            str(p.get("id")): p for p in (first.get("profiles") or []) if isinstance(p, dict)
        }
        offset = len(items)
        while offset < total:
            page = await api_get("/api/vk/community/conversations", {"filter": "unanswered", "count": 50, "offset": offset})
            page_items = page.get("items") or []
            if not page_items:
                break
            items.extend(page_items)
            for page_profile in page.get("profiles") or []:
                if isinstance(page_profile, dict):
                    profiles[str(page_profile.get("id"))] = page_profile
            offset += len(page_items)

        records = []
        age_buckets = {
            "актуальное · до 30 дней": 0,
            "старое · 1–6 месяцев": 0,
            "архивное · более 6 месяцев": 0,
            "давность неизвестна": 0,
        }
        history_ok = 0
        history_errors = 0
        batch_size = 20

        for start in range(0, len(items), batch_size):
            batch = items[start:start + batch_size]
            peer_ids = list(dict.fromkeys(
                pid for pid in (conversation_peer_id(item) for item in batch) if pid is not None
            ))
            histories_data = await api_get(
                "/api/vk/community/history-batch",
                {"peer_ids": ",".join(map(str, peer_ids))}
            ) if peer_ids else {"items": {}}
            histories = histories_data.get("items") or {}

            for item in batch:
                name, preview, timestamp = conversation_preview(item, profiles)
                peer_id = conversation_peer_id(item)
                history_data = histories.get(str(peer_id)) or {}
                history = history_data.get("items") or []
                if history_data.get("error"):
                    history_errors += 1
                    label, reason, priority, latest = (
                        "НУЖЕН ПРОСМОТР", "VK не вернул историю: " + str(history_data.get("error"))[:100], 1, preview
                    )
                else:
                    if history:
                        history_ok += 1
                    else:
                        history_errors += 1
                    label, reason, priority, latest = classify_community_history(history)

                conv = item.get("conversation") or {}
                last = conv.get("last_message") or item.get("last_message") or {}
                age = conversation_age(last.get("date"))
                age_buckets[age] = age_buckets.get(age, 0) + 1
                records.append({
                    "name": name, "message": latest or preview or "Вложение или сообщение без текста",
                    "timestamp": timestamp, "reason": reason, "priority": priority,
                    "age": age, "label": label,
                })

            done = min(start + len(batch), len(items))
            await message.edit_text(
                f"🧠 Анализирую переписки RAMZES…\n"
                f"Проверено диалогов: {done} из {len(items)}\n"
                f"История получена: {history_ok} · ошибок/пустых историй: {history_errors}\n"
                "Сообщения не отправляются и не помечаются прочитанными."
            )

        category_counts = {}
        for record in records:
            category_counts[record["label"]] = category_counts.get(record["label"], 0) + 1

        recent = [r for r in records if r["age"] == "актуальное · до 30 дней"]
        hot = [r for r in recent if r["priority"] >= 3]
        warm = [r for r in recent if r["priority"] == 2]
        review = [r for r in recent if r["priority"] == 1]
        order = ["ПОТЕНЦИАЛЬНЫЙ КЛИЕНТ", "ЗАПИСЬ / СЕАНС", "ВОПРОС О ЦЕНЕ", "ВОПРОС КЛИЕНТА",
                 "НУЖЕН ПРОСМОТР", "ДИАЛОГ ЗАВЕРШЁН", "ОТКАЗ / ОТЛОЖЕНО", "СПАМ / ПРЕДЛОЖЕНИЕ"]
        lines = [
            "🧠 ПОЛНЫЙ АНАЛИЗ ОБРАЩЕНИЙ RAMZES",
            f"Проверено диалогов: {len(records)} из {total} неотвеченных",
            f"История: успешно получена для {history_ok}; ошибок/пустых историй: {history_errors}",
            "",
            "📅 ДАВНОСТЬ ПОСЛЕДНЕГО СООБЩЕНИЯ",
        ]
        for age, count in age_buckets.items():
            if count:
                lines.append(f"• {age}: {count}")
        lines.extend(["", "📊 КЛАССИФИКАЦИЯ ВСЕХ ДИАЛОГОВ"])
        for label in order:
            count = category_counts.get(label, 0)
            if count:
                lines.append(f"• {label}: {count}")

        def add_priority_section(title, entries):
            lines.append("")
            lines.append(f"{title} — {len(entries)}")
            for r in entries[:8]:
                preview = r["message"].replace("\n", " ").strip()
                if len(preview) > 90:
                    preview = preview[:87] + "..."
                lines.append(f"• {r['name']}: {preview}")
                if r["timestamp"]:
                    lines.append(f"  {r['timestamp']} · {r['reason'][:75]}")

        lines.extend(["", "🎯 ПРИОРИТЕТНЫЕ ОБРАЩЕНИЯ ЗА ПОСЛЕДНИЕ 30 ДНЕЙ"])
        add_priority_section("🔥 Горячие — явное намерение записаться/сделать тату", hot)
        add_priority_section("🟠 Тёплые — вопрос о цене или условиях", warm)
        add_priority_section("🟡 Требуют ручного просмотра", review)
        lines.extend([
            "",
            "Приоритет — предварительная оценка по тексту, а не подтверждённая готовность купить.",
            "Неотвеченные диалоги не равны новым заявкам. Анализ только для чтения: сообщения не отправлялись, не открывались вручную и не помечались прочитанными."
        ])
        report = "\n".join(lines)
        if len(report) > 3900:
            report = report[:3850] + "\n… отчёт сокращён Telegram."
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 Повторить полный анализ", callback_data="community_analyze")],
            [InlineKeyboardButton("💰 Коммерческий аудит", callback_data="community_commercial_audit")],
            [InlineKeyboardButton("💬 К диалогам", callback_data="community:unanswered")],
            [InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")],
        ])
        await message.edit_text(report, reply_markup=keyboard)
    except Exception as exc:
        log.exception("Full VK community analysis failed")
        try:
            await message.edit_text(
                f"Не удалось завершить полный анализ обращений: {str(exc)[:900]}",
                reply_markup=MENU,
            )
        except Exception:
            pass


async def menu_action(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not allowed(update):
        await safe_edit_message_text(query, "Доступ закрыт.")
        return
    action = query.data

    if action == "main_menu":
        await safe_edit_message_text(query, "RAMZES ADS AI\nВыбери раздел:", reply_markup=MENU)
        return

    if action == "consultant_help":
        context.user_data["consultant_mode"] = True
        await safe_edit_message_text(
            query,
            "🎓 КОНСУЛЬТАНТ ПО VK ADS\n\n"
            "Задавай вопросы обычными сообщениями: бюджет, аудитория, цель, креативы, конкуренты или проблемы с результатами.\n\n"
            "Это первая экспертная версия на проверяемых правилах, пока не полноценная LLM-модель и не автоматический просмотр всех настроек кабинета. "
            "Для разбора конкретной кампании укажи её ID и период. Ничего не запускается и бюджет не меняется.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")]]),
        )
        return

    if action == "campaigns":
        try:
            data = await api_get("/api/vk/campaigns", {"limit": 100, "offset": 0})
            items = data.get("items", []) if isinstance(data, dict) else []
            count = data.get("count", len(items)) if isinstance(data, dict) else len(items)
            if not items:
                await safe_edit_message_text(query, "VK Ads не вернул кампании.", reply_markup=MENU)
                return
            await safe_edit_message_text(query, 
                f"📢 Кампании VK Ads: {count}\nВыбери кампанию, чтобы открыть группы, объявления, креативы и статусы:",
                reply_markup=campaign_keyboard(items),
            )
        except Exception as exc:
            await safe_edit_message_text(query, f"Не удалось получить кампании: {exc}", reply_markup=MENU)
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
            pages = split_telegram_text(format_campaign_detail(data))
            await safe_edit_message_text(query, pages[0], reply_markup=keyboard)
            for page in pages[1:]:
                await context.bot.send_message(chat_id=query.message.chat_id, text=page)
        except Exception as exc:
            await safe_edit_message_text(query, f"Не удалось открыть кампанию {campaign_id}: {exc}", reply_markup=InlineKeyboardMarkup([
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
            text = format_statistics(data, f"Статистика кампании {campaign_id}", f"{start_date} — {end}")
            await safe_edit_message_text(query, text[:3900], reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ К кампании", callback_data=f"campaign:{campaign_id}")],
                [InlineKeyboardButton("📢 К списку кампаний", callback_data="campaigns")],
            ]))
        except Exception as exc:
            await safe_edit_message_text(query, f"Не удалось получить статистику: {exc}", reply_markup=InlineKeyboardMarkup([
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
                result_text = format_statistics(data, f"Статистика по {title} · кампания {campaign_id}", f"{start_date} — {end}")
            await safe_edit_message_text(query, result_text[:3900], reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ К кампании", callback_data=f"campaign:{campaign_id}")],
                [InlineKeyboardButton("📢 К списку кампаний", callback_data="campaigns")],
            ]))
        except Exception as exc:
            await safe_edit_message_text(query, f"Не удалось получить статистику по {title}: {exc}", reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ К кампании", callback_data=f"campaign:{campaign_id}")]
            ]))
        return


    if action == "history":
        try:
            data = await api_get("/api/vk/statistics/history")
            date_from = data.get("date_from") or "—"
            date_to = data.get("date_to") or "—"
            # Исторический endpoint может вернуть как список items VK, так и уже
            # агрегированные campaigns. Приводим оба варианта к одному отчёту.
            if isinstance(data.get("items"), list):
                report_data = data
            else:
                campaigns = data.get("campaigns") or []
                report_items = []
                for campaign in campaigns:
                    totals = campaign.get("totals") or {}
                    report_items.append({
                        "id": campaign.get("id"),
                        "name": campaign.get("name"),
                        "total": {"base": totals},
                        "rows": campaign.get("daily") or campaign.get("items") or [],
                    })
                report_data = {"items": report_items}
            result_text = format_statistics(
                report_data,
                "История всех рекламных кампаний",
                f"{date_from} — {date_to}",
            )
            footer = f"\n\nЗапросов к VK: {data.get('chunks', 0)}"
            result_text += footer
            await safe_edit_message_text(query, result_text[:3900], reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Обновить отчёт", callback_data="history")],
                [InlineKeyboardButton("📢 К списку кампаний", callback_data="campaigns")],
                [InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")],
            ]))
        except Exception as exc:
            await safe_edit_message_text(query, f"Не удалось получить историческую статистику: {exc}", reply_markup=MENU)
        return

    if action == "leads_help":
        try:
            data = await api_get("/api/vk/leads", {"limit": 10, "offset": 0})
            items = data.get("items", []) if isinstance(data, dict) else []
            count = data.get("count", len(items)) if isinstance(data, dict) else len(items)
            if not items:
                text = "📥 Новых заявок из лид-форм VK Ads не найдено."
            else:
                pages = [f"📥 Заявки из лид-форм VK Ads: {count} всего\nПоказаны последние {len(items)}\n"]
                pages.extend(format_vk_lead(item) for item in items if isinstance(item, dict))
                text = "\n\n".join(pages)
            await safe_edit_message_text(query, text[:3900], reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Обновить заявки", callback_data="leads_help")],
                [InlineKeyboardButton("🧾 Лид-формы", callback_data="lead_forms")],
                [InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")],
            ]))
        except Exception as exc:
            await safe_edit_message_text(query, f"Не удалось получить заявки VK Ads: {exc}", reply_markup=MENU)
        return

    if action == "lead_forms":
        try:
            data = await api_get("/api/vk/lead-forms", {"limit": 50, "offset": 0})
            items = data.get("items", []) if isinstance(data, dict) else []
            count = data.get("count", len(items)) if isinstance(data, dict) else len(items)
            lines = [f"🧾 Лид-формы VK Ads: {count}"]
            for item in items:
                if isinstance(item, dict):
                    lines.append(f"• {item.get('name') or 'Без названия'} · ID {item.get('id')} · заявок: {item.get('leads_count', '—')}")
            if not items:
                lines.append("VK Ads не вернул лид-формы.")
            await safe_edit_message_text(query, "\n".join(lines)[:3900], reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📥 Открыть заявки", callback_data="leads_help")],
                [InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")],
            ]))
        except Exception as exc:
            await safe_edit_message_text(query, f"Не удалось получить лид-формы VK Ads: {exc}", reply_markup=MENU)
        return


    if action == "community_commercial_audit":
        await safe_edit_message_text(
            query,
            "💰 Запускаю отдельный коммерческий аудит. Проверю входящие сообщения в истории каждого диалога; ничего не отправляю и не помечаю прочитанным."
        )
        context.application.create_task(run_commercial_community_audit(query.message))
        return

    if action == "community_analyze":
        await safe_edit_message_text(
            query,
            "🧠 Запускаю полный анализ всех неотвеченных диалогов.\n"
            "Буду обрабатывать их пакетами; это займёт некоторое время.\n"
            "Сообщения не отправляются и не помечаются прочитанными."
        )
        context.application.create_task(run_full_community_analysis(query.message))
        return

    if action.startswith("community:"):
        inbox_filter = action.split(":", 1)[1]
        filter_names = {"all": "Все диалоги", "unanswered": "Неотвеченные", "unread": "Непрочитанные", "important": "Важные"}
        try:
            data = await api_get("/api/vk/community/conversations", {"filter": inbox_filter, "count": 20, "offset": 0})
            items = data.get("items") or []
            profiles = {str(p.get("id")): p for p in (data.get("profiles") or []) if isinstance(p, dict)}
            lines = [f"💬 Сообщения RAMZES · {filter_names.get(inbox_filter, inbox_filter)}",
                     f"Всего в фильтре: {data.get('count', 0)} · Непрочитанных: {data.get('unread_count', 0)}", ""]
            if not items:
                lines.append("Диалогов в этом фильтре не найдено.")
            for idx, item in enumerate(items, 1):
                conv = item.get("conversation") or {}
                last = conv.get("last_message") or item.get("last_message") or {}
                peer = conv.get("peer") or {}
                sender_id = str(last.get("from_id") or peer.get("id") or "")
                profile = profiles.get(sender_id) or {}
                name = " ".join(x for x in [profile.get("first_name"), profile.get("last_name")] if x).strip()
                if not name:
                    name = (conv.get("chat_settings") or {}).get("title") or f"Диалог {peer.get('id', '—')}"
                preview = str(last.get("text") or "Вложение или сообщение без текста").replace("\n", " ")
                if len(preview) > 160:
                    preview = preview[:157] + "..."
                timestamp = last.get("date")
                if isinstance(timestamp, (int, float)):
                    from datetime import datetime
                    timestamp = datetime.fromtimestamp(timestamp).strftime("%d.%m.%Y %H:%M")
                lines.append(f"{idx}. {name}")
                lines.append(f"   {preview}")
                if timestamp:
                    lines.append(f"   {timestamp}")
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("⏳ Неотвеченные", callback_data="community:unanswered"), InlineKeyboardButton("🔴 Непрочитанные", callback_data="community:unread")],
                [InlineKeyboardButton("📥 Все", callback_data="community:all"), InlineKeyboardButton("⭐ Важные", callback_data="community:important")],
                [InlineKeyboardButton("🔄 Обновить", callback_data=f"community:{inbox_filter}"), InlineKeyboardButton("🏠 Меню", callback_data="main_menu")],
            ])
            await safe_edit_message_text(query, "\n".join(lines)[:3900], reply_markup=keyboard)
        except Exception as exc:
            await safe_edit_message_text(query, f"Не удалось получить сообщения сообщества: {exc}", reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Проверить подключение", callback_data="community_help")],
                [InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")],
            ]))
        return

    if action == "community_help":
        try:
            data = await api_get("/api/vk/community/status")
            if not data.get("connected"):
                error = data.get("error") or "Токен сообщества ещё не добавлен в настройки сервера."
                await safe_edit_message_text(query, "💬 Сообщения сообщества VK\n\nДоступ к API сообщества пока не подтверждён.\n" + str(error)[:700] + "\n\nНужен отдельный ключ доступа сообщества с правом «Сообщения сообщества».", reply_markup=MENU)
            else:
                await safe_edit_message_text(query, "💬 Подключение сообщества активно. Загружаю неотвеченные диалоги…", reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("⏳ Неотвеченные", callback_data="community:unanswered")],
                    [InlineKeyboardButton("📥 Все диалоги", callback_data="community:all")],
                    [InlineKeyboardButton("🔴 Непрочитанные", callback_data="community:unread")],
                ]))
                data = await api_get("/api/vk/community/conversations", {"filter": "unanswered", "count": 20, "offset": 0})
                items = data.get("items") or []
                profiles = {str(p.get("id")): p for p in (data.get("profiles") or []) if isinstance(p, dict)}
                lines = [f"💬 Неотвеченные диалоги RAMZES: {data.get('count', 0)}", f"Непрочитанных: {data.get('unread_count', 0)}", ""]
                for idx, item in enumerate(items, 1):
                    conv = item.get("conversation") or {}
                    last = conv.get("last_message") or item.get("last_message") or {}
                    peer = conv.get("peer") or {}
                    profile = profiles.get(str(last.get("from_id") or peer.get("id") or ""), {})
                    name = " ".join(x for x in [profile.get("first_name"), profile.get("last_name")] if x).strip() or f"Диалог {peer.get('id', '—')}"
                    preview = str(last.get("text") or "Вложение или сообщение без текста").replace("\\\n", " ")
                    lines.append(f"{idx}. {name} — {preview[:140]}")
                await safe_edit_message_text(query, "\\\n".join(lines)[:3900], reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("⏳ Неотвеченные", callback_data="community:unanswered"), InlineKeyboardButton("🔴 Непрочитанные", callback_data="community:unread")],
                    [InlineKeyboardButton("📥 Все диалоги", callback_data="community:all"), InlineKeyboardButton("⭐ Важные", callback_data="community:important")],
                    [InlineKeyboardButton("🔄 Обновить", callback_data="community_help"), InlineKeyboardButton("🏠 Меню", callback_data="main_menu")],
                ]))
        except Exception as exc:
            await safe_edit_message_text(query, f"Не удалось проверить подключение сообщений сообщества: {exc}", reply_markup=MENU)
        return

    if action == "status":
        try:
            data = await api_get("/api/status")
            await safe_edit_message_text(query, "Подключение к рекламному API:\n" + short_json(data, 3200), reply_markup=MENU)
        except Exception as exc:
            await safe_edit_message_text(query, f"Не удалось проверить API: {exc}", reply_markup=MENU)
        return

    if action == "stats":
        try:
            end = date.today()
            start_date = end - timedelta(days=6)
            data = await api_get("/api/vk/statistics", {"date_from": start_date.isoformat(), "date_to": end.isoformat()})
            await safe_edit_message_text(query, 
                format_statistics(data, "Статистика по рекламному кабинету", f"{start_date} — {end}"),
                reply_markup=MENU,
            )
        except Exception as exc:
            await safe_edit_message_text(query, f"Не удалось получить статистику: {exc}", reply_markup=MENU)
        return

    messages = {
        "photo_help": "Приём и постоянное хранение фото подключим следующим этапом. Пока не отправляй сюда рабочие фото: сохранение в надёжное хранилище ещё не настроено.",
        "leads_help": "Учёт обращений, записей и оплаченных клиентов подключим отдельным этапом. Рекламные клики сами по себе не подтверждают факт записи или оплаты.",
        "competitors_help": "Раздел анализа конкурентов будет использовать только публично доступные данные. Бюджеты и конверсии конкурентов по открытым данным достоверно не определить.",
        "marketing_help": "ИИ-маркетолог будет анализировать креативы, аудитории и результаты. Рекомендации не запускают рекламу автоматически.",
        "budget_help": "Здесь будут расходы, лимиты и прогноз. Изменение бюджета потребует отдельного подтверждения.",
    }
    await safe_edit_message_text(query, messages.get(action, "Раздел готовится."), reply_markup=MENU)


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
        telegram_app.add_handler(CallbackQueryHandler(menu_action))
        telegram_app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, reject_unconfigured_media))
        telegram_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, fallback_message))
        telegram_app.add_error_handler(telegram_error_handler)
        await telegram_app.initialize()
        await telegram_app.start()
        await telegram_app.bot.set_webhook(
            url=WEBHOOK_URL,
            secret_token=WEBHOOK_SECRET,
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=False,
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


@app.get("/")
async def root():
    # Keep the platform's default HTTP probe healthy even when no explicit
    # healthCheckPath is configured in the hosting service.
    return {
        "service": "ramzes-ads-ai-telegram",
        "status": "ok",
        "telegram_configured": bool(BOT_TOKEN),
        "agent_api_configured": bool(AGENT_API_KEY),
    }


@app.get("/health")
async def health():
    return {
        "service": "ramzes-ads-ai-telegram",
        "status": "ok",
        "telegram_configured": bool(BOT_TOKEN),
        "agent_api_configured": bool(AGENT_API_KEY),
    }
