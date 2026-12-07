"""Напоминания в чатах (проектных и командных) и в личке для Sirius Agent.

Правила работы:
- Где попросили — туда и приходит (в чатах с `@username` адресата, в личке без тега);
  при явном указании «в личку» или «в чат <название>» уходит туда.
- Разовые и регулярные расписания (`once`, `daily`, `weekdays`, `weekly`, `monthly`)
  работают строго по календарной дате и времени (без сдвига праздников).
- Если время не указали — по умолчанию `10:00` в часовом поясе команды.
- Под напоминанием — inline-кнопки (`rem:<id>:ok|tomorrow|cancel`); для регулярного
  кнопка «На завтра» переносит только этот раз (`override_run_ts`), не ломая график.
- Управление также работает ответом (Reply) на подтверждение или само напоминание.
"""
from __future__ import annotations

import asyncio
import calendar
from datetime import date, datetime, timedelta, timezone
import html
import json
import logging
import re
from zoneinfo import ZoneInfo

from . import modes as modes_mod, names, projects as projects_mod

log = logging.getLogger("sirius.reminders")

FEATURE = "reminders"
CB_PREFIX = "rem"
DEFAULT_TIME = "10:00"
MAX_ACTIVE_PER_SCOPE = 30

WEEKDAYS_NOM = (
    "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье",
)
WEEKDAYS_ACC = (
    "понедельник", "вторник", "среду", "четверг", "пятницу", "субботу", "воскресенье",
)
WEEKDAYS_DAT_PL = (
    "понедельникам", "вторникам", "средам", "четвергам", "пятницам", "субботам", "воскресеньям",
)
WEEKDAYS_EACH = (
    "каждый понедельник", "каждый вторник", "каждую среду", "каждый четверг",
    "каждую пятницу", "каждую субботу", "каждое воскресенье",
)

_MONTHS = {
    "январ": 1, "феврал": 2, "март": 3, "апрел": 4, "ма": 5, "июн": 6,
    "июл": 7, "август": 8, "сентябр": 9, "октябр": 10, "ноябр": 11, "декабр": 12,
}
_WEEKDAY_PATTERNS: tuple[tuple[int, str], ...] = (
    (0, r"понедельник\w*|пн\b"),
    (1, r"вторник\w*|вт\b"),
    (2, r"сред(?:а|у|ы|е|ам)\b|ср\b"),
    (3, r"четверг\w*|чт\b"),
    (4, r"пятниц\w*|пт\b"),
    (5, r"суббот\w*|сб\b"),
    (6, r"воскресень\w*|вск?\b"),
)

_REMIND_TRIGGER_RE = re.compile(
    r"(?:напомн\w*|напомина\w*|будильник\w*|пингани\w*|пингни\w*|д[её]рни\w*|д[её]ргай\w*)",
    re.IGNORECASE,
)
_LIST_RE = re.compile(
    r"(?:^/reminders\b|"
    r"(?:какие|покажи|список|мои|наши|все|активные|есть\s+ли)\s+"
    r"(?:у\s+меня\s+|у\s+нас\s+|здесь\s+|тут\s+|в\s+(?:этом\s+)?чате\s+|в\s+проекте\s+)?"
    r"напоминан\w*|"
    r"напоминани\w*\s+(?:у\s+меня|у\s+нас|здесь|тут|в\s+(?:этом\s+)?чате|в\s+проекте|список))",
    re.IGNORECASE,
)
_CANCEL_WORD_RE = re.compile(
    r"(?:отмен\w*|удал\w*|убер\w*|отключ\w*|выключ\w*|не\s+напоминай\w*|"
    r"больше\s+не\s+напоминай\w*|не\s+надо|хватит|стоп)",
    re.IGNORECASE,
)
_ACK_WORD_RE = re.compile(
    r"^(?:ок|окей|ok|принял\w*|понял\w*|готов\w*|сделал\w*|спасибо|спс|супер|отлично)[.!)\s]*$",
    re.IGNORECASE,
)
_RESCHEDULE_HINT_RE = re.compile(
    r"(?:перенес\w*|сдвин\w*|давай\s+(?:в|на)|лучше\s+(?:в|на)|поставь\s+(?:в|на)|"
    r"завтра|послезавтра|через\s+\d|сегодня\s+в|\d{1,2}:\d{2}|\d{1,2}[./]\d{1,2}|"
    r"понедельник\w*|вторник\w*|сред[ауе]|четверг\w*|пятниц\w*|суббот\w*|воскресень\w*)",
    re.IGNORECASE,
)
_EXPLICIT_RESCHEDULE_RE = re.compile(
    r"\b(?:перенес\w*|сдвин\w*|давай\s+(?:в|на)|лучше\s+(?:в|на)|поставь\s+(?:в|на))\b",
    re.IGNORECASE,
)
_QUESTION_REPLY_RE = re.compile(
    r"(?:\?|\b(?:что\s+(?:ты|это|будет|будешь)|когда\s+(?:будет|прид[её]т|сработает)|"
    r"во\s+сколько|кому|куда|почему|зачем|какое|какой|покажи|проверь)\b)",
    re.IGNORECASE,
)
_NEGATED_RECURRING_RE = re.compile(
    r"(?:(?:каждый\s+день|ежедневно|по\s+будням|каждый\s+будний\s+день|"
    r"кажд\w+\s+(?:недел\w*|понедельник\w*|вторник\w*|сред\w*|четверг\w*|пятниц\w*|суббот\w*|воскресень\w*))"
    r"[^.!?\n]{0,30}\bне\s+(?:нужно|надо|стоит|напомина\w*|д[её]рга\w*|пинг\w*))"
    r"|(?:\bне\s+(?:нужно|надо|стоит)\s+(?:мне\s+|нам\s+)?(?:напомина\w*|д[её]рга\w*|пинг\w*)"
    r"[^.!?\n]{0,30}(?:каждый\s+день|ежедневно|по\s+будням|кажд\w+))"
    r"|(?:\bне\s+(?:напомина\w*|д[её]рга\w*|пинг\w*)\s+(?:мне\s+|нам\s+|по\s+\w+\s+)?"
    r"(?:каждый\s+день|ежедневно|по\s+будням|кажд\w+))",
    re.IGNORECASE,
)
_RETRO_MEMORY_RE = re.compile(
    r"^\s*(?:а\s+)?напомни(?:\s*,?\s*пожалуйста)?[\s,]+(?:"
    r"о\s+ч[её]м|про\s+что|что\s+(?:мы|он|она|они|было|там|решили|обсуждали|договорились|за\s+)|"
    r"как\s+(?:зовут|называется|дела|мы|там|было|это)|"
    r"кто\s+(?:вед[её]т|отвечает|писал|сказал|был|такой|такая|у\s+нас)|"
    r"где\s+(?:лежит|находится|ссылка|файл|таблица|чат|мы)|"
    r"когда\s+(?:мы|был|была|начался|закончился)|"
    r"сколько\s+|какой\s+|какая\s+|какие\s+были|почему\s+|зачем\s+)",
    re.IGNORECASE,
)
_FUTURE_HINT_RE = re.compile(
    r"(?:кажд\w+|по\s+(?:будням|понедельник\w*|вторник\w*|средам|четверг\w*|пятниц\w*|суббот\w*|воскресень\w*)|"
    r"ежедневн\w*|еженедельн\w*|ежемесячн\w*|через\s+\d+|завтра|послезавтра|сегодня\s+в|"
    r"в\s+\d{1,2}(?::\d{2})|\d{1,2}:\d{2}|\d{1,2}[./]\d{1,2}|"
    r"в\s+(?:понедельник|вторник|среду|четверг|пятницу|субботу|воскресенье)|"
    r"\d{1,2}\s*(?:-?го\s+)?(?:числа|январ|феврал|март|апрел|ма[яй]|июн|июл|август|сентябр|октябр|ноябр|декабр))",
    re.IGNORECASE,
)

