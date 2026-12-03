"""Универсальный реестр проектных чатов и их профилей для Sirius Agent.

Хранит в `kv` (`project:profile:<code>`):
- `code`: короткий латинский код проекта;
- `chat_id`, `title`: привязанный чат;
- `mode`: `quiet` (тихий сбор памяти) | `active` (активный разбор дел);
- `curators`: список главных/кураторов проекта, кому бот пишет в личку;
- `owner_copy`: дублировать ли владельцу в личку системные уведомления кураторам (по умолчанию True);
- `board_card_id`, `board_card_code`, `board_card_title`: привязанная карточка с доски задач.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

QUIET = "quiet"
ACTIVE = "active"
MODES = (QUIET, ACTIVE)

_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}
_NOISE_PARTS = {"внут", "внутр", "чат", "проект", "рабочий", "обсуждение"}


def slugify_project(title: str, existing: set[str] | frozenset[str] = ()) -> str:
    raw = (title or "").strip().casefold()
    tokens = [t for t in re.split(r"[^a-zа-яё0-9]+", raw) if t]
    meaningful = [t for t in tokens if t not in _NOISE_PARTS] or tokens
    joined = "-".join(meaningful[:3])
    ascii_chars = []
    for ch in joined:
        if ch in _TRANSLIT:
            ascii_chars.append(_TRANSLIT[ch])
        elif ch.isascii() and (ch.isalnum() or ch == "-"):
            ascii_chars.append(ch)
    base = re.sub(r"-{2,}", "-", "".join(ascii_chars)).strip("-")[:28] or "project"
    used = {c.casefold() for c in existing if c}
    if base not in used:
        return base
    idx = 2
    while f"{base}-{idx}" in used:
        idx += 1
    return f"{base}-{idx}"


def _profile_key(code: str) -> str:
    return f"project:profile:{code.strip().casefold()}"


def _normalize_curators(curators) -> list[str]:
    if not curators:
        return []
    if isinstance(curators, str):
        curators = [curators]
    seen: set[str] = set()
    out: list[str] = []
    for name in curators:
        clean = str(name or "").strip()
        if clean and clean.casefold() not in seen:
            seen.add(clean.casefold())
            out.append(clean)
    return out


def project_profile(store, code: str | None) -> dict | None:
    if not code:
        return None
    raw = store.kv_get(_profile_key(code))
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        data["curators"] = _normalize_curators(data.get("curators"))
        data.setdefault("owner_copy", True)
        return data
    except (TypeError, ValueError):
        return None


def list_projects(store) -> list[dict]:
    with store._lock:
        rows = store.db.execute(
            "SELECT key, value FROM kv WHERE key GLOB 'project:profile:*' ORDER BY key"
        ).fetchall()
    out = []
    for r in rows:
        try:
            data = json.loads(r["value"])
            if isinstance(data, dict) and data.get("code"):
                data["curators"] = _normalize_curators(data.get("curators"))
                data.setdefault("owner_copy", True)
                out.append(data)
        except (TypeError, ValueError):
            continue
    return out


def profile_by_chat(store, chat_id: int) -> dict | None:
    for p in list_projects(store):
        if p.get("chat_id") == int(chat_id):
            return p
    return None


def register_project(store, chat_id: int, title: str, *,
                     code: str | None = None, mode: str = QUIET,
                     curators: list[str] | None = None,
                     owner_copy: bool = True,
                     board_card_id: str | None = None,
                     board_card_code: str | None = None,
                     board_card_title: str | None = None) -> dict:
    if mode not in MODES:
        mode = QUIET
    existing = {p["code"] for p in list_projects(store)}
    prev = profile_by_chat(store, chat_id) or {}
    chosen = (code or prev.get("code") or slugify_project(title, existing)).strip().casefold()
    profile = {
        "code": chosen,
        "title": title or prev.get("title") or str(chat_id),
        "chat_id": int(chat_id),
        "mode": mode,
        "curators": _normalize_curators(curators) if curators is not None else _normalize_curators(prev.get("curators")),
        "owner_copy": bool(owner_copy),
        "board_card_id": board_card_id if board_card_id is not None else prev.get("board_card_id"),
        "board_card_code": board_card_code if board_card_code is not None else prev.get("board_card_code"),
        "board_card_title": board_card_title if board_card_title is not None else prev.get("board_card_title"),
        "updated_ts": datetime.now(timezone.utc).isoformat(),
    }
    store.kv_set(_profile_key(chosen), json.dumps(profile, ensure_ascii=False))
    return profile
