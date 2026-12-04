"""Режимы функций Сириуса — понятные человеку, с группировкой и откатом.

Режимы:
    off    ⚫ Выключено — не считает и никому не пишет
    dry    🔇 Вхолостую — считает в журнал, людям ничего не шлёт
    owner  👤 Только мне — всё приходит только владельцу на обкатку
    on     🟢 Всем — работает для всей команды
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import re

log = logging.getLogger("sirius.modes")

OFF, DRY, OWNER, ON = "off", "dry", "owner", "on"
MODES = (OFF, DRY, OWNER, ON)

MODE_KEY = "mode:"
PREV_KEY = "mode_prev:"
RECIPIENTS_KEY = "mode_recipients:"

MODE_META: dict[str, dict[str, str]] = {
    OFF:   {"icon": "⚫", "label": "Выключено", "short": "Выкл", "desc": "не работает и никому не пишет"},
    DRY:   {"icon": "🔇", "label": "Вхолостую", "short": "Вхолостую", "desc": "считает только в журнал, людям не пишет"},
    OWNER: {"icon": "👤", "label": "Только мне", "short": "Только мне", "desc": "приходит владельцу на проверку"},
    ON:    {"icon": "🟢", "label": "Всем", "short": "Всем", "desc": "работает для всей команды"},
}

GROUPS: tuple[tuple[str, str], ...] = (
    ("board",  "📋 Доска и отчёты"),
    ("memory", "🧠 Ответы и поиск"),
    ("wiki",   "📚 Вики и граф знаний"),
    ("calls",  "🎙 Созвоны и голос"),
    ("base",   "🔒 Базовые и защита"),
)


@dataclass(frozen=True)
class FeatureSpec:
    key: str
    title: str
    group: str
    default: str
    summary: str
    confirm_on: str = ""
    locked: bool = False


SPECS: tuple[FeatureSpec, ...] = (
    # 📋 Доска и отчёты
    FeatureSpec(
        "morning_post", "Утренний фокус по доске", "board", ON,
        "утренний срез в чат: задачи на сегодня, просрочка и что причесать",
        "Утренний отчёт по доске начнёт выходить в главный чат команды по расписанию.",
    ),
    FeatureSpec(
        "evening_post", "Вечерние итоги дня", "board", ON,
        "вечерняя сводка: закрытые задачи и выжимка решений из чатов",
        "Вечерний пост с итогами дня начнёт выходить в главный чат команды.",
    ),
    FeatureSpec(
        "board_edit", "Правки карточек словами", "board", ON,
        "пакеты правок доски из чата с подтверждением по кнопке",
        "Участники команды смогут менять сроки, ответственных и закрывать задачи через подтверждение кнопкой.",
    ),
    FeatureSpec(
        "board_live", "Локальный кэш доски", "board", ON,
        "обновление снимка доски каждые 10 минут для быстрых ответов",
        "Ответы по доске будут читаться из свежего локального кэша без ожидания API.",
    ),
    FeatureSpec(
        "project_tracker", "Разбор проектных чатов", "board", ON,
        "автосинк дел из переписки, утренний разбор в 09:30 и эскалации кураторам в 11:00",
        "Активные проектные чаты начнут получать утренний разбор дел в 09:30, а кураторы — напоминания в 11:00.",
    ),
    FeatureSpec(
        "reminders", "Напоминания (чаты и личка)", "board", ON,
        "разовые и регулярные напоминания по просьбе с кнопками и тегом адресата",
        "Участники команды смогут ставить разовые и регулярные напоминания в чатах и личке.",
    ),
    # 🧠 Ответы и поиск
    FeatureSpec(
        "fast_answer", "Быстрый разбор и поток ответа", "memory", ON,
        "один шаг подготовки вместо двух и показ ответа по мере генерации",
        "Все ответы команды пойдут через быстрый маршрутизатор с живым появлением текста.",
    ),
    FeatureSpec(
        "answer_sources", "Первоисточники («откуда взял?»)", "memory", ON,
        "показ страниц вики, цитат чата и созвонов репликой на ответ бота",
        "Любой участник команды сможет спросить «откуда ты это взял?» и увидеть источники.",
    ),
    FeatureSpec(
        "semantic_search", "Поиск по смыслу (векторы)", "memory", OFF,
        "локальный векторный поиск без общих слов (требует embed_setup.py)",
        "Поиск начнёт подбирать разделы вики и созвонов по смыслу через локальную модель.",
    ),
    # 📚 Вики и граф знаний
    FeatureSpec(
        "wiki_fill", "Ежедневный разбор чатов в вики", "wiki", ON,
        "вечернее обновление страниц Markdown-вики без потери старого текста",
        "Сириус будет каждый вечер разбирать переписку командных чатов в страницы вики.",
    ),
    FeatureSpec(
        "wiki_graph", "Граф узлов и связей вики", "wiki", ON,
        "автоподдержка узлов (люди, клиенты, проекты, решения) и связей",
        "Страницы вики будут связываться в граф сущностей для точных ответов.",
    ),
    FeatureSpec(
        "wiki_revision", "Ежемесячная ревизия вики", "wiki", OWNER,
        "поиск дублей, битых ссылок и устаревших страниц 1-го числа месяца",
        "Отчёт ежемесячной ревизии вики будет формироваться в штатном режиме.",
    ),
    FeatureSpec(
        "closed_folder", "Закрытая папка владельца", "wiki", ON,
        "хранение непубличных частей созвонов в закрыто/ (видно только владельцу)",
        "Закрытые фрагменты созвонов будут сохраняться в закрытую папку и использоваться только в личке владельца.",
    ),
    # 🎙 Созвоны и голос
    FeatureSpec(
        "voice", "Расшифровка голосовых (Deepgram)", "calls", ON,
        "перевод войсов и кружочков в текст и ответы на голосовые поручения",
        "Сириус будет расшифровывать голосовые сообщения в чатах команды.",
    ),
    FeatureSpec(
        "zoom", "Создание встреч Zoom", "calls", ON,
        "создание Zoom-ссылки по просьбе в чате и вызов нотетейкера",
        "Допущенные участники смогут создавать встречи Zoom прямо из чата.",
    ),
    FeatureSpec(
        "transcript", "Протоколы созвонов (Fireflies)", "calls", ON,
        "сборка протокола созвона с защитой «не для протокола» и кнопками",
        "Сириус будет собирать протоколы созвонов и присылать владельцу на подтверждение.",
    ),
    # 🔒 Базовые и защита (всегда включены)
    FeatureSpec("qa", "Ответы на вопросы в чате и личке", "base", ON, "базовый диалог с командой", locked=True),
    FeatureSpec("help", "Справка /help и /start", "base", ON, "памятки команде и владельцу", locked=True),
    FeatureSpec("guard", "Защита от посторонних и новых чатов", "base", ON, "отказ чужим и запрос владельцу о новых группах", locked=True),
    FeatureSpec("chat_send", "Сообщения в чат по поручению", "base", ON, "отправка от лица Сириуса после кнопки владельца", locked=True),
    FeatureSpec("health", "Самочувствие /health и /chats", "base", ON, "диагностика бота и список чатов", locked=True),
    FeatureSpec("alert", "Алерты владельцу о сбоях", "base", ON, "уведомления о неполадках", locked=True),
    FeatureSpec("signals", "Пульт настройки /signals (/settings)", "base", ON, "управление режимами и допусками", locked=True),
)

SPEC_BY_KEY: dict[str, FeatureSpec] = {s.key: s for s in SPECS}
FEATURES: dict[str, tuple[str, str]] = {s.key: (s.title, s.default) for s in SPECS}
LOCKED: tuple[str, ...] = tuple(s.key for s in SPECS if s.locked)

BUTTON_FEATURES = {
    "act": "board_edit",
    "tr": "transcript",
    "send": "chat_send",
    "mode": "signals",
    "mark": "signals",
    "nchat": "guard",
    "call": "transcript",
    "src": "answer_sources",
    "zo": "zoom",
}


def parse(value: str | None) -> str:
    v = str(value or "").strip().lower()
    if v == "timur":   # обратная совместимость со старым именем режима
        return OWNER
    return v if v in MODES else OFF


def env_key(feature: str) -> str:
    return "MODE_" + re.sub(r"[^A-Za-z0-9]+", "_", feature).upper()


def confirm_text(feature: str, before: str | None = None) -> str | None:
    spec = SPEC_BY_KEY.get(feature)
    if not spec or spec.locked or before == ON or not spec.confirm_on:
        return None
    return f"Включить «{spec.title}» для всей команды?\n\n{spec.confirm_on}"


class Modes:
    """Хранение и переключение режимов поверх таблицы kv в SQLite."""

    def __init__(self, store, owner_id: int):
        self.store = store
        self.owner_id = owner_id
        self.specs = SPEC_BY_KEY
        self.features = FEATURES

    def bootstrap(self, env: dict[str, str] | None = None) -> dict[str, str]:
        env = env or {}
        out: dict[str, str] = {}
        for spec in SPECS:
            if spec.locked:
                self.store.kv_set(MODE_KEY + spec.key, ON)
                out[spec.key] = ON
                continue
            have = self.store.kv_get(MODE_KEY + spec.key)
            if not have:
                raw = env.get(env_key(spec.key))
                mode = parse(raw) if raw is not None else spec.default
                self.store.kv_set(MODE_KEY + spec.key, mode)
            out[spec.key] = self.get(spec.key)
        return out

    def is_fixed(self, feature: str) -> bool:
        spec = self.specs.get(feature)
        return bool(spec and spec.locked)

    def get(self, feature: str) -> str:
        spec = self.specs.get(feature)
        if not spec:
            log.warning("Неизвестная функция %r — режим off", feature)
            return OFF
        if spec.locked:
            return ON
        raw = self.store.kv_get(MODE_KEY + feature)
        return parse(raw) if raw else spec.default

    def prev(self, feature: str) -> str | None:
        raw = self.store.kv_get(PREV_KEY + feature)
        if not raw:
            return None
        val = parse(raw)
        return val if val != self.get(feature) else None

    def set(self, feature: str, mode: str) -> bool:
        mode = parse(mode)
        spec = self.specs.get(feature)
        if not spec or spec.locked or mode not in MODES:
            return False
        current = self.get(feature)
        if current != mode:
            self.store.kv_set(PREV_KEY + feature, current)
        self.store.kv_set(MODE_KEY + feature, mode)
        return True

    def revert(self, feature: str) -> str | None:
        target = self.prev(feature)
        if not target:
            return None
        if self.set(feature, target):
            return target
        return None

    def testing_now(self) -> list[FeatureSpec]:
        return [s for s in SPECS if not s.locked and self.get(s.key) == OWNER]

    def by_group(self, group: str) -> list[tuple[FeatureSpec, str]]:
        return [(s, self.get(s.key)) for s in SPECS if s.group == group]

    def recipients(self, feature: str) -> list[int]:
        out = [self.owner_id] if self.owner_id > 0 else []
        raw = self.store.kv_get(RECIPIENTS_KEY + feature) or ""
        for part in raw.split(","):
            part = part.strip()
            if part.lstrip("-").isdigit():
                uid = int(part)
                if uid not in out:
                    out.append(uid)
        return out

    def noise_share(self, feature: str, days: int = 7) -> tuple[int, int, float | None]:
        counts = self.store.mark_counts(feature, days)
        useful, noise = counts.get("useful", 0), counts.get("noise", 0)
        total = useful + noise
        return useful, noise, (noise / total if total else None)