_PARSE_PROMPT = """Ты разбираешь сообщение пользователя для модуля напоминаний командного Telegram-бота.

Сейчас: {now_iso} ({weekday}, часовой пояс {tz_name}).
Автор сообщения: {author_name} (username: {author_username}).
Где написано сообщение: {where_desc}.
Известные люди команды: {people_list}.
Доступные групповые чаты/проекты: {chats_list}.
Активные напоминания в этом контексте:
{active_list}

Последние сообщения этого чата (для понимания темы, если человек написал коротко вроде «В понедельник напомни»):
{recent_chat}

НОВОЕ СООБЩЕНИЕ ПОЛЬЗОВАТЕЛЯ:
«{text}»

Верни СТРОГО JSON без пояснений и без текста вне JSON:
{{
  "action": "create" | "list" | "cancel" | "reschedule" | "not_reminder",
  "reminder_id": 123 или null,
  "text": "короткая ясная суть напоминания (до 200 знаков)" или null,
  "schedule_kind": "once" | "daily" | "weekdays" | "weekly" | "monthly" или null,
  "date": "YYYY-MM-DD" или null,
  "in_minutes": целое число минут или null,
  "weekdays": [0..6] или [],
  "day_of_month": 1..31 или null,
  "time_hm": "HH:MM",
  "destination": "here" | "dm" | "chat",
  "dest_chat_id": целое число chat_id или null,
  "target": "self" | "person" | "all",
  "target_name": "каноническое имя из списка команды" или null
}}

ПРАВИЛА:
1. Если спрашивают о прошлом («напомни, о чём мы договорились», «напомни срок») — верни `"action": "not_reminder"`.
2. Если просят напомнить в будущем или регулярно — `"action": "create"`.
3. Если тема не названа в сообщении, возьми её из последних сообщений чата.
4. Расписание строго календарное (0=пн..6=вс). По умолчанию `time_hm = "10:00"`, `destination = "here"`, `target = "self"`.
5. ОТРИЦАНИЯ И СОСТАВНЫЕ ОТВЕТЫ: если человек пишет «каждый день не нужно напоминать, напомни в среду» — это НЕ `daily`! Если в сообщении вперемешку статусы нескольких разных задач и отмена ежедневных пингов по разбору — верни `"action": "not_reminder"`, не заводи будильник со всем текстом сообщения."""


def _keyboard(rows: list[list[tuple[str, str]]]):
    try:
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t, callback_data=d) for t, d in row]
            for row in rows
        ])
    except ImportError:
        return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}


def _extract_json(raw: str) -> dict | None:
    s = (raw or "").strip()
    if not s:
        return None
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.S)
    if m:
        s = m.group(1)
    else:
        a, b = s.find("{"), s.rfind("}")
        if a == -1 or b == -1 or b <= a:
            return None
        s = s[a:b + 1]
    try:
        data = json.loads(s)
        return data if isinstance(data, dict) else None
    except ValueError:
        return None


def _parse_hm(raw: str | None) -> tuple[int, int, str]:
    s = (raw or "").strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        if 0 <= h <= 23 and 0 <= mi <= 59:
            return h, mi, f"{h:02d}:{mi:02d}"
    return 10, 0, DEFAULT_TIME


def _valid_date(raw: str | None) -> date | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        return date.fromisoformat(raw.strip()[:10])
    except ValueError:
        return None


def compute_next_run(
    schedule_kind: str,
    time_hm: str,
    *,
    now_local: datetime,
    target_date: date | None = None,
    weekdays: list[int] | None = None,
    day_of_month: int | None = None,
    in_minutes: int | None = None,
    strictly_future: bool = True,
) -> datetime:
    """Посчитать ближайшую дату и время срабатывания строго по календарю."""
    tz = now_local.tzinfo or ZoneInfo("Europe/Moscow")
    h, m, _ = _parse_hm(time_hm)

    if schedule_kind == "once":
        if in_minutes is not None and int(in_minutes) > 0:
            mins = int(in_minutes)
            dt = now_local + timedelta(minutes=mins)
            return dt.replace(second=0, microsecond=0) if mins >= 5 else dt.replace(microsecond=0)
        d = target_date or now_local.date()
        dt = datetime(d.year, d.month, d.day, h, m, tzinfo=tz)
        if target_date is None and strictly_future and dt <= now_local:
            dt += timedelta(days=1)
        elif target_date is not None and strictly_future and dt <= now_local - timedelta(minutes=1):
            if d == now_local.date():
                dt += timedelta(days=1)
        return dt

    base_day = now_local.date()
    if schedule_kind == "daily":
        dt = datetime(base_day.year, base_day.month, base_day.day, h, m, tzinfo=tz)
        return dt if dt > now_local else dt + timedelta(days=1)

    if schedule_kind == "weekdays":
        for off in range(0, 8):
            d = base_day + timedelta(days=off)
            if d.weekday() < 5:
                dt = datetime(d.year, d.month, d.day, h, m, tzinfo=tz)
                if dt > now_local:
                    return dt
        return datetime(base_day.year, base_day.month, base_day.day, h, m, tzinfo=tz) + timedelta(days=1)

    if schedule_kind == "weekly":
        days = sorted({int(x) for x in (weekdays or []) if 0 <= int(x) <= 6}) or [now_local.weekday()]
        for off in range(0, 8):
            d = base_day + timedelta(days=off)
            if d.weekday() in days:
                dt = datetime(d.year, d.month, d.day, h, m, tzinfo=tz)
                if dt > now_local:
                    return dt
        d = base_day + timedelta(days=7)
        return datetime(d.year, d.month, d.day, h, m, tzinfo=tz)

    if schedule_kind == "monthly":
        dom = max(1, min(31, int(day_of_month or base_day.day)))
        y, mo = base_day.year, base_day.month
        for _ in range(0, 14):
            last_day = calendar.monthrange(y, mo)[1]
            d = date(y, mo, min(dom, last_day))
            dt = datetime(d.year, d.month, d.day, h, m, tzinfo=tz)
            if dt > now_local:
                return dt
            mo += 1
            if mo > 12:
                mo = 1
                y += 1
        return datetime(base_day.year, base_day.month, base_day.day, h, m, tzinfo=tz) + timedelta(days=30)

    dt = datetime(base_day.year, base_day.month, base_day.day, h, m, tzinfo=tz)
    return dt if dt > now_local else dt + timedelta(days=1)


def advance_after_fire(rem: dict, now_local: datetime) -> str | None:
    kind = rem.get("schedule_kind") or "once"
    if kind == "once":
        return None
    nxt = compute_next_run(
        kind,
        rem.get("time_hm") or DEFAULT_TIME,
        now_local=now_local + timedelta(minutes=1),
        weekdays=rem.get("weekdays") or [],
        day_of_month=rem.get("day_of_month"),
    )
    return nxt.astimezone(timezone.utc).isoformat()


