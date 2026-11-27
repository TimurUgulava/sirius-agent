"""Конфигурация Сириуса: секреты из `.env`, настройки из `config.env`.

Бот не падает, если на старте ещё не привязаны `OWNER_CHAT_ID`, `TEAM_CHAT_ID`
или не подключены доска задач, Deepgram, Fireflies и Zoom — это позволяет
поднять бота сразу после получения токена @BotFather и донастроить по шагам.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from . import team_profile

PROJECT_DIR = Path(__file__).resolve().parent.parent


def load_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if k.startswith("export "):
            k = k[7:].strip()
        # убираем комментарий в хвосте, если значение не в кавычках
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        else:
            v = v.split(" #")[0].strip()
        out[k] = v
    return out


def save_env_key(path: Path, key: str, value: str) -> None:
    """Обновить или добавить ключ в `.env` / `config.env`, сохранив комментарии."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    replaced = False
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k.startswith("export "):
                k = k[7:].strip()
            if k == key:
                out.append(f"{key}={value}")
                replaced = True
                continue
        out.append(line)
    if not replaced:
        out.append(f"{key}={value}")
    path.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")


def parse_chat_ids(raw: str) -> tuple[int, ...]:
    out = []
    for part in (raw or "").split(","):
        part = part.strip()
        if part and part.lstrip("-").isdigit():
            val = int(part)
            if val != 0:
                out.append(val)
    return tuple(out)


def _int_opt(raw: str | None, default: int = 0) -> int:
    s = (raw or "").strip()
    if s and s.lstrip("-").isdigit():
        return int(s)
    return default


@dataclass(frozen=True)
class Config:
    tg_bot_token: str
    owner_chat_id: int = 0
    team_chat_id: int = 0
    extra_team_chats: tuple[int, ...] = ()

    # LLM (по умолчанию DeepSeek API, поддерживает любой OpenAI-совместимый URL)
    deepseek_key: str | None = None
    llm_base_url: str = "https://api.deepseek.com"
    llm_fast_model: str = "deepseek-chat"
    llm_deep_model: str = "deepseek-reasoner"
    llm_daily_limit: int = 60
    bg_daily_usd_cap: float = 2.0

    # Доска задач: none | yougile | custom
    board_provider: str = "none"
    yougile_base: str = "https://ru.yougile.com/api-v2"
    yougile_key: str | None = None
    yougile_company_id: str | None = None
    yougile_project_id: str | None = None
    yougile_board_id: str | None = None
    yougile_board_mode: str = "single"   # single (по board_id/первой доске) | monthly (по названию месяца)
    board_backlog_columns: tuple[str, ...] = ("бэклог", "беклог", "backlog", "идеи")
    board_done_columns: tuple[str, ...] = ("готово", "done", "выполнено", "закрыто", "завершено")

    # Голос и созвоны
    deepgram_key: str | None = None
    fireflies_key: str | None = None
    fireflies_daily_limit: int = 50
    zoom_account_id: str | None = None
    zoom_client_id: str | None = None
    zoom_secret: str | None = None
    zoom_allowed: tuple[str, ...] = ()

    # Хранилища и пути
    db_path: Path = PROJECT_DIR / "var" / "sirius.sqlite3"
    wiki_dir: Path = PROJECT_DIR.parent / "sirius-wiki"
    timezone: str = "Europe/Moscow"
    dev_mode: bool = False
    mode_env: dict[str, str] = field(default_factory=dict)
    profile: team_profile.TeamProfile = field(default_factory=team_profile.TeamProfile)

    @property
    def paired_owner(self) -> bool:
        return self.owner_chat_id > 0

    @property
    def paired_team(self) -> bool:
        return self.team_chat_id != 0

    @property
    def llm_ready(self) -> bool:
        return bool(self.deepseek_key)

    @property
    def board_ready(self) -> bool:
        p = (self.board_provider or "none").lower()
        if p == "none":
            return False
        if p == "yougile":
            return bool(self.yougile_key and (self.yougile_board_id or self.yougile_project_id))
        return True

    @property
    def voice_ready(self) -> bool:
        return bool(self.deepgram_key)

    @property
    def fireflies_ready(self) -> bool:
        return bool(self.fireflies_key)

    @property
    def zoom_ready(self) -> bool:
        return all((self.zoom_account_id, self.zoom_client_id, self.zoom_secret))


