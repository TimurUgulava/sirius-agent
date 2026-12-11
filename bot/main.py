"""Точка входа Telegram-бота «Сириус» (sirius-agent v0.1)."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
import html
import json
import logging
from pathlib import Path
import re
import sys
from zoneinfo import ZoneInfo

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from sirius import (
    __version__,
    access as access_mod,
    answer as answer_mod,
    config as config_mod,
    fireflies as ff_mod,
    fmt,
    help_card,
    llm as llm_mod,
    modes as modes_mod,
    names,
    outbox as outbox_mod,
    persona,
    prompts,
    speech,
    store as store_mod,
    team_profile,
    wiki as wiki_mod,
    zoom as zoom_mod,
)
from sirius.boards import analyze_snapshot, create_board_adapter
from sirius.boards.base import parse_numbered_reply, render_morning_post

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("sirius.bot")

WEEKDAYS_RU = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
_TELL_RE = re.compile(
    r"^\s*(?:сириус[,:\s]+)?(?:напиши|сообщи|передай|скажи|напомни)\s+(?:ребятам|команде|в\s+чат)\b[:\s,—–-]*(.+)$",
    re.I | re.S,
)
_MEETING_LINK_RE = re.compile(r"https?://(?:[\w.-]*zoom\.us|meet\.google\.com|telemost\.yandex\.\w+)/[^\s<>]+", re.I)


class Runtime:
    """Собранные сервисы бота — обновляются на лету при первичной привязке чатов."""

    def __init__(self, cfg: config_mod.Config):
        self.cfg = cfg
        names.configure(cfg.profile.aliases, cfg.profile.brand_terms)
        self.tz = ZoneInfo(cfg.timezone)
        self.store = store_mod.Store(cfg.db_path)
        self.modes = modes_mod.Modes(self.store, cfg.owner_chat_id)
        self.modes.bootstrap(cfg.mode_env)
        self.wiki = wiki_mod.WikiManager(cfg.wiki_dir, store=self.store)
        self.wiki.ensure_initialized(cfg.profile.team_name)
        self.wiki.reindex_all()
        self.llm = llm_mod.LLM(
            cfg.deepseek_key,
            base_url=cfg.llm_base_url,
            fast_model=cfg.llm_fast_model,
            deep_model=cfg.llm_deep_model,
            store=self.store,
            bg_daily_usd_cap=cfg.bg_daily_usd_cap,
        )
        self.board = create_board_adapter(cfg, store=self.store)
        self.access = access_mod.AccessControl(cfg, self.store)
        self.brain = answer_mod.Brain(cfg, self.store, self.llm, self.wiki, self.board, self.modes)
        self.zoom = (
            zoom_mod.Zoom(cfg.zoom_account_id, cfg.zoom_client_id, cfg.zoom_secret)
            if cfg.zoom_ready else None
        )
        self.fireflies = ff_mod.Fireflies(cfg.fireflies_key) if cfg.fireflies_ready else None
        self.bot = Bot(token=cfg.tg_bot_token)
        self.out = outbox_mod.Outbox(
            self.bot, self.store, self.modes,
            dev_mode=cfg.dev_mode, team_chat_id=cfg.team_chat_id,
        )

    def reload_config(self) -> None:
        self.cfg = config_mod.load(PROJECT_DIR)
        names.configure(self.cfg.profile.aliases, self.cfg.profile.brand_terms)
        self.modes.owner_id = self.cfg.owner_chat_id
        self.access.cfg = self.cfg
        self.brain.cfg = self.cfg
        self.out.team_chat_id = self.cfg.team_chat_id


rt: Runtime | None = None
router = Router()


def _user_display(user) -> str:
    if not user:
        return "?"
    full = " ".join(p for p in (user.first_name, user.last_name) if p).strip()
    return names.canon(full or user.username or str(user.id))


_DIRECT_BOT_START_RE = re.compile(
    r"^(?:ты\b|тебе\b|тебя\b|что\b|кто\b|где\b|когда\b|каки[ех]\b|какой\b|какая\b|"
    r"сколько\b|почему\b|зачем\b|как\b|куда\b|на\s+меня\b|покаж\w*|создай\w*|сделай\w*|"
    r"закрой\w*|открой\w*|напиш\w*|пришл\w*|найд\w*|добав\w*|убер\w*|удал\w*|перенес\w*|"
    r"постав\w*|смен\w*|обнов\w*|запомн\w*|напомн\w*|помог\w*|скаж\w*|подскаж\w*|"
    r"расскаж\w*|дай\w*|скин\w*|провер\w*|завед\w*|поправ\w*|исправ\w*|отмен\w*|help\b)",
    re.I,
)
_THIRD_PERSON_BOT_RE = re.compile(
    r"^(?:(?:не|уже|ещ[её]|сам|тоже|вчера|сегодня|утром|вечером|ночью|только|пока|вообще|"
    r"просто|всегда|снова|вроде|кажется|сейчас|по\s+идее)\s+){0,3}(?:"
    r"(?:умеет|может|будет|должен|готов|прав|нужен|стал|начал|перестал|работает|знает|"
    r"видит|понимает|помнит|молчит|пишет|шл[её]т|отвечает|заводит|созда[её]т|закрывает|"
    r"напоминает|глючит|тупит|висит|сходит|просит|бер[её]т|вед[её]т|думает|ищет|"
    r"подхватит|сделает|закроет|пришл[её]т|напишет|найд[её]т|ответит|поможет|"
    r"сказал|прислал|забыл|закрыл|удалил|написал|сделал|ответил|понял|сломал\w*|завис\w*|"
    r"глючил|пообещал|подхватил|создал|зав[её]л|вспомнил|перепутал|обозначает|считает)\b"
    r"|[а-яё]{3,}(?:ет|ёт|ит|ется|ётся|ится)\b)",
    re.I,
)
_THIRD_PERSON_DASH_RE = re.compile(r"^(?:это|наш|мой|твой|бот|ассистент|агент|программа|сервис)\b", re.I)


def _mentioned_bot(text: str, bot_username: str, bot_name: str) -> tuple[bool, str]:
    raw = (text or "").strip()
    if not raw:
        return False, ""
    if bot_username and f"@{bot_username.lower()}" in raw.lower():
        cleaned = re.sub(rf"@{re.escape(bot_username)}\b", "", raw, flags=re.I).strip(" ,:—–-")
        return True, cleaned or raw
    m = re.match(
        rf"^\s*(?P<lead>эй|слушай|привет|ок|окей)?[\s,]*{re.escape(bot_name)}\b(?P<sep>[\s,!.:—–-]*)(?P<rest>.*)$",
        raw, flags=re.I | re.S,
    )
    if m:
        sep = m.group("sep") or ""
        rest = (m.group("rest") or "").strip()
        if rest and not m.group("lead") and not any(c in sep for c in (",", ":", "!")):
            if not _DIRECT_BOT_START_RE.match(rest):
                if (("—" in sep or "-" in sep or "–" in sep) and _THIRD_PERSON_DASH_RE.match(rest)) or _THIRD_PERSON_BOT_RE.match(rest):
                    return False, raw
        return True, (rest or raw)
    return False, raw


# ==================== ПУЛЬТ /signals (/settings, /menu) ====================

def _recipient_names(feature: str) -> str:
    assert rt is not None
    ids = rt.modes.recipients(feature)
    if not ids:
        return rt.cfg.profile.owner_name
    labels = []
    for uid in ids:
        if uid == rt.cfg.owner_chat_id and rt.cfg.profile.owner_name != "руководитель":
            labels.append(rt.cfg.profile.owner_name)
        else:
            labels.append(rt.store.person_name(uid) or f"id {uid}")
    return ", ".join(labels)


def render_signals_home() -> tuple[str, InlineKeyboardMarkup]:
    assert rt is not None
    testing = rt.modes.testing_now()
    lines = ["<b>Настройка функций Сириуса</b>", ""]
    if testing:
        lines.append("<b>Сейчас обкатываем (приходит только тебе):</b>")
        for spec in testing:
            lines.append(f"👤 <b>{html.escape(spec.title)}</b>")
    else:
        lines.append("<i>На ручной обкатке («Только мне») сейчас ничего нет.</i>")

    lines.append("")
    for g_key, g_title in modes_mod.GROUPS:
        items = rt.modes.by_group(g_key)
        if g_key == "base":
            grants = len(rt.store.active_grants())
            lines.append(f"{g_title} — {len(items)} всегда включены · допусков: {grants}")
            continue
        counts: dict[str, int] = {}
        for _, m in items:
            counts[m] = counts.get(m, 0) + 1
        summary_parts = [
            f"{counts[m]} {modes_mod.MODE_META[m]['short'].lower()}"
            for m in (modes_mod.ON, modes_mod.OWNER, modes_mod.DRY, modes_mod.OFF)
            if counts.get(m)
        ]
        lines.append(f"{g_title} — {', '.join(summary_parts)}")

    rows: list[list[InlineKeyboardButton]] = []
    # Быстрые кнопки обкатываемых функций наверху
    quick = [
        InlineKeyboardButton(text=f"👤 {s.title[:26]}", callback_data=f"mode:show:{s.key}")
        for s in testing[:4]
    ]
    for i in range(0, len(quick), 2):
        rows.append(quick[i:i + 2])

    group_btns = [
        InlineKeyboardButton(text=g_title, callback_data=f"mode:grp:{g_key}")
        for g_key, g_title in modes_mod.GROUPS
    ]
    for i in range(0, len(group_btns), 2):
        rows.append(group_btns[i:i + 2])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def render_signals_group(group_key: str) -> tuple[str, InlineKeyboardMarkup]:
    assert rt is not None
    g_title = dict(modes_mod.GROUPS).get(group_key, "Раздел")
    items = rt.modes.by_group(group_key)
    lines = [f"<b>{html.escape(g_title)}</b>", ""]

    if group_key == "base":
        for spec, _ in items:
            lines.append(f"🟢 <b>{html.escape(spec.title)}</b> 🔒 — {html.escape(spec.summary)}")
        grants = rt.store.active_grants()
        lines += ["", "<b>Персональные допуски сверх главного чата:</b>"]
        if grants:
            for g in grants[:15]:
                lines.append(f"• @{html.escape(g['username'])} — выдал {html.escape(g.get('granted_by') or '?')}")
        else:
            lines.append("Нет дополнительных допусков (доступ у участников главного чата).")
        lines += ["", "Выдать: <code>/grant @логин</code> · Снять: <code>/revoke @логин</code>"]
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="← Ко всем разделам", callback_data="mode:home")
        ]])
        return "\n".join(lines), kb

    btns: list[InlineKeyboardButton] = []
    for spec, mode in items:
        meta = modes_mod.MODE_META[mode]
        lines.append(f"{meta['icon']} <b>{html.escape(spec.title)}</b> — {meta['label']}")
        btns.append(InlineKeyboardButton(
            text=f"{meta['icon']} {spec.title[:28]}",
            callback_data=f"mode:show:{spec.key}",
        ))
    lines += ["", "<i>Нажми на функцию, чтобы посмотреть статистику или переключить режим.</i>"]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([InlineKeyboardButton(text="← Ко всем разделам", callback_data="mode:home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def render_feature_card(key: str) -> tuple[str, InlineKeyboardMarkup]:
    assert rt is not None
    spec = modes_mod.SPEC_BY_KEY[key]
    mode = rt.modes.get(key)
    meta = modes_mod.MODE_META[mode]
    sends_7d = rt.store.feature_week_sends(key, days=7)
    useful, noise, share = rt.modes.noise_share(key, days=7)

    lines = [
        f"<b>{html.escape(spec.title)}</b> <code>{key}</code>",
        f"<i>{html.escape(spec.summary)}</i>",
        "",
        f"Сейчас: {meta['icon']} <b>{meta['label']}</b> — {meta['desc']}",
        f"Кто получает в режиме «Только мне»: <b>{html.escape(_recipient_names(key))}</b>",
    ]
    stat_parts = [f"отправок: {sends_7d}"]
    if share is not None:
        stat_parts.append(f"по делу {useful}, лишнее {noise} ({share:.0%})")
    lines.append(f"За 7 дней: {' · '.join(stat_parts)}")

    switch_row = [
        InlineKeyboardButton(
            text=("• " if m == mode else "") + modes_mod.MODE_META[m]["short"],
            callback_data=f"mode:set:{key}:{m}",
        )
        for m in modes_mod.MODES
    ]
    rows = [switch_row]
    prev_mode = rt.modes.prev(key)
    bottom: list[InlineKeyboardButton] = []
    if prev_mode:
        prev_short = modes_mod.MODE_META[prev_mode]["short"]
        bottom.append(InlineKeyboardButton(
            text=f"↩ Вернуть как было ({prev_short})",
            callback_data=f"mode:rev:{key}",
        ))
    bottom.append(InlineKeyboardButton(text="← К разделу", callback_data=f"mode:grp:{spec.group}"))
    rows.append(bottom)
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


# ==================== КОМАНДЫ ====================

@router.message(Command("start"))
async def cmd_start(message: Message):
    assert rt is not None
    u = message.from_user
    if not u:
        return
    rt.store.touch_person(u.id, u.username, _user_display(u), private_ok=(message.chat.type == "private"))

    # Привязка владельца одноразовым кодом (/start SIRIUS-XXXX)
    args = (message.text or "").split(maxsplit=1)
    arg = args[1].strip() if len(args) > 1 else ""
    expected_pin = rt.store.kv_get("pair:pin") or ""
    if message.chat.type == "private" and not rt.cfg.paired_owner and expected_pin and arg == expected_pin:
        config_mod.save_env_key(PROJECT_DIR / "config.env", "OWNER_CHAT_ID", str(u.id))
        prof = team_profile.load(PROJECT_DIR / "team_profile.json")
        if prof.owner_name == "руководитель":
            prof.owner_name = _user_display(u)
        if u.username and not prof.owner_username:
            prof.owner_username = u.username
        team_profile.save(prof, PROJECT_DIR / "team_profile.json")
        rt.store.kv_set("pair:pin", "")
        rt.reload_config()
        await rt.out.to("help").reply(
            message,
            f"✅ Отлично, <b>{html.escape(_user_display(u))}</b>! Теперь ты записан как владелец Сириуса.\n\n"
            "Следующий шаг — добавь меня в ваш командный чат (и убедись, что в @BotFather выключен Group Privacy или выданы права администратора).",
        )
        return

    if not await rt.access.is_team_member(rt.bot, u):
        if message.chat.type == "private":
            await rt.out.to("guard").reply(message, html.escape(persona.stranger_reply(rt.cfg.profile)))
        return

    is_owner = rt.access.is_owner(u) and message.chat.type == "private"
    card = help_card.owner_help(rt.cfg) if is_owner else help_card.team_help(rt.cfg)
    await rt.out.to("help").deliver_markdown(message.chat.id, card, reply_to_message_id=message.message_id)


@router.message(Command("help"))
async def cmd_help(message: Message):
    await cmd_start(message)


@router.message(Command("signals", "settings", "menu"))
async def cmd_signals(message: Message):
    assert rt is not None
    if message.chat.type != "private" or not rt.access.is_owner(message.from_user):
        return
    text, kb = render_signals_home()
    await rt.out.to("signals").say(message, text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data.startswith("mode:"))
async def on_mode_button(cb: CallbackQuery):
    assert rt is not None
    if not rt.access.is_owner(cb.from_user):
        await rt.out.toast(cb, "Настройки меняет только владелец.", show_alert=True)
        return
    parts = (cb.data or "").split(":")
    action = parts[1] if len(parts) > 1 else "home"
    toast_msg = None

    if action == "open_home":
        text, kb = render_signals_home()
        await rt.out.to("signals").say(cb.message, text, parse_mode="HTML", reply_markup=kb)
        await rt.out.toast(cb)
        return
    if action == "caps":
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🎛 Открыть пульт /signals", callback_data="mode:open_home"),
        ]])
        await rt.out.to("help").say(
            cb.message, help_card.capabilities_html(rt.cfg), parse_mode="HTML", reply_markup=kb
        )
        await rt.out.toast(cb)
        return
    if action == "how_to_test":
        voice_step = (
            "1. <b>Надиктуй мне голосовое прямо сюда</b> — расшифрую через Deepgram и сразу отвечу."
            if rt.cfg.voice_ready
            else "1. <b>Напиши мне любой вопрос прямо сюда</b> — проверишь, как отвечает мой мозг DeepSeek."
        )
        txt = (
            "🧪 <b>Как проверить меня прямо сейчас (3 быстрых теста)</b>\n\n"
            "<blockquote>"
            f"{voice_step}\n\n"
            "2. <b>Добавь меня в любую тестовую группу</b> и напиши там «привет» — "
            "я сам пришлю тебе сюда кнопку «Сделать главным чатом команды».\n\n"
            "3. <b>Нажми /health</b> — покажу живой пульс всех подключений, вики и среды работы."
            "</blockquote>\n\n"
            "Когда захочешь перевести меня с ноутбука на сервер 24/7 — просто напиши в чате агента: "
            "<i>«Перенеси Сириуса на VPS»</i>."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="💚 Показать пульс /health", callback_data="mode:health"),
            InlineKeyboardButton(text="🎛 Пульт /signals", callback_data="mode:open_home"),
        ]])
        await rt.out.to("help").say(cb.message, txt, parse_mode="HTML", reply_markup=kb)
        await rt.out.toast(cb)
        return
    if action == "health":
        await rt.out.to("health").say(cb.message, _render_health_html(), parse_mode="HTML")
        await rt.out.toast(cb)
        return
    if action == "home":
        text, kb = render_signals_home()
    elif action == "grp" and len(parts) >= 3:
        text, kb = render_signals_group(parts[2])
    elif action == "show" and len(parts) >= 3 and parts[2] in modes_mod.SPEC_BY_KEY:
        text, kb = render_feature_card(parts[2])
    elif action == "set" and len(parts) == 4 and parts[2] in modes_mod.SPEC_BY_KEY:
        key, target = parts[2], parts[3]
        before = rt.modes.get(key)
        if target == modes_mod.ON and before != modes_mod.ON:
            ask = modes_mod.confirm_text(key, before)
            if ask:
                kb = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="✅ Да, включить всем", callback_data=f"mode:on:{key}"),
                    InlineKeyboardButton(text="Отмена", callback_data=f"mode:show:{key}"),
                ]])
                await rt.out.to("signals").edit(cb.message, html.escape(ask), parse_mode="HTML", reply_markup=kb)
                await rt.out.toast(cb)
                return
        if rt.modes.set(key, target):
            toast_msg = f"{modes_mod.SPEC_BY_KEY[key].title}: {modes_mod.MODE_META[target]['label']}"
            rt.store.log_event("mode", key, True, detail=f"{before} -> {target}")
        text, kb = render_feature_card(key)
    elif action == "on" and len(parts) == 3 and parts[2] in modes_mod.SPEC_BY_KEY:
        key = parts[2]
        before = rt.modes.get(key)
        if rt.modes.set(key, modes_mod.ON):
            toast_msg = f"Включено всем: {modes_mod.SPEC_BY_KEY[key].title}"
            rt.store.log_event("mode", key, True, detail=f"{before} -> on")
        text, kb = render_feature_card(key)
    elif action == "rev" and len(parts) == 3 and parts[2] in modes_mod.SPEC_BY_KEY:
        key = parts[2]
        reverted = rt.modes.revert(key)
        if reverted:
            toast_msg = f"Вернул как было: {modes_mod.MODE_META[reverted]['label']}"
        text, kb = render_feature_card(key)
    else:
        text, kb = render_signals_home()

    await rt.out.to("signals").edit(cb.message, text, parse_mode="HTML", reply_markup=kb)
    await rt.out.toast(cb, toast_msg)


@router.callback_query(F.data.startswith("mark:"))
async def on_mark_button(cb: CallbackQuery):
    assert rt is not None
    parts = (cb.data or "").split(":")
    if len(parts) != 3:
        return
    _, feature, verdict = parts
    if cb.from_user.id not in rt.modes.recipients(feature):
        await rt.out.toast(cb, "Отметку ставит получатель проверки.", show_alert=True)
        return
    mark = outbox_mod.MARK_USEFUL if verdict == "ok" else outbox_mod.MARK_NOISE
    rt.store.add_mark(feature, cb.from_user.id, cb.message.chat.id, cb.message.message_id, mark)
    try:
        await cb.message.edit_reply_markup(reply_markup=outbox_mod.without_marks(cb.message.reply_markup))
    except Exception:
        pass
    await rt.out.toast(cb, "Отмечено: по делу" if mark == outbox_mod.MARK_USEFUL else "Отмечено: лишнее")


@router.message(Command("grant"))
async def cmd_grant(message: Message):
    assert rt is not None
    if message.chat.type != "private" or not rt.access.is_owner(message.from_user):
        return
    parts = (message.text or "").split()
    if len(parts) < 2:
        await rt.out.to("signals").reply(message, "Формат: <code>/grant @username</code>")
        return
    uname = parts[1].lstrip("@")
    rt.store.add_grant(uname, granted_by=_user_display(message.from_user))
    await rt.out.to("signals").reply(message, f"✅ Доступ выдан для @{html.escape(uname)}.")


@router.message(Command("revoke"))
async def cmd_revoke(message: Message):
    assert rt is not None
    if message.chat.type != "private" or not rt.access.is_owner(message.from_user):
        return
    parts = (message.text or "").split()
    if len(parts) < 2:
        await rt.out.to("signals").reply(message, "Формат: <code>/revoke @username</code>")
        return
    uname = parts[1].lstrip("@")
    ok = rt.store.revoke_grant(uname)
    await rt.out.to("signals").reply(
        message,
        f"Доступ @{html.escape(uname)} снят." if ok else f"У @{html.escape(uname)} не было отдельного допуска.",
    )


@router.message(Command("report"))
async def cmd_report(message: Message):
    assert rt is not None
    if not await rt.access.is_team_member(rt.bot, message.from_user):
        return
    await send_morning_report(target_chat_id=message.chat.id)


@router.message(Command("summary"))
async def cmd_summary(message: Message):
    assert rt is not None
    if not await rt.access.is_team_member(rt.bot, message.from_user):
        return
    await send_evening_summary(target_chat_id=message.chat.id)


@router.message(Command("ingest"))
async def cmd_ingest(message: Message):
    assert rt is not None
    if not rt.access.is_owner(message.from_user):
        return
    parts = (message.text or "").split()
    arg = parts[1].strip().casefold() if len(parts) > 1 else ""
    if arg in ("projects", "project", "проекты", "закрытые"):
        from sirius import project_wiki
        note = await rt.out.to("wiki_fill").reply(message, "🔒 Обновляю закрытые вики проектов…")
        now = datetime.now(rt.tz)
        res = await project_wiki.tick_all(rt.store, rt.wiki, rt.tz, llm=rt.llm, now=now)
        report = project_wiki.format_daily_report(res, now.date(), include_unchanged=True)
        if note:
            await rt.out.to("wiki_fill").edit(note, report, parse_mode="HTML")
        else:
            await rt.out.to("wiki_fill").reply(message, report, parse_mode="HTML")
        return
    day_iso = parts[1] if len(parts) > 1 and re.match(r"^\d{4}-\d{2}-\d{2}$", parts[1]) else datetime.now(rt.tz).date().isoformat()
    note = await rt.out.to("wiki_fill").reply(message, f"📚 Разбираю переписку за {day_iso} в вики…")
    count = await run_wiki_ingest(day_iso)
    nodes, edges = rt.store.graph_stats()
    reply = (
        f"✅ Разбор за <b>{day_iso}</b> завершён: обновлено записей — <b>{count}</b>.\n"
        f"В графе вики сейчас: <b>{nodes}</b> узлов и <b>{edges}</b> связей."
    )
    if note:
        await rt.out.to("wiki_fill").edit(note, reply)
    else:
        await rt.out.to("wiki_fill").reply(message, reply)


@router.message(Command("lint"))
async def cmd_lint(message: Message):
    assert rt is not None
    if not rt.access.is_owner(message.from_user):
        return
    rep = rt.wiki.lint()
    nodes, edges = rt.wiki.reindex_all()
    lines = [
        "<b>Проверка вики и графа</b>",
        f"▪ Страниц: <b>{rep['pages']}</b> · Узлов: <b>{nodes}</b> · Связей: <b>{edges}</b>",
        f"▪ Битых ссылок: <b>{len(rep['broken_links'])}</b>",
        f"▪ Несвязанных страниц: <b>{len(rep['orphans'])}</b>",
    ]
    if rep["broken_links"]:
        lines.append("\nБитые ссылки:\n" + "\n".join(f"• <code>{html.escape(x)}</code>" for x in rep["broken_links"][:8]))
    await rt.out.to("health").reply(message, "\n".join(lines))


@router.message(Command("chats"))
async def cmd_chats(message: Message):
    assert rt is not None
    if not await rt.access.is_team_member(rt.bot, message.from_user):
        return
    chats = rt.store.active_chats()
    if not chats:
        await rt.out.to("health").reply(message, "Активных зарегистрированных групп пока нет.")
        return
    lines = ["<b>Подключённые чаты команды:</b>"]
    for c in chats:
        main_tag = " (главный)" if c["chat_id"] == rt.cfg.team_chat_id else ""
        lines.append(f"▪ <b>{html.escape(c['title'] or str(c['chat_id']))}</b>{main_tag} · <code>{c['chat_id']}</code>")
    await rt.out.to("health").reply(message, "\n".join(lines))


@router.message(Command("people"))
async def cmd_people(message: Message):
    assert rt is not None
    if not rt.access.is_owner(message.from_user):
        return
    people = rt.store.list_people()
    if not people:
        await rt.out.to("health").reply(message, "Пока никто не писал боту.")
        return
    lines = ["<b>Известные участники команды:</b>"]
    for p in people:
        dm = "✅ личка открыта" if p["private_ok"] else "⚪ без лички"
        un = f" (@{html.escape(p['username'])})" if p.get("username") else ""
        lines.append(f"▪ <b>{html.escape(p['name'] or '?')}</b>{un} — {dm}")
    await rt.out.to("health").reply(message, "\n".join(lines))


@router.message(Command("calls"))
async def cmd_calls(message: Message):
    assert rt is not None
    if message.chat.type != "private" or not rt.access.is_owner(message.from_user):
        return
    rows = rt.store.list_transcripts(limit=10)
    if not rows:
        await rt.out.to("transcript").reply(message, "Сохранённых созвонов пока нет.")
        return
    lines = ["<b>Последние созвоны:</b>", ""]
    btns = []
    for r in rows:
        vis = "📢 в чате" if r["visibility"] == "chat" else "🔒 только тебе"
        dt = (r["started_ts"] or "")[:10]
        lines.append(f"▪ #{r['id']} <b>{html.escape(r['title'] or 'Созвон')}</b> ({dt}) — {vis}")
        if r["visibility"] != "chat":
            btns.append([InlineKeyboardButton(text=f"📢 Опубликовать #{r['id']}", callback_data=f"tr:pub:{r['id']}")])
    kb = InlineKeyboardMarkup(inline_keyboard=btns) if btns else None
    await rt.out.to("transcript").reply(message, "\n".join(lines), reply_markup=kb)


def _render_health_html() -> str:
    assert rt is not None
    h = rt.store.health_summary(24)
    env_label = "💻 локально на компьютере" if sys.platform == "darwin" or sys.platform == "win32" else "☁️ сервер 24/7"
    calls_ok = rt.cfg.fireflies_ready or rt.cfg.zoom_ready
    status_lines = [
        "• <b>Telegram</b> — ✅ на связи",
        f"• <b>Мозг (DeepSeek)</b> — {'✅ готов' if rt.llm.available else '⚪ не подключён'}",
        f"• <b>Голос (Deepgram)</b> — {'✅ готов' if rt.cfg.voice_ready else '⚪ подключается позже'}",
        f"• <b>Трекер задач</b> — {'✅ ' + html.escape(rt.cfg.board_provider) if rt.board.is_configured() else '⚪ пока без доски'}",
        f"• <b>Созвоны (Zoom / Fireflies)</b> — {'✅ подключены' if calls_ok else '⚪ подключаются позже'}",
        f"• <b>Вики (Obsidian)</b> — ✅ готова ({h['wiki_nodes']} узлов, {h['wiki_edges']} связей)",
        f"• <b>Среда работы</b> — {env_label}",
    ]
    lines = [
        f"💚 <b>Пульс {html.escape(rt.cfg.profile.bot_name)} (v{__version__})</b>",
        "",
        "<blockquote>" + "\n".join(status_lines) + "</blockquote>",
        "",
        f"▪ Сообщений за 24 ч: <b>{h['messages_24h']}</b> · запросов к модели: <b>{h['llm_calls_24h']}</b> (~${h['llm_usd_24h']:.3f})",
    ]
    if h["errors"]:
        lines.append("\n<b>Последние сбои:</b>")
        for e in h["errors"]:
            lines.append(f"• {e['ts'][11:16]} <code>{html.escape(e['kind'])}</code>: {html.escape((e['detail'] or '')[:100])}")
    return "\n".join(lines)


@router.message(Command("health"))
async def cmd_health(message: Message):
    assert rt is not None
    if not await rt.access.is_team_member(rt.bot, message.from_user):
        return
    await rt.out.to("health").reply(message, _render_health_html())


# ==================== ОПЕРАЦИИ С ДОСКОЙ, ЧАТАМИ И СОЗВОНАМИ ====================

async def offer_board_actions(message: Message, actions: list[dict]) -> None:
    assert rt is not None
    if not actions or not rt.board.is_configured():
        return
    aid = rt.store.create_action(message.chat.id, message.from_user.id, _user_display(message.from_user), actions)
    lines = ["<b>Подтверди правки на доске:</b>"]
    for a in actions:
        label = a.get("label") or f"{a.get('op')} → {a.get('title') or a.get('task') or ''}"
        if a.get("value"):
            label += f" ({a['value']})"
        lines.append(f"▪ {html.escape(str(label))}")
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Применить", callback_data=f"act:yes:{aid}"),
        InlineKeyboardButton(text="❌ Отмена", callback_data=f"act:no:{aid}"),
    ]])
    await rt.out.to("board_edit").reply(message, "\n".join(lines), reply_markup=kb)


@router.callback_query(F.data.startswith("act:"))
async def on_action_button(cb: CallbackQuery):
    assert rt is not None
    parts = (cb.data or "").split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        return
    decision, aid = parts[1], int(parts[2])
    rec = rt.store.get_action(aid)
    if not rec or rec["status"] != "pending":
        await rt.out.toast(cb, "Этот пакет уже обработан.")
        return
    if cb.from_user.id != rec["actor_id"] and not rt.access.is_owner(cb.from_user):
        await rt.out.toast(cb, "Кнопку нажимает автор запроса или руководитель.", show_alert=True)
        return
    if decision == "no":
        rt.store.finish_action(aid, "cancelled")
        await rt.out.to("board_edit").edit(cb.message, "Правки доски отменены.")
        await rt.out.toast(cb, "Отменено")
        return

    rt.store.finish_action(aid, "applied")
    results = []
    actor_name = _user_display(cb.from_user)
    for op_item in rec["payload"]:
        try:
            res = await asyncio.to_thread(rt.board.apply_action, op_item, actor_name)
        except Exception as e:
            res = f"💥 Ошибка: {e}"
        results.append(html.escape(res))
    rt.store.mark_board_dirty()
    await rt.out.to("board_edit").edit(cb.message, "<b>Результат правок доски:</b>\n" + "\n".join(results))
    await rt.out.toast(cb, "Применено")


@router.callback_query(F.data.startswith("nchat:"))
async def on_new_chat_button(cb: CallbackQuery):
    assert rt is not None
    if not rt.access.is_owner(cb.from_user):
        return
    _, decision, raw_cid = (cb.data or "").split(":", 2)
    cid = int(raw_cid)
    chat_rec = rt.store.get_chat(cid)
    title = (chat_rec or {}).get("title") or str(cid)

    if decision == "main":
        config_mod.save_env_key(PROJECT_DIR / "config.env", "TEAM_CHAT_ID", str(cid))
        rt.store.register_chat(cid, title, status="active")
        rt.reload_config()
        await rt.out.to("guard").edit(cb.message, f"✅ Чат <b>{html.escape(title)}</b> установлен как главный чат команды!")
    elif decision == "extra":
        extras = list(rt.cfg.extra_team_chats)
        if cid not in extras:
            extras.append(cid)
            config_mod.save_env_key(PROJECT_DIR / "config.env", "EXTRA_TEAM_CHATS", ",".join(map(str, extras)))
        rt.store.register_chat(cid, title, status="active")
        rt.reload_config()
        await rt.out.to("guard").edit(cb.message, f"✅ Чат <b>{html.escape(title)}</b> подключён как дополнительный чат команды.")
    elif decision == "project":
        from sirius import projects as projects_mod
        rt.store.register_chat(cid, title, status="active")
        prof = projects_mod.register_project(rt.store, cid, title, mode=projects_mod.QUIET)
        people_names = [p["name"] for p in rt.store.list_people() if p.get("name")]
        if people_names:
            rows = projects_mod.curator_buttons(cid, people_names, prof.get("curators") or [])
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows
            ])
            await rt.out.to("guard").edit(
                cb.message,
                f"📌 Чат <b>{html.escape(title)}</b> подключён как проектный (<code>{html.escape(prof['code'])}</code>).\n\n"
                "Выбери главных (кураторов) проекта — им будут приходить напоминания в личку:",
                reply_markup=kb,
            )
        else:
            rows = projects_mod.mode_buttons(cid)
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows
            ])
            await rt.out.to("guard").edit(
                cb.message,
                f"📌 Чат <b>{html.escape(title)}</b> подключён как проектный (<code>{html.escape(prof['code'])}</code>).\n\n"
                "Выбери режим работы:",
                reply_markup=kb,
            )
    else:
        rt.store.register_chat(cid, title, status="ignored")
        await rt.out.to("guard").edit(cb.message, f"Чат <b>{html.escape(title)}</b> оставлен в режиме тишины.")
    await rt.out.toast(cb)


@router.callback_query(F.data.startswith("pcur:"))
async def on_project_curator_button(cb: CallbackQuery):
    assert rt is not None
    if not rt.access.is_owner(cb.from_user):
        return
    parts = (cb.data or "").split(":", 2)
    if len(parts) != 3 or not parts[1].lstrip("-").isdigit():
        await rt.out.toast(cb, "Некорректная кнопка.")
        return
    cid, choice = int(parts[1]), parts[2]
    from sirius import projects as projects_mod
    if choice == "done":
        prof = projects_mod.profile_by_chat(rt.store, cid) or {}
        cur_txt = ", ".join(prof.get("curators") or ()) or "не назначены"
        rows = projects_mod.mode_buttons(cid)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows
        ])
        await rt.out.to("guard").edit(
            cb.message,
            f"📌 <b>{html.escape(prof.get('title') or str(cid))}</b>\n"
            f"Кураторы: {html.escape(cur_txt)}\n\nВыбери режим работы:",
            reply_markup=kb,
        )
        await rt.out.toast(cb)
        return
    prof = projects_mod.toggle_project_curator(rt.store, cid, choice) or {}
    people_names = [p["name"] for p in rt.store.list_people() if p.get("name")]
    rows = projects_mod.curator_buttons(cid, people_names, prof.get("curators") or [])
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows
    ])
    cur_txt = ", ".join(prof.get("curators") or ()) or "пока никто"
    await rt.out.to("guard").edit(
        cb.message,
        f"📌 <b>{html.escape(prof.get('title') or str(cid))}</b>\n"
        f"Выбраны кураторы: {html.escape(cur_txt)}",
        reply_markup=kb,
    )
    await rt.out.toast(cb)


@router.callback_query(F.data.startswith("proj:"))
async def on_project_mode_button(cb: CallbackQuery):
    assert rt is not None
    if not rt.access.is_owner(cb.from_user):
        return
    parts = (cb.data or "").split(":", 2)
    if len(parts) != 3 or not parts[1].lstrip("-").isdigit():
        await rt.out.toast(cb, "Некорректная кнопка.")
        return
    cid, mode = int(parts[1]), parts[2]
    from sirius import project_live, projects as projects_mod
    prof = projects_mod.set_project_mode(rt.store, cid, mode)
    if not prof:
        await rt.out.toast(cb, "Проект не найден.")
        return
    title = html.escape(prof.get("title") or str(cid))
    code = html.escape(prof.get("code") or "")
    if mode == projects_mod.ACTIVE:
        msg = (
            f"<b>Проект «{title}» (<code>{code}</code>) — активный разбор дел</b>\n\n"
            "Каждое рабочее утро в 09:30 бот синхронизирует переписку и пришлёт лаконичный разбор в чат, "
            "а в 11:00 напомнит кураторам о застывших делах в личку. "
            "Также работают команды «что в разборе», «запиши: …», «закрой …»."
        )
        from sirius import project_wiki as pw_mod

        async def _bootstrap_project():
            if rt.llm.available:
                await project_live.sync_project_items(rt.store, rt.llm, prof, rt.tz)
            res = await pw_mod.compile_project(rt.store, rt.wiki, prof, llm=rt.llm, tz=rt.tz)
            if rt.cfg.paired_owner:
                report = pw_mod.format_bootstrap_report(res, datetime.now(rt.tz).date())
                if report:
                    await rt.out.to("wiki_fill").send(rt.cfg.owner_chat_id, report, parse_mode="HTML")

        asyncio.create_task(_bootstrap_project())
    else:
        msg = (
            f"<b>Проект «{title}» (<code>{code}</code>) — тихий сбор памяти</b>\n\n"
            "Собираю переписку в контуре проекта и отвечаю на вопросы без авторазбора дел."
        )
    await rt.out.to("guard").edit(cb.message, msg)
    await rt.out.toast(cb, "Готово")


@router.callback_query(F.data.startswith("send:"))
async def on_send_chat_button(cb: CallbackQuery):
    assert rt is not None
    if not rt.access.is_owner(cb.from_user):
        return
    _, decision, key = (cb.data or "").split(":", 2)
    draft = rt.store.kv_get(f"draft_send:{key}")
    if not draft:
        await rt.out.toast(cb, "Черновик устарел.")
        return
    rt.store.kv_set(f"draft_send:{key}", "")
    if decision == "no":
        await rt.out.to("chat_send").edit(cb.message, "Отправка отменена.")
        await rt.out.toast(cb, "Отменено")
        return
    if not rt.cfg.team_chat_id:
        await rt.out.toast(cb, "Главный чат команды ещё не привязан.", show_alert=True)
        return
    await rt.out.to("chat_send").deliver_markdown(rt.cfg.team_chat_id, draft)
    await rt.out.to("chat_send").edit(cb.message, "✅ Отправлено в командный чат:\n\n" + fmt.to_html(draft))
    await rt.out.toast(cb, "Отправлено")


@router.callback_query(F.data.startswith("tr:"))
async def on_transcript_button(cb: CallbackQuery):
    assert rt is not None
    if not rt.access.is_owner(cb.from_user):
        return
    _, action, raw_id = (cb.data or "").split(":", 2)
    tr_id = int(raw_id)
    tr = rt.store.get_transcript(tr_id)
    if not tr:
        await rt.out.toast(cb, "Запись не найдена.")
        return

    if action == "del":
        rt.store.delete_transcript_record(tr_id)
        await rt.out.to("transcript").edit(cb.message, f"🗑 Созвон #{tr_id} удалён из базы и поиска.")
        await rt.out.toast(cb, "Удалено")
        return

    if action == "keep":
        rt.store.update_transcript(tr_id, visibility="owner", status="approved")
        await rt.out.to("transcript").edit(cb.message, f"🔒 Созвон «{html.escape(tr['title'] or '')}» сохранён только для тебя.")
        await rt.out.toast(cb, "Оставлено закрытым")
        return

    if action == "pub":
        red = json.loads(tr["redactions"]) if tr.get("redactions") else {}
        pub_text, _ = ff_mod.public_transcript(tr["text"], red)
        protocol = tr.get("protocol") or ""
        rt.store.update_transcript(tr_id, visibility="chat", status="approved", public_body=protocol + "\n\n" + pub_text)
        day_str = (tr.get("started_ts") or datetime.now(rt.tz).isoformat())[:10]
        rt.wiki.write_session_page(
            f"{day_str}-{tr.get('title') or 'sozvon'}",
            f"{tr.get('title') or 'Созвон'} ({day_str})",
            protocol,
            pub_text,
            updated=day_str,
        )
        rt.wiki.reindex_all()
        rt.wiki.commit(f"session: {tr.get('title') or tr_id}")
        if rt.cfg.team_chat_id:
            await rt.out.to("transcript").deliver_markdown(rt.cfg.team_chat_id, protocol)
        await rt.out.to("transcript").edit(cb.message, f"📢 Протокол опубликован в командный чат и записан в вики (<code>сессии/</code>).")
        await rt.out.toast(cb, "Опубликовано")


async def handle_zoom_request(message: Message, text: str, *, force: bool = False) -> bool:
    assert rt is not None
    if not zoom_mod.wants_zoom(text):
        return False
    if not rt.cfg.zoom_ready or rt.zoom is None:
        await rt.out.to("zoom").reply(
            message,
            "Интеграция с Zoom ещё не подключена. Попроси агента в чате разработки: «Подключи мне Zoom» — он даст инструкцию на 5 шагов.",
        )
        return True
    if not rt.access.can_create_zoom(message.from_user):
        await rt.out.to("zoom").reply(message, "Создавать Zoom-встречи могут только допущенные участники команды.")
        return True

    now = datetime.now(rt.tz)
    plan = zoom_mod.parse_zoom_request(text, now)
    try:
        info = await asyncio.to_thread(
            rt.zoom.create_meeting,
            plan["topic"],
            plan["start"],
            plan["duration"],
            rt.cfg.timezone,
            force=force,
        )
    except zoom_mod.ZoomConflictError as conflict:
        alt_str = conflict.free_slot.astimezone(rt.tz).strftime("%H:%M") if conflict.free_slot else "позже"
        kb = None
        if rt.access.is_owner(message.from_user):
            rt.store.kv_set(f"zoom_force:{message.message_id}", text)
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="⚡ Создать всё равно", callback_data=f"zo:force:{message.message_id}")
            ]])
        await rt.out.to("zoom").reply(
            message,
            f"В это время в Zoom уже назначена встреча. Ближайшее свободное окно — <b>{alt_str}</b>. Назови другое время"
            + (" или подтверди принудительное создание." if kb else "."),
            reply_markup=kb,
        )
        return True
    except zoom_mod.ZoomError as e:
        await rt.out.to("zoom").reply(message, f"Не удалось создать Zoom: {html.escape(str(e)[:220])}")
        return True

    note = ""
    if rt.fireflies is not None and info["instant"]:
        try:
            ok = await asyncio.to_thread(
                rt.fireflies.add_to_live_meeting, info["join_url"], info["topic"], info["duration"]
            )
            if ok:
                note = "\n\n" + persona.NOTETAKER_NOW
        except Exception as e:
            log.info("Fireflies не позвался на мгновенный зум: %s", e)
    elif rt.fireflies is not None:
        note = "\n\n" + persona.NOTETAKER_NOTE

    when_label = "сейчас" if info["instant"] else plan["start"].strftime("%d.%m в %H:%M")
    lead = persona.zoom_created(message.message_id)
    reply_html = (
        f"{html.escape(lead)}\n\n"
        f"🎙 <b>{html.escape(info['topic'])}</b> ({when_label}, {info['duration']} мин)\n"
        f"{html.escape(info['join_url'])}"
        f"{html.escape(note)}"
    )
    await rt.out.to("zoom").reply(message, reply_html, disable_web_page_preview=True)
    rt.store.log_event("zoom", info["id"], True, detail=info["topic"])
    return True


@router.message(Command("reminders"))
async def cmd_reminders(message: Message):
    assert rt is not None
    if not await rt.access.is_team_member(rt.bot, message.from_user):
        return
    from sirius import reminders
    await reminders.try_handle(
        rt.store, rt.out, rt.llm, message, "/reminders",
        owner_id=rt.cfg.owner_chat_id, tz=rt.tz,
    )


@router.callback_query(F.data.startswith("rem:"))
async def on_reminder_button(cb: CallbackQuery):
    assert rt is not None
    from sirius import reminders
    await reminders.handle_callback(rt.store, rt.out, cb, owner_id=rt.cfg.owner_chat_id, tz=rt.tz)


@router.callback_query(F.data.startswith("plp:"))
async def on_project_live_proposal(cb: CallbackQuery):
    assert rt is not None
    from sirius import project_live
    await project_live.handle_callback(
        rt.store, rt.out, cb, rt.tz, is_owner=rt.access.is_owner(cb.from_user),
    )


@router.callback_query(F.data.startswith("zo:force:"))
async def on_zoom_force(cb: CallbackQuery):
    assert rt is not None
    if not rt.access.is_owner(cb.from_user):
        return
    msg_id = (cb.data or "").split(":")[-1]
    saved = rt.store.kv_get(f"zoom_force:{msg_id}") or "создай зум сейчас"
    await handle_zoom_request(cb.message, saved, force=True)
    await rt.out.toast(cb, "Создаю встречу")


# ==================== ГОЛОСОВЫЕ И ТЕКСТОВЫЕ СООБЩЕНИЯ ====================

@router.message(F.voice | F.video_note)
async def on_voice_message(message: Message):
    assert rt is not None
    u = message.from_user
    if not u:
        return
    if not await rt.access.is_team_member(rt.bot, u):
        return
    if not rt.cfg.voice_ready or not rt.cfg.deepgram_key:
        if message.chat.type == "private":
            await rt.out.to("voice").reply(
                message,
                "Распознавание голосовых ещё не подключено (нет <code>DEEPGRAM_API_KEY</code> в <code>.env</code>).",
            )
        return

    media = message.voice or message.video_note
    mime = "audio/ogg" if message.voice else "video/mp4"
    try:
        file_info = await rt.bot.get_file(media.file_id)
        buf = await rt.bot.download_file(file_info.file_path)
        audio_bytes = buf.read()
        transcript, conf = await asyncio.to_thread(speech.transcribe, audio_bytes, rt.cfg.deepgram_key, mime)
    except Exception as e:
        log.warning("Ошибка распознавания войса: %s", e)
        rt.store.log_event("voice", str(message.chat.id), False, detail=str(e)[:180])
        if message.chat.type == "private":
            await rt.out.to("voice").reply(message, f"Не удалось распознать голосовое: {html.escape(str(e)[:180])}")
        return

    author = _user_display(u)
    rt.store.touch_person(u.id, u.username, author, private_ok=(message.chat.type == "private"))
    reply_mid = message.reply_to_message.message_id if getattr(message, "reply_to_message", None) else None
    rt.store.save_message(message.chat.id, message.message_id, u.id, author, u.username, transcript, kind="voice", reply_to_msg_id=reply_mid)
    rt.store.log_event("voice", str(message.chat.id), True, detail=f"conf={conf:.2f}")

    if message.chat.type != "private":
        await rt.out.to("voice").reply(message, f"🎙 <i>{html.escape(author)}:</i> {html.escape(transcript)}")
        bot_me = await rt.bot.get_me()
        called, cleaned = _mentioned_bot(transcript, bot_me.username or "", rt.cfg.profile.bot_name)
        is_reply_to_bot = bool(message.reply_to_message and message.reply_to_message.from_user and message.reply_to_message.from_user.id == bot_me.id)
        if called or is_reply_to_bot:
            from sirius import project_live, reminders
            fb_reply = is_reply_to_bot and project_live.is_feedback_reply(rt.store, message, bot_me.id)
            if not fb_reply and await reminders.try_handle(
                rt.store, rt.out, rt.llm, message, cleaned,
                owner_id=rt.cfg.owner_chat_id, tz=rt.tz,
            ):
                return
            await process_team_turn(message, cleaned, author, deferred_reminder=fb_reply)
    else:
        await process_private_turn(message, transcript, author)


@router.message(F.text)
async def on_text_message(message: Message):
    assert rt is not None
    u = message.from_user
    text = (message.text or "").strip()
    if not u or not text or text.startswith("/"):
        return

    author = _user_display(u)
    if message.chat.type == "private":
        if not await rt.access.is_team_member(rt.bot, u):
            await rt.out.to("guard").reply(message, html.escape(persona.stranger_reply(rt.cfg.profile)))
            if rt.cfg.paired_owner:
                un = f" (@{html.escape(u.username)})" if u.username else ""
                await rt.out.to("guard").send(
                    rt.cfg.owner_chat_id,
                    f"🛡 Посторонний написал в личку: <b>{html.escape(author)}</b>{un}, id <code>{u.id}</code>.\n"
                    f"Текст: <i>{html.escape(text[:200])}</i>\n"
                    + (f"Дать доступ: <code>/grant @{html.escape(u.username)}</code>" if u.username else ""),
                )
            return
        rt.store.touch_person(u.id, u.username, author, private_ok=True)
        rt.store.save_message(message.chat.id, message.message_id, u.id, author, u.username, text, index_memory=False)
        await process_private_turn(message, text, author)
        return

    # Групповой чат
    known = rt.store.get_chat(message.chat.id)
    allowed_ids = {c for c in (rt.cfg.team_chat_id, *rt.cfg.extra_team_chats) if c != 0}
    if message.chat.id not in allowed_ids and (not known or known["status"] != "active"):
        if not known and rt.cfg.paired_owner:
            title = message.chat.title or str(message.chat.id)
            rt.store.register_chat(message.chat.id, title, status="pending")
            btns = []
            if not rt.cfg.paired_team:
                btns.append([InlineKeyboardButton(text="✅ Сделать главным чатом команды", callback_data=f"nchat:main:{message.chat.id}")])
            btns.append([
                InlineKeyboardButton(text="➕ Доп. чат команды", callback_data=f"nchat:extra:{message.chat.id}"),
                InlineKeyboardButton(text="📌 Проектный чат", callback_data=f"nchat:project:{message.chat.id}"),
            ])
            btns.append([
                InlineKeyboardButton(text="❌ Игнорировать", callback_data=f"nchat:ignore:{message.chat.id}"),
            ])
            await rt.out.to("guard").send(
                rt.cfg.owner_chat_id,
                f"👀 Меня добавили в группу <b>{html.escape(title)}</b> (<code>{message.chat.id}</code>).\nКак с ней работать?",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=btns),
            )
        return

    if not known or known["status"] != "active":
        rt.store.register_chat(message.chat.id, message.chat.title or str(message.chat.id), status="active")

    rt.store.touch_person(u.id, u.username, author)
    reply_mid = message.reply_to_message.message_id if getattr(message, "reply_to_message", None) else None
    rt.store.save_message(message.chat.id, message.message_id, u.id, author, u.username, text, index_memory=True, reply_to_msg_id=reply_mid)

    # Автовызов Fireflies, если в чат скинули ссылку на живой созвон и позвали бота
    m_link = _MEETING_LINK_RE.search(text)
    bot_me = await rt.bot.get_me()
    called, cleaned = _mentioned_bot(text, bot_me.username or "", rt.cfg.profile.bot_name)
    if m_link and called and rt.fireflies is not None and any(w in cleaned.lower() for w in ("запиши", "приди", "зайди", "нотетейкер", "протокол")):
        ok = await asyncio.to_thread(rt.fireflies.add_to_live_meeting, m_link.group(0), message.chat.title or "Созвон")
        if ok:
            await rt.out.to("transcript").reply(message, html.escape(persona.NOTETAKER_NOW))
            return

    # Ответ на сообщение самого бота
    parent = message.reply_to_message
    is_reply_to_bot = bool(parent and parent.from_user and parent.from_user.id == bot_me.id)

    if is_reply_to_bot and parent:
        # 1) «Откуда ты это взял?»
        if answer_mod.wants_sources(cleaned) and rt.modes.get("answer_sources") != modes_mod.OFF:
            rec = rt.store.get_reply_sources(message.chat.id, parent.message_id)
            txt = answer_mod.format_sources_reply(rec or {})
            await rt.out.to("answer_sources").deliver_markdown(message.chat.id, txt, reply_to_message_id=message.message_id)
            return

        # 2) Ответ по номерам строк на утренний пост
        morning_msg_id = rt.store.kv_get(f"morning_msg:{message.chat.id}")
        if morning_msg_id and str(parent.message_id) == morning_msg_id:
            numbered_raw = rt.store.kv_get(f"morning_items:{message.chat.id}")
            numbered = json.loads(numbered_raw) if numbered_raw else []
            ops = parse_numbered_reply(cleaned, numbered, datetime.now(rt.tz).date())
            if ops:
                await offer_board_actions(message, ops)
                return
            # Если человек просто отчитался под утренним постом для команды (с попутным вопросом
            # коллегам и без прямого обращения к боту), не перехватываем разговор справочником.
            if not called and re.search(r"\b(?:коллеги|ребят\w*|нам\s+|привет|отправил\w*|прислал\w*)\b", cleaned, re.I):
                return

    if called or is_reply_to_bot:
        from sirius import project_live, reminders
        fb_reply = is_reply_to_bot and project_live.is_feedback_reply(rt.store, message, bot_me.id)
        if not fb_reply and await reminders.try_handle(
            rt.store, rt.out, rt.llm, message, cleaned,
            owner_id=rt.cfg.owner_chat_id, tz=rt.tz,
        ):
            return
        await process_team_turn(message, cleaned, author, deferred_reminder=fb_reply)


_CAPABILITIES_RE = re.compile(
    r"(что\s+ты\s+умеешь|какие\s+(у\s+тебя\s+)?(есть\s+)?возможност|что\s+(ты\s+)?можешь(\s+сделать)?|"
    r"чем\s+(ты\s+)?можешь\s+помочь|расскажи\s+(про|о)\s+себе|твои\s+функци)",
    re.I,
)


async def process_private_turn(message: Message, text: str, author: str) -> None:
    assert rt is not None
    is_owner = rt.access.is_owner(message.from_user)

    # Развёрнутая карточка возможностей на живой вопрос «что ты умеешь?»
    if _CAPABILITIES_RE.search(text) and len(text) < 160:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🎛 Открыть пульт /signals", callback_data="mode:open_home"),
        ]]) if is_owner else None
        await rt.out.to("help").say(
            message, help_card.capabilities_html(rt.cfg), parse_mode="HTML", reply_markup=kb
        )
        return

    # «Откуда ты это взял?» репликой в личке
    if message.reply_to_message and answer_mod.wants_sources(text):
        rec = rt.store.get_reply_sources(message.chat.id, message.reply_to_message.message_id)
        await rt.out.to("answer_sources").deliver_markdown(
            message.chat.id, answer_mod.format_sources_reply(rec or {}), reply_to_message_id=message.message_id
        )
        return

    if await handle_zoom_request(message, text):
        return

    from sirius import project_live, reminders
    bot_me = await rt.bot.get_me()
    fb_reply = project_live.is_feedback_reply(rt.store, message, bot_me.id)
    if not fb_reply and await reminders.try_handle(
        rt.store, rt.out, rt.llm, message, text,
        owner_id=rt.cfg.owner_chat_id, tz=rt.tz,
    ):
        return
    if await project_live.handle_command_or_feedback(
        rt.store, rt.out, rt.llm, rt.cfg, message, text,
        bot_id=bot_me.id, tz=rt.tz, is_owner=is_owner,
    ):
        return
    if fb_reply and await reminders.try_handle(
        rt.store, rt.out, rt.llm, message, text,
        owner_id=rt.cfg.owner_chat_id, tz=rt.tz,
    ):
        return

    # Поручение руководителя «напиши в чат, что ...»
    if is_owner:
        m_tell = _TELL_RE.match(text)
        if m_tell and rt.llm.available:
            instruction = m_tell.group(1).strip()
            board_ctx = "нет доски"
            if rt.board.is_configured():
                try:
                    snap = await asyncio.to_thread(rt.board.load_snapshot, datetime.now(rt.tz).date())
                    board_ctx = rt.board.format_context(snap, datetime.now(rt.tz).date())[:3000]
                except Exception:
                    pass
            persona_str = prompts.build_persona(rt.cfg.profile, is_owner=True, asker_name=author)
            prompt = prompts.TEAM_TELL_PROMPT.format(
                persona=persona_str,
                format_note=prompts.FORMAT_NOTE,
                owner_name=rt.cfg.profile.owner_name,
                chat_title=rt.cfg.profile.team_name,
                instruction=instruction,
                today=datetime.now(rt.tz).date().isoformat(),
                board=board_ctx,
            )
            with llm_mod.purpose("chat_send"):
                draft = await rt.llm.run(prompt, task_class="qa_fast", timeout=60)
            key = str(message.message_id)
            rt.store.kv_set(f"draft_send:{key}", draft)
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="📢 Отправить в чат", callback_data=f"send:yes:{key}"),
                InlineKeyboardButton(text="❌ Отмена", callback_data=f"send:no:{key}"),
            ]])
            await rt.out.to("chat_send").reply(
                message,
                "<b>Черновик для командного чата:</b>\n\n" + fmt.to_html(draft),
                reply_markup=kb,
            )
            return

    await rt.brain.answer(
        message=message,
        question=text,
        asker_name=author,
        is_owner=is_owner,
        out=rt.out,
        offer_actions_cb=offer_board_actions,
    )


async def process_team_turn(
    message: Message, text: str, author: str, *, deferred_reminder: bool = False,
) -> None:
    assert rt is not None
    if await handle_zoom_request(message, text):
        return

    from sirius import project_live, reminders
    bot_me = await rt.bot.get_me()
    if await project_live.handle_command_or_feedback(
        rt.store, rt.out, rt.llm, rt.cfg, message, text,
        bot_id=bot_me.id, tz=rt.tz, is_owner=rt.access.is_owner(message.from_user),
    ):
        return
    if deferred_reminder and await reminders.try_handle(
        rt.store, rt.out, rt.llm, message, text,
        owner_id=rt.cfg.owner_chat_id, tz=rt.tz,
    ):
        return
    await rt.brain.answer(
        message=message,
        question=text,
        asker_name=author,
        is_owner=rt.access.is_owner(message.from_user),
        out=rt.out,
        offer_actions_cb=offer_board_actions,
    )


# ==================== ФОНОВЫЕ ЗАДАЧИ И РАСПИСАНИЕ ====================

async def send_morning_report(target_chat_id: int | None = None) -> None:
    assert rt is not None
    chat_id = target_chat_id or rt.cfg.team_chat_id
    if not chat_id:
        return
    if not rt.board.is_configured():
        if target_chat_id:
            await rt.out.to("morning_post").send(chat_id, "Доска задач не подключена — утренний срез по карточкам пропущен.")
        return
    today = datetime.now(rt.tz).date()
    try:
        snap = await asyncio.to_thread(rt.board.load_snapshot, today)
        rt.store.set_board_cache(rt.board.serialize_snapshot(snap))
        md, numbered = render_morning_post(snap, today)
        sent = await rt.out.to("morning_post").send(chat_id, fmt.to_html(md))
        if sent and getattr(sent, "message_id", None):
            rt.store.kv_set(f"morning_msg:{chat_id}", str(sent.message_id))
            rt.store.kv_set(f"morning_items:{chat_id}", json.dumps(numbered, ensure_ascii=False))
    except Exception as e:
        log.exception("Сбой утреннего отчёта")
        rt.store.log_event("morning_post", str(chat_id), False, detail=str(e)[:200])


async def send_evening_summary(target_chat_id: int | None = None) -> None:
    assert rt is not None
    chat_id = target_chat_id or rt.cfg.team_chat_id
    if not chat_id:
        return
    today = datetime.now(rt.tz).date()
    day_iso = today.isoformat()
    parts = [f"**🌙 Итоги дня — {today.strftime('%d.%m.%Y')}**"]

    if rt.board.is_configured():
        try:
            snap = await asyncio.to_thread(rt.board.load_snapshot, today)
            b = analyze_snapshot(snap, today)
            if b.completed_today:
                parts.append("\n**☑️ Закрыто на доске за день**")
                for t in b.completed_today[:15]:
                    parts.append(f"▪ {t.title}")
        except Exception as e:
            log.warning("Вечерний пост: не удалось прочитать доску: %s", e)

    msgs = rt.store.day_messages(day_iso)
    if msgs and rt.llm.available:
        chat_dump = "\n".join(f"[{m['ts'][11:16]}] {m['user']}: {m['text'][:350]}" for m in msgs[-150:])
        persona_str = prompts.build_persona(rt.cfg.profile, is_owner=True)
        prompt = prompts.EVENING_SUMMARY_PROMPT.format(
            persona=persona_str,
            weekday=WEEKDAYS_RU[today.weekday()],
            date=today.strftime("%d.%m.%Y"),
            chat=chat_dump[:18000],
        )
        try:
            with llm_mod.purpose("evening_summary", background=(target_chat_id is None)):
                summary_md = await rt.llm.run(prompt, task_class="qa_fast", timeout=120)
            parts.append("\n" + summary_md.strip())
        except Exception as e:
            log.warning("Не собралась выжимка чатов за день: %s", e)
    elif not msgs:
        parts.append("\nПо командным чатам сегодня тишина.")

    await rt.out.to("evening_post").deliver_markdown(chat_id, "\n".join(parts))


def _open_ingest_chats(store, cfg) -> list[dict]:
    """Открытые рабочие чаты для общего разбора дня (без закрытых проектных чатов)."""
    from sirius import projects as projects_mod

    chats = list(store.active_chats())
    if cfg.team_chat_id and all(c["chat_id"] != cfg.team_chat_id for c in chats):
        chats.append({"chat_id": cfg.team_chat_id, "title": cfg.profile.team_name})
    out: list[dict] = []
    for ch in chats:
        cid = int(ch["chat_id"])
        if cid >= 0:
            continue
        if cid != cfg.team_chat_id and projects_mod.profile_by_chat(store, cid) is not None:
            continue
        out.append(ch)
    return out


def _wiki_catchup_decision(store, cfg, day_iso: str, tz, *,
                           min_messages: int = 2, after_hour: int = 19) -> tuple[str | None, int]:
    """Определить, нужен ли утренний догон за `day_iso`:
    - `('missed', total)` — вчерашний разбор не завершился, а в открытых чатах накопились сообщения;
    - `('late', late)` — разбор прошёл, но после 19:00 ещё писали;
    - `(None, 0)` — догонять нечего.
    """
    chats = _open_ingest_chats(store, cfg)
    if not chats:
        return None, 0

    def _human_msgs(chat_id: int) -> list[dict]:
        return [
            m for m in store.day_messages(day_iso, [chat_id])
            if m.get("kind") != "bot"
            and (m.get("user") or "").strip().casefold() != "сириус"
            and (m.get("text") or "").strip()
        ]

    if not store.wiki_ingest_done(day_iso):
        total, peak = 0, 0
        for ch in chats:
            cnt = len(_human_msgs(int(ch["chat_id"])))
            total += cnt
            if cnt > peak:
                peak = cnt
        if peak >= min_messages:
            return "missed", total
        return None, total

    late = 0
    for ch in chats:
        for m in _human_msgs(int(ch["chat_id"])):
            try:
                when = datetime.fromisoformat(m["ts"]).astimezone(tz)
            except (TypeError, ValueError):
                continue
            if when.hour >= after_hour:
                late += 1
    if late >= min_messages:
        return "late", late
    return None, late


async def run_wiki_ingest(day_iso: str | None = None) -> int:
    assert rt is not None
    if rt.modes.get("wiki_fill") == modes_mod.OFF or not rt.llm.available:
        return 0
    target_day = day_iso or datetime.now(rt.tz).date().isoformat()
    chats = _open_ingest_chats(rt.store, rt.cfg)

    written = 0
    persona_str = prompts.build_persona(rt.cfg.profile, is_owner=True)
    sections_str = ", ".join(rt.wiki.allowed_folders(include_sessions=False))
    index_txt = (rt.wiki.root / "index.md").read_text(encoding="utf-8") if (rt.wiki.root / "index.md").exists() else ""

    for ch in chats:
        msgs = rt.store.day_messages(target_day, [ch["chat_id"]])
        if len(msgs) < 2:
            continue
        chat_dump = "\n".join(f"{m['user']}: {m['text'][:400]}" for m in msgs)
        prompt = prompts.WIKI_INGEST_PROMPT.format(
            persona=persona_str,
            chat_title=ch.get("title") or str(ch["chat_id"]),
            date_h=target_day,
            sections=sections_str,
            index=index_txt[:4000],
            chat=chat_dump[:16000],
        )
        try:
            with llm_mod.purpose("wiki_ingest", background=True):
                raw = await rt.llm.run(prompt, task_class="wiki", timeout=150, think=False)
            m = re.search(r"\{.*\}", raw, flags=re.S)
            data = json.loads(m.group(0) if m else raw)
            for entry in data.get("entries") or []:
                if not isinstance(entry, dict):
                    continue
                rel = str(entry.get("page") or "")
                title = str(entry.get("title") or rel)
                sec = str(entry.get("section") or "Хроника")
                fact = str(entry.get("fact") or "").strip()
                ntype = str(entry.get("node_type") or "")
                if rel and fact and rt.modes.get("wiki_fill") != modes_mod.DRY:
                    saved = rt.wiki.upsert_section(rel, title, sec, fact, node_type=ntype, updated=target_day)
                    if saved:
                        written += 1
        except Exception as e:
            log.warning("Разбор чата %s в вики не удался: %s", ch.get("chat_id"), e)

    if written:
        rt.wiki.reindex_all()
        rt.wiki.commit(f"ingest {target_day}: {written} updates")
    rt.store.log_event("wiki_ingest", target_day, True, detail=f"written={written}")
    return written


async def poll_fireflies_job() -> None:
    assert rt is not None
    if rt.fireflies is None or not rt.cfg.paired_owner or rt.modes.get("transcript") == modes_mod.OFF:
        return
    try:
        recent = await asyncio.to_thread(rt.fireflies.recent_transcripts, 5)
    except Exception as e:
        log.debug("Опрос Fireflies пропущен: %s", e)
        return

    for item in recent:
        ext_id = str(item.get("id") or "")
        if not ext_id or rt.store.has_external_transcript(ext_id):
            continue
        try:
            full = await asyncio.to_thread(rt.fireflies.transcript_text, ext_id)
            sentences = full.get("sentences") or []
            if not sentences:
                continue
            raw_text, speakers = ff_mod.format_sentences(sentences)
            if not raw_text.strip():
                continue
            title = full.get("title") or item.get("title") or "Созвон"
            duration = float(full.get("duration") or item.get("duration") or 0.0)
            redactions = await ff_mod.detect_privacy_requests(
                rt.llm, title, raw_text, bot_name=rt.cfg.profile.bot_name
            )
            pub_text, req_note = ff_mod.public_transcript(raw_text, redactions)

            # Закрытые куски — в закрытую папку вики владельца
            if rt.modes.get("closed_folder") == modes_mod.ON:
                for idx, (topic, chunk) in enumerate(ff_mod.closed_fragments(raw_text, redactions), 1):
                    rt.wiki.write_closed_note(
                        f"{date.today().isoformat()}-{title}-{idx}",
                        f"Закрытая часть: {title} — {topic}",
                        chunk,
                    )

            protocol = "Протокол не собран: участники просили не публиковать созвон целиком."
            if pub_text.strip() and rt.llm.available:
                known_people = [p["name"] for p in rt.store.list_people() if p.get("name")]
                hints = names.speaker_hints(pub_text, known_people)
                spk_note = ("\nПодсказка по голосам: " + "; ".join(hints)) if hints else ""
                persona_str = prompts.build_persona(rt.cfg.profile, is_owner=True)
                prompt = prompts.MEETING_PROTOCOL_PROMPT.format(
                    persona=persona_str,
                    title=title,
                    minutes=max(1, int(round(duration))),
                    date_h=datetime.now(rt.tz).strftime("%d.%m.%Y"),
                    speakers=", ".join(speakers) or "участники",
                    speaker_note=spk_note,
                    requests_note=req_note,
                    transcript=pub_text[:45000],
                )
                with llm_mod.purpose("protocol", background=True):
                    protocol = await rt.llm.run(prompt, task_class="protocol", timeout=180, think=False)

            tr_id = rt.store.save_transcript(
                "fireflies", ext_id, rt.cfg.team_chat_id or None,
                title, datetime.now(rt.tz).isoformat(), duration,
                full.get("meeting_link"), raw_text,
                visibility="owner", redactions=redactions, protocol=protocol,
            )

            priv_banner = ""
            if redactions.get("state") == "applied":
                reqs = redactions.get("requests") or []
                topics = ", ".join(r.get("topic", "фрагмент") for r in reqs)
                priv_banner = f"\n\n🔒 <i>Учтены просьбы не публиковать ({html.escape(topics)}) — вырезано из протокола.</i>"
            elif redactions.get("state") == "doubt":
                priv_banner = "\n\n⚠️ <i>Обнаружена неясная просьба о приватности — проверь перед публикацией!</i>"

            btns = []
            if pub_text.strip() and redactions.get("state") != "doubt":
                btns.append(InlineKeyboardButton(text="📢 В чат и в вики", callback_data=f"tr:pub:{tr_id}"))
            btns.append(InlineKeyboardButton(text="🔒 Только мне", callback_data=f"tr:keep:{tr_id}"))
            btns.append(InlineKeyboardButton(text="🗑 Удалить", callback_data=f"tr:del:{tr_id}"))

            await rt.out.to("transcript").send(
                rt.cfg.owner_chat_id,
                f"<b>Новый протокол созвона #{tr_id}</b>\n\n" + fmt.to_html(protocol) + priv_banner,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[btns]),
            )
        except Exception as e:
            log.exception("Ошибка разбора транскрипта Fireflies %s: %s", ext_id, e)


async def refresh_board_cache_job() -> None:
    assert rt is not None
    if not rt.board.is_configured() or rt.modes.get("board_live") == modes_mod.OFF:
        return
    try:
        snap = await asyncio.to_thread(rt.board.load_snapshot, datetime.now(rt.tz).date())
        rt.store.set_board_cache(rt.board.serialize_snapshot(snap))
    except Exception as e:
        log.debug("Фоновое обновление кэша доски пропущено: %s", e)


def _parse_hm(hm: str, default: tuple[int, int]) -> tuple[int, int]:
    m = re.match(r"^(\d{1,2}):(\d{2})$", (hm or "").strip())
    if not m:
        return default
    return max(0, min(23, int(m.group(1)))), max(0, min(59, int(m.group(2))))


async def run_project_digest_job(slot: str) -> None:
    if rt is None:
        return
    from sirius import project_live
    try:
        await project_live.tick_all(
            rt.store, rt.out, rt.cfg.owner_chat_id, datetime.now(rt.tz), rt.tz,
            llm=rt.llm, slot_override=slot,
        )
    except Exception:
        log.exception("Ошибка расписания активных проектов (%s)", slot)


async def run_wiki_catchup_job() -> None:
    """Утренний догон разбора дня в вики (09:40): страхует сорвавшийся вчерашний разбор и поздний вечер."""
    if rt is None or rt.modes.get("wiki_fill") == modes_mod.OFF or not rt.llm.available:
        return
    day_iso = (datetime.now(rt.tz) - timedelta(days=1)).date().isoformat()
    reason, count = _wiki_catchup_decision(rt.store, rt.cfg, day_iso, rt.tz)
    if reason is None:
        log.info("Утренний догон вики за %s: догонять нечего (%d), пропускаю", day_iso, count)
        return
    log.info("Утренний догон вики за %s (%s, %d сообщений)", day_iso, reason, count)
    written = await run_wiki_ingest(day_iso)
    if rt.cfg.paired_owner and (reason == "missed" or written > 0):
        prefix = (
            f"🌅 Вчерашний разбор дня ({day_iso}) не завершился — добрал весь день."
            if reason == "missed"
            else f"🌙 Догнал вчерашний вечер ({day_iso})."
        )
        tail = f"Обновлено страниц в вики: {written}." if written else "Новых записей для вики не нашлось."
        await rt.out.to("wiki_fill").deliver_markdown(rt.cfg.owner_chat_id, f"{prefix} {tail}")


async def run_project_wiki_job() -> None:
    if rt is None:
        return
    from sirius import project_wiki
    now = datetime.now(rt.tz)
    try:
        res = await project_wiki.tick_all(rt.store, rt.wiki, rt.tz, llm=rt.llm, now=now)
        if res.get("changed"):
            log.info("Обновлены закрытые мини-вики проектов: %d файлов", len(res["changed"]))
        if rt.cfg.paired_owner:
            report = project_wiki.format_daily_report(res, now.date(), include_unchanged=False)
            if report:
                await rt.out.to("wiki_fill").send(rt.cfg.owner_chat_id, report, parse_mode="HTML")
    except Exception:
        log.exception("Ошибка вечерней сборки закрытых мини-вики проектов")


async def run_reminders_job() -> None:
    assert rt is not None
    from sirius import reminders
    try:
        sent = await reminders.tick_due(rt.store, rt.out, tz=rt.tz)
        if sent:
            log.info("Напоминания отправлены: %s", ", ".join(sent))
    except Exception:
        log.exception("Ошибка тикера напоминаний")


def setup_scheduler(runtime: Runtime) -> AsyncIOScheduler:
    sched = AsyncIOScheduler(timezone=runtime.tz)
    mh, mm = _parse_hm(runtime.cfg.profile.morning_time, (9, 0))
    eh, em = _parse_hm(runtime.cfg.profile.evening_time, (19, 0))
    wh, wm = _parse_hm(runtime.cfg.profile.wiki_ingest_time, (19, 5))

    sched.add_job(send_morning_report, CronTrigger(day_of_week="mon-fri", hour=mh, minute=mm, timezone=runtime.tz), id="morning_post")
    sched.add_job(run_project_digest_job, CronTrigger(day_of_week="mon-fri", hour=9, minute=30, timezone=runtime.tz), args=["morning"], id="project_digest_morning")
    sched.add_job(run_project_digest_job, CronTrigger(day_of_week="mon-fri", hour=11, minute=0, timezone=runtime.tz), args=["escalate"], id="project_digest_escalate")
    sched.add_job(send_evening_summary, CronTrigger(day_of_week="mon-fri", hour=eh, minute=em, timezone=runtime.tz), id="evening_post")
    sched.add_job(run_wiki_ingest, CronTrigger(hour=wh, minute=wm, timezone=runtime.tz),
                  id="wiki_ingest", misfire_grace_time=3600, coalesce=True, max_instances=1)
    sched.add_job(run_wiki_catchup_job, CronTrigger(hour=9, minute=40, timezone=runtime.tz),
                  id="wiki_catchup", misfire_grace_time=3600, coalesce=True, max_instances=1)
    sched.add_job(run_project_wiki_job, CronTrigger(hour=19, minute=15, timezone=runtime.tz),
                  id="project_wiki_daily", misfire_grace_time=3600, max_instances=1, coalesce=True)
    sched.add_job(refresh_board_cache_job, IntervalTrigger(minutes=10), id="board_live")
    sched.add_job(poll_fireflies_job, IntervalTrigger(minutes=5), id="fireflies_poll")
    sched.add_job(run_reminders_job, CronTrigger(minute="*", timezone=runtime.tz),
                  id="reminders_tick", coalesce=True, max_instances=1, misfire_grace_time=55)
    return sched


async def _send_first_launch_welcome(runtime: Runtime, bot_username: str) -> None:
    """Один раз при первом запуске шлёт владельцу в личку понятный онбординг-план."""
    cfg = runtime.cfg
    if not cfg.owner_chat_id:
        return
    if runtime.store.kv_get("onboard:welcome_sent"):
        return

    modules = ["Telegram", "Мозг (DeepSeek)", "База знаний (Obsidian)"]
    if cfg.voice_ready:
        modules.append("Голос (Deepgram — расшифровка войсов)")
    if cfg.board_ready:
        modules.append(f"Трекер задач ({cfg.board_provider})")
    if cfg.fireflies_ready:
        modules.append("Протоколы созвонов (Fireflies)")
    if cfg.zoom_ready:
        modules.append("Создание встреч (Zoom)")

    owner = html.escape(cfg.profile.owner_name or "друг")
    bname = html.escape(cfg.profile.bot_name or "Сириус")
    raw_team = (cfg.profile.team_name or "").strip()
    team_phrase = f"для «{html.escape(raw_team)}»" if raw_team and raw_team != "Команда" else "твоей команды"
    mods_html = "\n".join(f"• {html.escape(m)}" for m in modules)

    text = (
        f"🚀 <b>{bname} запущен и на связи!</b>\n\n"
        f"Привет, {owner}! Я готов работать нейро-тимлидом {team_phrase}.\n\n"
        f"<blockquote><b>Что уже подключено сейчас:</b>\n{mods_html}</blockquote>\n\n"
        "<b>С чего начать (3 простых шага):</b>\n\n"
        "1. <b>Добавь меня в рабочий чат команды</b> — я сам пришлю тебе сюда кнопку "
        "«Сделать главным чатом команды» (или «Проектный чат»). В чате я начну читать переписку, "
        "расшифровывать голосовые и фиксировать договорённости в базу знаний.\n\n"
        "2. <b>Открой пульт /signals</b> — я не вываливаю всё на команду сразу: каждый отчёт "
        "(утренний фокус, вечерние итоги, напоминания) сначала можно включить в режиме «Только мне», "
        "а потом открыть всей команде.\n\n"
        "3. <b>Проверь меня прямо здесь</b> — задай любой вопрос текстом или голосом, я уже отвечаю.\n\n"
        "<i>Все команды всегда под рукой по значку <code>/</code> (кнопка «Меню» внизу) или <code>/help</code>.</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✨ Что я умею", callback_data="mode:caps"),
            InlineKeyboardButton(text="🎛 Пульт /signals", callback_data="mode:open_home"),
        ],
        [
            InlineKeyboardButton(text="🧪 Как меня проверить прямо сейчас", callback_data="mode:how_to_test"),
        ],
    ])
    try:
        await runtime.bot.send_message(
            cfg.owner_chat_id, text, parse_mode="HTML", reply_markup=kb
        )
        runtime.store.kv_set("onboard:welcome_sent", "1")
        log.info("Отправлено приветственное онбординг-сообщение владельцу @%s", bot_username)
    except Exception as e:  # noqa: BLE001
        log.warning("Не удалось отправить приветствие владельцу: %s", e)


async def _register_bot_commands(runtime: Runtime) -> None:
    """Регистрирует меню слэш-команд в Telegram (кнопка Меню и подсказки по «/»)."""
    owner_cmds = [
        BotCommand(command="signals", description="Пульт функций и режимов работы"),
        BotCommand(command="help", description="Памятка и список всех команд"),
        BotCommand(command="health", description="Пульс бота и статус подключений"),
        BotCommand(command="chats", description="Подключённые чаты и проекты"),
        BotCommand(command="reminders", description="Активные напоминания"),
        BotCommand(command="summary", description="Вечерние итоги дня сейчас"),
        BotCommand(command="report", description="Утренний срез по доске задач"),
        BotCommand(command="ingest", description="Разобрать переписку дня в вики"),
        BotCommand(command="lint", description="Проверить граф знаний и вики"),
        BotCommand(command="people", description="Кто из команды подключил личку"),
        BotCommand(command="calls", description="Созвоны и протоколы встреч"),
    ]
    group_cmds = [
        BotCommand(command="help", description="Что умеет бот и как к нему обращаться"),
        BotCommand(command="summary", description="Итоги дня по рабочим чатам"),
        BotCommand(command="report", description="Задачи на сегодня"),
        BotCommand(command="chats", description="Подключённые чаты команды"),
        BotCommand(command="reminders", description="Напоминания этого чата"),
        BotCommand(command="health", description="Статус бота"),
    ]
    default_cmds = [
        BotCommand(command="signals", description="Пульт функций и режимов работы"),
        BotCommand(command="help", description="Памятка и список всех команд"),
        BotCommand(command="health", description="Пульс бота и статус подключений"),
        BotCommand(command="chats", description="Подключённые чаты и проекты"),
        BotCommand(command="reminders", description="Активные напоминания"),
        BotCommand(command="summary", description="Итоги дня сейчас"),
    ]
    try:
        await runtime.bot.set_my_commands(default_cmds, scope=BotCommandScopeDefault())
        await runtime.bot.set_my_commands(group_cmds, scope=BotCommandScopeAllGroupChats())
        if runtime.cfg.owner_chat_id:
            await runtime.bot.set_my_commands(
                owner_cmds, scope=BotCommandScopeChat(chat_id=runtime.cfg.owner_chat_id)
            )
    except Exception as e:  # noqa: BLE001
        log.warning("Не удалось зарегистрировать меню команд: %s", e)


async def main() -> None:
    global rt
    cfg = config_mod.load(PROJECT_DIR)
    rt = Runtime(cfg)
    dp = Dispatcher()
    dp.include_router(router)

    me = await rt.bot.get_me()
    await rt.bot.delete_webhook(drop_pending_updates=False)
    sched = setup_scheduler(rt)
    sched.start()
    log.info("Запущен @%s (v%s) · команда=%s · доска=%s", me.username, __version__, cfg.profile.team_name, cfg.board_provider)
    await _register_bot_commands(rt)
    await _send_first_launch_welcome(rt, me.username or "")
    try:
        await dp.start_polling(rt.bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        sched.shutdown(wait=False)
        await rt.bot.session.close()
        rt.store.close()


if __name__ == "__main__":
    asyncio.run(main())
