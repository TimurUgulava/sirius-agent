"""Универсальный контур активных проектных чатов для Sirius Agent (public).

Возможности для каждого проекта с `mode == 'active'`:
- `sync_project_items`: инкрементально дочитывает новые сообщения проектного чата
  и синхронизирует `project_items` (создание / обновление / закрытие без дублей).
- `render_morning_markdown`: лаконичный утренний разбор (группировка по ответственным
  с `@username`, подсветка сроков и ожиданий, футер для ответов).
- `tick_all`: 09:30 (пн–пт) утренний разбор в чат проекта (+ сохранение контекста
  `project_live:context:{chat_id}:{mid}`), 11:00 (пн–пт) эскалация кураторам в личку
  с копией владельцу (`owner_copy=True`).
- `handle_command_or_feedback`: ручные команды («что в разборе», «запиши: ...»,
  «закрой ...», «срок ...», «ведёт ...») и естественные ответы на утренний разбор
  или эскалацию в личке с понятным подтверждением того, что именно обновилось.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import html
import json
import logging
import re
import secrets
import time

from . import llm as llm_mod, modes as modes_mod, names, project_items as pi, projects as projects_mod

log = logging.getLogger("sirius.project_live")
FEATURE = "project_tracker"
PROPOSAL_PREFIX = "plp:"
WAIT_CLEAR = "__clear__"
STALE_DAYS = 14
INITIAL_LOOKBACK_DAYS = 14
INITIAL_MSG_LIMIT = 60
BATCH_MSG_LIMIT = 80
MSG_CHAR_LIMIT = 4000
FEED_CHAR_BUDGET = 35000
FEEDBACK_CHAR_LIMIT = 4000
FEEDBACK_CTX_LIMIT = 10
FEEDBACK_CTX_BUDGET = 10000
FOOTER = "Ответьте здесь словами — обновлю разбор"
_INFLIGHT_REFRESH: set[str] = set()
_MEMBER_CACHE_TTL = 600.0
_MEMBER_CACHE: dict[tuple[int, int], tuple[bool, float]] = {}
_MEMBER_STATUSES = ("creator", "administrator", "member", "restricted")

_WEEKDAYS_RU = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
_MONTHS_GEN = {
    "январ": 1, "феврал": 2, "март": 3, "апрел": 4, "ма": 5, "июн": 6,
    "июл": 7, "август": 8, "сентябр": 9, "октябр": 10, "ноябр": 11, "декабр": 12,
}
_REMOVE_VERBS = r"(?:сними|закрой|убери|удали|отмени)"
_OBJECT_NOISE = r"(?:(?:эту|это|у себя)\s+)*(?:задачу|дело|вопрос|пункт)\s+"
_PURE_QUESTION_RE = re.compile(
    r"^(?:а\s+)?(?:как|что|где|когда|кто|почему|зачем|сколько|покажи|подскажи|расскажи|напомни)\b",
    re.I,
)
_ACTION_HINT_RE = re.compile(
    r"\b(?:готов\w*|сделал\w*|закрыл\w*|закрыв\w*|согласовал\w*|отменил\w*|перенес\w*|"
    r"сдвинул\w*|отправил\w*|жд[её]м|жду|напомнил\w*|напомина\w*|запросил\w*|в работе|не актуально|"
    r"запиши|добавь|закрой|сними|убери|срок|вед[её]т|дедлайн|тегай|пауз\w*|отлож\w*|верн[её]мся|"
    r"задач\w*|статус\w*|уточнил\w*|уточню|проверил\w*|сходит\w*|раскида\w*|запустил\w*|"
    r"прислал\w*|передал\w*|взял\w*|беру|на мне|"
    r"не\s+переживай\w*|с\s+контроля|не\s+напоминай\w*|в\s+рамках\s+отч[её]т\w*|оцениваем)\b",
    re.I,
)
_REFRESH_RE = re.compile(
    r"^(?:обнови(?:ть)?|перечитай|актуализируй)\s+(?:разбор|статус(?:ы)?|дела)(?:\s+по\s+.+)?[.?!]*$",
    re.I,
)
_ROLES_SET_RE = re.compile(
    r"^(?:(?:обнови(?:ть)?|запиши|сохрани|укажи|задай)\s+)?роли(?:\s+проекта)?(?:\s+(?:по|в|для)\s+[^:\n—–-]+)?\s*[:—–-]\s*(.+)$",
    re.I | re.S,
)
_ROLES_CLEAR_RE = re.compile(
    r"^(?:очист(?:и|ить)|сброс(?:ь|ить)|удал(?:и|ить)|убери)\s+роли(?:\s+проекта)?(?:\s+(?:по|в|для)\s+.+)?[.?!]*$",
    re.I,
)
_ROLES_SHOW_RE = re.compile(
    r"^(?:(?:какие|покажи)\s+)?роли(?:\s+проекта)?(?:\s+(?:по|в|для)\s+.+)?[.?!]*$",
    re.I,
)

_SYNC_PROMPT = """Ты ассистент проектного менеджмента. Синхронизируй реестр ОТКРЫТЫХ дел по проекту «{title}» по переписке проектного чата.

Сегодня: {today} ({weekday}).
Кураторы проекта: {curators}.
Участники проекта (команда и допущенные): {people}.

{roles_block}{reminders_block}ТЕКУЩИЕ ОТКРЫТЫЕ ДЕЛА В РЕЕСТРЕ:
{open_items}

{messages}

Верни СТРОГО JSON (без текста вне JSON):
{{
  "create": [
    {{
      "title": "короткое конкретное название дела (до 90 символов, без точки)",
      "owner": "каноническое имя ответственного или null",
      "due": "YYYY-MM-DD или null",
      "waiting_for": "клиент | подрядчик | null",
      "msg_id": 123
    }}
  ],
  "update": [
    {{
      "id": 1,
      "title": "новое название или null (меняй ТОЛЬКО если реально изменилась суть задачи, НЕ ради косметической правки)",
      "owner": "новое имя или null",
      "due": "YYYY-MM-DD или null",
      "waiting_for": "клиент | подрядчик | none (снять ожидание) | null (не менялось)",
      "snooze_until": "YYYY-MM-DD (отложить напоминания по делу в разборе до этой даты) | none (снять паузу) | null (не менялось)",
      "note": "короткий новый факт прогресса (до 150 символов) или null",
      "msg_id": 124
    }}
  ],
  "close": [
    {{
      "id": 2,
      "reason": "коротко почему закрыто",
      "msg_id": 125
    }}
  ]
}}

ПРАВИЛА:
1. Создавай дело (`create`) только для явных незакрытых задач, договорённостей, дедлайнов или ожиданий клиента/подрядчика.
2. НЕ ЗАДАЧА (обсуждение в моменте / гипотеза / микродеталь): не создавай дела из сиюминутных рабочих уточнений по ходу текущей задачи («ставить один вариант или два? — один — ок»), из размышлений вслух и гипотез («думаю, может, провести тест…»), из попутных ремарок при передаче доступов/паролей и если в следующих сообщениях этого же блока результат уже виден; если для принятого дела названа будущая дата проверки — обязательно заполняй `due` или `snooze_until`.
3. НЕ создавай дело для уже завершённых/согласованных этапов (например: «сходится», «проверила, всё верно» — если такое дело уже открыто, ОБЯЗАТЕЛЬНО закрой его через `close`, а не просто добавляй заметку).
3. НЕ создавай дела из болтовни, приветствий, благодарностей, просьб к боту поставить/отменить напоминание и обсуждения настроек бота. Если в открытых делах висит «настроить/поставить напоминание ...», а в блоке «АКТИВНЫЕ НАПОМИНАНИЯ В ЭТОМ ЧАТЕ» такой будильник уже стоит — ОБЯЗАТЕЛЬНО закрой это дело через `close`. НО если участник сообщает статус, сдвиг, паузу или уточнение по делу — ОБЯЗАТЕЛЬНО обнови соответствующее дело через `update` (или `close`/`create`).
4. НЕ дублируй открытые дела — если в чате уточнили формулировку, статус или ожидание по уже открытой теме, используй `update` (включая `title`, если название устарело по смыслу), а НЕ создавай дубль через `create`.
5. ХРОНОЛОГИЯ И ВРЕМЯ: более позднее уточнение главнее; НИКОГДА не превращай будущее время («раскидаю», «отправлю», «посмотрит») в прошедшее («раскидал», «отправила», «посмотрела»); НЕ предлагай `update`, если суть уже записана в деле.
6. РОЛИ И АТРИБУЦИЯ: используй имя того, кто реально делает задачу или ведёт общение с клиентом (опирайся на «РОЛИ В ПРОЕКТЕ», если в живой переписке не договорились иначе). НЕ перевешивай клиентские задачи на куратора или автора поясняющей реплики.
7. Ставь `waiting_for: "подрядчик"` только для внешних подрядчиков (НЕ для сотрудников команды). Если клиент/подрядчик уже ответил — верни `"waiting_for": "none"`.
8. ПАУЗА ПО ДЕЛУ (`snooze_until`): если просят не дёргать по конкретному делу каждый день и вернуться позже («каждый день не нужно напоминать, напомни в среду») — поставь `"snooze_until": "YYYY-MM-DD"`. Если изменений нет — верни {{"create": [], "update": [], "close": []}}."""

_FEEDBACK_PROMPT = """Участник проекта «{title}» обратился к ассистенту по поводу открытых дел.

Сегодня: {today} ({weekday}).
Кураторы проекта: {curators}.
Автор сообщения: {author}.
Участники проекта (команда и допущенные): {people}.

{roles_block}{reminders_block}{chat_context}ТЕКУЩИЕ ОТКРЫТЫЕ ДЕЛА:
{open_items}

{replied_block}СООБЩЕНИЕ АВТОРА:
«{reply_text}»