def format_schedule_ru(rem: dict, tz: ZoneInfo) -> str:
    kind = rem.get("schedule_kind") or "once"
    hm = rem.get("time_hm") or DEFAULT_TIME
    if kind == "daily":
        return f"каждый день в {hm}"
    if kind == "weekdays":
        return f"по будням в {hm}"
    if kind == "weekly":
        days = sorted({int(x) for x in (rem.get("weekdays") or []) if 0 <= int(x) <= 6})
        if len(days) == 1:
            return f"{WEEKDAYS_EACH[days[0]]} в {hm}"
        if days:
            return "по " + " и ".join(WEEKDAYS_DAT_PL[d] for d in days) + f" в {hm}"
        return f"еженедельно в {hm}"
    if kind == "monthly":
        return f"{rem.get('day_of_month') or 1}-го числа каждого месяца в {hm}"
    raw = rem.get("override_run_ts") or rem.get("next_run_ts") or ""
    try:
        dt = datetime.fromisoformat(raw).astimezone(tz)
        return f"{WEEKDAYS_ACC[dt.weekday()]} {dt.strftime('%d.%m')} в {dt.strftime('%H:%M')}"
    except ValueError:
        return f"в {hm}"


def _next_local(rem: dict, tz: ZoneInfo) -> datetime | None:
    cands = []
    for k in ("override_run_ts", "next_run_ts"):
        raw = rem.get(k)
        if raw:
            try:
                cands.append(datetime.fromisoformat(raw).astimezone(tz))
            except ValueError:
                pass
    return min(cands) if cands else None


def _extract_time_from_text(text: str) -> tuple[str | None, str]:
    s = text
    m = re.search(r"(?:в\s+)?(\d{1,2}):(\d{2})(?!\d)", s)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        if 0 <= h <= 23 and 0 <= mi <= 59:
            return f"{h:02d}:{mi:02d}", (s[:m.start()] + " " + s[m.end():]).strip()
    m = re.search(r"\bв\s+(\d{1,2})\s*(?:час\w*|утра|дня|вечера|ночи)?\b(?!\s*[./])", s, re.IGNORECASE)
    if m:
        h = int(m.group(1))
        chunk = m.group(0).casefold()
        if "вечера" in chunk and 1 <= h <= 11:
            h += 12
        elif "дня" in chunk and 1 <= h <= 6:
            h += 12
        if 0 <= h <= 23:
            return f"{h:02d}:00", (s[:m.start()] + " " + s[m.end():]).strip()
    if re.search(r"\bутром\b", s, re.IGNORECASE):
        return "10:00", re.sub(r"\bутром\b", " ", s, flags=re.IGNORECASE).strip()
    if re.search(r"\bвечером\b", s, re.IGNORECASE):
        return "18:00", re.sub(r"\bвечером\b", " ", s, flags=re.IGNORECASE).strip()
    if re.search(r"\bдн[её]м\b|\bв\s+обед\b", s, re.IGNORECASE):
        return "13:00", re.sub(r"\bдн[её]м\b|\bв\s+обед\b", " ", s, flags=re.IGNORECASE).strip()
    return None, s


def _extract_date_from_text(text: str, today: date) -> tuple[date | None, str]:
    s = text
    if re.search(r"\bпослезавтра\b", s, re.IGNORECASE):
        return today + timedelta(days=2), re.sub(r"\bпослезавтра\b", " ", s, flags=re.IGNORECASE).strip()
    if re.search(r"\bзавтра\b", s, re.IGNORECASE):
        return today + timedelta(days=1), re.sub(r"\bзавтра\b", " ", s, flags=re.IGNORECASE).strip()
    if re.search(r"\bсегодня\b", s, re.IGNORECASE):
        return today, re.sub(r"\bсегодня\b", " ", s, flags=re.IGNORECASE).strip()

    m = re.search(r"(?<!\d)(\d{1,2})[./](\d{1,2})(?:[./](20\d{2}|\d{2}))?(?!\d)", s)
    if m:
        day_i, mon_i = int(m.group(1)), int(m.group(2))
        yr_raw = m.group(3)
        yr = (2000 + int(yr_raw)) if (yr_raw and len(yr_raw) == 2) else (int(yr_raw) if yr_raw else today.year)
        if 1 <= mon_i <= 12 and 1 <= day_i <= calendar.monthrange(yr, mon_i)[1]:
            d = date(yr, mon_i, day_i)
            if not yr_raw and d < today:
                try:
                    d = date(today.year + 1, mon_i, day_i)
                except ValueError:
                    pass
            return d, (s[:m.start()] + " " + s[m.end():]).strip()

    mon_pat = "|".join(_MONTHS.keys())
    m = re.search(rf"(?<!\d)(\d{{1,2}})\s*(?:-?(?:го|е|му))?\s+({mon_pat})[а-яё]*", s, re.IGNORECASE)
    if m:
        day_i = int(m.group(1))
        stem = m.group(2).casefold()
        mon_i = next((v for k, v in _MONTHS.items() if stem.startswith(k)), 0)
        if mon_i and 1 <= day_i <= calendar.monthrange(today.year, mon_i)[1]:
            d = date(today.year, mon_i, day_i)
            if d < today:
                d = date(today.year + 1, mon_i, day_i)
            return d, (s[:m.start()] + " " + s[m.end():]).strip()

    for wd, pat in _WEEKDAY_PATTERNS:
        m = re.search(rf"\b(?:в|во|на|к|до)?\s*(?:следующ\w+\s+)?({pat})", s, re.IGNORECASE)
        if m:
            delta = (wd - today.weekday()) % 7 or 7
            return today + timedelta(days=delta), (s[:m.start()] + " " + s[m.end():]).strip()
    return None, s


def _extract_in_minutes(text: str) -> tuple[int | None, str]:
    m = re.search(
        r"\bчерез\s+(?:(\d+)\s*(?:ч(?:ас\w*)?\.?|мин(?:ут\w*)?\.?|дн\w*|день)|"
        r"(полчаса|час|минуту))\b",
        text, re.IGNORECASE,
    )
    if not m:
        return None, text
    raw = m.group(0).casefold()
    rest = (text[:m.start()] + " " + text[m.end():]).strip()
    if m.group(2):
        w = m.group(2).casefold()
        return (30 if "полчаса" in w else (60 if "час" in w else 1)), rest
    num = int(m.group(1))
    if "час" in raw or re.search(r"\d\s*ч\b", raw):
        return num * 60, rest
    if "дн" in raw or "день" in raw:
        return num * 24 * 60, rest
    return num, rest


