"""Базовый контракт доски задач, универсальная аналитика и разбор быстрых правок."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
import re

from .. import persona


@dataclass
class TaskItem:
    id: str
    short_id: str
    title: str
    column_id: str
    column_title: str
    assignees: list[str] = field(default_factory=list)
    deadline: str | None = None          # YYYY-MM-DD
    completed: bool = False
    completed_date: str | None = None    # YYYY-MM-DD
    description: str = ""
    url: str = ""
    parent_id: str | None = None


@dataclass
class BoardColumn:
    id: str
    title: str
    kind: str = "work"                   # work | backlog | done
    tasks: list[TaskItem] = field(default_factory=list)


@dataclass
class BoardSnapshot:
    provider: str
    board_title: str
    columns: list[BoardColumn] = field(default_factory=list)
    users: dict[str, str] = field(default_factory=dict)  # board_user_id -> display_name

    def all_tasks(self) -> list[TaskItem]:
        return [t for col in self.columns for t in col.tasks]

    def find_task(self, ref: str) -> TaskItem | None:
        want = (ref or "").strip().lower()
        if not want:
            return None
        for t in self.all_tasks():
            if t.id.lower() == want or t.short_id.lower() == want:
                return t
        for t in self.all_tasks():
            if want in t.title.lower():
                return t
        return None


@dataclass
class Bottlenecks:
    due_today: list[TaskItem] = field(default_factory=list)
    overdue: list[tuple[TaskItem, int]] = field(default_factory=list)
    untidy: list[tuple[TaskItem, str]] = field(default_factory=list)
    completed_today: list[TaskItem] = field(default_factory=list)


def classify_column(
    title: str,
    backlog_words: tuple[str, ...] = ("бэклог", "беклог", "backlog", "идеи"),
    done_words: tuple[str, ...] = ("готово", "done", "выполнено", "закрыто", "завершено"),
) -> str:
    low = (title or "").strip().lower()
    if any(w in low for w in done_words):
        return "done"
    if any(w in low for w in backlog_words):
        return "backlog"
    return "work"


def analyze_snapshot(snap: BoardSnapshot, today: date) -> Bottlenecks:
    b = Bottlenecks()
    today_iso = today.isoformat()
    for col in snap.columns:
        for t in col.tasks:
            if t.completed or col.kind == "done":
                if t.completed_date == today_iso:
                    b.completed_today.append(t)
                continue
            if col.kind == "backlog":
                continue
            if t.deadline:
                try:
                    d = date.fromisoformat(t.deadline[:10])
                    if d == today:
                        b.due_today.append(t)
                    elif d < today:
                        b.overdue.append((t, (today - d).days))
                except ValueError:
                    pass
            missing = []
            if not t.assignees:
                missing.append("нет ответственного")
            if not t.deadline:
                missing.append("нет срока")
            if missing:
                b.untidy.append((t, ", ".join(missing)))
    b.overdue.sort(key=lambda x: -x[1])
    return b


def render_morning_post(snap: BoardSnapshot, today: date, greeting: str | None = None) -> tuple[str, list[dict]]:
    """Формирует утренний фокус-пост по людям и возвращает (markdown_text, нумерованные_строки)."""
    b = analyze_snapshot(snap, today)
    head = greeting.strip() if greeting else persona.opener(today)
    lines = [f"**☀️ Фокус дня — {today.strftime('%d.%m.%Y')} ({snap.board_title})**", "", head]
    numbered: list[dict] = []

    seen: set[str] = set()
    by_person: dict[str, list[tuple[TaskItem, str]]] = {}
    unassigned: list[tuple[TaskItem, str]] = []

    def collect(task: TaskItem, note: str) -> None:
        if task.id in seen:
            return
        seen.add(task.id)
        if task.assignees:
            owner = ", ".join(task.assignees)
            by_person.setdefault(owner, []).append((task, note))
        else:
            unassigned.append((task, note))

    for t, days in b.overdue[:15]:
        collect(t, f"==просрочено на {days} дн.== (было {t.deadline})")
    for t in b.due_today:
        collect(t, "==сегодня срок==")
    for t, why in b.untidy[:12]:
        collect(t, why)

    def render_row(task: TaskItem, suffix: str) -> str:
        numbered.append({"n": len(numbered) + 1, "id": task.id, "short_id": task.short_id, "title": task.title})
        extra = f" — {suffix}" if suffix else ""
        return f"{len(numbered)}. **{task.title}**{extra}"

    for owner, items in by_person.items():
        lines += ["", f"__👤 {owner}__"]
        for task, note in items:
            lines.append(render_row(task, note))

    if unassigned:
        lines += ["", "__🧹 Без ответственного__"]
        for task, note in unassigned:
            lines.append(render_row(task, note))

    if not numbered:
        lines += ["", "На сегодня срочных хвостов и просрочки нет — все рабочие карточки в порядке."]
    else:
        lines += [
            "",
            "_Чтобы поправить карточку, ответь на это сообщение: «2 — пятница», «закрой 3», «1 — Имя» или «сними срок у 4»._",
        ]
    lines += ["", persona.closer(today)]
    return "\n".join(lines), numbered


_WEEKDAYS_NEXT = {
    "понедельник": 0, "пн": 0,
    "вторник": 1, "вт": 1,
    "среду": 2, "среда": 2, "ср": 2,
    "четверг": 3, "чт": 3,
    "пятницу": 4, "пятница": 4, "пт": 4,
    "субботу": 5, "сб": 5,
    "воскресенье": 6, "вс": 6,
}


def _parse_human_date(raw: str, today: date) -> str | None:
    s = raw.strip().lower()
    if s == "сегодня":
        return today.isoformat()
    if s == "завтра":
        return (today + timedelta(days=1)).isoformat()
    if s == "послезавтра":
        return (today + timedelta(days=2)).isoformat()
    for word, idx in _WEEKDAYS_NEXT.items():
        if word in s:
            delta = (idx - today.weekday()) % 7 or 7
            return (today + timedelta(days=delta)).isoformat()
    m = re.search(r"\b(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?\b", s)
    if m:
        d, mo = int(m.group(1)), int(m.group(2))
        yr = int(m.group(3)) if m.group(3) else today.year
        try:
            dt = date(yr, mo, d)
            if not m.group(3) and dt < today - timedelta(days=30):
                dt = date(yr + 1, mo, d)
            return dt.isoformat()
        except ValueError:
            return None
    return None


def parse_numbered_reply(text: str, numbered: list[dict], today: date) -> list[dict]:
    """Детерминированный разбор ответа на утренний пост по номерам строк (без LLM)."""
    by_n = {int(item["n"]): item for item in (numbered or [])}
    if not by_n:
        return []
    ops: list[dict] = []
    chunks = [c.strip() for c in re.split(r"[\n;]+", text or "") if c.strip()]
    for chunk in chunks:
        m_close = re.match(r"^(?:закрой|закрыть|готово|выполнено|сделано)\s+(\d{1,2})\b", chunk, re.I)
        if not m_close:
            m_close = re.match(r"^(\d{1,2})\s*[-—–:]?\s*(?:закрой|закрыто|готово|выполнено|сделано)\b", chunk, re.I)
        if m_close:
            item = by_n.get(int(m_close.group(1)))
            if item:
                ops.append({"op": "complete", "task": item["id"], "label": f"Закрыть «{item['title']}»"})
            continue

        m_clear = re.match(r"^сними\s+срок\s+(?:у\s+)?(\d{1,2})\b", chunk, re.I)
        if m_clear:
            item = by_n.get(int(m_clear.group(1)))
            if item:
                ops.append({"op": "clear_deadline", "task": item["id"], "label": f"Снять срок у «{item['title']}»"})
            continue

        m_num = re.match(r"^(\d{1,2})\s*[-—–:]\s*(.+)$", chunk)
        if m_num:
            item = by_n.get(int(m_num.group(1)))
            rest = m_num.group(2).strip()
            if not item:
                continue
            dt = _parse_human_date(rest, today)
            if dt:
                ops.append({"op": "set_deadline", "task": item["id"], "value": dt, "label": f"Срок «{item['title']}» → {dt}"})
            elif len(rest.split()) <= 3:
                ops.append({"op": "assign", "task": item["id"], "value": rest, "label": f"Ответственный «{item['title']}» → {rest}"})
    return ops


_WHOLE_BOARD_RE = re.compile(
    r"вс[яюе]\s+доск|по\s+всей\s+доске|доск\w*\s+целиком|"
    r"что\s+(?:у\s+нас\s+)?(?:на|по)\s+доске\s*\??$|что\s+горит|узк\w+\s+мест|"
    r"просроч|общ\w+\s+картин|как\s+(?:у\s+нас\s+)?дела\s+(?:на|по)\s+доске|"
    r"срез\s+(?:ситуац|по\s+доск|доск)|ситуаци\w*\s+(?:на|по)\s+доск|"
    r"сводк\w*\s+(?:на|по)\s+доск|что\s+происходит|"
    r"без\s+(?:ответственн|хозяин|срок)|нет\s+(?:ответственн|хозяин|срок)|"
    r"сколько\s+(?:всего\s+)?(?:карточек|целей|задач)",
    re.I,
)
_FILTER_STOP = (
    "цел", "задач", "карточ", "доск", "недел", "хозя", "срок", "колонк",
    "бэклог", "беклог", "сегодн", "завтр", "работ", "сделат", "какие", "какой",
    "котор", "сейчас", "план", "месяц", "делат", "нужн", "можно", "сделан",
    "открыт", "закрыт", "горит", "просроч", "статус", "что", "кто", "когда",
    "клиент", "компани", "проект",
    "январ", "феврал", "март", "апрел", "июн", "июл", "август",
    "сентябр", "октябр", "ноябр", "декабр",
)


class BoardAdapter(ABC):
    provider_name: str = "none"

    @abstractmethod
    def is_configured(self) -> bool:
        ...

    @abstractmethod
    def test_connection(self) -> dict:
        ...

    @abstractmethod
    def load_snapshot(self, today: date) -> BoardSnapshot:
        ...

    @abstractmethod
    def apply_action(self, action: dict, actor: str) -> str:
        ...

    def serialize_snapshot(self, snap: BoardSnapshot) -> dict:
        return asdict(snap)

    def deserialize_snapshot(self, data: dict) -> BoardSnapshot | None:
        try:
            cols = []
            for c in data.get("columns") or []:
                tasks = [TaskItem(**t) for t in (c.get("tasks") or [])]
                cols.append(BoardColumn(id=c["id"], title=c["title"], kind=c.get("kind", "work"), tasks=tasks))
            return BoardSnapshot(
                provider=data.get("provider", self.provider_name),
                board_title=data.get("board_title", "Доска"),
                columns=cols,
                users=data.get("users") or {},
            )
        except (KeyError, TypeError):
            return None

    def format_context(self, snap: BoardSnapshot, today: date,
                       *, query: str = "", terms: list[str] | None = None) -> str:
        """Компактное текстовое представление доски для промпта модели.

        До 100 карточек (и всегда на обзорных вопросах вроде «что горит», «срез ситуации»,
        «без ответственного») отдаём доску целиком: так не теряются нужные карточки и
        стабильно работает prefix-кэш LLM.
        """
        raw_words = [w.lower() for w in (terms or []) if len(w) >= 3]
        words = [w for w in raw_words if not any(w.startswith(s) for s in _FILTER_STOP)]
        lines = [f"Доска: «{snap.board_title}» (провайдер: {snap.provider})"]
        total_tasks = sum(len(c.tasks) for c in snap.columns)
        whole_board = bool(query and _WHOLE_BOARD_RE.search(query))
        filter_needed = total_tasks > 100 and bool(words) and not whole_board

        for col in snap.columns:
            if col.kind == "done":
                continue
            visible = col.tasks
            if filter_needed:
                matched = [
                    t for t in col.tasks
                    if any(w in (t.title + " " + " ".join(t.assignees)).lower() for w in words)
                ]
                if matched:
                    visible = matched
                elif col.kind == "backlog":
                    continue
                else:
                    visible = col.tasks[:8]
            lines.append(f"\n[{col.title}] ({col.kind}, карточек: {len(col.tasks)})")
            cap = 30 if filter_needed else 60
            for t in visible[:cap]:
                who = ", ".join(t.assignees) if t.assignees else "без ответственного"
                due = f", срок {t.deadline}" if t.deadline else ""
                done = " [ЗАКРЫТА]" if t.completed else ""
                lines.append(f"- ({t.short_id}) {t.title} — {who}{due}{done}")
        return "\n".join(lines)