Верни СТРОГО JSON:
{{
  "update": [
    {{"id": 1, "title": "новое название или null", "owner": "имя или null", "due": "YYYY-MM-DD или null", "waiting_for": "клиент | подрядчик | none | null", "snooze_until": "YYYY-MM-DD | none | null", "note": "короткий новый статус или null"}}
  ],
  "close": [
    {{"id": 2, "reason": "короткая причина закрытия"}}
  ],
  "create": [
    {{"title": "новое дело", "owner": "имя или null", "due": "YYYY-MM-DD или null", "waiting_for": "клиент | подрядчик | null"}}
  ],
  "reply": "одна короткая понятная фраза, ЧТО именно обновлено или закрыто (до 180 символов), либо пустая строка"
}}

ПРАВИЛА:
- Изменяй только дела из списка выше; учитывай контекст чата и роли проекта. Если автор явно просит тегать конкретного человека («тут тегай ...») — смени `owner`.
- НИКОГДА не превращай будущее время («раскидаю», «посмотрит») в прошедшее («раскидал», «посмотрела»).
- Если ожидание клиента/подрядчика снято — передай `"waiting_for": "none"`.
- Если участник живой фразой снимает дело с контроля («за ... не переживай», «сними с контроля», «про это не напоминай», «оцениваем в рамках отчёта», «уже не актуально») — закрой это дело через `close` с короткой причиной.
- Если просят не напоминать каждый день по делу и вернуться к нему позже («вернись в среду») — передай `"snooze_until": "YYYY-MM-DD"` (снять паузу — `"none"`).
- НЕ предлагай `update`, если факт уже записан в деле. Если это просто вопрос или болтовня — верни пустые списки."""


def _tokens(s: str) -> list[str]:
    return [w for w in re.findall(r"[a-zа-яё0-9]+", (s or "").casefold().replace("ё", "е")) if len(w) >= 3]


def _extract_json(raw: str) -> dict | None:
    s = (raw or "").strip()
    if not s:
        return None
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.S)
    if m:
        s = m.group(1)
    else:
        start, end = s.find("{"), s.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return None
        s = s[start:end + 1]
    try:
        data = json.loads(s)
        return data if isinstance(data, dict) else None
    except ValueError:
        return None


def _valid_date(raw) -> date | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        return date.fromisoformat(raw.strip()[:10])
    except ValueError:
        return None


def _parse_human_date(text: str, today: date) -> date | None:
    low = (text or "").casefold()
    if "сегодня" in low:
        return today
    if "послезавтра" in low:
        return today + timedelta(days=2)
    if "завтра" in low:
        return today + timedelta(days=1)
    m = re.search(r"\b(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?\b", low)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3)) if m.group(3) else today.year
        try:
            cand = date(y, mo, d)
            if not m.group(3) and cand < today - timedelta(days=60):
                cand = date(y + 1, mo, d)
            return cand
        except ValueError:
            return None
    m = re.search(r"\b(\d{1,2})\s+([а-яё]{3,10})\b", low)
    if m:
        d = int(m.group(1))
        word = m.group(2)
        for prefix, mo in _MONTHS_GEN.items():
            if word.startswith(prefix):
                try:
                    cand = date(today.year, mo, d)
                    if cand < today - timedelta(days=60):
                        cand = date(today.year + 1, mo, d)
                    return cand
                except ValueError:
                    return None
    return None


def _clean_waiting(raw) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    val = raw.strip()
    return None if val.casefold() in ("", "null", "none", "-", "нет", "снять") else val[:40]


def _parse_waiting_update(raw) -> str | None:
    if raw is None or not isinstance(raw, str):
        return None
    low = raw.strip().casefold()
    if not low or low == "null":
        return None
    if low in ("none", "-", "нет", "снять", "убрать", "clear"):
        return WAIT_CLEAR
    return raw.strip()[:40]


def _people_index(store, code: str) -> tuple[list[str], dict[int, str], dict[str, str]]:
    seen: set[str] = set()
    known: list[str] = []
    by_uid: dict[int, str] = {}
    by_username: dict[str, str] = {}

    def _reg(name: str | None, uid: int | None, username: str | None) -> None:
        clean_name = (name or "").strip()
        if not clean_name:
            return
        if clean_name.casefold() not in seen:
            seen.add(clean_name.casefold())
            known.append(clean_name)
        if isinstance(uid, int) and uid > 0 and uid not in by_uid:
            by_uid[uid] = clean_name
        login = (username or "").strip().lstrip("@").casefold()
        if login and login not in by_username:
            by_username[login] = clean_name

    for row in store.list_people():
        _reg(row.get("name"), row.get("user_id"), row.get("username"))
    allowed = {"all", f"project:{(code or '').strip().casefold()}"}
    if hasattr(store, "active_grants"):
        for g in store.active_grants():
            if g.get("scope") not in allowed:
                continue
            _reg(g.get("name"), g.get("user_id"), g.get("username"))
    return known, by_uid, by_username


def _resolve_author(row: dict, by_uid: dict[int, str], by_username: dict[str, str],
                    known_people: list[str]) -> str:
    uid = row.get("user_id")
    if isinstance(uid, int) and uid in by_uid:
        return by_uid[uid]
    login = (row.get("username") or "").strip().lstrip("@").casefold()
    if login and login in by_username:
        return by_username[login]
    raw_user = (row.get("user") or "").strip()
    if raw_user:
        return _clean_owner(raw_user, known_people) or names.canon(raw_user)
    return "?"


def _resolve_mentions(text: str, by_username: dict[str, str]) -> str:
    if not text or "@" not in text:
        return text
    return re.sub(
        r"@([A-Za-z0-9_]{4,32})",
        lambda m: by_username.get(m.group(1).casefold(), m.group(0)),
        text,
    )


def _same_surname(a: str, b: str) -> bool:
    pa, pb = a.casefold().split(), b.casefold().split()
    return len(pa) >= 2 and len(pb) >= 2 and len(pa[-1]) >= 4 and pa[-1] == pb[-1]


def _clean_owner(raw, known_people: list[str]) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val or val.casefold() in ("null", "none", "-", "нет"):
        return None
    canon = names.canon(val)
    for p in known_people:
        if p.casefold() == canon.casefold() or p.casefold().split()[0] == canon.casefold().split()[0]:
            return p
    surname_hits = [p for p in known_people if _same_surname(p, canon)]
    if len(surname_hits) == 1:
        return surname_hits[0]
    return canon[:40]


def _similar_item(open_rows: list[dict], title: str) -> dict | None:
    wanted = set(_tokens(title))
    if not wanted:
        return None
    best_row, best_ratio = None, 0.0
    for row in open_rows:
        existing = set(_tokens(row["title"]))
        if not existing:
            continue
        ratio = len(wanted & existing) / max(1, min(len(wanted), len(existing)))
        if ratio >= 0.7 and ratio > best_ratio:
            best_row, best_ratio = row, ratio
    return best_row


def _workdays_between(start: date, end: date) -> int:
    if end < start:
        return 0
    cnt = 0
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            cnt += 1
        cur += timedelta(days=1)
    return cnt


def _movement_date(row: dict, tz) -> date:
    raw = row.get("last_movement") or row.get("opened_on") or ""
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(tz).date()
    except ValueError:
        return date.fromisoformat(raw[:10])


def _snooze_key(code: str, item_id: int) -> str:
    return f"project_live:snooze:{(code or '').strip().casefold()}:{int(item_id)}"


def get_item_snooze(store, code: str, item_id: int) -> date | None:
    return _valid_date(store.kv_get(_snooze_key(code, item_id)))


def set_item_snooze(store, code: str, item_id: int, until: date | None) -> None:
    key = _snooze_key(code, item_id)
    if until is None:
        if hasattr(store, "kv_delete"):
            store.kv_delete(key)
        else:
            store.kv_set(key, "")
    else:
        store.kv_set(key, until.isoformat())


def is_item_snoozed(store, code: str, item_id: int, today: date) -> bool:
    until = get_item_snooze(store, code, item_id)
    return until is not None and today < until


def _parse_snooze_update(raw) -> date | str | None:
    if raw is None or not isinstance(raw, str):
        return None
    low = raw.strip().casefold()
    if not low or low == "null":
        return None
    if low in ("none", "-", "нет", "снять", "убрать", "clear"):
        return WAIT_CLEAR
    return _valid_date(raw)


def _format_reminders_block(store, chat_id: int | None, tz) -> str:
    if not isinstance(chat_id, int) or chat_id >= 0 or not hasattr(store, "list_reminders"):
        return ""
    try:
        rows = store.list_reminders(chat_id=chat_id, status="active")
    except Exception:
        return ""
    if not rows:
        return ""
    from . import reminders as rem_mod
    lines = []
    for r in rows[:15]:
        sched = rem_mod.format_schedule_ru(r, tz)
        who = f" ({r['target_name']})" if r.get("target_name") else ""
        lines.append(f"• #{r['id']} · {sched}{who} — {r.get('text', '')[:120]}")
    return (
        "АКТИВНЫЕ НАПОМИНАНИЯ В ЭТОМ ЧАТЕ (уже настроены — НЕ заводи из них дела и ЗАКРЫВАЙ "
        "открытые дела вида «Настроить напоминание ...», если такой будильник уже стоит):\n"
        + "\n".join(lines)
        + "\n\n"
    )


def _format_open_items(open_rows: list[dict], tz=None, *, store=None, code: str | None = None,
                       today: date | None = None) -> str:
    if not open_rows:
        return "(нет открытых дел)"
    ref_day = today or (datetime.now(tz).date() if tz else date.today())
    lines = []
    for r in open_rows:
        parts = [f"#{r['id']} {r['title']}"]
        if r.get("owner"):
            parts.append(f"ответственный: {r['owner']}")
        if r.get("due"):
            parts.append(f"срок: {r['due']}")
        if r.get("waiting_for"):
            parts.append(f"ждём: {r['waiting_for']}")
        if store is not None and code:
            sn = get_item_snooze(store, code, r["id"])
            if sn and ref_day < sn:
                parts.append(f"на паузе до: {sn.isoformat()}")
        mv_raw = r.get("last_movement") or r.get("opened_on") or ""
        if mv_raw:
            try:
                dt = datetime.fromisoformat(mv_raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                mv_str = (dt.astimezone(tz) if tz else dt).strftime("%d.%m %H:%M")
            except ValueError:
                mv_str = mv_raw[:10]
            parts.append(f"обновлено: {mv_str}")
        if r.get("details"):
            det_lines = [ln.strip() for ln in str(r["details"]).strip().splitlines() if ln.strip()][-4:]
            det_text = " / ".join(det_lines)
            if len(det_text) > 600:
                det_text = det_text[:597].rsplit(" ", 1)[0] + "…"
            parts.append(f"статус/заметки: {det_text}")
        lines.append("• " + " · ".join(parts))
    return "\n".join(lines)


def _format_roles_block(store, code: str) -> str:
    roles = projects_mod.get_project_roles(store, code)
    if not roles:
        return ""
    return (
        "РОЛИ В ПРОЕКТЕ (ориентир по умолчанию; если в живой переписке явно договорились иначе — приоритет у переписки):\n"
        + roles
        + "\n\n"
    )


def _format_message_lines(rows: list[dict], by_uid: dict[int, str], by_username: dict[str, str],
                          known_people: list[str], tz, *,
                          msg_limit: int = MSG_CHAR_LIMIT,
                          char_budget: int = FEED_CHAR_BUDGET) -> list[str]:
    formatted: list[str] = []
    for r in rows:
        mid = int(r["msg_id"])
        try:
            dt = datetime.fromisoformat(r["ts"]).astimezone(tz).strftime("%d.%m %H:%M")
        except ValueError:
            dt = (r.get("ts") or "")[:16]
        author = _resolve_author(r, by_uid, by_username, known_people)
        reply_to = r.get("reply_to_msg_id")
        reply_tag = f" | ответ на #{int(reply_to)}" if isinstance(reply_to, int) and reply_to > 0 else ""
        body = _resolve_mentions((r.get("text") or "").strip(), by_username)
        if len(body) > msg_limit:
            body = body[:msg_limit - 12].rstrip() + " [обрезано]"
        formatted.append(f"[msg_id={mid}{reply_tag} | {dt} | {author}]: {body}")
    kept: list[str] = []
    used = 0
    for line in reversed(formatted):
        if used + len(line) + 1 > char_budget and kept:
            break
        kept.append(line)
        used += len(line) + 1
    kept.reverse()
    return kept


def _find_person(store, name: str) -> dict | None:
    target = names.canon(name or "").casefold()
    if not target:
        return None
    for p in store.list_people():
        pn = (p.get("name") or "").strip().casefold()
        if pn == target or (pn and pn.split()[0] == target.split()[0]):
            return p
    return None


def _tag_person(store, person: str) -> str:
    rec = _find_person(store, person)
    login = (rec or {}).get("username") or ""
    if re.fullmatch(r"[A-Za-z0-9_]{5,32}", login):
        return f"@{login}"
    return person


def _item_question(item: dict, today: date, tz) -> str:
    due = _valid_date(item.get("due"))
    mv = _movement_date(item, tz)
    if (today - mv).days > STALE_DAYS:
        return f"последнее движение {mv:%d.%m}. Ещё актуально?"
    if due and due == today:
        return "по этому делу **сегодня срок**."
    if due and due < today:
        return f"по этому делу **срок прошёл {due:%d.%m}**. Как продвигается?"
    if due:
        return f"в плане стоит **{due:%d.%m}**. Всё в силе?"
    waiting = (item.get("waiting_for") or "").casefold()
    if waiting.startswith(("клиент", "подрядчик")):
        who = "подрядчик" if waiting.startswith("подрядчик") else "клиент"
        return f"ждём ответ с {mv:%d.%m}. Что говорит {who}?"
    return f"последнее движение {mv:%d.%m}. Как продвигается дело?"


async def sync_project_items(store, llm, prof: dict, tz, *,
                             now: datetime | None = None,
                             force: bool = False,
                             dry_run: bool = False,
                             recent_limit: int = 0,
                             exclude_msg_id: int | None = None) -> dict:
    """Инкрементально синхронизировать дела проекта по сообщениям чата."""
    code = (prof.get("code") or "").strip().casefold()
    chat_id = prof.get("chat_id")
    if not code or not isinstance(chat_id, int) or chat_id >= 0:
        return {"created": 0, "updated": 0, "closed": 0, "skipped": True}
    if prof.get("mode") != projects_mod.ACTIVE:
        return {"created": 0, "updated": 0, "closed": 0, "skipped": True}
    if llm is None or not getattr(llm, "available", False):
        return {"created": 0, "updated": 0, "closed": 0, "skipped": True}

    local_now = (now or datetime.now(tz)).astimezone(tz)
    key = f"project_live:sync_rowid:{code}"

    def fetch_messages():
        last_raw = store.kv_get(key)
        last_rowid = int(last_raw) if (last_raw and str(last_raw).isdigit()) else 0
        with store._lock:
            if recent_limit > 0:
                since = (local_now - timedelta(days=3)).astimezone(timezone.utc).isoformat()
                rows = store.db.execute(
                    "SELECT rowid, msg_id, ts, user_id, user, username, text, kind, reply_to_msg_id FROM messages "
                    "WHERE chat_id=? AND ts>=? ORDER BY rowid DESC LIMIT ?",
                    (chat_id, since, recent_limit),
                ).fetchall()
                rows = list(reversed(rows))
            elif last_rowid > 0:
                rows = store.db.execute(
                    "SELECT rowid, msg_id, ts, user_id, user, username, text, kind, reply_to_msg_id FROM messages "
                    "WHERE chat_id=? AND rowid>? ORDER BY rowid ASC LIMIT ?",
                    (chat_id, last_rowid, BATCH_MSG_LIMIT),
                ).fetchall()
            else:
                since = (local_now - timedelta(days=INITIAL_LOOKBACK_DAYS)).astimezone(timezone.utc).isoformat()
                rows = store.db.execute(
                    "SELECT rowid, msg_id, ts, user_id, user, username, text, kind, reply_to_msg_id FROM messages "
                    "WHERE chat_id=? AND ts>=? ORDER BY rowid DESC LIMIT ?",
                    (chat_id, since, INITIAL_MSG_LIMIT),
                ).fetchall()
                rows = list(reversed(rows))
        return last_rowid, [dict(r) for r in rows]

    last_rowid, raw_rows = await asyncio.to_thread(fetch_messages)
    pending_voice_rowid = min(
        (r["rowid"] for r in raw_rows
         if r.get("kind") == "voice" and not (r.get("text") or "").strip()),
        default=None,
    )
    eligible_rows = [r for r in raw_rows if pending_voice_rowid is None or r["rowid"] < pending_voice_rowid]

    def _is_service_cmd(txt: str) -> bool:
        stripped = re.sub(r"^(?:@\w+[\s,:—-]+|сириус[\s,:—-]+)+", "", txt.strip(), flags=re.I)
        return bool(_REFRESH_RE.match(stripped))

    human_rows = [
        r for r in eligible_rows
        if r.get("kind") in ("text", "voice")
        and (r.get("user") or "").strip().casefold() != "сириус"
        and (r.get("text") or "").strip()
        and (exclude_msg_id is None or int(r["msg_id"]) != exclude_msg_id)
        and not _is_service_cmd(r.get("text") or "")
    ]
    max_rowid = max((r["rowid"] for r in eligible_rows), default=last_rowid)
    if not human_rows and not force:
        if not dry_run and max_rowid > last_rowid:
            store.kv_set(key, str(max_rowid))
        return {"created": 0, "updated": 0, "closed": 0, "skipped": True}
    if not human_rows:
        return {"created": 0, "updated": 0, "closed": 0, "skipped": True}

    items = pi.ProjectItems(store)
    open_rows = items.list(code, status="open")
    known_people, by_uid, by_username = _people_index(store, code)
    roles_block = _format_roles_block(store, code)
    reminders_block = _format_reminders_block(store, chat_id, tz)

    msg_by_id: dict[int, dict] = {int(r["msg_id"]): r for r in human_rows}
    if recent_limit > 0 and last_rowid > 0:
        ctx_rows = [r for r in human_rows if r["rowid"] <= last_rowid]
        new_rows = [r for r in human_rows if r["rowid"] > last_rowid]
        new_lines = _format_message_lines(new_rows, by_uid, by_username, known_people, tz,
                                          char_budget=int(FEED_CHAR_BUDGET * 0.6))
        ctx_budget = max(4000, FEED_CHAR_BUDGET - sum(len(x) + 1 for x in new_lines))
        ctx_lines = _format_message_lines(ctx_rows, by_uid, by_username, known_people, tz,
                                          char_budget=ctx_budget)
        sections = []
        if ctx_lines:
            sections.append(
                "РАНЕЕ УЧТЁННЫЙ КОНТЕКСТ (до последнего обновления — только для понимания нити, НЕ предлагай повторно уже записанное):\n"
                + "\n".join(ctx_lines)
            )
        if new_lines:
            sections.append("НОВЫЕ СООБЩЕНИЯ (после последнего обновления):\n" + "\n".join(new_lines))
        else:
            sections.append(
                "НОВЫЕ СООБЩЕНИЯ (после последнего обновления):\n"
                "(новых сообщений нет — предлагай правку ТОЛЬКО при явной фактической ошибке в текущих делах, иначе верни пустые списки)"
            )
        messages_block = "\n\n".join(sections)
    else:
        msg_lines = _format_message_lines(human_rows, by_uid, by_username, known_people, tz)
        messages_block = "НОВЫЕ СООБЩЕНИЯ ЧАТА:\n" + "\n".join(msg_lines)

    prompt = _SYNC_PROMPT.format(
        title=projects_mod.display_title(prof),
        today=local_now.date().isoformat(),
        weekday=_WEEKDAYS_RU[local_now.weekday()],
        curators=", ".join(prof.get("curators") or ()) or "не назначены",
        people=", ".join(known_people[:30]) or "не указаны",
        roles_block=roles_block,
        reminders_block=reminders_block,
        open_items=_format_open_items(open_rows, tz, store=store, code=code, today=local_now.date()),
        messages=messages_block,
    )
    try:
        with llm_mod.purpose(f"project_sync:{code}"):
            raw_reply = await llm.run(prompt, task_class="project_sync", timeout=150, think=True)
    except Exception as exc:
        log.warning("Синк дел %s не удался: %s", code, exc)
        return {"created": 0, "updated": 0, "closed": 0, "error": str(exc)}

    data = _extract_json(raw_reply)
    if data is None:
        return {"created": 0, "updated": 0, "closed": 0, "error": "bad_json"}

    created, updated, closed = 0, 0, 0
    open_by_id = {r["id"]: r for r in open_rows}
    last_msg = human_rows[-1]
    if dry_run:
        return {
            "dry_run": True,
            "data": data,
            "max_rowid": max_rowid,
            "last_rowid": last_rowid,
            "open_rows": open_rows,
            "known_people": known_people,
        }

    def _mv_ts(msg_id_val) -> str:
        rec = msg_by_id.get(int(msg_id_val)) if str(msg_id_val or "").lstrip("-").isdigit() else None
        return (rec or last_msg).get("ts") or local_now.astimezone(timezone.utc).isoformat()

    for entry in data.get("close") or ():
        if not isinstance(entry, dict):
            continue
        iid = entry.get("id")
        if isinstance(iid, int) and iid in open_by_id:
            reason = str(entry.get("reason") or "Завершено по переписке").strip()[:160]
            items.close(code, iid, reason=reason, movement_ts=_mv_ts(entry.get("msg_id")))
            set_item_snooze(store, code, iid, None)
            open_by_id.pop(iid, None)
            closed += 1

    for entry in data.get("update") or ():
        if not isinstance(entry, dict):
            continue
        iid = entry.get("id")
        if not isinstance(iid, int) or iid not in open_by_id:
            continue
        row = open_by_id[iid]
        kwargs: dict = {}
        ow = _clean_owner(entry.get("owner"), known_people)
        if ow:
            kwargs["owner"] = ow
        due = _valid_date(entry.get("due"))
        if due:
            kwargs["due"] = due
        wf = _parse_waiting_update(entry.get("waiting_for"))
        if wf == WAIT_CLEAR and row.get("waiting_for"):
            kwargs["waiting_for"] = None
        elif wf and wf != WAIT_CLEAR:
            kwargs["waiting_for"] = wf
        note = str(entry.get("note") or "").strip()[:200]
        if note:
            prev = (row.get("details") or "").strip()
            if note not in prev:
                kwargs["details"] = (prev + "\n" + note).strip() if prev else note
        sn = _parse_snooze_update(entry.get("snooze_until"))
        sn_changed = False
        if sn == WAIT_CLEAR and get_item_snooze(store, code, iid) is not None:
            set_item_snooze(store, code, iid, None)
            sn_changed = True
        elif isinstance(sn, date) and sn != get_item_snooze(store, code, iid):
            set_item_snooze(store, code, iid, sn)
            sn_changed = True
        if kwargs:
            res = items.update(code, iid, movement_ts=_mv_ts(entry.get("msg_id")), **kwargs)
            if res:
                open_by_id[iid] = res
                updated += 1
            elif sn_changed:
                updated += 1
        elif sn_changed:
            updated += 1

    current_open = list(open_by_id.values())
    for entry in data.get("create") or ():
        if not isinstance(entry, dict):
            continue
        title = " ".join(str(entry.get("title") or "").split()).strip(" .")[:110]
        if len(title) < 4:
            continue
        ow = _clean_owner(entry.get("owner"), known_people)
        due = _valid_date(entry.get("due"))
        wf = _clean_waiting(entry.get("waiting_for"))
        dup = _similar_item(current_open, title)
        if dup is not None:
            upd: dict = {}
            if ow and ow != dup.get("owner"):
                upd["owner"] = ow
            if due and str(due) != dup.get("due"):
                upd["due"] = due
            if wf and wf != dup.get("waiting_for"):
                upd["waiting_for"] = wf
            if upd:
                items.update(code, dup["id"], movement_ts=_mv_ts(entry.get("msg_id")), **upd)
                updated += 1
            continue
        mid = entry.get("msg_id") or last_msg["msg_id"]
        created_row = items.create(
            code, title=title, owner=ow, waiting_for=wf, due=due,
            opened_on=local_now.date(), movement_ts=_mv_ts(mid),
            source_ref=f"{chat_id}:{mid}",
        )
        if created_row:
            current_open.append(created_row)
            created += 1

    if max_rowid > last_rowid:
        store.kv_set(key, str(max_rowid))
    return {"created": created, "updated": updated, "closed": closed}


async def _detect_absent_members(
    store,
    prof: dict,
    open_rows: list[dict],
    *,
    out=None,
    bot=None,
    is_member_fn=None,
) -> set[str]:
    chat_id = prof.get("chat_id")
    if not isinstance(chat_id, int) or chat_id >= 0 or not open_rows:
        return set()
    if bot is None and out is not None:
        bot = (
            getattr(out, "bot", None)
            or getattr(getattr(out, "_out", None), "bot", None)
            or getattr(getattr(out, "out", None), "bot", None)
        )
    if is_member_fn is None and (bot is None or not hasattr(bot, "get_chat_member")):
        return set()

    candidates: dict[str, int] = {}
    for item in open_rows:
        raw_person = item.get("owner")
        if not raw_person:
            continue
        person = names.canon(raw_person)
        if not person or person in candidates:
            continue
        rec = _find_person(store, person)
        uid = (rec or {}).get("user_id")
        if isinstance(uid, int) and uid > 0:
            candidates[person] = uid

    absent: set[str] = set()
    now_mono = time.monotonic()
    for person, uid in candidates.items():
        res: bool | None = None
        try:
            if is_member_fn is not None:
                res = await is_member_fn(chat_id, uid)
            else:
                ckey = (chat_id, uid)
                hit = _MEMBER_CACHE.get(ckey)
                if hit and now_mono - hit[1] < _MEMBER_CACHE_TTL:
                    res = hit[0]
                else:
                    try:
                        m = await bot.get_chat_member(chat_id, uid)
                        res = m.status in _MEMBER_STATUSES and (
                            m.status != "restricted" or getattr(m, "is_member", False)
                        )
                        _MEMBER_CACHE[ckey] = (res, now_mono)
                    except Exception as exc:
                        emsg = str(exc).lower()
                        if ("user not found" in emsg or "participant_id_invalid" in emsg
                                or "user_not_participant" in emsg):
                            res = False
                            _MEMBER_CACHE[ckey] = (False, now_mono)
                        else:
                            res = None
        except Exception:
            res = None
        if res is False:
            absent.add(person)
    return absent


def _overdue_reason(item: dict, today: date, tz) -> str:
    due = _valid_date(item.get("due"))
    mv = _movement_date(item, tz)
    if (today - mv).days > STALE_DAYS:
        return f"последнее движение {mv:%d.%m}. Ещё актуально?"
    waiting = (item.get("waiting_for") or "").casefold()
    if waiting.startswith(("клиент", "подрядчик")):
        who = "подрядчик" if waiting.startswith("подрядчик") else "клиент"
        if due and due < today:
            return f"срок прошёл {due:%d.%m}, ждём ответ с {mv:%d.%m}. Что говорит {who}?"
        return f"ждём ответ с {mv:%d.%m}. Что говорит {who}?"
    if due and due < today:
        return f"срок прошёл {due:%d.%m}. Как продвигается?"
    return f"без движения с {mv:%d.%m}. Как продвигается?"


def _format_escalation_line(row: dict) -> str:
    line = f"• {row['title']}"
    if row.get("owner"):
        line += f" ({row['owner']})"
    due = _valid_date(row.get("due"))
    if due:
        line += f" — срок {due:%d.%m}"
    elif row.get("waiting_for"):
        line += f" — ждём: {row['waiting_for']}"
    details = (row.get("details") or "").strip()
    if details:
        last_note = details.splitlines()[-1].strip()[:140]
        if last_note:
            line += f"\n  Статус: {last_note}"
    return line


def render_morning_markdown(
    store, prof: dict, today: date, tz, *, absent_members: set[str] | None = None,
    include_all: bool = False,
) -> tuple[str | None, list[list[int]]]:
    """Собрать лёгкий утренний разбор проекта (формат 2В: 3 блока, 🔻/🔸, без жирного и лишних вопросов)."""
    code = (prof.get("code") or "").strip().casefold()
    open_rows = pi.ProjectItems(store).list(code, status="open")
    if not open_rows:
        return None, []
    curators = prof.get("curators") or []
    fallback_curator = curators[0] if curators else None
    absent_low = {a.casefold() for a in (absent_members or ())}
    week_end = today + timedelta(days=max(0, 6 - today.weekday()))

    overdue_items: list[tuple[dict, str]] = []
    today_items: list[tuple[dict, str]] = []
    week_items: list[tuple[dict, str]] = []
    other_items: list[tuple[dict, str]] = []
    snoozed_count = 0

    for item in open_rows[:25]:
        if is_item_snoozed(store, code, item["id"], today):
            snoozed_count += 1
            continue
        raw_person = item.get("owner") or fallback_curator or ""
        person = names.canon(raw_person) if raw_person else ""
        is_absent = bool(person and person.casefold() in absent_low)
        if is_absent and fallback_curator and fallback_curator != person:
            contact_name = fallback_curator
        else:
            contact_name = person
        contact_tag = (
            contact_name if (is_absent and contact_name == person)
            else (_tag_person(store, contact_name) if contact_name else "")
        )
        absent_prefix = ""
        if is_absent:
            absent_prefix = (
                f"исполнителя ({person}) нет в этом чате, " if contact_name != person
                else "нет в этом чате, "
            )

        due = _valid_date(item.get("due"))
        mv = _movement_date(item, tz)
        days_quiet = _workdays_between(mv + timedelta(days=1), today)
        is_ext = (item.get("waiting_for") or "").casefold().startswith(("клиент", "подрядчик"))
        is_stale_old = (today - mv).days > STALE_DAYS
        is_due_overdue = bool(due and due < today) and (not is_ext or is_stale_old or days_quiet >= 3)
        is_no_due_stale = (not due) and (days_quiet >= 3 if is_ext else days_quiet >= 2)

        if is_due_overdue or is_stale_old or is_no_due_stale:
            who_part = f" ({contact_tag})" if contact_tag else ""
            reason = absent_prefix + _overdue_reason(item, today, tz)
            overdue_items.append((item, f"🔻 {item['title']}{who_part} — {reason}"))
        elif due and due == today:
            who_part = f" ({contact_tag})" if contact_tag else ""
            tail = f" — {absent_prefix.rstrip(', ')}" if absent_prefix else ""
            today_items.append((item, f"🔸 {item['title']}{who_part}{tail}"))
        elif due and today < due <= week_end:
            # На эту неделю — имя текстом без @тега и без вопросов
            meta_bits = [b for b in (contact_name, f"до {due:%d.%m}") if b]
            meta = f" ({', '.join(meta_bits)})" if meta_bits else ""
            week_items.append((item, f"🔸 {item['title']}{meta}"))
        elif include_all:
            meta_bits = [b for b in (contact_name, f"до {due:%d.%m}" if due else "") if b]
            meta = f" ({', '.join(meta_bits)})" if meta_bits else ""
            other_items.append((item, f"🔸 {item['title']}{meta}"))

    sections = [
        ("Просрочено", overdue_items),
        ("На сегодня", today_items),
        ("На эту неделю", week_items),
    ]
    if include_all and other_items:
        sections.append(("В работе", other_items))
    sections = [(title, rows) for title, rows in sections if rows]
    if not sections:
        return None, []

    lines = [f"**{projects_mod.display_title(prof)} · {today:%d.%m}**", ""]
    pairs: list[list[int]] = []
    for sec_title, rows in sections:
        lines.append(f"**{sec_title}**")
        for idx, (item, text_line) in enumerate(rows):
            if idx > 0:
                lines.append("·")
            lines.append(text_line)
            pairs.append([int(item["id"]), int(item["revision"])])
        lines.append("")
    footer = FOOTER + (f" · на паузе: {snoozed_count}" if snoozed_count > 0 else "")
    lines.append(f"_{footer}_")
    return "\n".join(lines).strip(), pairs


async def notify_curator(store, out, owner_id: int, prof: dict,
                         curator_name: str, body: str, reason: str,
                         *, context_pairs: list[list[int]] | None = None,
                         tz=None) -> str:
    rec = _find_person(store, curator_name)
    uid = (rec or {}).get("user_id")
    if not (rec and rec.get("private_ok") and isinstance(uid, int) and uid > 0 and uid != owner_id):
        return "no_dm"
    proj_title = projects_mod.display_title(prof)
    code = prof.get("code") or ""
    full_body = f"<b>Проект «{html.escape(proj_title)}»</b> (список дел из чата проекта, не доска задач)\n\n{html.escape(body)}"
    try:
        msg = await out.to(FEATURE).send(uid, full_body, parse_mode="HTML")
    except Exception as exc:
        log.warning("Эскалация %s (%s): %s", code, curator_name, type(exc).__name__)
        return f"error:{type(exc).__name__}"
    mid = getattr(msg, "message_id", None)
    if isinstance(mid, int) and mid > 0 and context_pairs:
        store.kv_set(f"project_live:context:{uid}:{mid}", json.dumps({"project": code, "pairs": context_pairs}))
        now_iso = datetime.now(tz or timezone.utc).isoformat()
        store.kv_set(f"project_live:last_dm:{uid}", json.dumps({
            "project": code, "msg_id": mid, "ts": now_iso, "pairs": context_pairs,
        }))
    if prof.get("owner_copy", True) and owner_id:
        copy_body = (
            f"Ушло {html.escape(curator_name)} в личку · проект <b>«{html.escape(proj_title)}»</b>\n"
            f"Причина: {html.escape(reason)}\n\n{html.escape(body)}"
        )
        try:
            await out.to(FEATURE).send(owner_id, copy_body, parse_mode="HTML")
        except Exception:
            pass
    return f"sent:{uid}:{mid or 0}"


async def tick_all(store, out, owner_id: int, now: datetime, tz, *,
                   llm=None, slot_override: str | None = None,
                   is_member_fn=None) -> list[str]:
    """Пройти по всем активным проектам: 09:30 утренний разбор, 11:00 эскалация."""
    local = now.astimezone(tz)
    today = local.date()
    if today.weekday() >= 5 and slot_override is None:
        return []
    slot = slot_override or (
        "morning" if (local.hour, local.minute) == (9, 30)
        else ("escalate" if (local.hour, local.minute) == (11, 0) else None)
    )
    if slot is None:
        return []
    if out.modes.get(FEATURE) == modes_mod.OFF:
        return []

    results: list[str] = []
    today_iso = today.isoformat()
    items = pi.ProjectItems(store)

    for prof in projects_mod.list_projects(store):
        code = (prof.get("code") or "").strip().casefold()
        chat_id = prof.get("chat_id")
        if not code or prof.get("mode") != projects_mod.ACTIVE or not isinstance(chat_id, int) or chat_id >= 0:
            continue
        chat_rec = store.get_chat(chat_id)
        if not chat_rec or chat_rec.get("status") != "active":
            continue

        if llm is not None:
            await sync_project_items(store, llm, prof, tz, now=local)

        if slot == "morning":
            key = f"project_live:delivery:{code}:{today_iso}:morning"
            if store.kv_get(key):
                continue
            cur_open = items.list(code, status="open")
            absent = await _detect_absent_members(store, prof, cur_open, out=out, is_member_fn=is_member_fn)
            md, pairs = render_morning_markdown(store, prof, today, tz, absent_members=absent, include_all=True)
            if not md or not pairs:
                continue
            sent = await out.to(FEATURE).deliver_markdown(chat_id, md)
            mid = getattr(sent, "message_id", None)
            if isinstance(mid, int) and mid > 0:
                store.kv_set(key, f"sent:{chat_id}:{mid}")
                store.kv_set(
                    f"project_live:context:{chat_id}:{mid}",
                    json.dumps({"project": code, "pairs": pairs}),
                )
                results.append(f"{code}:morning:{mid}")

        elif slot == "escalate":
            open_rows = items.list(code, status="open")
            stale: list[tuple[str, str, dict]] = []
            pairs = []
            reasons_seen: list[str] = []
            for r in open_rows:
                if is_item_snoozed(store, code, r["id"], today):
                    continue
                mv = _movement_date(r, tz)
                if mv >= today:
                    continue
                if (today - mv).days > STALE_DAYS:
                    continue
                due = r.get("due")
                days_quiet = _workdays_between(mv + timedelta(days=1), today)
                is_ext = (r.get("waiting_for") or "").casefold().startswith(("клиент", "подрядчик"))
                due_now = bool(due and due < today_iso and not is_ext)
                ext_wait = bool(is_ext and days_quiet >= 3)
                quiet_now = bool(not is_ext and not due and days_quiet >= 2)
                if due_now or ext_wait or quiet_now:
                    esc_key = f"project_live:esc:{code}:{r['id']}:{r['revision']}"
                    day_key = f"project_live:esc_day:{code}:{r['id']}:{today_iso}"
                    if not store.kv_get(esc_key) and not store.kv_get(day_key):
                        stale.append((esc_key, day_key, r))
                        pairs.append([int(r["id"]), int(r["revision"])])
                        if due_now and "просроченные дела" not in reasons_seen:
                            reasons_seen.append("просроченные дела")
                        if ext_wait and "дела в ожидании клиента/подрядчика ≥3 р.д." not in reasons_seen:
                            reasons_seen.append("дела в ожидании клиента/подрядчика ≥3 р.д.")
                        if quiet_now and "дела без движения ≥2 р.д." not in reasons_seen:
                            reasons_seen.append("дела без движения ≥2 р.д.")
            if not stale:
                continue
            reason_line = ", ".join(reasons_seen) or "дела, требующие внимания"
            body = (
                f"По списку чата проекта есть {reason_line}. Подключишься?\n\n"
                + "\n".join(_format_escalation_line(r) for _, _, r in stale)
                + "\n\nОтветь прямо здесь словами (это дела из чата проекта, не общая доска) — обновлю список."
            )
            for curator in prof.get("curators") or ():
                receipt = await notify_curator(
                    store, out, owner_id, prof, curator, body,
                    reason=reason_line,
                    context_pairs=pairs, tz=tz,
                )
                if receipt.startswith("sent:"):
                    for esc_key, day_key, _ in stale:
                        store.kv_set(esc_key, receipt)
                        store.kv_set(day_key, receipt)
                    results.append(f"{code}:escalate:{curator}")
    return results


def parse_manual_command(text: str, prof: dict) -> tuple[str, str, str] | None:
    """Разобрать ручную команду разбора проекта: (op, subject, value)."""
    aliases = projects_mod.project_aliases(prof)
    variants = sorted({prof.get("code") or "", *aliases}, key=len, reverse=True)
    label = "(?:" + "|".join(re.escape(v) for v in variants if v) + ")"
    s = (text or "").strip()
    if label != "(?:)":
        proj_pat = rf"[«\"']?{label}[»\"']?"
        s = re.sub(rf"^(?:(?:по|для|про|в)\s+)?(?:проекту\s+)?{proj_pat}(?:\s*[:,—-]\s*|\s+)", "", s, flags=re.I)
        s = re.sub(rf"(?:\s+(?:по|для|про|в)\s+)(?:проекту\s+)?{proj_pat}[.?!]?$", "", s, flags=re.I)
    s = s.strip(" ?!")
    if re.fullmatch(r"(?:что (?:у нас )?в разборе|(?:покажи|открой) разбор)", s, re.I):
        return ("list", "", "")
    m = re.fullmatch(r"что (?:висит|записано) на (.+)", s, re.I)
    if m:
        return ("list", "", m.group(1).strip(" ?!.,"))
    m = re.fullmatch(rf"(запиши|добавь дело|{_REMOVE_VERBS}|верни)\b\s*[:—-]?\s*(.+)", s, re.I)
    if m:
        verb = m.group(1).casefold()
        op = "add" if verb in ("запиши", "добавь дело") else ("reopen" if verb == "верни" else "close")
        subj = re.sub(rf"^{_OBJECT_NOISE}", "", m.group(2).strip(), flags=re.I).strip()
        bits = re.split(r"\s+[—–-]\s+", subj, maxsplit=1) if op == "close" else [subj]
        return (op, bits[0].strip(), bits[1].strip() if len(bits) == 2 else "")
    m = re.fullmatch(r"(.+?)\s+(?:[—–-]\s*)?(срок|вед[её]т)\s*[:—-]?\s+(.+)", s, re.I)
    if m:
        op = "due" if m.group(2).casefold() == "срок" else "owner"
        return (op, m.group(1).strip(), m.group(3).strip())
    return None


def _match_item_by_subject(rows: list[dict], subject: str) -> dict | None:
    wanted = set(_tokens(subject))
    if not wanted:
        return None
    scored = []
    for r in rows:
        hay = set(_tokens(r["title"]))
        hits = sum(1 for w in wanted if any(t == w or (len(w) >= 5 and t.startswith(w[:-2])) for t in hay))
        if hits:
            scored.append((hits, r))
    if not scored:
        return None
    scored.sort(key=lambda pair: pair[0], reverse=True)
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        return None
    return scored[0][1]


def _can_edit(store, user_id: int, is_owner: bool, prof: dict) -> bool:
    if is_owner:
        return True
    for cur in prof.get("curators") or ():
        rec = _find_person(store, cur)
        if rec and rec.get("user_id") == user_id:
            return True
    return False


def _read_feedback_context(store, message, bot_id: int, *, reply_only: bool = False) -> tuple[str, list[list[int]]] | None:
    chat = message.chat
    reply = getattr(message, "reply_to_message", None)
    parent = getattr(reply, "from_user", None)

    def _unpack(raw: str | None) -> tuple[str, list[list[int]]] | None:
        if not raw:
            return None
        try:
            d = json.loads(raw)
            code = (d.get("project") or "").strip().casefold()
            pairs = d.get("pairs")
            return (code, pairs) if code and isinstance(pairs, list) and pairs else None
        except (TypeError, ValueError):
            return None

    if chat.type == "private":
        if reply and parent and parent.is_bot and parent.id == bot_id:
            got = _unpack(store.kv_get(f"project_live:context:{chat.id}:{reply.message_id}"))
            if got:
                return got
        if reply_only:
            return None
        raw_last = store.kv_get(f"project_live:last_dm:{chat.id}")
        if raw_last:
            try:
                d = json.loads(raw_last)
                ts = datetime.fromisoformat(d["ts"])
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) - ts.astimezone(timezone.utc) <= timedelta(hours=48):
                    return _unpack(raw_last)
            except (TypeError, ValueError, KeyError):
                return None
        return None

    if reply and parent and parent.is_bot and parent.id == bot_id:
        return _unpack(store.kv_get(f"project_live:context:{chat.id}:{reply.message_id}"))
    return None


def is_feedback_reply(store, message, bot_id: int) -> bool:
    """True, если сообщение — прямой Reply на утренний разбор проекта или эскалацию."""
    if getattr(message, "reply_to_message", None) is None:
        return False
    return _read_feedback_context(store, message, bot_id, reply_only=True) is not None


def dm_project_context(
    store, user_id: int, *, reply_msg_id: int | None = None,
    max_age_hours: float = 2.0, now: datetime | None = None,
) -> tuple[str | None, bool]:
    """Вернуть (код проекта, прямой_ли_Reply) для ответа пользователя в личке после эскалации."""
    if not isinstance(user_id, int) or user_id <= 0:
        return None, False
    if isinstance(reply_msg_id, int) and reply_msg_id > 0:
        raw = store.kv_get(f"project_live:context:{user_id}:{reply_msg_id}")
        if raw:
            try:
                code = (json.loads(raw).get("project") or "").strip().casefold()
                if code:
                    return code, True
            except (TypeError, ValueError):
                pass
    raw_last = store.kv_get(f"project_live:last_dm:{user_id}")
    if raw_last:
        try:
            d = json.loads(raw_last)
            code = (d.get("project") or "").strip().casefold()
            ts = datetime.fromisoformat(d["ts"])
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            cur = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
            if code and cur - ts.astimezone(timezone.utc) <= timedelta(hours=max_age_hours):
                return code, False
        except (TypeError, ValueError, KeyError):
            pass
    return None, False


async def handle_command_or_feedback(
    store, out, llm, cfg, message, text: str, *, bot_id: int, tz, is_owner: bool
) -> bool:
    """Обработать ручные команды или ответ на утренний разбор / личную эскалацию."""
    if out.modes.get(FEATURE) == modes_mod.OFF:
        return False
    clean = (text or "").strip()
    if not clean or not getattr(message, "from_user", None):
        return False

    items = pi.ProjectItems(store)
    today = datetime.now(tz).date()

    # 1. Проверяем, является ли сообщение ответом на утренний разбор или эскалацию
    fb_ctx = _read_feedback_context(store, message, bot_id)
    prof = None
    if fb_ctx:
        prof = projects_mod.project_profile(store, fb_ctx[0])
    elif message.chat.type != "private":
        prof = projects_mod.profile_by_chat(store, message.chat.id)
    else:
        prof = projects_mod.match_project_in_text(store, clean, active_only=True)

    if not prof or prof.get("mode") != projects_mod.ACTIVE:
        return False
    code = prof["code"]

    # 1.5. Команды «роли: …» / «роли» / «очисти роли» — СТРОГО ДО parse_manual_command (иначе перехватит «ведёт»)
    if is_roles_command(clean):
        return await handle_roles_command(store, out, message, clean, prof, is_owner=is_owner)

    # 2. Ручная команда («что в разборе», «запиши: ...», «закрой ...», «срок ...», «ведёт ...»)
    cmd = parse_manual_command(clean, prof)
    if cmd is not None:
        op, subj, val = cmd
        if op == "list":
            if llm is not None:
                await sync_project_items(store, llm, prof, tz)
            rows = items.list(code, status="open")
            if val:
                vl = val.casefold()
                rows = [r for r in rows if (r.get("owner") or "").casefold().startswith(vl[:4])]
            if not rows:
                await out.to(FEATURE).reply(message, "В этом разборе открытых дел нет.")
                return True
            lines = [f"<b>Открытые дела · {html.escape(projects_mod.display_title(prof))} ({len(rows)})</b>"]
            for r in rows:
                line = f"• {html.escape(r['title'])}"
                if r.get("owner"):
                    line += f" · {html.escape(r['owner'])}"
                if r.get("due"):
                    line += f" · до {html.escape(str(r['due']))}"
                lines.append(line)
            await out.to(FEATURE).reply(message, "\n".join(lines), parse_mode="HTML")
            return True

        if not _can_edit(store, message.from_user.id, is_owner, prof):
            await out.to(FEATURE).reply(message, "Править дела могут владелец и назначенные кураторы проекта.")
            return True

        if op == "add":
            due = _parse_human_date(subj, today)
            author = store.person_name(message.from_user.id) or (message.from_user.first_name or "?")
            created = items.create(code, title=subj, owner=author, due=due, opened_on=today)
            extra = f" (срок до {due:%d.%m})" if due else ""
            await out.to(FEATURE).reply(message, html.escape(f"Записал дело «{created['title']}»{extra}."))
            return True

        pool = items.list(code, status="closed") if op == "reopen" else items.list(code, status="open")
        target = _match_item_by_subject(pool, subj)
        if target is None:
            await out.to(FEATURE).reply(message, "Не нашёл однозначного дела по этому названию. Уточни, о каком речь.")
            return True
        if op == "close":
            reason = val or "Снято по запросу"
            items.close(code, target["id"], reason=reason)
            await out.to(FEATURE).reply(message, html.escape(f"Закрыл дело «{target['title']}» ({reason})."))
            return True
        if op == "reopen":
            items.reopen(code, target["id"])
            await out.to(FEATURE).reply(message, html.escape(f"Вернул в разбор дело «{target['title']}»."))
            return True
        if op == "due":
            due = _parse_human_date(val, today)
            if due is None:
                await out.to(FEATURE).reply(message, "Укажи дату срока, например 07.12 или «завтра».")
                return True
            items.update(code, target["id"], due=due)
            await out.to(FEATURE).reply(message, html.escape(f"Обновил срок по делу «{target['title']}» → до {due:%d.%m}."))
            return True
        if op == "owner":
            owner_name = _clean_owner(val, [p["name"] for p in store.list_people() if p.get("name")]) or val
            items.update(code, target["id"], owner=owner_name)
            await out.to(FEATURE).reply(message, html.escape(f"Обновил ответственного по делу «{target['title']}» → {owner_name}."))
            return True

    if is_refresh_command(clean):
        return await handle_refresh(store, out, llm, message, prof, tz, is_owner=is_owner)

    # 3. Естественное сообщение о сдвиге по делу (реплай на разбор/эскалацию ИЛИ прямое обращение в чате)
    direct_mode = fb_ctx is None
    if direct_mode:
        if message.chat.type not in ("group", "supergroup") or message.chat.id >= 0:
            return False
        if "?" in clean and not _ACTION_HINT_RE.search(clean):
            return False
        if not _ACTION_HINT_RE.search(clean):
            return False
    if llm is None or not getattr(llm, "available", False):
        return False
    if "?" in clean and _PURE_QUESTION_RE.search(clean) and not _ACTION_HINT_RE.search(clean):
        return False

    all_open = items.list(code, status="open")
    if direct_mode:
        shown_rows = all_open
    else:
        shown_ids = {int(p[0]) for p in fb_ctx[1] if isinstance(p, (list, tuple)) and p}
        shown_rows = [r for r in all_open if r["id"] in shown_ids] or all_open
    if not shown_rows and not direct_mode:
        return False

    author = store.person_name(message.from_user.id) or (message.from_user.first_name or "?")
    known_people, _, by_username = _people_index(store, code)
    roles_block = _format_roles_block(store, code)
    reminders_block = _format_reminders_block(store, prof.get("chat_id"), tz)
    chat_context = _recent_chat_context(store, prof.get("chat_id"), code, tz,
                                        exclude_msg_id=getattr(message, "message_id", None))
    reply_msg = getattr(message, "reply_to_message", None)
    replied_block = ""
    if reply_msg is not None and not getattr(getattr(reply_msg, "from_user", None), "is_bot", False):
        r_txt = (getattr(reply_msg, "text", None) or getattr(reply_msg, "caption", None) or "").strip()
        if r_txt:
            r_who = getattr(getattr(reply_msg, "from_user", None), "first_name", None) or "участник"
            replied_block = f"АВТОР ОТВЕТИЛ РЕПЛАЕМ НА РЕПЛИКУ ({r_who}):\n«{_resolve_mentions(r_txt[:1000], by_username)}»\n\n"
    now = datetime.now(tz)
    prompt = _FEEDBACK_PROMPT.format(
        title=projects_mod.display_title(prof),
        today=now.date().isoformat(),
        weekday=_WEEKDAYS_RU[now.weekday()],
        curators=", ".join(prof.get("curators") or ()) or "не назначены",
        author=author,
        people=", ".join(known_people[:30]) or "не указаны",
        roles_block=roles_block,
        reminders_block=reminders_block,
        chat_context=chat_context,
        open_items=_format_open_items(shown_rows, tz, store=store, code=code, today=now.date()),
        replied_block=replied_block,
        reply_text=_resolve_mentions(clean[:FEEDBACK_CHAR_LIMIT], by_username),
    )
    try:
        with llm_mod.purpose(f"project_feedback:{code}"):
            raw_reply = await llm.run(prompt, task_class="project_sync", timeout=120, think=True)
    except Exception:
        return False
    data = _extract_json(raw_reply)
    if not data:
        return False

    can_ed = _can_edit(store, message.from_user.id, is_owner, prof)
    built = _build_proposal(
        prof, shown_rows, data, known_people,
        can_ed=can_ed, user_id=message.from_user.id, author=author,
        chat_id=message.chat.id, msg_id=message.message_id, ts_iso=now.isoformat(),
        store=store,
    )
    if built is None:
        return False
    proposal, preview = built
    await _send_proposal(store, out, message, proposal, preview)
    return True


def is_refresh_command(text: str) -> bool:
    return bool(_REFRESH_RE.match((text or "").strip()))


def _proposal_key(token: str) -> str:
    return f"project_live:proposal:{token}"


def _proposal_keyboard(token: str):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Применить", callback_data=f"{PROPOSAL_PREFIX}apply:{token}"),
        InlineKeyboardButton(text="✖ Отмена", callback_data=f"{PROPOSAL_PREFIX}cancel:{token}"),
    ]])


def _build_proposal(
    prof: dict, open_rows: list[dict], data: dict, known_people: list[str],
    *, can_ed: bool, user_id: int, author: str, chat_id: int, msg_id: int, ts_iso: str,
    sync_rowid_to: int | None = None, show_card_after: bool = False, store=None,
) -> tuple[dict, str] | None:
    code = (prof.get("code") or "").strip().casefold()
    open_by_id = {r["id"]: r for r in open_rows}
    actions: list[dict] = []
    close_blocks: list[str] = []
    update_blocks: list[str] = []
    create_blocks: list[str] = []

    for entry in data.get("close") or ():
        if not isinstance(entry, dict):
            continue
        iid = entry.get("id")
        if isinstance(iid, int) and iid in open_by_id and can_ed:
            row = open_by_id[iid]
            reason = str(entry.get("reason") or "Подтвердили в чате").strip()[:160]
            actions.append({"op": "close", "id": iid, "title": row["title"], "reason": reason})
            close_blocks.append(f"• <b>{html.escape(row['title'])}</b>\n  ↳ {html.escape(reason)}")

    closed_ids = {a["id"] for a in actions if a["op"] == "close"}
    for entry in data.get("update") or ():
        if not isinstance(entry, dict):
            continue
        iid = entry.get("id")
        if not isinstance(iid, int) or iid not in open_by_id or iid in closed_ids:
            continue
        row = open_by_id[iid]
        fields: dict = {}
        diff_parts: list[str] = []
        new_title = " ".join(str(entry.get("title") or "").split()).strip(" .")[:110]
        if len(new_title) >= 4 and new_title.casefold() != (row.get("title") or "").strip().casefold():
            fields["title"] = new_title
            diff_parts.append(f"название → «{new_title}»")
        ow = _clean_owner(entry.get("owner"), known_people)
        if ow and ow != row.get("owner"):
            fields["owner"] = ow
            diff_parts.append(f"ответственный → {ow}")
        due = _valid_date(entry.get("due"))
        if due and str(due) != row.get("due"):
            fields["due"] = due.isoformat()
            diff_parts.append(f"срок → до {due:%d.%m}")
        wf = _parse_waiting_update(entry.get("waiting_for"))
        if wf == WAIT_CLEAR and row.get("waiting_for"):
            fields["waiting_for"] = WAIT_CLEAR
            diff_parts.append("ожидание снято")
        elif wf and wf != WAIT_CLEAR and wf != row.get("waiting_for"):
            fields["waiting_for"] = wf
            diff_parts.append(f"ждём: {wf}")
        sn = _parse_snooze_update(entry.get("snooze_until"))
        cur_sn = get_item_snooze(store, code, iid) if store is not None else None
        if sn == WAIT_CLEAR and (cur_sn is not None or store is None):
            fields["snooze_until"] = WAIT_CLEAR
            diff_parts.append("пауза снята")
        elif isinstance(sn, date) and sn != cur_sn:
            fields["snooze_until"] = sn.isoformat()
            diff_parts.append(f"пауза до {sn:%d.%m}")
        note = str(entry.get("note") or "").strip()[:200]
        if note:
            prev = (row.get("details") or "").strip()
            if note not in prev:
                fields["note"] = note
                diff_parts.append(f"статус: «{note[:120]}»")
        if not fields:
            continue
        diff_str = "; ".join(diff_parts)
        actions.append({"op": "update", "id": iid, "title": row["title"], "fields": fields, "diff": diff_str})
        update_blocks.append(f"• <b>{html.escape(row['title'])}</b>\n  ↳ {html.escape(diff_str)}")

    existing_open = [r for r in open_rows if r["id"] not in closed_ids]
    for entry in data.get("create") or ():
        if not isinstance(entry, dict):
            continue
        title = " ".join(str(entry.get("title") or "").split()).strip(" .")[:110]
        if len(title) < 4 or _similar_item(existing_open, title) is not None:
            continue
        ow = _clean_owner(entry.get("owner"), known_people)
        due = _valid_date(entry.get("due"))
        wf = _clean_waiting(entry.get("waiting_for"))
        meta = [x for x in (
            ow or "",
            f"до {due:%d.%m}" if due else "",
            f"ждём: {wf}" if wf else "",
        ) if x]
        actions.append({"op": "create", "title": title, "owner": ow, "due": due.isoformat() if due else None, "waiting_for": wf})
        sub = f"\n  ↳ {html.escape(' · '.join(meta))}" if meta else ""
        create_blocks.append(f"• <b>{html.escape(title)}</b>{sub}")

    if not actions:
        return None
    proposal = {
        "project": code, "chat_id": chat_id, "msg_id": msg_id,
        "author_id": user_id, "author": author, "ts": ts_iso,
        "actions": actions, "sync_rowid_to": sync_rowid_to,
        "show_card_after": show_card_after, "used": False,
    }
    sections: list[str] = [f"<b>📝 Обновить разбор · {html.escape(projects_mod.display_title(prof))}?</b>"]
    if update_blocks:
        sections.append("<b>Обновить:</b>\n" + "\n\n".join(update_blocks))
    if create_blocks:
        sections.append("<b>Новые дела:</b>\n" + "\n\n".join(create_blocks))
    if close_blocks:
        sections.append("<b>Закрыть:</b>\n" + "\n\n".join(close_blocks))
    preview = "\n\n".join(sections)
    return proposal, preview


async def _send_proposal(store, out, message, proposal: dict, preview: str, *, edit_msg=None) -> str:
    token = secrets.token_hex(6)
    store.kv_set(_proposal_key(token), json.dumps(proposal, ensure_ascii=False))
    kb = _proposal_keyboard(token)
    if edit_msg is not None and hasattr(edit_msg, "edit_text"):
        try:
            await edit_msg.edit_text(preview, parse_mode="HTML", reply_markup=kb)
            return token
        except Exception:
            pass
    await out.to(FEATURE).reply(message, preview, parse_mode="HTML", reply_markup=kb)
    return token


def is_roles_command(text: str) -> bool:
    s = (text or "").strip()
    return bool(_ROLES_SET_RE.match(s) or _ROLES_CLEAR_RE.match(s) or _ROLES_SHOW_RE.match(s))


async def handle_roles_command(store, out, message, text: str, prof: dict, *, is_owner: bool = False) -> bool:
    clean = (text or "").strip()
    if not clean or not is_roles_command(clean):
        return False
    code = (prof.get("code") or "").strip().casefold()
    if not code:
        return False
    title = projects_mod.display_title(prof)
    can_ed = _can_edit(store, message.from_user.id, is_owner, prof)

    m_set = _ROLES_SET_RE.match(clean)
    if m_set:
        if not can_ed:
            await out.to(FEATURE).reply(message, "Менять роли проекта могут владелец и кураторы.")
            return True
        saved = projects_mod.set_project_roles(store, code, m_set.group(1))
        await out.to(FEATURE).reply(
            message, f"<b>Записал роли по {html.escape(title)}:</b>\n{html.escape(saved)}", parse_mode="HTML"
        )
        return True
    if _ROLES_CLEAR_RE.match(clean):
        if not can_ed:
            await out.to(FEATURE).reply(message, "Менять роли проекта могут владелец и кураторы.")
            return True
        projects_mod.set_project_roles(store, code, "")
        await out.to(FEATURE).reply(message, f"Очистил заметку о ролях по {html.escape(title)}.")
        return True
    if _ROLES_SHOW_RE.match(clean):
        cur = projects_mod.get_project_roles(store, code)
        if cur:
            await out.to(FEATURE).reply(
                message, f"<b>Роли по {html.escape(title)}:</b>\n{html.escape(cur)}", parse_mode="HTML"
            )
        else:
            await out.to(FEATURE).reply(
                message, f"Роли по {html.escape(title)} пока не заданы. Задать можно фразой: «Сириус, роли: кто за что отвечает»."
            )
        return True
    return False


def _recent_chat_context(store, chat_id: int | None, code: str, tz, *, exclude_msg_id: int | None = None) -> str:
    if not isinstance(chat_id, int) or chat_id >= 0:
        return ""
    with store._lock:
        rows = store.db.execute(
            "SELECT rowid, msg_id, ts, user_id, user, username, text, kind, reply_to_msg_id FROM messages "
            "WHERE chat_id=? ORDER BY rowid DESC LIMIT ?",
            (chat_id, FEEDBACK_CTX_LIMIT + 4),
        ).fetchall()
    raw = [dict(r) for r in reversed(rows)]
    human = [
        r for r in raw
        if r.get("kind") in ("text", "voice")
        and (r.get("user") or "").strip().casefold() != "сириус"
        and (r.get("text") or "").strip()
        and (exclude_msg_id is None or int(r["msg_id"]) != exclude_msg_id)
    ][-FEEDBACK_CTX_LIMIT:]
    if not human:
        return ""
    known_people, by_uid, by_username = _people_index(store, code)
    lines = _format_message_lines(human, by_uid, by_username, known_people, tz,
                                  msg_limit=MSG_CHAR_LIMIT, char_budget=FEEDBACK_CTX_BUDGET)
    return ("НЕДАВНИЙ КОНТЕКСТ ЧАТА:\n" + "\n".join(lines) + "\n\n") if lines else ""


def apply_proposal(store, proposal: dict, tz) -> list[str]:
    code = proposal["project"]
    items = pi.ProjectItems(store)
    notes: list[str] = []
    for act in proposal.get("actions") or ():
        op = act.get("op")
        if op == "close":
            items.close(code, int(act["id"]), reason=act.get("reason") or "Подтвердили в чате")
            set_item_snooze(store, code, int(act["id"]), None)
            notes.append(f"Закрыл «{act['title']}» ({act.get('reason') or 'готово'}).")
        elif op == "update":
            iid = int(act["id"])
            cur = items.get(code, iid)
            if not cur or cur.get("status") != "open":
                continue
            raw_f = act.get("fields") or {}
            kwargs: dict = {}
            if raw_f.get("title"):
                kwargs["title"] = raw_f["title"]
            if raw_f.get("owner"):
                kwargs["owner"] = raw_f["owner"]
            if raw_f.get("due"):
                due = _valid_date(raw_f["due"])
                if due:
                    kwargs["due"] = due
            if "waiting_for" in raw_f:
                wf_val = raw_f["waiting_for"]
                kwargs["waiting_for"] = None if wf_val in (None, WAIT_CLEAR) else wf_val
            if raw_f.get("note"):
                prev = (cur.get("details") or "").strip()
                note = str(raw_f["note"]).strip()[:200]
                if note and note not in prev:
                    kwargs["details"] = (prev + "\n" + note).strip() if prev else note
            sn_changed = False
            if "snooze_until" in raw_f:
                sn_val = raw_f["snooze_until"]
                if sn_val in (None, WAIT_CLEAR):
                    set_item_snooze(store, code, iid, None)
                    sn_changed = True
                else:
                    sn_d = _valid_date(sn_val)
                    if sn_d:
                        set_item_snooze(store, code, iid, sn_d)
                        sn_changed = True
            if kwargs:
                items.update(code, iid, **kwargs)
                notes.append(f"Обновил «{act['title']}» — {act.get('diff') or 'обновлён ход дела'}.")
            elif sn_changed:
                notes.append(f"Обновил «{act['title']}» — {act.get('diff') or 'обновлена пауза'}.")
        elif op == "create":
            items.create(
                code, title=act["title"], owner=act.get("owner"),
                waiting_for=act.get("waiting_for"), due=_valid_date(act.get("due")),
                opened_on=datetime.now(tz).date(),
            )
            notes.append(f"Записал «{act['title']}».")
    sync_to = proposal.get("sync_rowid_to")
    if isinstance(sync_to, int) and sync_to > 0:
        key = f"project_live:sync_rowid:{code}"
        cur = int(store.kv_get(key) or 0)
        if sync_to > cur:
            store.kv_set(key, str(sync_to))
    return notes


async def handle_callback(store, out, cb, tz, *, is_owner: bool = False) -> bool:
    data_str = getattr(cb, "data", "") or ""
    if not data_str.startswith(PROPOSAL_PREFIX):
        return False
    parts = data_str.split(":", 2)
    if len(parts) != 3 or parts[1] not in ("apply", "cancel"):
        await cb.answer("Неизвестная кнопка.")
        return True
    action, token = parts[1], parts[2].strip()
    raw = store.kv_get(_proposal_key(token))
    if not raw:
        await cb.answer("Это предложение устарело.")
        return True
    try:
        proposal = json.loads(raw)
    except ValueError:
        await cb.answer("Не удалось прочитать предложение.")
        return True
    if proposal.get("used"):
        await cb.answer("Уже обработано.")
        return True
    user = getattr(cb, "from_user", None)
    if user is None:
        return True
    code = proposal["project"]
    prof = projects_mod.project_profile(store, code) or {}
    known = store.person_name(user.id) is not None
    if not (_can_edit(store, user.id, is_owner, prof) or known or user.id == proposal.get("author_id")):
        await cb.answer("Нет прав на изменение разбора.", show_alert=True)
        return True

    proposal["used"] = True
    store.kv_set(_proposal_key(token), json.dumps(proposal, ensure_ascii=False))
    msg = getattr(cb, "message", None)
    if action == "cancel":
        if msg is not None:
            await msg.edit_text("Отменено — разбор не менял.")
        await cb.answer("Отменено")
        return True

    notes = apply_proposal(store, proposal, tz)
    body = ("<b>✅ Применил:</b>\n\n" + "\n\n".join("• " + html.escape(n) for n in notes)) if notes else "Изменений не потребовалось — всё уже актуально."
    if msg is not None:
        await msg.edit_text(body, parse_mode="HTML")
    await cb.answer("Применил")

    if proposal.get("show_card_after") and prof and msg is not None:
        today = datetime.now(tz).date()
        cur_open = pi.ProjectItems(store).list(code, status="open")
        cb_bot = getattr(cb, "bot", None) or getattr(msg, "bot", None)
        absent = await _detect_absent_members(store, prof, cur_open, out=out, bot=cb_bot)
        md, pairs = render_morning_markdown(store, prof, today, tz, absent_members=absent, include_all=True)
        if md and pairs:
            sent = await out.to(FEATURE).send_md(msg.chat.id, md)
            mid = getattr(sent, "message_id", None)
            if isinstance(mid, int) and mid > 0:
                store.kv_set(f"project_live:context:{msg.chat.id}:{mid}", json.dumps({"project": code, "pairs": pairs}))
    return True


async def handle_refresh(store, out, llm, message, prof: dict, tz, *, is_owner: bool = False) -> bool:
    code = (prof.get("code") or "").strip().casefold()
    if not code or prof.get("mode") != projects_mod.ACTIVE:
        return False
    if code in _INFLIGHT_REFRESH:
        await out.to(FEATURE).reply(message, "Уже перечитываю этот чат — секунду…")
        return True
    _INFLIGHT_REFRESH.add(code)
    status_msg = None
    try:
        now = datetime.now(tz)
        dry = None
        if llm is not None and getattr(llm, "available", False):
            status_msg = await out.to(FEATURE).reply(message, "🔍 Перечитываю чат…")
            dry = await sync_project_items(
                store, llm, prof, tz, now=now, dry_run=True, recent_limit=25,
                exclude_msg_id=getattr(message, "message_id", None),
            )
        if dry and dry.get("error"):
            err_txt = "⚠️ Не удалось разобрать переписку (сбой модели) — попробуй ещё раз чуть позже."
            if status_msg is not None and hasattr(status_msg, "edit_text"):
                await status_msg.edit_text(err_txt)
            else:
                await out.to(FEATURE).reply(message, err_txt)
            return True
        if dry and dry.get("dry_run"):
            author = store.person_name(message.from_user.id) or (message.from_user.first_name or "?")
            can_ed = _can_edit(store, message.from_user.id, is_owner, prof)
            built = _build_proposal(
                prof, dry["open_rows"], dry["data"], dry["known_people"],
                can_ed=can_ed, user_id=message.from_user.id, author=author,
                chat_id=message.chat.id, msg_id=message.message_id, ts_iso=now.isoformat(),
                sync_rowid_to=dry["max_rowid"], show_card_after=True, store=store,
            )
            if built is not None:
                proposal, preview = built
                await _send_proposal(store, out, message, proposal, preview, edit_msg=status_msg)
                return True
            if dry["max_rowid"] > dry["last_rowid"]:
                store.kv_set(f"project_live:sync_rowid:{code}", str(dry["max_rowid"]))
        cur_open = pi.ProjectItems(store).list(code, status="open")
        absent = await _detect_absent_members(
            store, prof, cur_open, out=out, bot=getattr(message, "bot", None),
        )
        md, pairs = render_morning_markdown(store, prof, now.date(), tz, absent_members=absent, include_all=True)
        if not md or not pairs:
            empty_txt = f"По {html.escape(projects_mod.display_title(prof))} сейчас открытых дел нет, новых сдвигов не нашёл."
            if status_msg is not None and hasattr(status_msg, "edit_text"):
                await status_msg.edit_text(empty_txt)
            else:
                await out.to(FEATURE).reply(message, empty_txt)
            return True
        if status_msg is not None and hasattr(status_msg, "edit_text"):
            await status_msg.edit_text("Новых сдвигов в чате не нашёл — актуальный разбор ниже:")
        sent = await out.to(FEATURE).send_md(message.chat.id, md)
        mid = getattr(sent, "message_id", None)
        if isinstance(mid, int) and mid > 0:
            store.kv_set(f"project_live:context:{message.chat.id}:{mid}", json.dumps({"project": code, "pairs": pairs}))
        return True
    finally:
        _INFLIGHT_REFRESH.discard(code)
