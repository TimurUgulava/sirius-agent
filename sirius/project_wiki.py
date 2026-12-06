"""Закрытые мини-вики для активных проектов (`проекты/<код>/` в локальной Obsidian-вики).

Для каждого активного проекта поддерживает компактный набор живых страниц:
- `index.md` — паспорт и каталог страниц блока (ссылки только внутри блока);
- `карточка-проекта.md` — паспорт проекта, кураторы, роли и привязанная карточка доски;
- `открытые-дела.md` — актуальные открытые и последние закрытые дела;
- `решения-и-история.md` — инкрементальная выжимка решений, договорённостей,
  рабочих материалов и хроники из переписки проектного чата;
- `log.md` — журнал обновлений блока.

Гарантии:
- Закрытые папки `проекты/<код>/` не попадают в общий `index.md` и общий поиск вики.
- Все ручные правки владельца в Obsidian вне маркеров `<!-- sirius:... -->` сохраняются.
- Секреты, пароли, токены, телефоны, e-mail и приватные `t.me`/`tg://` ссылки вырезаются.
- Ссылки за стену проекта (`[[проекты/<другой-код>/...]]`, `[[закрыто/...]]`) удаляются.
- Git-коммит затрагивает строго файлы внутри `проекты/<код>/`.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import subprocess
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit
from zoneinfo import ZoneInfo

from . import project_items as pi_mod, project_live, projects as projects_mod, wiki as wiki_mod

log = logging.getLogger("sirius.project_wiki")

INDEX = "index.md"
CARD = "карточка-проекта.md"
ITEMS = "открытые-дела.md"
DECISIONS = "решения-и-история.md"
JOURNAL = "log.md"
MANAGED_PAGES = (CARD, ITEMS, DECISIONS, INDEX, JOURNAL)

BATCH_MSG_LIMIT = 80
MAX_BATCHES_PER_RUN = 4
BATCH_CHAR_BUDGET = 24_000
PENDING_VOICE_GRACE_MINUTES = 60
MAX_CHRONICLE_ENTRIES = 50
MAX_SUMMARY_ITEMS = 12
MAX_MATERIAL_ITEMS = 15
MAX_QUESTION_ITEMS = 10

_STATUS_RU = {
    "open": "открыто",
    "closed": "закрыто",
    "removed": "снято",
}

_GUARD = re.compile(
    r"(?i)\b(?:client[\s_-]*secret|api[\s_-]*key|(?:access[\s_-]*|refresh[\s_-]*)?token|"
    r"password|passwd|парол[ьяею]|токен(?:а|ы)?|bearer|private[\s_-]*key|"
    r"ssh[\s_-]*key|логин(?:а|ы)?|паспорт\w*|снилс|"
    r"project\s*:\s*[\w-]+|(?:телефон|мобильный|e-?mail|почта)\s*[:=]|"
    r"granted_by|tg_user_id)\b"
)
_OPAQUE = re.compile(r"(?<![A-Za-z0-9_/-])[A-Za-z0-9_+/-]{28,}={0,2}(?![A-Za-z0-9_/-])")
_EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[a-zа-я]{2,}", re.I)
_PHONE = re.compile(r"(?<!\w)(?:\+?[78][ ()-]*)?(?:\(?\d{3}\)?[ -]*)\d{3}[ -]*\d{2}[ -]*\d{2}(?!\w)")
_HANDLE = re.compile(r"(?<!\w)@[a-zA-Z][a-zA-Z0-9_]{4,}\b")
_URL = re.compile(r'https?://[^\s<>\[\]()"\x00-\x1f]+', re.I)
_GOOGLE_RESOURCE = re.compile(
    r"https://docs\.google\.com/(?:document|spreadsheets|presentation)/d/"
    r"[A-Za-z0-9_-]{10,128}(?:/(?:edit|view|preview|present))?"
    r"(?:\?usp=sharing)?(?:#gid=\d{1,20})?"
)
_NONWEB = re.compile(r"(?i)\b(?:file|obsidian|tg|ssh|ftp|smb|data|javascript):\S+")
_HTML = re.compile(r"<[^>\n]+>")
_URL_KEY = re.compile(r"key|auth|sig|credential|^x-amz", re.I)
_WIKI_LINK = re.compile(r"\[\[([^\]]+)\]\]")

_DECISIONS_PROMPT = """Ты ведёшь закрытую мини-вики проекта «{title}» для долговременной памяти ассистента команды.
Ниже — текущая сводка проекта, роли участников и новые сообщения проектного чата.

Сегодня: {today}.
Кураторы проекта: {curators}.
Участники проекта: {people}.
{roles_block}
ТЕКУЩАЯ СВОДКА ПРОЕКТА (JSON):
{current_state}

НОВЫЕ СООБЩЕНИЯ ЧАТА (хронология):
{messages}

Обнови структурированную память проекта и верни СТРОГО JSON (без текста вне JSON):
{{
  "summary": [
    "короткий ключевой факт, договорённость, цель, метрика или текущее состояние проекта (до 220 символов)"
  ],
  "materials": [
    {{
      "title": "название документа, таблицы, презентации, дашборда или ссылки",
      "url": "https://... или null",
      "note": "зачем этот материал / кто принёс (до 160 символов)"
    }}
  ],
  "questions": [
    "важный открытый вопрос, риск или неподтверждённый момент без ответа (до 180 символов)"
  ],
  "new_chronicle": [
    {{
      "date": "YYYY-MM-DD",
      "title": "короткая суть решения или события (до 100 символов)",
      "detail": "что именно решили/сделали/изменилось (до 240 символов, строго в правильном времени глагола)",
      "who": "кто участвовал (имена)"
    }}
  ]
}}