def _split_words(raw: str | None, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return default
    return tuple(x.strip().lower() for x in raw.split(",") if x.strip())


def load(project_dir: Path | None = None, *, require_token: bool = True) -> Config:
    root = project_dir or PROJECT_DIR
    merged: dict[str, str] = {}
    merged.update(load_env_file(root / "config.env"))
    merged.update(load_env_file(root / ".env"))
    for k, v in os.environ.items():
        if v != "":
            merged[k] = v

    prof = team_profile.load(root / "team_profile.json")
    token = merged.get("TELEGRAM_BOT_TOKEN", "").strip()
    if require_token and not token:
        raise RuntimeError(
            "Не задан TELEGRAM_BOT_TOKEN в .env. Создай бота через @BotFather "
            "или запусти онбординг в чате агента."
        )

    wiki_raw = merged.get("WIKI_DIR", "").strip()
    wiki_path = Path(wiki_raw).expanduser() if wiki_raw else (root.parent / "sirius-wiki")
    if not wiki_path.is_absolute():
        wiki_path = (root / wiki_path).resolve()

    db_raw = merged.get("DB_PATH", "").strip()
    db_path = Path(db_raw).expanduser() if db_raw else (root / "var" / "sirius.sqlite3")
    if not db_path.is_absolute():
        db_path = (root / db_path).resolve()

    tz = merged.get("TIMEZONE", "").strip() or prof.timezone or "Europe/Moscow"
    zoom_users = tuple(
        u.strip().lstrip("@").lower()
        for u in (merged.get("ZOOM_ALLOWED") or "").split(",")
        if u.strip()
    )
    if prof.owner_username and prof.owner_username.lstrip("@").lower() not in zoom_users:
        zoom_users = (prof.owner_username.lstrip("@").lower(),) + zoom_users

    mode_env = {k: v for k, v in merged.items() if k.startswith("MODE_")}

    board_provider = (merged.get("BOARD_PROVIDER") or "").strip().lower()
    if not board_provider:
        board_provider = "yougile" if merged.get("YOUGILE_API_KEY") else "none"

    return Config(
        tg_bot_token=token,
        owner_chat_id=_int_opt(merged.get("OWNER_CHAT_ID"), 0),
        team_chat_id=_int_opt(merged.get("TEAM_CHAT_ID"), 0),
        extra_team_chats=parse_chat_ids(merged.get("EXTRA_TEAM_CHATS", "")),
        deepseek_key=merged.get("DEEPSEEK_API_KEY") or None,
        llm_base_url=(merged.get("LLM_BASE_URL") or "https://api.deepseek.com").rstrip("/"),
        llm_fast_model=merged.get("LLM_FAST_MODEL") or "deepseek-chat",
        llm_deep_model=merged.get("LLM_DEEP_MODEL") or "deepseek-reasoner",
        llm_daily_limit=_int_opt(merged.get("LLM_DAILY_LIMIT"), 60),
        bg_daily_usd_cap=float(merged.get("BG_DAILY_USD_CAP") or "2.0"),
        board_provider=board_provider,
        yougile_base=(merged.get("YOUGILE_API_BASE") or "https://ru.yougile.com/api-v2").rstrip("/"),
        yougile_key=merged.get("YOUGILE_API_KEY") or None,
        yougile_company_id=merged.get("YOUGILE_COMPANY_ID") or None,
        yougile_project_id=merged.get("YOUGILE_PROJECT_ID") or None,
        yougile_board_id=merged.get("YOUGILE_BOARD_ID") or None,
        yougile_board_mode=(merged.get("YOUGILE_BOARD_MODE") or "single").strip().lower(),
        board_backlog_columns=_split_words(
            merged.get("BOARD_BACKLOG_COLUMNS"),
            ("бэклог", "беклог", "backlog", "идеи"),
        ),
        board_done_columns=_split_words(
            merged.get("BOARD_DONE_COLUMNS"),
            ("готово", "done", "выполнено", "закрыто", "завершено"),
        ),
        deepgram_key=merged.get("DEEPGRAM_API_KEY") or None,
        fireflies_key=merged.get("FIREFLIES_API_KEY") or None,
        fireflies_daily_limit=_int_opt(merged.get("FIREFLIES_DAILY_LIMIT"), 50),
        zoom_account_id=merged.get("ZOOM_ACCOUNT_ID") or None,
        zoom_client_id=merged.get("ZOOM_CLIENT_ID") or None,
        zoom_secret=merged.get("ZOOM_CLIENT_SECRET") or None,
        zoom_allowed=zoom_users,
        db_path=db_path,
        wiki_dir=wiki_path,
        timezone=tz,
        dev_mode=merged.get("DEV", "").strip() in ("1", "true", "yes"),
        mode_env=mode_env,
        profile=prof,
    )
