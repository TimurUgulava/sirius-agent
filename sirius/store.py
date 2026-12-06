"""SQLite-хранилище Сириуса: переписка, созвоны, FTS5-поиск, граф вики, журналы."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import re
import sqlite3
import threading

log = logging.getLogger("sirius.store")

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS messages (
    chat_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL,
    ts TEXT NOT NULL,
    user_id INTEGER,
    user TEXT NOT NULL,
    username TEXT,
    kind TEXT DEFAULT 'text',
    text TEXT,
    has_link INTEGER DEFAULT 0,
    reply_to_msg_id INTEGER,
    PRIMARY KEY (chat_id, msg_id)
);
CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages (chat_id, ts);

CREATE TABLE IF NOT EXISTS chats (
    chat_id INTEGER PRIMARY KEY,
    title TEXT,
    status TEXT DEFAULT 'active',   -- active | pending | ignored | left
    added_ts TEXT
);

CREATE TABLE IF NOT EXISTS people (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    name TEXT,
    private_ok INTEGER DEFAULT 0,
    board_user_id TEXT,
    updated_ts TEXT
);

CREATE TABLE IF NOT EXISTS grants (
    username TEXT PRIMARY KEY,
    user_id INTEGER,
    name TEXT,
    scope TEXT DEFAULT 'all',
    granted_by TEXT,
    granted_ts TEXT
);

CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_ts TEXT NOT NULL,
    chat_id INTEGER,
    actor_id INTEGER,
    requested_by TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT DEFAULT 'pending'   -- pending | applied | cancelled | expired
);

CREATE TABLE IF NOT EXISTS meetings (
    zoom_id TEXT PRIMARY KEY,
    link TEXT NOT NULL,
    topic TEXT,
    chat_id INTEGER,
    start_ts TEXT NOT NULL,
    duration INTEGER,
    status TEXT DEFAULT 'watching'
);

CREATE TABLE IF NOT EXISTS transcripts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    external_id TEXT UNIQUE,
    chat_id INTEGER,
    title TEXT,
    started_ts TEXT,
    duration_min REAL,
    meeting_link TEXT,
    text TEXT NOT NULL,
    protocol TEXT,
    visibility TEXT DEFAULT 'owner',  -- owner | chat
    redactions TEXT,
    status TEXT DEFAULT 'new'         -- new | approved | dropped
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    subject TEXT,
    ok INTEGER NOT NULL,
    ms INTEGER,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events (ts);

CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    feature TEXT NOT NULL,
    mode TEXT NOT NULL,
    kind TEXT NOT NULL,
    length INTEGER NOT NULL,
    ok INTEGER NOT NULL,
    msg_id INTEGER,
    reason TEXT
);

CREATE TABLE IF NOT EXISTS marks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    feature TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL,
    verdict TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    user_id INTEGER,
    purpose TEXT NOT NULL,
    background INTEGER NOT NULL DEFAULT 0,
    model TEXT,
    prompt_tokens INTEGER DEFAULT 0,
    completion_tokens INTEGER DEFAULT 0,
    cached_tokens INTEGER DEFAULT 0,
    usd REAL DEFAULT 0.0,
    ms INTEGER DEFAULT 0,
    ok INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_llm_calls_ts ON llm_calls (ts);

CREATE TABLE IF NOT EXISTS wiki_nodes (
    slug TEXT PRIMARY KEY,
    node_type TEXT NOT NULL,
    title TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    updated TEXT,
    summary TEXT,
    scope TEXT DEFAULT 'team'
);

CREATE TABLE IF NOT EXISTS wiki_edges (
    src_slug TEXT NOT NULL,
    dst_slug TEXT NOT NULL,
    rel_type TEXT NOT NULL DEFAULT 'упоминает',
    PRIMARY KEY (src_slug, dst_slug, rel_type)
);

CREATE TABLE IF NOT EXISTS project_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL,
    title TEXT NOT NULL,
    owner TEXT,
    waiting_for TEXT,
    due TEXT,
    details TEXT,
    status TEXT NOT NULL DEFAULT 'open', -- open | closed | removed
    reason TEXT,
    opened_on TEXT NOT NULL,
    last_movement TEXT NOT NULL,
    source_ref TEXT,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_project_items_proj ON project_items (project, status);

CREATE TABLE IF NOT EXISTS reply_sources (
    chat_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL,
    ts TEXT NOT NULL,
    route TEXT NOT NULL,
    question TEXT,
    sources_json TEXT NOT NULL,
    PRIMARY KEY (chat_id, msg_id)
);

CREATE TABLE IF NOT EXISTS board_cache (
    key TEXT PRIMARY KEY,
    updated_ts TEXT NOT NULL,
    dirty INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    source_chat_id INTEGER NOT NULL,
    author_id INTEGER NOT NULL,
    author_name TEXT NOT NULL,
    target_id INTEGER,
    target_name TEXT,
    target_username TEXT,
    text TEXT NOT NULL,
    schedule_kind TEXT NOT NULL
        CHECK (schedule_kind IN ('once', 'daily', 'weekdays', 'weekly', 'monthly')),
    weekdays TEXT,
    day_of_month INTEGER,
    time_hm TEXT NOT NULL,
    next_run_ts TEXT NOT NULL,
    override_run_ts TEXT,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'done', 'cancelled')),
    last_sent_ts TEXT,
    msg_ids TEXT NOT NULL DEFAULT '[]',
    created_ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders (status, next_run_ts);
CREATE INDEX IF NOT EXISTS idx_reminders_chat ON reminders (chat_id, status);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
    body,
    src UNINDEXED,
    ref UNINDEXED,
    chat_id UNINDEXED,
    ts UNINDEXED,
    author UNINDEXED,
    visibility UNINDEXED,
    tokenize='unicode61'
);
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _stem(word: str) -> str:
    w = re.sub(r"[^\wа-яёА-ЯЁ-]", "", (word or "").lower())
    if len(w) >= 6:
        return w[: max(4, len(w) - 2)]
    return w


class Store:
    def __init__(self, path: Path, *, readonly: bool = False):
        self.path = Path(path)
        self.readonly = readonly
        self._lock = threading.RLock()
        if readonly:
            uri = f"file:{self.path}?mode=ro"
            self.db = sqlite3.connect(uri, uri=True, check_same_thread=False)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(str(self.path), check_same_thread=False)
            self.db.execute("PRAGMA journal_mode=WAL;")
            self.db.execute("PRAGMA synchronous=NORMAL;")
            self.db.executescript(SCHEMA)
            cols = {r[1] for r in self.db.execute("PRAGMA table_info(messages)").fetchall()}
            if "reply_to_msg_id" not in cols:
                self.db.execute("ALTER TABLE messages ADD COLUMN reply_to_msg_id INTEGER")
            self.db.commit()
        self.db.row_factory = sqlite3.Row

    def close(self) -> None:
        with self._lock:
            self.db.close()

    def backup_to(self, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            target = sqlite3.connect(str(dest))
            try:
                self.db.backup(target)
            finally:
                target.close()

    # --- kv ---

    def kv_get(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self.db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def kv_set(self, key: str, value: str) -> None:
        if self.readonly:
            return
        with self._lock:
            self.db.execute(
                "INSERT INTO kv(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
            self.db.commit()

    # --- сообщения и чаты ---

    def save_message(self, chat_id: int, msg_id: int, user_id: int | None,
                     user: str, username: str | None, text: str,
                     *, kind: str = "text", ts: str | None = None,
                     index_memory: bool = True,
                     reply_to_msg_id: int | None = None) -> None:
        if self.readonly or not (text or "").strip():
            return
        stamp = ts or _utc_now()
        has_link = 1 if ("http://" in text or "https://" in text) else 0
        with self._lock:
            self.db.execute(
                """INSERT INTO messages(chat_id, msg_id, ts, user_id, user, username, kind, text, has_link, reply_to_msg_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(chat_id, msg_id) DO UPDATE SET text=excluded.text, kind=excluded.kind,
                   reply_to_msg_id=COALESCE(excluded.reply_to_msg_id, messages.reply_to_msg_id)""",
                (chat_id, msg_id, stamp, user_id, user, username, kind, text, has_link, reply_to_msg_id),
            )
            if index_memory and chat_id < 0:
                ref = f"msg:{chat_id}:{msg_id}"
                self.db.execute("DELETE FROM memory_fts WHERE ref = ?", (ref,))
                self.db.execute(
                    "INSERT INTO memory_fts(body, src, ref, chat_id, ts, author, visibility) "
                    "VALUES (?, 'msg', ?, ?, ?, ?, 'team')",
                    (text, ref, str(chat_id), stamp, user),
                )
            self.db.commit()

    def recent_messages(self, chat_id: int, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self.db.execute(
                "SELECT msg_id, ts, user, username, kind, text FROM messages "
                "WHERE chat_id = ? ORDER BY msg_id DESC LIMIT ?",
                (chat_id, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def day_messages(self, day_iso: str, chat_ids: list[int] | None = None) -> list[dict]:
        with self._lock:
            if chat_ids:
                placeholders = ",".join("?" for _ in chat_ids)
                rows = self.db.execute(
                    f"SELECT chat_id, msg_id, ts, user, username, kind, text FROM messages "
                    f"WHERE substr(ts, 1, 10) = ? AND chat_id IN ({placeholders}) ORDER BY ts ASC",
                    [day_iso, *chat_ids],
                ).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT chat_id, msg_id, ts, user, username, kind, text FROM messages "
                    "WHERE substr(ts, 1, 10) = ? AND chat_id < 0 ORDER BY ts ASC",
                    (day_iso,),
                ).fetchall()
        return [dict(r) for r in rows]

    def register_chat(self, chat_id: int, title: str, status: str = "active") -> None:
        if self.readonly:
            return
        with self._lock:
            self.db.execute(
                """INSERT INTO chats(chat_id, title, status, added_ts) VALUES (?, ?, ?, ?)
                   ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title, status=excluded.status""",
                (chat_id, title, status, _utc_now()),
            )
            self.db.commit()

    def get_chat(self, chat_id: int) -> dict | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
            return dict(row) if row else None

    def active_chats(self) -> list[dict]:
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM chats WHERE status = 'active' ORDER BY added_ts ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def list_chats(self, *, include_left: bool = False) -> list[dict]:
        """Возвращает список зарегистрированных чатов (по умолчанию без покинутых)."""
        with self._lock:
            if include_left:
                rows = self.db.execute("SELECT * FROM chats ORDER BY added_ts ASC").fetchall()
            else:
                rows = self.db.execute(
                    "SELECT * FROM chats WHERE status != 'left' ORDER BY added_ts ASC"
                ).fetchall()
            return [dict(r) for r in rows]

    # --- люди и допуски ---

    def touch_person(self, user_id: int, username: str | None, name: str,
                     *, private_ok: bool | None = None) -> None:
        if self.readonly or not user_id:
            return
        uname_clean = (username or "").strip().lstrip("@")
        with self._lock:
            cur = self.db.execute("SELECT private_ok FROM people WHERE user_id = ?", (user_id,)).fetchone()
            pok = int(private_ok) if private_ok is not None else (cur["private_ok"] if cur else 0)
            self.db.execute(
                """INSERT INTO people(user_id, username, name, private_ok, updated_ts)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET
                   username=COALESCE(excluded.username, people.username),
                   name=excluded.name,
                   private_ok=MAX(people.private_ok, excluded.private_ok),
                   updated_ts=excluded.updated_ts""",
                (user_id, uname_clean or None, name, pok, _utc_now()),
            )
            if uname_clean:
                self.db.execute(
                    "UPDATE grants SET user_id = ?, name = COALESCE(grants.name, ?) "
                    "WHERE username = ? AND user_id IS NULL",
                    (user_id, name, uname_clean.lower()),
                )
            self.db.commit()

    def list_people(self) -> list[dict]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM people ORDER BY name ASC").fetchall()
            return [dict(r) for r in rows]

    def person_name(self, user_id: int) -> str | None:
        with self._lock:
            row = self.db.execute("SELECT name, username FROM people WHERE user_id = ?", (user_id,)).fetchone()
            if not row:
                return None
            return row["name"] or (f"@{row['username']}" if row["username"] else None)

    def add_grant(self, username: str, granted_by: str, scope: str = "all",
                  user_id: int | None = None, name: str | None = None) -> None:
        if self.readonly:
            return
        clean = username.strip().lstrip("@").lower()
        with self._lock:
            self.db.execute(
                """INSERT INTO grants(username, user_id, name, scope, granted_by, granted_ts)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(username) DO UPDATE SET scope=excluded.scope, granted_by=excluded.granted_by, granted_ts=excluded.granted_ts""",
                (clean, user_id, name, scope, granted_by, _utc_now()),
            )
            self.db.commit()

    def revoke_grant(self, username: str) -> bool:
        if self.readonly:
            return False
        clean = username.strip().lstrip("@").lower()
        with self._lock:
            cur = self.db.execute("DELETE FROM grants WHERE username = ?", (clean,))
            self.db.commit()
            return cur.rowcount > 0

    def active_grants(self) -> list[dict]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM grants ORDER BY granted_ts DESC").fetchall()
            return [dict(r) for r in rows]

    def has_grant(self, user_id: int | None, username: str | None) -> bool:
        uname = (username or "").strip().lstrip("@").lower()
        with self._lock:
            if user_id:
                row = self.db.execute("SELECT 1 FROM grants WHERE user_id = ?", (user_id,)).fetchone()
                if row:
                    return True
            if uname:
                # До первого сообщения человека сверяем по логину; после привязки user_id
                # чужой аккаунт с тем же логином допуск не наследует.
                row = self.db.execute(
                    "SELECT 1 FROM grants WHERE username = ? AND user_id IS NULL", (uname,)
                ).fetchone()
                if row:
                    return True
        return False

    # --- индексация вики и созвонов + FTS5 поиск ---

    def index_wiki_page(self, rel_path: str, body: str, updated: str = "",
                        *, visibility: str = "team") -> None:
        if self.readonly:
            return
        sections = self._split_wiki_sections(rel_path, body)
        with self._lock:
            self.db.execute("DELETE FROM memory_fts WHERE src = 'wiki' AND ref LIKE ?", (f"wiki:{rel_path}#%",))
            self.db.execute("DELETE FROM memory_fts WHERE src = 'wiki' AND ref = ?", (f"wiki:{rel_path}",))
            for sec_title, sec_body in sections:
                ref = f"wiki:{rel_path}#{sec_title}" if sec_title else f"wiki:{rel_path}"
                self.db.execute(
                    "INSERT INTO memory_fts(body, src, ref, chat_id, ts, author, visibility) "
                    "VALUES (?, 'wiki', ?, '0', ?, 'wiki', ?)",
                    (sec_body, ref, updated or _utc_now()[:10], visibility),
                )
            self.db.commit()

    @staticmethod
    def _split_wiki_sections(rel_path: str, body: str) -> list[tuple[str, str]]:
        text = re.sub(r"^---\n.*?\n---\n*", "", body or "", flags=re.S).strip()
        if not text:
            return []
        parts = re.split(r"(?m)^(?=##\s+)", text)
        out: list[tuple[str, str]] = []
        head_match = re.search(r"^#\s+(.+)$", text, flags=re.M)
        doc_title = head_match.group(1).strip() if head_match else rel_path
        for p in parts:
            p = p.strip()
            if not p:
                continue
            m = re.match(r"^##\s+(.+)$", p.splitlines()[0])
            sec = m.group(1).strip() if m else "Общее"
            out.append((sec, f"[{doc_title} — {sec}]\n{p}"))
        return out or [("Общее", text)]

    def save_transcript(self, source: str, external_id: str, chat_id: int | None,
                        title: str, started_ts: str, duration_min: float,
                        meeting_link: str | None, text: str,
                        *, visibility: str = "owner", redactions: dict | None = None,
                        protocol: str | None = None) -> int:
        with self._lock:
            cur = self.db.execute(
                """INSERT INTO transcripts(source, external_id, chat_id, title, started_ts, duration_min,
                   meeting_link, text, protocol, visibility, redactions, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new')
                   ON CONFLICT(external_id) DO UPDATE SET
                   text=excluded.text, protocol=COALESCE(excluded.protocol, transcripts.protocol),
                   redactions=COALESCE(excluded.redactions, transcripts.redactions)
                   RETURNING id""",
                (
                    source, external_id, chat_id, title, started_ts, duration_min,
                    meeting_link, text, protocol, visibility,
                    json.dumps(redactions, ensure_ascii=False) if redactions else None,
                ),
            )
            tr_id = int(cur.fetchone()[0])
            self._reindex_transcript_locked(tr_id)
            self.db.commit()
            return tr_id

    def update_transcript(self, tr_id: int, *, visibility: str | None = None,
                          status: str | None = None, protocol: str | None = None,
                          public_body: str | None = None) -> None:
        with self._lock:
            if visibility is not None:
                self.db.execute("UPDATE transcripts SET visibility = ? WHERE id = ?", (visibility, tr_id))
            if status is not None:
                self.db.execute("UPDATE transcripts SET status = ? WHERE id = ?", (status, tr_id))
            if protocol is not None:
                self.db.execute("UPDATE transcripts SET protocol = ? WHERE id = ?", (protocol, tr_id))
            self._reindex_transcript_locked(tr_id, public_body=public_body)
            self.db.commit()

    def delete_transcript_record(self, tr_id: int) -> None:
        with self._lock:
            self.db.execute("DELETE FROM memory_fts WHERE ref = ?", (f"tr:{tr_id}",))
            self.db.execute("UPDATE transcripts SET status = 'dropped', text = '', protocol = '' WHERE id = ?", (tr_id,))
            self.db.commit()

    def _reindex_transcript_locked(self, tr_id: int, public_body: str | None = None) -> None:
        row = self.db.execute("SELECT * FROM transcripts WHERE id = ?", (tr_id,)).fetchone()
        ref = f"tr:{tr_id}"
        self.db.execute("DELETE FROM memory_fts WHERE ref = ?", (ref,))
        if not row or row["status"] == "dropped":
            return
        vis = "team" if row["visibility"] == "chat" else "owner"
        content = public_body if public_body is not None else ((row["protocol"] or "") + "\n\n" + (row["text"] or "")[:8000])
        if content.strip():
            self.db.execute(
                "INSERT INTO memory_fts(body, src, ref, chat_id, ts, author, visibility) "
                "VALUES (?, 'tr', ?, ?, ?, ?, ?)",
                (content.strip(), ref, str(row["chat_id"] or 0), row["started_ts"] or _utc_now(), row["title"] or "Созвон", vis),
            )

    def get_transcript(self, tr_id: int) -> dict | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM transcripts WHERE id = ?", (tr_id,)).fetchone()
            return dict(row) if row else None

    def list_transcripts(self, limit: int = 15) -> list[dict]:
        with self._lock:
            rows = self.db.execute(
                "SELECT id, title, started_ts, duration_min, visibility, status, redactions "
                "FROM transcripts WHERE status != 'dropped' ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def has_external_transcript(self, external_id: str) -> bool:
        with self._lock:
            row = self.db.execute("SELECT 1 FROM transcripts WHERE external_id = ?", (external_id,)).fetchone()
            return bool(row)

    def search_memory(self, query: str, terms: list[str] | None = None,
                      *, sees_closed: bool = False, limit: int = 20) -> list[dict]:
        raw_words = list(terms or []) + re.findall(r"[а-яёa-z0-9]{3,}", (query or "").lower())
        stems = []
        seen = set()
        for w in raw_words:
            s = _stem(w)
            if len(s) >= 3 and s not in seen:
                seen.add(s)
                stems.append(f'"{s}"*')
        if not stems:
            return []
        fts_expr = " OR ".join(stems[:16])
        vis_clause = "" if sees_closed else "AND visibility = 'team'"
        sql = f"""
            SELECT body, src, ref, chat_id, ts, author, visibility, bm25(memory_fts) AS score
            FROM memory_fts
            WHERE memory_fts MATCH ? {vis_clause}
            ORDER BY score ASC
            LIMIT ?
        """
        with self._lock:
            try:
                rows = self.db.execute(sql, (fts_expr, limit * 2)).fetchall()
            except sqlite3.OperationalError:
                return []
        hits = [dict(r) for r in rows]
        # Балансировка: сперва разделы вики и созвоны, затем свежая переписка
        wiki_hits = [h for h in hits if h["src"] == "wiki"][:8]
        tr_hits = [h for h in hits if h["src"] == "tr"][:5]
        msg_hits = [h for h in hits if h["src"] == "msg"][:10]
        merged = wiki_hits + tr_hits + msg_hits
        return merged[:limit]

    # --- пакеты действий с доской ---

    def create_action(self, chat_id: int, actor_id: int, requested_by: str, payload: list[dict]) -> int:
        with self._lock:
            cur = self.db.execute(
                "INSERT INTO actions(created_ts, chat_id, actor_id, requested_by, payload, status) "
                "VALUES (?, ?, ?, ?, ?, 'pending') RETURNING id",
                (_utc_now(), chat_id, actor_id, requested_by, json.dumps(payload, ensure_ascii=False)),
            )
            aid = int(cur.fetchone()[0])
            self.db.commit()
            return aid

    def get_action(self, action_id: int) -> dict | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM actions WHERE id = ?", (action_id,)).fetchone()
            if not row:
                return None
            d = dict(row)
            d["payload"] = json.loads(d["payload"])
            return d

    def finish_action(self, action_id: int, status: str) -> bool:
        with self._lock:
            cur = self.db.execute(
                "UPDATE actions SET status = ? WHERE id = ? AND status = 'pending'",
                (status, action_id),
            )
            self.db.commit()
            return cur.rowcount > 0

    # --- первоисточники ответов (№81) ---

    def save_reply_sources(self, chat_id: int, msg_id: int, route: str,
                           question: str, sources: list[dict]) -> None:
        if self.readonly or not msg_id:
            return
        with self._lock:
            self.db.execute(
                """INSERT INTO reply_sources(chat_id, msg_id, ts, route, question, sources_json)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(chat_id, msg_id) DO UPDATE SET sources_json=excluded.sources_json""",
                (chat_id, msg_id, _utc_now(), route, question, json.dumps(sources, ensure_ascii=False)),
            )
            self.db.commit()

    def get_reply_sources(self, chat_id: int, msg_id: int) -> dict | None:
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM reply_sources WHERE chat_id = ? AND msg_id = ?",
                (chat_id, msg_id),
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["sources"] = json.loads(d["sources_json"] or "[]")
            return d

    # --- граф вики ---

    def replace_wiki_graph(self, nodes: list[dict], edges: list[tuple[str, str, str]]) -> None:
        if self.readonly:
            return
        with self._lock:
            self.db.execute("DELETE FROM wiki_nodes")
            self.db.execute("DELETE FROM wiki_edges")
            for n in nodes:
                self.db.execute(
                    "INSERT OR REPLACE INTO wiki_nodes(slug, node_type, title, rel_path, updated, summary, scope) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (n["slug"], n["node_type"], n["title"], n["rel_path"], n.get("updated", ""), n.get("summary", ""), n.get("scope", "team")),
                )
            for s, d, r in edges:
                self.db.execute(
                    "INSERT OR IGNORE INTO wiki_edges(src_slug, dst_slug, rel_type) VALUES (?, ?, ?)",
                    (s, d, r),
                )
            self.db.commit()

    def find_graph_nodes(self, query: str, *, sees_closed: bool = False) -> list[dict]:
        words = [w for w in re.findall(r"[а-яёa-z0-9]{3,}", (query or "").lower())]
        if not words:
            return []
        with self._lock:
            rows = self.db.execute("SELECT * FROM wiki_nodes").fetchall()
            out = []
            for r in rows:
                if not sees_closed and r["scope"] != "team":
                    continue
                hay = f"{r['title']} {r['slug']}".lower()
                if any(w[:4] in hay for w in words):
                    d = dict(r)
                    rels = self.db.execute(
                        "SELECT dst_slug, rel_type FROM wiki_edges WHERE src_slug = ? "
                        "UNION SELECT src_slug, rel_type FROM wiki_edges WHERE dst_slug = ?",
                        (r["slug"], r["slug"]),
                    ).fetchall()
                    d["neighbors"] = [dict(x) for x in rels[:10]]
                    out.append(d)
            return out[:5]

    def graph_stats(self) -> tuple[int, int]:
        with self._lock:
            n = self.db.execute("SELECT COUNT(*) FROM wiki_nodes").fetchone()[0]
            e = self.db.execute("SELECT COUNT(*) FROM wiki_edges").fetchone()[0]
            return int(n), int(e)

    # --- кэш доски ---

    def set_board_cache(self, payload: dict) -> None:
        if self.readonly:
            return
        with self._lock:
            self.db.execute(
                """INSERT INTO board_cache(key, updated_ts, dirty, payload)
                   VALUES ('main', ?, 0, ?)
                   ON CONFLICT(key) DO UPDATE SET updated_ts=excluded.updated_ts, dirty=0, payload=excluded.payload""",
                (_utc_now(), json.dumps(payload, ensure_ascii=False)),
            )
            self.db.commit()

    def mark_board_dirty(self) -> None:
        if self.readonly:
            return
        with self._lock:
            self.db.execute("UPDATE board_cache SET dirty = 1 WHERE key = 'main'")
            self.db.commit()

    def get_board_cache(self, max_age_sec: int = 600) -> dict | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM board_cache WHERE key = 'main'").fetchone()
            if not row or row["dirty"]:
                return None
            try:
                ts = datetime.fromisoformat(row["updated_ts"])
                if (datetime.now(timezone.utc) - ts).total_seconds() > max_age_sec:
                    return None
                return json.loads(row["payload"])
            except (ValueError, TypeError):
                return None

    # --- журналы, лимиты, статистика ---

    def log_event(self, kind: str, subject: str | None = None, ok: bool = True,
                  ms: int | None = None, detail: str | None = None) -> None:
        if self.readonly:
            return
        with self._lock:
            self.db.execute(
                "INSERT INTO events(ts, kind, subject, ok, ms, detail) VALUES (?, ?, ?, ?, ?, ?)",
                (_utc_now(), kind, subject, 1 if ok else 0, ms, detail),
            )
            self.db.commit()

    def wiki_ingest_done(self, day_iso: str) -> bool:
        """Завершился ли успешно разбор дня `day_iso` (`YYYY-MM-DD`) в общую вики."""
        subj = day_iso.isoformat() if hasattr(day_iso, "isoformat") else str(day_iso or "").strip()
        if not subj:
            return False
        with self._lock:
            row = self.db.execute(
                "SELECT 1 FROM events WHERE kind = 'wiki_ingest' AND subject = ? AND ok = 1 LIMIT 1",
                (subj,),
            ).fetchone()
            return row is not None

    def log_outbox(self, chat_id: int, feature: str, mode: str, kind: str,
                   length: int, ok: bool, msg_id: int | None, reason: str | None = None) -> None:
        if self.readonly:
            return
        with self._lock:
            self.db.execute(
                "INSERT INTO outbox(ts, chat_id, feature, mode, kind, length, ok, msg_id, reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (_utc_now(), chat_id, feature, mode, kind, length, 1 if ok else 0, msg_id, reason),
            )
            self.db.commit()

    def feature_week_sends(self, feature: str, days: int = 7) -> int:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        with self._lock:
            row = self.db.execute(
                "SELECT COUNT(*) FROM outbox WHERE feature = ? AND ok = 1 AND kind = 'send' AND ts >= ?",
                (feature, since),
            ).fetchone()
            return int(row[0]) if row else 0

    def add_mark(self, feature: str, user_id: int, chat_id: int, msg_id: int, verdict: str) -> None:
        if self.readonly:
            return
        with self._lock:
            self.db.execute(
                "INSERT INTO marks(ts, feature, user_id, chat_id, msg_id, verdict) VALUES (?, ?, ?, ?, ?, ?)",
                (_utc_now(), feature, user_id, chat_id, msg_id, verdict),
            )
            self.db.commit()

    def mark_counts(self, feature: str, days: int = 7) -> dict[str, int]:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        with self._lock:
            rows = self.db.execute(
                "SELECT verdict, COUNT(*) AS cnt FROM marks WHERE feature = ? AND ts >= ? GROUP BY verdict",
                (feature, since),
            ).fetchall()
            return {r["verdict"]: int(r["cnt"]) for r in rows}

    def log_llm_call(self, *, purpose: str, background: bool, model: str,
                     prompt_tokens: int, completion_tokens: int, cached_tokens: int,
                     usd: float, ms: int, ok: bool, user_id: int | None = None) -> None:
        if self.readonly:
            return
        with self._lock:
            self.db.execute(
                """INSERT INTO llm_calls(ts, user_id, purpose, background, model,
                   prompt_tokens, completion_tokens, cached_tokens, usd, ms, ok)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (_utc_now(), user_id, purpose, 1 if background else 0, model,
                 prompt_tokens, completion_tokens, cached_tokens, usd, ms, 1 if ok else 0),
            )
            self.db.commit()

    def today_bg_spend_usd(self) -> float:
        day = _utc_now()[:10]
        with self._lock:
            row = self.db.execute(
                "SELECT COALESCE(SUM(usd), 0.0) FROM llm_calls WHERE background = 1 AND substr(ts, 1, 10) = ?",
                (day,),
            ).fetchone()
            return float(row[0] or 0.0)

    def user_questions_today(self, user_id: int) -> int:
        day = _utc_now()[:10]
        with self._lock:
            row = self.db.execute(
                "SELECT COUNT(*) FROM events WHERE kind = 'qa' AND subject = ? AND substr(ts, 1, 10) = ?",
                (str(user_id), day),
            ).fetchone()
            return int(row[0] or 0)

    def health_summary(self, hours: int = 24) -> dict:
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        with self._lock:
            msgs = self.db.execute("SELECT COUNT(*) FROM messages WHERE ts >= ?", (since,)).fetchone()[0]
            errs = self.db.execute(
                "SELECT kind, subject, detail, ts FROM events WHERE ok = 0 AND ts >= ? ORDER BY id DESC LIMIT 5",
                (since,),
            ).fetchall()
            llm = self.db.execute(
                "SELECT COUNT(*) AS calls, COALESCE(SUM(usd), 0.0) AS usd FROM llm_calls WHERE ts >= ?",
                (since,),
            ).fetchone()
            nodes, edges = self.graph_stats()
        return {
            "messages_24h": int(msgs),
            "llm_calls_24h": int(llm["calls"] or 0),
            "llm_usd_24h": float(llm["usd"] or 0.0),
            "wiki_nodes": nodes,
            "wiki_edges": edges,
            "errors": [dict(r) for r in errs],
        }

    # --- Напоминания в чатах и личке ---

    @staticmethod
    def _unpack_reminder(row) -> dict | None:
        if not row:
            return None
        d = dict(row)
        try:
            d["weekdays"] = json.loads(d["weekdays"]) if d.get("weekdays") else []
        except ValueError:
            d["weekdays"] = []
        try:
            d["msg_ids"] = json.loads(d["msg_ids"]) if d.get("msg_ids") else []
        except ValueError:
            d["msg_ids"] = []
        return d

    def add_reminder(
        self,
        *,
        chat_id: int,
        source_chat_id: int,
        author_id: int,
        author_name: str,
        target_id: int | None,
        target_name: str | None,
        target_username: str | None,
        text: str,
        schedule_kind: str,
        weekdays: list[int] | None,
        day_of_month: int | None,
        time_hm: str,
        next_run_ts: str,
        now_utc: datetime | None = None,
    ) -> dict:
        created = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
        wd_json = json.dumps(sorted({int(x) for x in (weekdays or []) if 0 <= int(x) <= 6}))
        with self._lock:
            cur = self.db.execute(
                "INSERT INTO reminders (chat_id, source_chat_id, author_id, author_name, "
                "target_id, target_name, target_username, text, schedule_kind, weekdays, "
                "day_of_month, time_hm, next_run_ts, override_run_ts, status, last_sent_ts, "
                "msg_ids, created_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,'active',NULL,'[]',?)",
                (
                    int(chat_id), int(source_chat_id), int(author_id), str(author_name or ""),
                    int(target_id) if target_id is not None else None,
                    target_name or None,
                    (target_username or "").lstrip("@") or None,
                    str(text).strip(),
                    schedule_kind,
                    wd_json,
                    int(day_of_month) if day_of_month is not None else None,
                    time_hm,
                    next_run_ts,
                    created,
                ),
            )
            self.db.commit()
            row = self.db.execute("SELECT * FROM reminders WHERE id=?", (cur.lastrowid,)).fetchone()
            return self._unpack_reminder(row)

    def get_reminder(self, rid: int) -> dict | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM reminders WHERE id=?", (int(rid),)).fetchone()
            return self._unpack_reminder(row)

    def list_reminders(
        self,
        *,
        chat_id: int | None = None,
        author_id: int | None = None,
        target_id: int | None = None,
        status: str | None = "active",
    ) -> list[dict]:
        clauses, params = [], []
        if status is not None:
            clauses.append("status=?")
            params.append(status)
        if chat_id is not None:
            clauses.append("chat_id=?")
            params.append(int(chat_id))
        if author_id is not None and target_id is not None and author_id == target_id:
            clauses.append("(author_id=? OR target_id=?)")
            params.extend([int(author_id), int(target_id)])
        else:
            if author_id is not None:
                clauses.append("author_id=?")
                params.append(int(author_id))
            if target_id is not None:
                clauses.append("target_id=?")
                params.append(int(target_id))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self.db.execute(
                f"SELECT * FROM reminders {where} ORDER BY COALESCE(override_run_ts, next_run_ts), id",
                params,
            ).fetchall()
            return [self._unpack_reminder(r) for r in rows]

    def due_reminders(self, now_utc_iso: str) -> list[dict]:
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM reminders WHERE status='active' "
                "AND (next_run_ts <= ? OR (override_run_ts IS NOT NULL AND override_run_ts <= ?)) "
                "ORDER BY id",
                (now_utc_iso, now_utc_iso),
            ).fetchall()
            return [self._unpack_reminder(r) for r in rows]

    def update_reminder(self, rid: int, **fields) -> dict | None:
        allowed = {
            "chat_id", "target_id", "target_name", "target_username", "text",
            "schedule_kind", "weekdays", "day_of_month", "time_hm",
            "next_run_ts", "override_run_ts", "status", "last_sent_ts", "msg_ids",
        }
        sets, params = [], []
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k == "weekdays" and isinstance(v, (list, tuple, set)):
                v = json.dumps(sorted({int(x) for x in v if 0 <= int(x) <= 6}))
            elif k == "msg_ids" and isinstance(v, list):
                v = json.dumps(v[-12:])
            sets.append(f"{k}=?")
            params.append(v)
        if not sets:
            return self.get_reminder(rid)
        params.append(int(rid))
        with self._lock:
            self.db.execute(f"UPDATE reminders SET {', '.join(sets)} WHERE id=?", params)
            self.db.commit()
            row = self.db.execute("SELECT * FROM reminders WHERE id=?", (int(rid),)).fetchone()
            return self._unpack_reminder(row)

    def append_reminder_msg(self, rid: int, chat_id: int, msg_id: int) -> None:
        with self._lock:
            row = self.db.execute("SELECT msg_ids FROM reminders WHERE id=?", (int(rid),)).fetchone()
            if not row:
                return
            try:
                pairs = json.loads(row["msg_ids"] or "[]")
            except ValueError:
                pairs = []
            pair = [int(chat_id), int(msg_id)]
            if pair not in pairs:
                pairs.append(pair)
            self.db.execute(
                "UPDATE reminders SET msg_ids=? WHERE id=?",
                (json.dumps(pairs[-12:]), int(rid)),
            )
            self.db.commit()

    def find_reminder_by_msg(self, chat_id: int, msg_id: int) -> dict | None:
        target = [int(chat_id), int(msg_id)]
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM reminders WHERE msg_ids LIKE ? ORDER BY id DESC LIMIT 30",
                (f"%{int(msg_id)}%",),
            ).fetchall()
            for r in rows:
                d = self._unpack_reminder(r)
                if d and target in (d.get("msg_ids") or []):
                    return d
            return None