def looks_like_reminder(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return False
    if _LIST_RE.search(s):
        return True
    if not _REMIND_TRIGGER_RE.search(s):
        return False
    if _RETRO_MEMORY_RE.search(s) and not _FUTURE_HINT_RE.search(s):
        return False
    return True


def _clean_reminder_body(raw: str) -> str:
    s = (raw or "").strip()
    s = re.sub(r"^(?:сириус|бот)[,:\s!]+", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(
        r"^(?:пожалуйста[,\s]+)?(?:можешь\s+|сможешь\s+|будешь\s+|нужно\s+|надо\s+|давай\s+)?"
        r"(?:напомина\w*|напомн\w*|пингани\w*|пингни\w*|д[её]рни\w*|д[её]ргай\w*)"
        r"(?:\s+(?:мне|нам|всем|здесь|тут|в\s+личку|в\s+лс|в\s+чате|в\s+чат))*\b[,:\s—–-]*",
        "",
        s,
        flags=re.IGNORECASE,
    ).strip()
    s = re.sub(r"^(?:про|о|об|что\s+надо|чтобы|чтоб)\s+", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"^[,.:;\-—–\s]+", "", s).strip()
    s = re.sub(r"\s{2,}", " ", s)
    if s and s[0].islower():
        s = s[0].upper() + s[1:]
    return s[:200]


def _extract_topic_from_history(history: list[dict]) -> str:
    for row in reversed(history[-6:]):
        txt = (row.get("text") or "").strip()
        if not txt or len(txt) < 8:
            continue
        if _REMIND_TRIGGER_RE.search(txt) and len(txt) < 35:
            continue
        m = re.search(r"«([^»]{4,120})»", txt)
        if m:
            return m.group(1).strip()
        for ln in (x.strip() for x in txt.splitlines() if x.strip()):
            if len(ln) >= 10:
                return ln[:160]
    return ""


def _match_active_reminder(text: str, active: list[dict]) -> int | None:
    if not active:
        return None
    m_num = re.search(r"#(\d+)\b", text)
    if m_num:
        rid = int(m_num.group(1))
        if any(r["id"] == rid for r in active):
            return rid
    if len(active) == 1:
        return active[0]["id"]
    tokens = {w.casefold() for w in re.findall(r"[а-яёa-z]{4,}", text, re.IGNORECASE)}
    tokens -= {"отмени", "удали", "убери", "отключи", "напоминание", "напоминания", "перенеси", "больше", "напоминай"}
    best_id, best_score = None, 0
    for r in active:
        rtoks = {w.casefold() for w in re.findall(r"[а-яёa-z]{4,}", r.get("text") or "", re.IGNORECASE)}
        score = len(tokens & rtoks)
        if score > best_score:
            best_id, best_score = r["id"], score
    return best_id if best_score > 0 else None


def _parse_fallback(text: str, now_local: datetime, *, people_names: list[str],
                    history: list[dict], active: list[dict],
                    llm_failed: bool = False) -> dict:
    s = (text or "").strip()
    if _LIST_RE.search(s):
        return {"action": "list"}
    if _CANCEL_WORD_RE.search(s) and re.search(r"напоминан|повтор|будильник", s, re.IGNORECASE):
        return {"action": "cancel", "reminder_id": _match_active_reminder(s, active)}
    if _RETRO_MEMORY_RE.search(s) and not _FUTURE_HINT_RE.search(s):
        return {"action": "not_reminder"}

    has_neg_recurring = bool(_NEGATED_RECURRING_RE.search(s))
    sentences = [p.strip() for p in re.split(r"[.!?\n]+", s) if len(p.strip()) >= 5]
    is_composite = len(s) > 160 or len(sentences) >= 3
    if (llm_failed and (has_neg_recurring or is_composite)) or (has_neg_recurring and is_composite):
        return {"action": "clarify"}

    destination = "here"
    work = _NEGATED_RECURRING_RE.sub(" ", s).strip() if has_neg_recurring else s
    if not work:
        return {"action": "clarify"}
    if re.search(r"\bв\s+(?:личку|лс|личные)\b", work, re.IGNORECASE):
        destination = "dm"
        work = re.sub(r"\b(?:мне\s+)?в\s+(?:личку|лс|личные)\b", " ", work, flags=re.IGNORECASE)

    target, target_name = "self", None
    if re.search(r"\b(?:нам|всем)\b", work, re.IGNORECASE):
        target = "all"
    else:
        for p in people_names:
            first = p.split()[0]
            if len(first) >= 3 and re.search(rf"\b{re.escape(first[:-1])}[а-яё]*\b", work, re.IGNORECASE):
                target, target_name = "person", p
                break

    hm, work_t = _extract_time_from_text(work)
    chosen_hm = hm or DEFAULT_TIME

    if re.search(r"\b(?:по\s+будням|каждый\s+будний\s+день)\b", work_t, re.IGNORECASE):
        body = re.sub(r"\b(?:по\s+будням|каждый\s+будний\s+день)\b", " ", work_t, flags=re.IGNORECASE)
        return {
            "action": "create", "schedule_kind": "weekdays", "time_hm": chosen_hm,
            "destination": destination, "target": target, "target_name": target_name,
            "text": _clean_reminder_body(body) or _extract_topic_from_history(history),
        }
    if re.search(r"\b(?:каждый\s+день|ежедневно)\b", work_t, re.IGNORECASE):
        body = re.sub(r"\b(?:каждый\s+день|ежедневно)\b", " ", work_t, flags=re.IGNORECASE)
        return {
            "action": "create", "schedule_kind": "daily", "time_hm": chosen_hm,
            "destination": destination, "target": target, "target_name": target_name,
            "text": _clean_reminder_body(body) or _extract_topic_from_history(history),
        }
    m_mon = re.search(
        r"\b(\d{1,2})\s*(?:-?го\s+)?числа\s+кажд\w*\s+месяц\w*|\bкажд\w*\s+месяц\w*\s+(\d{1,2})\b",
        work_t, re.IGNORECASE,
    )
    if m_mon:
        dom = int(m_mon.group(1) or m_mon.group(2))
        body = (work_t[:m_mon.start()] + " " + work_t[m_mon.end():]).strip()
        return {
            "action": "create", "schedule_kind": "monthly", "day_of_month": max(1, min(31, dom)),
            "time_hm": chosen_hm, "destination": destination, "target": target, "target_name": target_name,
            "text": _clean_reminder_body(body) or _extract_topic_from_history(history),
        }
    if re.search(
        r"\b(?:кажд\w+|по\s+(?:понедельник|вторник|сред|четверг|пятниц|суббот|воскресень)|еженедельн\w*)\b",
        work_t, re.IGNORECASE,
    ):
        found_wds: list[int] = []
        body_wd = work_t
        for wd, pat in _WEEKDAY_PATTERNS:
            if re.search(rf"\b(?:{pat})", body_wd, re.IGNORECASE):
                found_wds.append(wd)
                body_wd = re.sub(rf"\b(?:кажд\w+\s+|по\s+|и\s+)?(?:{pat})", " ", body_wd, flags=re.IGNORECASE)
        body_wd = re.sub(r"\b(?:кажд\w+\s+недел\w*|еженедельн\w*)\b", " ", body_wd, flags=re.IGNORECASE)
        if found_wds:
            return {
                "action": "create", "schedule_kind": "weekly", "weekdays": sorted(set(found_wds)),
                "time_hm": chosen_hm, "destination": destination, "target": target, "target_name": target_name,
                "text": _clean_reminder_body(body_wd) or _extract_topic_from_history(history),
            }
    in_min, body_in = _extract_in_minutes(work)
    if in_min:
        return {
            "action": "create", "schedule_kind": "once", "in_minutes": in_min,
            "time_hm": (now_local + timedelta(minutes=in_min)).strftime("%H:%M"),
            "destination": destination, "target": target, "target_name": target_name,
            "text": _clean_reminder_body(body_in) or _extract_topic_from_history(history),
        }
    d, body_d = _extract_date_from_text(work_t, now_local.date())
    if d is not None or hm is not None:
        return {
            "action": "create", "schedule_kind": "once",
            "date": d.isoformat() if d else None,
            "time_hm": chosen_hm, "destination": destination, "target": target, "target_name": target_name,
            "text": _clean_reminder_body(body_d) or _extract_topic_from_history(history),
        }
    return {"action": "not_reminder"}


async def _parse_request(
    text: str, *, now_local: datetime, llm, author_name: str, author_username: str | None,
    where_desc: str, people_rows: list[dict], chats_rows: list[dict],
    history: list[dict], active: list[dict],
) -> dict:
    people_names = [p["name"] for p in people_rows if p.get("name")]
    if _LIST_RE.search(text):
        return {"action": "list"}
    if llm is not None and getattr(llm, "available", False):
        tz = now_local.tzinfo or ZoneInfo("Europe/Moscow")
        people_str = ", ".join(
            f"{p['name']} (@{p['username']})" if p.get("username") else p["name"]
            for p in people_rows[:30] if p.get("name")
        ) or "(нет)"
        chats_str = ", ".join(
            f"{c['chat_id']}: {c.get('title') or c['chat_id']}" for c in chats_rows[:25]
        ) or "(нет)"
        active_str = "\n".join(
            f"#{r['id']} · {format_schedule_ru(r, tz)} · {r['text']}" for r in active[:15]
        ) or "(нет активных)"
        recent_str = "\n".join(
            f"[{m.get('user', '?')}]: {(m.get('text') or '').strip()[:250]}"
            for m in history[-6:] if (m.get("text") or "").strip()
        ) or "(пусто)"
        prompt = _PARSE_PROMPT.format(
            now_iso=now_local.strftime("%Y-%m-%d %H:%M"),
            weekday=WEEKDAYS_NOM[now_local.weekday()],
            tz_name=str(tz),
            author_name=author_name,
            author_username=f"@{author_username}" if author_username else "нет",
            where_desc=where_desc,
            people_list=people_str,
            chats_list=chats_str,
            active_list=active_str,
            recent_chat=recent_str,
            text=text.strip()[:500],
        )
        llm_failed = False
        try:
            raw = await llm.run(prompt, task_class="qa_fast", timeout=45)
            parsed = _extract_json(raw)
            if parsed and parsed.get("action") in ("create", "list", "cancel", "reschedule", "not_reminder"):
                return parsed
            llm_failed = True
        except Exception as exc:                             # noqa: BLE001
            llm_failed = True
            log.warning("разбор напоминания LLM не удался (%s) — использую локальный разбор", type(exc).__name__)
    else:
        llm_failed = False
    return _parse_fallback(
        text, now_local, people_names=people_names, history=history, active=active,
        llm_failed=llm_failed,
    )


def _resolve_person(store, name: str | None) -> dict | None:
    if not name:
        return None
    canon = names.canon(name).casefold()
    first = canon.split()[0]
    for p in store.list_people():
        pn = (p.get("name") or "").casefold()
        if pn == canon or (pn and pn.split()[0] == first):
            return p
    return None


def _target_tag(store, rem: dict) -> str:
    tname = rem.get("target_name") or ""
    login = (rem.get("target_username") or "").lstrip("@")
    if tname:
        row = _resolve_person(store, tname) or {}
        cand = str(row.get("username") or "").lstrip("@")
        if re.fullmatch(r"[A-Za-z0-9_]{5,32}", cand):
            login = cand
    if re.fullmatch(r"[A-Za-z0-9_]{5,32}", login):
        return f"@{login}"
    return html.escape(tname, quote=False) if tname else ""


def can_manage(store, owner_id: int, rem: dict, user_id: int) -> bool:
    if not user_id:
        return False
    if owner_id and user_id == owner_id:
        return True
    if user_id == rem.get("author_id"):
        return True
    if rem.get("target_id") and user_id == rem.get("target_id"):
        return True
    chat_id = rem.get("chat_id")
    if isinstance(chat_id, int) and chat_id < 0:
        prof = projects_mod.profile_by_chat(store, chat_id)
        if prof:
            for cur in (prof.get("curators") or []):
                row = _resolve_person(store, cur) or {}
                if row.get("user_id") == user_id:
                    return True
    return False


def confirm_buttons(rid: int):
    return _keyboard([[("❌ Отменить", f"{CB_PREFIX}:{rid}:cancel")]])


def manage_buttons(rem: dict):
    rid = rem["id"]
    cancel_label = "❌ Отключить повтор" if (rem.get("schedule_kind") or "once") != "once" else "❌ Отменить"
    return _keyboard([[
        ("⏳ На завтра", f"{CB_PREFIX}:{rid}:tomorrow"),
        (cancel_label, f"{CB_PREFIX}:{rid}:cancel"),
    ]])


def render_status_card(store, rem: dict, tz: ZoneInfo) -> str:
    """Честная карточка фактического состояния напоминания из БД."""
    rid = rem["id"]
    status = rem.get("status") or "active"
    body = html.escape(rem.get("text") or "", quote=False)
    if status == "cancelled":
        return f"⏰ Напоминание <b>#{rid}</b> уже отменено — ничего присылать не буду.\n<i>Текст был: {body}</i>"
    if status == "done":
        return f"⏰ Напоминание <b>#{rid}</b> уже закрыто — больше срабатывать не будет.\n<i>Текст был: {body}</i>"
    sched = html.escape(format_schedule_ru(rem, tz), quote=False)
    nxt = _next_local(rem, tz)
    nxt_s = f" (ближайшее — {nxt.strftime('%d.%m')} в {nxt.strftime('%H:%M')})" if nxt else ""
    who = _target_tag(store, rem) if rem.get("chat_id", 0) < 0 else (rem.get("target_name") or "тебе в личку")
    lines = [
        f"⏰ <b>Напоминание #{rid} сейчас активно</b>",
        f"• Расписание: {sched}{nxt_s}",
    ]
    if who:
        lines.append(f"• Кому: {who}")
    lines.append(f"• Текст: {body}")
    lines.append("\n<i>Если оно лишнее или нужно сдвинуть — нажми кнопку ниже или ответь «отмени» / «перенеси на …».</i>")
    return "\n".join(lines)


def delivery_buttons(rem: dict):
    rid = rem["id"]
    if (rem.get("schedule_kind") or "once") == "once":
        return _keyboard([[
            ("✅ Готово", f"{CB_PREFIX}:{rid}:ok"),
            ("⏳ На завтра", f"{CB_PREFIX}:{rid}:tomorrow"),
            ("❌ Отменить", f"{CB_PREFIX}:{rid}:cancel"),
        ]])
    return _keyboard([[
        ("✅ Ок", f"{CB_PREFIX}:{rid}:ok"),
        ("⏳ На завтра", f"{CB_PREFIX}:{rid}:tomorrow"),
        ("❌ Отключить повтор", f"{CB_PREFIX}:{rid}:cancel"),
    ]])


def render_confirmation(store, rem: dict, tz: ZoneInfo, *, source_chat_id: int,
                        dest_title: str | None = None) -> str:
    sched = format_schedule_ru(rem, tz)
    body = html.escape(rem["text"], quote=False)
    is_group = rem["chat_id"] < 0
    if rem["chat_id"] == source_chat_id:
        where_part = "здесь" if is_group else "в личке"
    elif not is_group:
        where_part = "в личке"
    else:
        where_part = f"в чате «{html.escape(dest_title or str(rem['chat_id']), quote=False)}»"
    tag = _target_tag(store, rem) if is_group else ""
    who_part = f" {tag}" if tag else ""
    if (rem.get("schedule_kind") or "once") == "once":
        line1 = f"⏰ Запомнил: в {sched} напомню {where_part}{who_part} — {body}."
        line2 = "Отменить или перенести можно кнопкой или ответом на это сообщение."
    else:
        nxt = _next_local(rem, tz)
        nxt_s = f"Ближайшее — {nxt.strftime('%d.%m')} в {nxt.strftime('%H:%M')}. " if nxt else ""
        line1 = f"⏰ Запомнил: {sched} буду напоминать {where_part}{who_part} — {body}."
        line2 = f"{nxt_s}Отменить или перенести можно ответом на это сообщение."
    return f"{line1}\n<i>{line2}</i>"


def render_delivery(store, rem: dict, tz: ZoneInfo) -> str:
    is_group = rem["chat_id"] < 0
    tag = _target_tag(store, rem) if is_group else ""
    head = f"⏰ <b>Напоминание</b> · {tag}" if tag else "⏰ <b>Напоминание</b>"
    lines = [head, html.escape(rem["text"], quote=False)]
    if (rem.get("schedule_kind") or "once") != "once":
        lines.append(f"\n<i>Повтор: {html.escape(format_schedule_ru(rem, tz), quote=False)}</i>")
    return "\n".join(lines)


def render_list(store, items: list[dict], tz: ZoneInfo, *, is_private: bool) -> str:
    if not items:
        return "⏰ Активных напоминаний сейчас нет."
    head = "⏰ <b>Твои активные напоминания:</b>" if is_private else "⏰ <b>Напоминания в этом чате:</b>"
    rows = [head, ""]
    for rem in items[:20]:
        sched = html.escape(format_schedule_ru(rem, tz), quote=False)
        body = html.escape(rem["text"], quote=False)
        tag = f" ({_target_tag(store, rem)})" if (rem["chat_id"] < 0 and _target_tag(store, rem)) else ""
        extra = ""
        if rem.get("override_run_ts"):
            try:
                ov = datetime.fromisoformat(rem["override_run_ts"]).astimezone(tz)
                extra = f" · перенесено на {ov.strftime('%d.%m %H:%M')}"
            except ValueError:
                pass
        rows.append(f"• <b>#{rem['id']}</b> · {sched}{extra}{tag} — {body}")
    rows.append("\n<i>Чтобы отменить или перенести, напиши: «отмени напоминание #номер» или ответь на напоминание.</i>")
    return "\n".join(rows)


async def _handle_reply_manage(
    store, out, message, text: str, rem: dict, *, owner_id: int, tz: ZoneInfo, now_local: datetime,
) -> bool:
    user = message.from_user
    if not user:
        return False
    low = (text or "").strip()
    if not low:
        return False
    if _ACK_WORD_RE.match(low):
        if not can_manage(store, owner_id, rem, user.id):
            return False
        if (rem.get("schedule_kind") or "once") == "once" and rem.get("status") == "active":
            await asyncio.to_thread(store.update_reminder, rem["id"], status="done", override_run_ts=None)
        reply = "✅ Принято!" if (rem.get("schedule_kind") or "once") != "once" else "✅ Отлично, закрыл напоминание."
        await out.to(FEATURE).reply(message, reply, parse_mode="HTML")
        return True
    if _CANCEL_WORD_RE.search(low) and not _RESCHEDULE_HINT_RE.search(low):
        if not can_manage(store, owner_id, rem, user.id):
            await out.to(FEATURE).reply(message, "Отменить это напоминание может автор, адресат или куратор 🙂")
            return True
        await asyncio.to_thread(store.update_reminder, rem["id"], status="cancelled", override_run_ts=None)
        await out.to(FEATURE).reply(message, f"❌ Напоминание #{rem['id']} отменено.", parse_mode="HTML")
        return True
    if _QUESTION_REPLY_RE.search(low) and not _EXPLICIT_RESCHEDULE_RE.search(low):
        fresh = await asyncio.to_thread(store.get_reminder, rem["id"]) or rem
        reply = render_status_card(store, fresh, tz)
        kb = manage_buttons(fresh) if (fresh.get("status") or "active") == "active" else None
        sent = await out.to(FEATURE).reply(message, reply, parse_mode="HTML", reply_markup=kb)
        if getattr(sent, "message_id", None):
            await asyncio.to_thread(store.append_reminder_msg, fresh["id"], message.chat.id, sent.message_id)
        return True
    if _RESCHEDULE_HINT_RE.search(low):
        if not can_manage(store, owner_id, rem, user.id):
            await out.to(FEATURE).reply(message, "Перенести это напоминание может автор, адресат или куратор 🙂")
            return True
        hm, rest = _extract_time_from_text(low)
        in_min, _ = _extract_in_minutes(low)
        d, _ = _extract_date_from_text(rest, now_local.date())
        chosen_hm = hm or rem.get("time_hm") or DEFAULT_TIME
        if in_min:
            new_dt = compute_next_run("once", chosen_hm, now_local=now_local, in_minutes=in_min)
            chosen_hm = new_dt.strftime("%H:%M")
        elif d is not None or hm is not None:
            new_dt = compute_next_run("once", chosen_hm, now_local=now_local, target_date=d)
        else:
            return False
        new_utc = new_dt.astimezone(timezone.utc).isoformat()
        if (rem.get("schedule_kind") or "once") == "once":
            updated = await asyncio.to_thread(
                store.update_reminder, rem["id"],
                status="active", time_hm=chosen_hm, next_run_ts=new_utc, override_run_ts=None,
            )
            note = ""
        else:
            updated = await asyncio.to_thread(
                store.update_reminder, rem["id"], status="active", override_run_ts=new_utc,
            )
            note = " (обычный график при этом сохранится)"
        reply = (
            f"⏳ Перенёс напоминание #{updated['id']} на "
            f"<b>{WEEKDAYS_ACC[new_dt.weekday()]} {new_dt.strftime('%d.%m')} в {new_dt.strftime('%H:%M')}</b>{note}."
        )
        sent = await out.to(FEATURE).reply(message, reply, parse_mode="HTML", reply_markup=confirm_buttons(updated["id"]))
        if getattr(sent, "message_id", None):
            await asyncio.to_thread(store.append_reminder_msg, updated["id"], message.chat.id, sent.message_id)
        return True
    return False


async def try_handle(
    store, out, llm, message, text: str, *,
    owner_id: int, tz: ZoneInfo, now: datetime | None = None,
) -> bool:
    if out.modes.get(FEATURE) != modes_mod.ON:
        return False
    user = getattr(message, "from_user", None)
    if not user or getattr(user, "is_bot", False):
        return False
    clean = (text or "").strip()
    if not clean:
        return False

    now_local = (now or datetime.now(tz)).astimezone(tz)
    now_utc = now_local.astimezone(timezone.utc)
    chat_id = message.chat.id
    is_private = message.chat.type == "private"

    reply_msg = getattr(message, "reply_to_message", None)
    if reply_msg and getattr(reply_msg, "message_id", None):
        bound_rem = await asyncio.to_thread(store.find_reminder_by_msg, chat_id, reply_msg.message_id)
        if bound_rem and await _handle_reply_manage(
            store, out, message, clean, bound_rem, owner_id=owner_id, tz=tz, now_local=now_local,
        ):
            return True

    if not looks_like_reminder(clean):
        return False

    if _LIST_RE.search(clean):
        items = await asyncio.to_thread(
            store.list_reminders,
            chat_id=None if is_private else chat_id,
            author_id=user.id if is_private else None,
            target_id=user.id if is_private else None,
            status="active",
        )
        await out.to(FEATURE).reply(message, render_list(store, items, tz, is_private=is_private), parse_mode="HTML")
        return True

    author_name = names.canon(" ".join(x for x in (user.first_name, getattr(user, "last_name", "")) if x) or user.username or "Участник")
    people_rows = await asyncio.to_thread(store.list_people)
    chats_rows = [c for c in await asyncio.to_thread(store.list_chats) if c["chat_id"] < 0]
    history = await asyncio.to_thread(store.recent_messages, chat_id, 8)
    active = await asyncio.to_thread(
        store.list_reminders,
        chat_id=None if is_private else chat_id,
        author_id=user.id if is_private else None,
        target_id=user.id if is_private else None,
        status="active",
    )
    where_desc = "личка с ботом" if is_private else f"групповой чат «{message.chat.title or chat_id}» (id {chat_id})"
    parsed = await _parse_request(
        clean, now_local=now_local, llm=llm,
        author_name=author_name, author_username=user.username,
        where_desc=where_desc, people_rows=people_rows,
        chats_rows=chats_rows, history=history, active=active,
    )
    action = parsed.get("action")
    if action == "not_reminder" or not action:
        return False
    if action == "clarify":
        await out.to(FEATURE).reply(
            message,
            "Не уверен, что правильно понял расписание напоминания — "
            "напиши, пожалуйста, коротко в одном сообщении, когда и о чём напомнить "
            "(например: «напомни в среду в 11:00 по отчёту»).",
        )
        return True
    if action == "list":
        await out.to(FEATURE).reply(message, render_list(store, active, tz, is_private=is_private), parse_mode="HTML")
        return True
    if action == "cancel":
        rid = parsed.get("reminder_id") or _match_active_reminder(clean, active)
        rem = await asyncio.to_thread(store.get_reminder, int(rid)) if rid else None
        if not rem or rem.get("status") != "active":
            await out.to(FEATURE).reply(message, "Не нашёл подходящее активное напоминание. Напиши /reminders, чтобы увидеть список.")
            return True
        if not can_manage(store, owner_id, rem, user.id):
            await out.to(FEATURE).reply(message, "Отменить это напоминание может автор, адресат или куратор 🙂")
            return True
        await asyncio.to_thread(store.update_reminder, rem["id"], status="cancelled", override_run_ts=None)
        await out.to(FEATURE).reply(
            message, f"❌ Напоминание #{rem['id']} («{html.escape(rem['text'], quote=False)}») отменено.",
            parse_mode="HTML",
        )
        return True
    if action == "reschedule":
        rid = parsed.get("reminder_id") or _match_active_reminder(clean, active)
        rem = await asyncio.to_thread(store.get_reminder, int(rid)) if rid else None
        if not rem:
            await out.to(FEATURE).reply(message, "Не понял, какое напоминание перенести. Ответь прямо на него или укажи `#номер`.", parse_mode="HTML")
            return True
        if not can_manage(store, owner_id, rem, user.id):
            await out.to(FEATURE).reply(message, "Перенести это напоминание может автор, адресат или куратор 🙂")
            return True
        _, _, hm = _parse_hm(parsed.get("time_hm") or rem.get("time_hm"))
        new_dt = compute_next_run(
            "once", hm, now_local=now_local,
            target_date=_valid_date(parsed.get("date")), in_minutes=parsed.get("in_minutes"),
        )
        new_utc = new_dt.astimezone(timezone.utc).isoformat()
        if (rem.get("schedule_kind") or "once") == "once":
            await asyncio.to_thread(
                store.update_reminder, rem["id"],
                status="active", time_hm=new_dt.strftime("%H:%M"), next_run_ts=new_utc, override_run_ts=None,
            )
        else:
            await asyncio.to_thread(store.update_reminder, rem["id"], status="active", override_run_ts=new_utc)
        reply = (
            f"⏳ Перенёс напоминание #{rem['id']} на "
            f"<b>{WEEKDAYS_ACC[new_dt.weekday()]} {new_dt.strftime('%d.%m')} в {new_dt.strftime('%H:%M')}</b>."
        )
        sent = await out.to(FEATURE).reply(message, reply, parse_mode="HTML", reply_markup=confirm_buttons(rem["id"]))
        if getattr(sent, "message_id", None):
            await asyncio.to_thread(store.append_reminder_msg, rem["id"], chat_id, sent.message_id)
        return True

    body = (parsed.get("text") or "").strip() or _extract_topic_from_history(history)
    if not body:
        await out.to(FEATURE).reply(
            message,
            "О чём именно напомнить? Напиши время и суть, например: «напомни в понедельник в 10:00 запросить статистику».",
        )
        return True

    target_kind = parsed.get("target") or "self"
    target_id, target_name, target_username = user.id, author_name, user.username
    if target_kind == "all":
        target_id, target_name, target_username = None, None, None
    elif target_kind == "person" and parsed.get("target_name"):
        p_row = _resolve_person(store, parsed["target_name"])
        if p_row:
            target_id, target_name, target_username = p_row.get("user_id"), p_row.get("name"), p_row.get("username")
        else:
            target_id, target_name, target_username = None, names.canon(parsed["target_name"]), None

    dest_kind = parsed.get("destination") or "here"
    dest_chat_id = chat_id
    dest_title = getattr(message.chat, "title", None)
    if dest_kind == "dm":
        if target_kind == "all":
            dest_chat_id = user.id
        elif target_id and target_id > 0:
            p_row = _resolve_person(store, target_name) if target_name else None
            if (target_id == user.id and is_private) or (p_row and p_row.get("private_ok")):
                dest_chat_id = int((p_row or {}).get("user_id") or target_id)
            else:
                who = html.escape(target_name or "адресату", quote=False)
                await out.to(FEATURE).reply(
                    message,
                    f"Не смогу прислать напоминание {who} в личку — сначала нужно нажать /start в личке со мной.",
                    parse_mode="HTML",
                )
                return True
        else:
            await out.to(FEATURE).reply(message, "Не нашёл открытую личку этого участника.")
            return True
    elif dest_kind == "chat" and parsed.get("dest_chat_id"):
        want_cid = int(parsed["dest_chat_id"])
        mc = next((c for c in chats_rows if int(c["chat_id"]) == want_cid), None)
        if mc:
            dest_chat_id, dest_title = want_cid, mc.get("title")

    existing_scope = await asyncio.to_thread(store.list_reminders, chat_id=dest_chat_id, status="active")
    if len(existing_scope) >= MAX_ACTIVE_PER_SCOPE:
        await out.to(FEATURE).reply(message, f"В этом чате уже {MAX_ACTIVE_PER_SCOPE} активных напоминаний — отмени лишние.")
        return True

    skind = parsed.get("schedule_kind") or "once"
    if skind not in ("once", "daily", "weekdays", "weekly", "monthly"):
        skind = "once"
    _, _, hm = _parse_hm(parsed.get("time_hm"))
    wds = [int(x) for x in (parsed.get("weekdays") or []) if str(x).isdigit() and 0 <= int(x) <= 6]
    dom = int(parsed["day_of_month"]) if parsed.get("day_of_month") and str(parsed["day_of_month"]).isdigit() else None
    tdate = _valid_date(parsed.get("date"))
    in_min = int(parsed["in_minutes"]) if parsed.get("in_minutes") and str(parsed["in_minutes"]).isdigit() else None
    if skind == "once" and in_min is None and tdate is None and not parsed.get("time_hm"):
        await out.to(FEATURE).reply(message, "Когда именно напомнить? Например: «завтра в 10:00» или «каждый понедельник в 10:00».")
        return True

    next_dt = compute_next_run(
        skind, hm, now_local=now_local, target_date=tdate, weekdays=wds, day_of_month=dom, in_minutes=in_min,
    )
    final_hm = next_dt.strftime("%H:%M") if (skind == "once" and in_min) else hm
    rem = await asyncio.to_thread(
        store.add_reminder,
        chat_id=dest_chat_id, source_chat_id=chat_id,
        author_id=user.id, author_name=author_name,
        target_id=target_id, target_name=target_name, target_username=target_username,
        text=body[:200], schedule_kind=skind, weekdays=wds, day_of_month=dom,
        time_hm=final_hm, next_run_ts=next_dt.astimezone(timezone.utc).isoformat(),
        now_utc=now_utc,
    )
    reply = render_confirmation(store, rem, tz, source_chat_id=chat_id, dest_title=dest_title)
    sent = await out.to(FEATURE).reply(message, reply, parse_mode="HTML", reply_markup=confirm_buttons(rem["id"]))
    if getattr(sent, "message_id", None):
        await asyncio.to_thread(store.append_reminder_msg, rem["id"], chat_id, sent.message_id)
    return True


async def handle_callback(store, out, cb, *, owner_id: int, tz: ZoneInfo, now: datetime | None = None) -> None:
    parts = (cb.data or "").split(":")
    if len(parts) != 3 or parts[0] != CB_PREFIX or not parts[1].isdigit():
        await out.toast(cb, "Некорректная кнопка.")
        return
    rid, action = int(parts[1]), parts[2]
    rem = await asyncio.to_thread(store.get_reminder, rid)
    if not rem:
        await out.toast(cb, "Этого напоминания уже нет.")
        return
    user = cb.from_user
    if not user or not can_manage(store, owner_id, rem, user.id):
        await out.toast(cb, "Эту кнопку жмёт автор, адресат или куратор 🙂", show_alert=True)
        return

    now_local = (now or datetime.now(tz)).astimezone(tz)
    base_html = getattr(cb.message, "html_text", None) or html.escape(getattr(cb.message, "text", "") or "", quote=False)
    base_html = re.sub(r"\n\n(?:✓|⏳|❌) [^\n]+$", "", base_html)

    if action == "ok":
        if (rem.get("schedule_kind") or "once") == "once" and rem.get("status") == "active":
            await asyncio.to_thread(store.update_reminder, rid, status="done", override_run_ts=None)
        note = "✓ Готово" if (rem.get("schedule_kind") or "once") == "once" else "✓ Принято"
        await out.to(FEATURE).edit(cb.message, f"{base_html}\n\n{note}", parse_mode="HTML")
        await out.toast(cb, note)
        return
    if action == "tomorrow":
        tomorrow = now_local.date() + timedelta(days=1)
        h, m, hm = _parse_hm(rem.get("time_hm"))
        new_utc = datetime(tomorrow.year, tomorrow.month, tomorrow.day, h, m, tzinfo=tz).astimezone(timezone.utc).isoformat()
        if (rem.get("schedule_kind") or "once") == "once":
            await asyncio.to_thread(store.update_reminder, rid, status="active", next_run_ts=new_utc, override_run_ts=None)
            note = f"⏳ Перенесено на завтра {tomorrow.strftime('%d.%m')} в {hm}"
        else:
            await asyncio.to_thread(store.update_reminder, rid, status="active", override_run_ts=new_utc)
            note = f"⏳ Перенесено на завтра {tomorrow.strftime('%d.%m')} в {hm} (график сохранён)"
        await out.to(FEATURE).edit(cb.message, f"{base_html}\n\n{note}", parse_mode="HTML", reply_markup=confirm_buttons(rid))
        await out.toast(cb, f"На завтра в {hm}")
        return
    if action == "cancel":
        await asyncio.to_thread(store.update_reminder, rid, status="cancelled", override_run_ts=None)
        label = "❌ Повтор отключён" if (rem.get("schedule_kind") or "once") != "once" else "❌ Напоминание отменено"
        await out.to(FEATURE).edit(cb.message, f"{base_html}\n\n{label}", parse_mode="HTML")
        await out.toast(cb, label)
        return
    await out.toast(cb, "Неизвестное действие.")


async def tick_due(store, out, *, tz: ZoneInfo, now: datetime | None = None) -> list[str]:
    if out.modes.get(FEATURE) != modes_mod.ON:
        return []
    now_local = (now or datetime.now(tz)).astimezone(tz)
    now_iso = now_local.astimezone(timezone.utc).isoformat()
    due = await asyncio.to_thread(store.due_reminders, now_iso)
    if not due:
        return []

    sent_ids: list[str] = []
    for rem in due:
        rid, chat_id = rem["id"], rem["chat_id"]
        if chat_id < 0:
            chat_row = await asyncio.to_thread(store.get_chat, chat_id)
            if chat_row and chat_row.get("status") != "active":
                await asyncio.to_thread(store.update_reminder, rid, status="cancelled", override_run_ts=None)
                continue

        override_due = bool(rem.get("override_run_ts") and rem["override_run_ts"] <= now_iso)
        main_due = bool(rem.get("next_run_ts") and rem["next_run_ts"] <= now_iso)
        if override_due and not main_due:
            await asyncio.to_thread(store.update_reminder, rid, override_run_ts=None, last_sent_ts=now_iso)
        else:
            nxt_utc = advance_after_fire(rem, now_local)
            if nxt_utc is None:
                await asyncio.to_thread(store.update_reminder, rid, status="done", override_run_ts=None, last_sent_ts=now_iso)
            else:
                await asyncio.to_thread(store.update_reminder, rid, next_run_ts=nxt_utc, override_run_ts=None, last_sent_ts=now_iso)

        body = render_delivery(store, rem, tz)
        try:
            sent = await out.to(FEATURE).send(chat_id, body, parse_mode="HTML", reply_markup=delivery_buttons(rem))
        except Exception as exc:                             # noqa: BLE001
            log.warning("напоминание #%s не ушло в %s: %s", rid, chat_id, type(exc).__name__)
            continue
        mid = getattr(sent, "message_id", None)
        if isinstance(mid, int) and mid > 0:
            await asyncio.to_thread(store.append_reminder_msg, rid, chat_id, mid)
        sent_ids.append(f"rem:{rid}:{chat_id}")
    return sent_ids