ЖЁСТКИЕ ПРАВИЛА:
1. Пиши ТОЛЬКО подтверждённые факты из текущей сводки и новых сообщений. Ничего не выдумывай.
2. ХРОНОЛОГИЯ И ВРЕМЯ ГЛАГОЛОВ: не превращай планы и намерения («отправлю», «посмотрим») в свершившийся факт.
3. БЕЗ СЕКРЕТОВ: не включай пароли, логины, токены, API-ключи, телефоны, e-mail, @username и ссылки t.me / tg://.
   Безопасные ссылки на документы (Google Docs / Sheets / публичные https-страницы) сохраняй в `materials`.
4. БЕЗ МУСОРА: пропускай приветствия, благодарности и болтовню. В `summary`, `materials`, `questions` верни ПОЛНЫЙ актуальный список, в `new_chronicle` — только новые события."""


def _slug_code(code: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "-", (code or "").strip().lower()).strip("-")


def block_folder(code: str) -> str:
    slug = _slug_code(code)
    if not slug:
        raise ValueError(f"некорректный код проекта: {code}")
    return f"{wiki_mod.PROJECT_BLOCKS_FOLDER}/{slug}"


def _sync_rowid_key(code: str) -> str:
    return f"project_wiki:sync_rowid:{code.strip().casefold()}"


def _state_key(code: str) -> str:
    return f"project_wiki:state:{code.strip().casefold()}"


def _safe_url(url: str) -> bool:
    u = (url or "").rstrip(".,!?;:)")
    if _GOOGLE_RESOURCE.fullmatch(u):
        return True
    try:
        parts = urlsplit(u)
        host = parts.hostname
        if (parts.scheme != "https" or not host or parts.username or parts.password
                or parts.port not in (None, 443) or not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", host)
                or host.endswith((".local", ".internal", ".localhost", ".test", ".invalid"))
                or host in {"t.me", "telegram.me"} or host.endswith((".t.me", ".telegram.me"))):
            return False
        decoded = unquote(parts.path + "#" + parts.fragment)
        if _GUARD.search(decoded) or _EMAIL.search(decoded) or _PHONE.search(decoded):
            return False
        return not any(
            _GUARD.search(k) or _URL_KEY.search(k) or _GUARD.search(v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
        )
    except ValueError:
        return False


def sanitize_line(text: str, *, by_username: dict[str, str] | None = None) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    if by_username:
        raw = project_live._resolve_mentions(raw, by_username)
    if _GUARD.search(raw):
        return ""

    placeholders: dict[str, str] = {}

    def _hold_url(m: re.Match) -> str:
        url = m.group(0)
        trimmed = url.rstrip(".,!?;:)")
        tail = url[len(trimmed):]
        if _safe_url(trimmed):
            tok = f"__SAFEURL_{len(placeholders)}__"
            placeholders[tok] = trimmed
            return tok + tail
        return "[ссылка скрыта]" + tail

    cleaned = _URL.sub(_hold_url, raw)
    cleaned = _NONWEB.sub("[ссылка скрыта]", cleaned)
    cleaned = _EMAIL.sub("[контакт скрыт]", cleaned)
    cleaned = _PHONE.sub("[контакт скрыт]", cleaned)
    cleaned = _HANDLE.sub("[упоминание]", cleaned)
    cleaned = _HTML.sub("", cleaned)

    def _mask_opaque(m: re.Match) -> str:
        val = m.group(0)
        if val.startswith("__SAFEURL_") and val.endswith("__"):
            return val
        if len(set(val)) >= 12 and any(c.isalpha() for c in val) and any(c.isdigit() for c in val):
            return "[скрыто]"
        return val

    cleaned = _OPAQUE.sub(_mask_opaque, cleaned)
    for tok, url in placeholders.items():
        cleaned = cleaned.replace(tok, url)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def sanitize_block(text: str, *, by_username: dict[str, str] | None = None,
                   max_chars: int = 8000) -> str:
    out: list[str] = []
    hide_next = False
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            if out and out[-1] != "":
                out.append("")
            hide_next = False
            continue
        if hide_next:
            hide_next = False
            continue
        if _GUARD.search(stripped):
            hide_next = stripped.endswith(":")
            continue
        clean = sanitize_line(stripped, by_username=by_username)
        if clean:
            out.append(clean)
    joined = re.sub(r"\n{3,}", "\n\n", "\n".join(out).strip())
    if len(joined) > max_chars:
        joined = joined[:max_chars].rstrip() + "\n…"
    return joined


def strip_wall_links(folder: str, body: str) -> str:
    """Убрать ссылки за стену проекта: в `закрыто/` или в чужой `проекты/<другой-код>/`."""
    own_prefix = folder.lower().rstrip("/") + "/"

    def _repl(m: re.Match) -> str:
        raw = m.group(1)
        target = raw.split("|", 1)[0].split("#", 1)[0].strip().replace("\\", "/").lstrip("/").lower()
        if not target or target.startswith("http"):
            return m.group(0)
        if target.startswith(wiki_mod.CLOSED_FOLDER + "/"):
            return ""
        parts = [p for p in target.split("/") if p]
        if len(parts) >= 2 and parts[0] == wiki_mod.PROJECT_BLOCKS_FOLDER:
            if not (target.startswith(own_prefix) or target == folder.lower()):
                return ""
        return m.group(0)

    return _WIKI_LINK.sub(_repl, body or "")


def _safe_path(root: Path, rel: str) -> Path:
    path = root
    for part in Path(rel).parts:
        if part in ("", ".", ".."):
            raise ValueError(f"небезопасный путь: {rel}")
        path = path / part
        if path.is_symlink():
            raise ValueError(f"символическая ссылка в закрытом блоке: {rel}")
    return path


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = (path.stat().st_mode & 0o777) if path.exists() else 0o644
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(text)
            stream.flush()
            tmp.chmod(mode)
            tmp.replace(path)
        finally:
            if tmp.exists():
                tmp.unlink()


def _different(old: str, new: str) -> bool:
    strip = lambda s: re.sub(r"^updated: .*\n", "", s or "", count=1, flags=re.M)
    return strip(old) != strip(new)


def _managed_span(text: str, name: str) -> tuple[int, int] | None:
    begin, end = f"<!-- sirius:{name} -->", f"<!-- /sirius:{name} -->"
    if begin not in text and end not in text:
        return None
    if text.count(begin) != 1 or text.count(end) != 1 or text.index(begin) > text.index(end):
        raise ValueError(f"служебный блок {name} повреждён")
    return text.index(begin), text.index(end) + len(end)


def _managed_block(name: str, lines: list[str]) -> str:
    content = [ln for ln in lines if ln is not None] or ["_пока пусто_"]
    return "\n".join([f"<!-- sirius:{name} -->", *content, f"<!-- /sirius:{name} -->"])


def _replace_managed(text: str, section_heading: str, name: str, lines: list[str]) -> str:
    block = _managed_block(name, lines)
    span = _managed_span(text, name)
    if span is not None:
        return text[:span[0]] + block + text[span[1]:]
    m = re.search(rf"^{re.escape(section_heading)}[ \t]*$", text, flags=re.M)
    if m:
        pos = m.end()
        return text[:pos] + "\n\n" + block + text[pos:]
    return text.rstrip() + f"\n\n{section_heading}\n\n{block}\n"


def _set_updated(text: str, today: str) -> str:
    if text.startswith("---\n"):
        if re.search(r"^updated:.*$", text, flags=re.M):
            return re.sub(r"^updated:.*$", f"updated: {today}", text, count=1, flags=re.M)
        return text.replace("---\n", f"---\nupdated: {today}\n", 1)
    return f"---\nupdated: {today}\n---\n\n{text}"


def extract_manual_notes(page_text: str) -> str:
    """Вернуть только ручные авторские заметки вне managed-блоков `<!-- sirius:... -->`."""
    if not page_text:
        return ""
    body = re.sub(r"\A---\s*\n.*?\n---\s*\n", "", page_text, count=1, flags=re.S)
    body = re.sub(r"<!--\s*sirius:[\w-]+\s*-->[\s\S]*?<!--\s*/sirius:[\w-]+\s*-->", "", body)
    skip_headings = {
        "## Паспорт и роли", "## Открытые", "## Закрытые и снятые", "## Заметки команды",
        "## Заметки", "## Ключевые факты и договорённости", "## Рабочие материалы и ссылки",
        "## Открытые вопросы", "## Хроника решений и событий", "## Авторские заметки",
    }
    keep: list[str] = []
    for ln in body.splitlines():
        s = ln.strip()
        if (not s or s.startswith("# ") or s == "_пока пусто_" or s in skip_headings
                or s.startswith("См. также [[") or s.startswith("Сириус обновляет ")):
            continue
        if s.startswith("<!--") and s.endswith("-->"):
            continue
        keep.append(s)
    return "\n".join(keep).strip()


# ---------- рендер 5 страниц блока ----------

def _render_card_page(old: str | None, *, store, prof: dict, folder: str, today: str,
                      by_username: dict[str, str]) -> str:
    code = prof["code"]
    title = projects_mod.display_title(prof)
    base = old or (
        f"---\ntype: карточка-проекта\nupdated: {today}\n---\n\n"
        f"# Карточка проекта — {title}\n\n"
        f"Сириус обновляет блоки ниже автоматически; заметки вне маркеров сохраняются.\n\n"
        f"## Паспорт и роли\n\n"
        f"<!-- sirius:project-meta -->\n_пока пусто_\n<!-- /sirius:project-meta -->\n\n"
        f"## Заметки команды\n\n"
        f"См. также [[{folder}/открытые-дела]] и [[{folder}/решения-и-история]].\n"
    )
    curators = ", ".join(prof.get("curators") or []) or "не назначены"
    meta = [
        f"- **Проект:** {sanitize_line(title, by_username=by_username)}",
        f"- **Код блока:** `{code}`",
        f"- **Кураторы:** {sanitize_line(curators, by_username=by_username)}",
        f"- **Режим трекера:** {'активный разбор дел' if prof.get('mode') == projects_mod.ACTIVE else 'тихий сбор памяти'}",
    ]
    if prof.get("board_card_code") or prof.get("board_card_title"):
        lbl = f"{prof.get('board_card_code') or ''} {prof.get('board_card_title') or ''}".strip()
        meta.append(f"- **Карточка доски:** {sanitize_line(lbl, by_username=by_username)}")
    roles = projects_mod.get_project_roles(store, code)
    if roles:
        meta.append("")
        meta.append("### Роли в проекте")
        meta.extend(sanitize_block(roles, by_username=by_username, max_chars=2000).splitlines())

    updated = _replace_managed(base, "## Паспорт и роли", "project-meta", meta)
    if old is None or _different(old, updated):
        updated = _set_updated(updated, today)
    return updated.rstrip() + "\n"


def _render_items_page(old: str | None, *, store, prof: dict, folder: str, today: str,
                       by_username: dict[str, str]) -> str:
    code = prof["code"]
    title = projects_mod.display_title(prof)
    base = old or (
        f"---\ntype: дела-проекта\nupdated: {today}\n---\n\n"
        f"# Открытые дела — {title}\n\n"
        f"## Открытые\n\n"
        f"<!-- sirius:open-items -->\n_пока пусто_\n<!-- /sirius:open-items -->\n\n"
        f"## Закрытые и снятые\n\n"
        f"<!-- sirius:closed-items -->\n_пока пусто_\n<!-- /sirius:closed-items -->\n\n"
        f"## Заметки\n\n"
        f"См. также [[{folder}/решения-и-история]] и [[{folder}/карточка-проекта]].\n"
    )
    rows = pi_mod.ProjectItems(store).list(code, status=None)
    open_rows = [r for r in rows if r.get("status") == "open"]
    closed_rows = [r for r in rows if r.get("status") != "open"]
    closed_rows.sort(
        key=lambda r: (str(r.get("last_movement") or r.get("opened_on") or ""), int(r.get("id") or 0)),
        reverse=True,
    )

    open_lines: list[str] = []
    for r in open_rows:
        t = sanitize_line(r.get("title") or "", by_username=by_username) or "Дело без названия"
        parts = [f"№{r['id']} · {t}"]
        if r.get("owner"):
            parts.append(f"ведёт {sanitize_line(r['owner'], by_username=by_username)}")
        if r.get("due"):
            parts.append(f"срок {r['due']}")
        if r.get("waiting_for"):
            parts.append(f"ждём: {sanitize_line(r['waiting_for'], by_username=by_username)}")
        open_lines.append("- " + " · ".join(parts))
        details = str(r.get("details") or "").strip()
        if details:
            dlines = [sanitize_line(ln, by_username=by_username) for ln in details.splitlines()]
            for dln in [x for x in dlines if x][-3:]:
                open_lines.append(f"  - {dln[:260]}")
    if not open_lines:
        open_lines = ["_открытых дел нет_"]

    closed_lines: list[str] = []
    for r in closed_rows[:30]:
        t = sanitize_line(r.get("title") or "", by_username=by_username) or "Дело без названия"
        st = _STATUS_RU.get(str(r.get("status") or ""), str(r.get("status") or "закрыто"))
        when = str(r.get("last_movement") or r.get("opened_on") or "")[:10]
        parts = [f"№{r['id']} · {t}", st]
        if when:
            parts.append(when)
        reason = sanitize_line(r.get("reason") or "", by_username=by_username)
        if reason:
            parts.append(reason[:160])
        closed_lines.append("- " + " · ".join(parts))
    if not closed_lines:
        closed_lines = ["_закрытых дел пока нет_"]

    updated = _replace_managed(base, "## Открытые", "open-items", open_lines)
    updated = _replace_managed(updated, "## Закрытые и снятые", "closed-items", closed_lines)
    if old is None or _different(old, updated):
        updated = _set_updated(updated, today)
    return updated.rstrip() + "\n"


def _load_state(store, code: str) -> dict:
    raw = store.kv_get(_state_key(code))
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return {
                    "summary": list(data.get("summary") or []),
                    "materials": list(data.get("materials") or []),
                    "questions": list(data.get("questions") or []),
                    "chronicle": list(data.get("chronicle") or []),
                }
        except (TypeError, ValueError):
            pass
    return {"summary": [], "materials": [], "questions": [], "chronicle": []}


def _merge_state(prev: dict, parsed: dict, *, by_username: dict[str, str]) -> dict:
    def _clean_list(raw_list, limit: int, fallback: list[str]) -> list[str]:
        if not isinstance(raw_list, list):
            return fallback[:limit]
        out: list[str] = []
        seen: set[str] = set()
        for item in raw_list:
            clean = sanitize_line(str(item or ""), by_username=by_username)[:260]
            k = clean.casefold()
            if clean and k not in seen:
                seen.add(k)
                out.append(clean)
            if len(out) >= limit:
                break
        return out

    summary = _clean_list(parsed.get("summary"), MAX_SUMMARY_ITEMS, prev.get("summary") or [])
    questions = _clean_list(parsed.get("questions"), MAX_QUESTION_ITEMS, prev.get("questions") or [])

    materials: list[dict] = []
    if isinstance(parsed.get("materials"), list):
        seen_m: set[str] = set()
        for m in parsed["materials"]:
            if not isinstance(m, dict):
                continue
            mt = sanitize_line(str(m.get("title") or ""), by_username=by_username)[:140]
            mu_raw = str(m.get("url") or "").strip()
            mu = mu_raw if (mu_raw and _safe_url(mu_raw)) else ""
            mn = sanitize_line(str(m.get("note") or ""), by_username=by_username)[:200]
            if not mt and not mu:
                continue
            k = (mu or mt).casefold()
            if k in seen_m:
                continue
            seen_m.add(k)
            materials.append({"title": mt or mu, "url": mu, "note": mn})
            if len(materials) >= MAX_MATERIAL_ITEMS:
                break
    else:
        materials = list(prev.get("materials") or [])[:MAX_MATERIAL_ITEMS]

    chronicle: list[dict] = []
    seen_c: set[tuple[str, str]] = set()
    incoming = parsed.get("new_chronicle") if isinstance(parsed.get("new_chronicle"), list) else []
    for e in list(incoming) + list(prev.get("chronicle") or []):
        if not isinstance(e, dict):
            continue
        dt = str(e.get("date") or "").strip()[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", dt):
            dt = ""
        et = sanitize_line(str(e.get("title") or ""), by_username=by_username)[:120]
        ed = sanitize_line(str(e.get("detail") or ""), by_username=by_username)[:280]
        ew = sanitize_line(str(e.get("who") or ""), by_username=by_username)[:80]
        if not et and not ed:
            continue
        k = (dt, (et or ed).casefold()[:60])
        if k in seen_c:
            continue
        seen_c.add(k)
        chronicle.append({"date": dt, "title": et, "detail": ed, "who": ew})
    chronicle.sort(key=lambda x: x.get("date") or "", reverse=True)
    return {
        "summary": summary,
        "materials": materials,
        "questions": questions,
        "chronicle": chronicle[:MAX_CHRONICLE_ENTRIES],
    }


def _render_decisions_page(old: str | None, *, prof: dict, folder: str, today: str, state: dict) -> str:
    title = projects_mod.display_title(prof)
    base = old or (
        f"---\ntype: решения-и-история\nupdated: {today}\n---\n\n"
        f"# Решения и история — {title}\n\n"
        f"## Ключевые факты и договорённости\n\n"
        f"<!-- sirius:project-summary -->\n_пока пусто_\n<!-- /sirius:project-summary -->\n\n"
        f"## Рабочие материалы и ссылки\n\n"
        f"<!-- sirius:project-materials -->\n_пока пусто_\n<!-- /sirius:project-materials -->\n\n"
        f"## Открытые вопросы\n\n"
        f"<!-- sirius:project-questions -->\n_пока пусто_\n<!-- /sirius:project-questions -->\n\n"
        f"## Хроника решений и событий\n\n"
        f"<!-- sirius:project-chronicle -->\n_пока пусто_\n<!-- /sirius:project-chronicle -->\n\n"
        f"## Авторские заметки\n\n"
        f"См. также [[{folder}/карточка-проекта]] и [[{folder}/открытые-дела]].\n"
    )
    summary_lines = [f"- {s}" for s in (state.get("summary") or [])] or ["_пока нет зафиксированных договорённостей_"]
    mat_lines: list[str] = []
    for m in state.get("materials") or []:
        m_title = m.get("title") or "Материал"
        m_url = m.get("url") or ""
        m_note = m.get("note") or ""
        head = f"[{m_title}]({m_url})" if m_url else m_title
        mat_lines.append(f"- {head}" + (f" — {m_note}" if m_note else ""))
    if not mat_lines:
        mat_lines = ["_рабочие ссылки и материалы пока не зафиксированы_"]
    q_lines = [f"- {q}" for q in (state.get("questions") or [])] or ["_открытых вопросов нет_"]
    chr_lines: list[str] = []
    for e in state.get("chronicle") or []:
        dt, et, ed, ew = e.get("date") or "", e.get("title") or "", e.get("detail") or "", e.get("who") or ""
        head = f"**{dt}**" if dt else ""
        if et:
            head = f"{head} · **{et}**" if head else f"**{et}**"
        tail = f"{ed} ({ew})" if (ed and ew) else (ed or (f"({ew})" if ew else ""))
        chr_lines.append(f"- {head}: {tail}" if (head and tail) else f"- {head or tail}")
    if not chr_lines:
        chr_lines = ["_хроника пока пуста_"]

    updated = _replace_managed(base, "## Ключевые факты и договорённости", "project-summary", summary_lines)
    updated = _replace_managed(updated, "## Рабочие материалы и ссылки", "project-materials", mat_lines)
    updated = _replace_managed(updated, "## Открытые вопросы", "project-questions", q_lines)
    updated = _replace_managed(updated, "## Хроника решений и событий", "project-chronicle", chr_lines)
    if old is None or _different(old, updated):
        updated = _set_updated(updated, today)
    return updated.rstrip() + "\n"


def _render_index_page(old: str | None, *, root: Path, folder: str, title: str) -> str:
    base = old or (
        f"# {title} — каталог блока\n\n"
        f"Закрытая мини-вики проекта. Сириус читает этот блок как долговременную память проекта.\n\n"
        f"<!-- sirius:page-index -->\n_пока пусто_\n<!-- /sirius:page-index -->\n"
        f"- [[{folder}/log]] — журнал блока\n"
    )
    folder_dir = _safe_path(root, folder)
    entries: list[tuple[str, str, str]] = []
    if folder_dir.is_dir():
        for md in sorted(folder_dir.rglob("*.md")):
            if md.is_symlink() or not md.is_file() or md.name.lower() in ("index.md", "log.md"):
                continue
            rel = md.relative_to(root).as_posix()
            body = md.read_text(encoding="utf-8")
            m_up = re.search(r"(?m)^updated:\s*(\S+)", body)
            upd = m_up.group(1) if m_up else ""
            m_t = re.search(r"(?m)^#\s+(.+)$", body)
            ptitle = m_t.group(1).strip() if m_t else rel[:-3]
            entries.append((upd, rel, ptitle))
    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    lines = [f"- [[{rel[:-3]}]] — {ptitle} · upd {upd}" for upd, rel, ptitle in entries] or ["_пока пусто_"]
    return _replace_managed(base, f"# {title} — каталог блока", "page-index", lines).rstrip() + "\n"


def _render_log_page(old: str | None, *, title: str, today: str, summary_line: str) -> str:
    base = old or f"# {title} — журнал блока\n"
    entry = f"- {today} · {summary_line}"
    if entry in base:
        return base.rstrip() + "\n"
    return base.rstrip() + "\n" + entry + "\n"


# ---------- инкрементальное чтение чата ----------

def _fetch_chat_batch(store, chat_id: int, last_rowid: int, local_now: datetime) -> tuple[list[dict], int]:
    with store._lock:
        rows = store.db.execute(
            "SELECT rowid, msg_id, ts, user_id, user, username, text, kind, reply_to_msg_id "
            "FROM messages WHERE chat_id=? AND rowid>? ORDER BY rowid ASC LIMIT ?",
            (int(chat_id), int(last_rowid), BATCH_MSG_LIMIT),
        ).fetchall()
    raw_rows = [dict(r) for r in rows]
    if not raw_rows:
        return [], last_rowid
    grace_edge = (local_now - timedelta(minutes=PENDING_VOICE_GRACE_MINUTES)).astimezone(timezone.utc)
    pending_rowid = None
    for r in raw_rows:
        if r.get("kind") in ("voice", "video_note") and not (r.get("text") or "").strip():
            try:
                ts = datetime.fromisoformat(str(r.get("ts") or "")).astimezone(timezone.utc)
            except Exception:
                ts = local_now.astimezone(timezone.utc)
            if ts >= grace_edge:
                pending_rowid = r["rowid"]
                break
    eligible = [r for r in raw_rows if pending_rowid is None or r["rowid"] < pending_rowid]
    max_rowid = max((r["rowid"] for r in eligible), default=last_rowid)
    human = [
        r for r in eligible
        if r.get("kind") in ("text", "voice", "video_note")
        and (r.get("user") or "").strip().casefold() != "сириус"
        and (r.get("text") or "").strip()
    ]
    return human, max_rowid


async def _sync_decisions_from_chat(store, llm, prof: dict, tz, local_now: datetime,
                                    known_people: list[str], by_uid: dict[int, str],
                                    by_username: dict[str, str]) -> dict:
    code = prof["code"]
    chat_id = prof.get("chat_id")
    state = _load_state(store, code)
    if llm is None or not getattr(llm, "available", False) or not isinstance(chat_id, int) or chat_id >= 0:
        return state

    key = _sync_rowid_key(code)
    raw_last = store.kv_get(key)
    last_rowid = int(raw_last) if (raw_last and str(raw_last).isdigit()) else 0
    title = projects_mod.display_title(prof)
    curators = ", ".join(prof.get("curators") or []) or "не назначены"
    people_str = ", ".join(known_people) if known_people else "не заданы"
    roles = projects_mod.get_project_roles(store, code)
    roles_block = f"РОЛИ В ПРОЕКТЕ:\n{sanitize_block(roles, by_username=by_username, max_chars=1200)}\n\n" if roles else ""

    for _ in range(MAX_BATCHES_PER_RUN):
        human_rows, max_rowid = _fetch_chat_batch(store, chat_id, last_rowid, local_now)
        if not human_rows:
            if max_rowid > last_rowid:
                store.kv_set(key, str(max_rowid))
                last_rowid = max_rowid
            break
        msg_lines = project_live._format_message_lines(
            human_rows, by_uid, by_username, known_people, tz, char_budget=BATCH_CHAR_BUDGET,
        )
        safe_lines = [sanitize_line(ln, by_username=by_username) for ln in msg_lines]
        safe_lines = [ln for ln in safe_lines if ln]
        if not safe_lines:
            store.kv_set(key, str(max_rowid))
            last_rowid = max_rowid
            continue

        state_preview = json.dumps({
            "summary": state["summary"][:MAX_SUMMARY_ITEMS],
            "materials": state["materials"][:MAX_MATERIAL_ITEMS],
            "questions": state["questions"][:MAX_QUESTION_ITEMS],
            "recent_chronicle": state["chronicle"][:10],
        }, ensure_ascii=False, indent=2)
        prompt = _DECISIONS_PROMPT.format(
            title=title, today=local_now.date().isoformat(), curators=curators,
            people=people_str, roles_block=roles_block,
            current_state=state_preview[:6000], messages="\n".join(safe_lines),
        )
        try:
            raw_reply = await llm.run(prompt, task_class="project_sync", timeout=90)
        except Exception as e:
            log.warning("project_wiki (%s): сбой LLM: %s", code, e)
            break
        parsed = project_live._extract_json(raw_reply or "")
        if not isinstance(parsed, dict):
            log.warning("project_wiki (%s): невалидный JSON от LLM", code)
            break
        state = _merge_state(state, parsed, by_username=by_username)
        store.kv_set(_state_key(code), json.dumps(state, ensure_ascii=False))
        if max_rowid > last_rowid:
            store.kv_set(key, str(max_rowid))
            last_rowid = max_rowid
        if len(human_rows) < BATCH_MSG_LIMIT:
            break
    return state


def _git_commit_paths(root: Path, changed_rels: list[str], commit_msg: str) -> bool:
    if not changed_rels or not (root / ".git").exists():
        return False
    for rel in changed_rels:
        parts = Path(rel).parts
        if len(parts) < 3 or parts[0].lower() != wiki_mod.PROJECT_BLOCKS_FOLDER:
            raise ValueError(f"отказ коммитить путь вне закрытого блока: {rel}")
    try:
        subprocess.run(["git", "add", "--", *changed_rels], cwd=str(root), check=True, timeout=15)
        r = subprocess.run(
            ["git", "-c", "user.name=Sirius", "-c", "user.email=sirius@local",
             "commit", "--only", "-qm", commit_msg, "--", *changed_rels],
            cwd=str(root), capture_output=True, text=True, timeout=15,
        )
        return r.returncode == 0
    except (subprocess.SubprocessError, OSError):
        return False


# ---------- публичный API ----------

async def compile_project(store, wiki_mgr, prof: dict, *, llm=None, tz=None,
                          now: datetime | None = None, commit: bool = True) -> dict:
    """Собрать/обновить закрытую мини-вики `проекты/<код>/` для одного проекта."""
    code = (prof.get("code") or "").strip().casefold()
    if not code or wiki_mgr is None or not wiki_mgr.root.exists():
        return {"code": code, "status": "skipped", "changed": []}
    tzinfo = tz or ZoneInfo("Europe/Moscow")
    local_now = (now or datetime.now(tzinfo)).astimezone(tzinfo)
    today = local_now.date().isoformat()
    folder = block_folder(code)
    title = projects_mod.display_title(prof)

    known_people, by_uid, by_username = project_live._people_index(store, code)
    state = await _sync_decisions_from_chat(
        store, llm, prof, tzinfo, local_now, known_people, by_uid, by_username,
    )

    root = wiki_mgr.root
    (_safe_path(root, folder)).mkdir(parents=True, exist_ok=True)
    changed_rels: list[str] = []
    changed_names: list[str] = []

    def _read_existing(rel: str) -> str | None:
        p = _safe_path(root, rel)
        return p.read_text(encoding="utf-8") if p.is_file() else None

    def _write_if_changed(rel: str, body: str, label: str | None = None) -> bool:
        safe = strip_wall_links(folder, body)
        old = _read_existing(rel)
        if old is not None and not _different(old, safe):
            return False
        _atomic_write(_safe_path(root, rel), safe)
        changed_rels.append(rel)
        if label:
            changed_names.append(label)
        return True

    _write_if_changed(
        f"{folder}/{CARD}",
        _render_card_page(_read_existing(f"{folder}/{CARD}"), store=store, prof=prof,
                          folder=folder, today=today, by_username=by_username),
        "карточка и роли",
    )
    _write_if_changed(
        f"{folder}/{ITEMS}",
        _render_items_page(_read_existing(f"{folder}/{ITEMS}"), store=store, prof=prof,
                           folder=folder, today=today, by_username=by_username),
        "дела проекта",
    )
    _write_if_changed(
        f"{folder}/{DECISIONS}",
        _render_decisions_page(_read_existing(f"{folder}/{DECISIONS}"), prof=prof,
                               folder=folder, today=today, state=state),
        "решения и история",
    )
    _write_if_changed(
        f"{folder}/{INDEX}",
        _render_index_page(_read_existing(f"{folder}/{INDEX}"), root=root, folder=folder, title=title),
    )
    old_log = _read_existing(f"{folder}/{JOURNAL}")
    created = old_log is None
    if old_log is None or changed_names:
        summary_line = (
            "блок создан · " + ", ".join(changed_names)
            if old_log is None and changed_names
            else "блок создан" if old_log is None
            else "обновлено: " + ", ".join(changed_names)
        )
        _write_if_changed(
            f"{folder}/{JOURNAL}",
            _render_log_page(old_log, title=title, today=today, summary_line=summary_line),
        )

    if not changed_rels:
        return {
            "code": code,
            "title": title,
            "folder": folder,
            "status": "unchanged",
            "changed": [],
            "labels": [],
            "created": False,
        }
    if commit:
        await asyncio.to_thread(_git_commit_paths, root, changed_rels, f"Вики проекта {code}: {today}")
    return {
        "code": code,
        "title": title,
        "folder": folder,
        "status": "updated",
        "changed": changed_rels,
        "labels": changed_names,
        "created": created,
    }


async def tick_all(store, wiki_mgr, tz, *, llm=None, now: datetime | None = None,
                   commit: bool = True) -> dict:
    """Обновить закрытые мини-вики для всех активных проектов."""
    if wiki_mgr is None or not wiki_mgr.root.exists():
        return {"status": "no_wiki", "projects": [], "changed": []}
    profs = [p for p in projects_mod.list_projects(store) if p.get("mode") == projects_mod.ACTIVE]
    if not profs:
        return {"status": "empty", "projects": [], "changed": []}
    local_now = (now or datetime.now(tz)).astimezone(tz)
    all_changed: list[str] = []
    results: list[dict] = []
    for prof in profs:
        try:
            res = await compile_project(store, wiki_mgr, prof, llm=llm, tz=tz, now=local_now, commit=False)
            results.append(res)
            all_changed.extend(res.get("changed") or [])
        except Exception as e:
            log.exception("project_wiki: ошибка проекта %s", prof.get("code"))
            results.append({
                "code": prof.get("code"),
                "title": projects_mod.display_title(prof),
                "status": f"error: {type(e).__name__}",
                "error": f"{type(e).__name__}: {str(e)[:120]}",
                "changed": [],
                "labels": [],
            })
    if not all_changed:
        return {"status": "unchanged", "projects": results, "changed": []}
    if commit:
        codes = ", ".join(r["code"] for r in results if r.get("changed"))
        await asyncio.to_thread(
            _git_commit_paths, wiki_mgr.root, all_changed,
            f"Вики проектов ({codes}): {local_now.date().isoformat()}",
        )
    return {"status": "updated", "projects": results, "changed": all_changed}


def _fmt_day_ru(day: date | datetime | str) -> str:
    if isinstance(day, (date, datetime)):
        return day.strftime("%d.%m.%Y")
    raw = str(day or "").strip()[:10]
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", raw)
    return f"{m.group(3)}.{m.group(2)}.{m.group(1)}" if m else raw


def _labels_from_changed(changed: list[str] | None) -> list[str]:
    mapping = {
        CARD: "карточка и роли",
        ITEMS: "дела проекта",
        DECISIONS: "решения и история",
    }
    out: list[str] = []
    for rel in changed or ():
        name = Path(str(rel)).name
        if name in (INDEX, JOURNAL):
            continue
        lbl = mapping.get(name) or Path(name).stem
        if lbl not in out:
            out.append(lbl)
    return out


def format_daily_report(
    res: dict | None,
    day: date | datetime | str,
    *,
    include_unchanged: bool = False,
    heading: str | None = None,
) -> str:
    """Собрать читаемый HTML-отчёт для лички владельца по закрытым мини-вики проектов.

    В тихие дни без изменений и ошибок при `include_unchanged=False` возвращает пустую строку.
    """
    data = res or {}
    projects = list(data.get("projects") or [])
    updated_blocks: list[str] = []
    issue_lines: list[str] = []
    checked_titles: list[str] = []

    for item in projects:
        title = str(item.get("title") or item.get("code") or "Проект").strip()
        if title and title not in checked_titles:
            checked_titles.append(title)
        err = str(item.get("error") or "").strip()
        status = str(item.get("status") or "")
        if err or status.startswith("error:"):
            reason = err or status.removeprefix("error:").strip() or "ошибка сборки"
            issue_lines.append(f"  ↳ <b>{html.escape(title)}</b> — {html.escape(reason[:160])}")
            continue
        changed = item.get("changed") or []
        if changed:
            labels = list(item.get("labels") or []) or _labels_from_changed(changed)
            icon = "🆕" if item.get("created") else "📌"
            folder = str(item.get("folder") or "")
            head = f"{icon} <b>{html.escape(title)}</b>" + (f" · <code>{html.escape(folder)}</code>" if folder else "")
            rows = [lbl for lbl in labels if lbl] or ["служебные файлы каталога"]
            updated_blocks.append("\n".join([head, *(f"  ↳ {html.escape(lbl)}" for lbl in rows)]))

    if not updated_blocks and not issue_lines:
        if not include_unchanged:
            return ""
        title_line = heading or f"<b>🔒 Вики проектов · {html.escape(_fmt_day_ru(day))}</b>"
        if checked_titles:
            names_str = html.escape(", ".join(checked_titles))
            return f"{title_line}\n\nИзменений нет — все закрытые вики уже актуальны ({names_str})."
        return f"{title_line}\n\nАктивных закрытых вики проектов пока нет."

    sections: list[str] = [heading or f"<b>🔒 Вики проектов · {html.escape(_fmt_day_ru(day))}</b>"]
    sections.extend(updated_blocks)
    if issue_lines:
        sections.append("<b>⚠️ Нужна проверка</b>\n" + "\n".join(issue_lines))
    if updated_blocks:
        tail = "Остальные изменения сохранены в вики." if issue_lines else "Изменения сохранены в вики."
        sections.append(f"✅ {tail}")
    return "\n\n".join(sections)


def format_bootstrap_report(res: dict | None, day: date | datetime | str) -> str:
    """Короткая HTML-квитанция владельцу после первичной сборки закрытой вики нового проекта."""
    item = res or {}
    if not item or (not item.get("changed") and not item.get("error")):
        return ""
    wrapped = {"status": item.get("status", "updated"), "changed": item.get("changed") or [], "projects": [item]}
    heading = (
        "<b>🔒 Создана закрытая вики проекта</b>"
        if item.get("created")
        else "<b>🔒 Обновлена закрытая вики проекта</b>"
    )
    return format_daily_report(wrapped, day, include_unchanged=False, heading=heading)


def read_project_wiki_for_qa(wiki_mgr, *, code: str, question: str,
                             has_live_context: bool = False,
                             max_chars: int = 9000) -> list[tuple[str, str, str]]:
    """Прочитать релевантные страницы закрытой мини-вики `проекты/<код>/` для ответа,
    без дублирования живых дел при `has_live_context=True`."""
    if wiki_mgr is None or not code:
        return []
    raw_pages = wiki_mgr.project_block_pages(code)
    if not raw_pages:
        return []

    def _clean(raw: str, cap: int) -> str:
        t = re.sub(r"\A---\s*\n.*?\n---\s*\n", "", raw or "", count=1, flags=re.S)
        t = re.sub(r"<!--\s*/?sirius:[\w-]+\s*-->", "", t)
        t = re.sub(r"^См\. также \[\[.*?\]\].*$", "", t, flags=re.M)
        t = re.sub(r"^Сириус обновляет блоки ниже.*$", "", t, flags=re.M)
        return sanitize_block(t, max_chars=cap)

    def _meaningful(text: str) -> bool:
        stripped = re.sub(
            r"(?m)^(?:#.*|_пока[^_\n]*_|_хроника пока пуста_|_открытых [^_\n]*_|"
            r"_закрытых [^_\n]*_|_рабочие ссылки[^_\n]*_|\s)*$",
            "", text or "",
        ).strip()
        return len(stripped) >= 20

    by_name = {rel.rsplit("/", 1)[-1]: (rel, body, upd) for rel, body, upd in raw_pages}
    extras = [
        (rel, body, upd) for rel, body, upd in raw_pages
        if rel.rsplit("/", 1)[-1] not in (DECISIONS, ITEMS, CARD)
    ]
    q_words = {w.casefold() for w in re.findall(r"[a-zа-яё0-9]{3,}", question or "", flags=re.I)}

    out: list[tuple[str, str, str]] = []
    used = 0

    def _add(rel: str, text: str, upd: str, cap: int) -> None:
        nonlocal used
        if not text or used >= max_chars:
            return
        allow = min(cap, max_chars - used)
        if allow < 120:
            return
        piece = text[:allow].rstrip()
        if _meaningful(piece):
            out.append((rel, piece, upd))
            used += len(piece)

    if DECISIONS in by_name:
        rel, body, upd = by_name[DECISIONS]
        _add(rel, _clean(body, 5500), upd, 5500)

    if ITEMS in by_name:
        rel, body, upd = by_name[ITEMS]
        if has_live_context:
            manual = sanitize_block(extract_manual_notes(body), max_chars=1500)
            if manual:
                _add(rel, f"(ручные заметки по делам)\n{manual}", upd, 1500)
        else:
            _add(rel, _clean(body, 3000), upd, 3000)

    if CARD in by_name:
        rel, body, upd = by_name[CARD]
        if has_live_context:
            manual = sanitize_block(extract_manual_notes(body), max_chars=1500)
            if manual:
                _add(rel, f"(ручные заметки по проекту)\n{manual}", upd, 1500)
        else:
            _add(rel, _clean(body, 2500), upd, 2500)

    if extras and used < max_chars - 400:
        def _score(item):
            rel, body, upd = item
            words = {w.casefold() for w in re.findall(r"[a-zа-яё0-9]{3,}", rel + " " + body[:2000], flags=re.I)}
            return (len(q_words & words), upd)

        extras.sort(key=_score, reverse=True)
        for rel, body, upd in extras[:2]:
            _add(rel, _clean(body, 2500), upd, 2500)

    return out
