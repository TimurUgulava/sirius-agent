"""Реестр открытых и завершённых дел по проектным чатам для Sirius Agent."""
from __future__ import annotations

from datetime import date, datetime, timezone


def _iso_date(value: date | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value.isoformat()
    s = str(value).strip()[:10]
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        return None


class ProjectItems:
    """CRUD-хранилище проектных дел поверх SQLite-таблицы `project_items`."""

    def __init__(self, store) -> None:
        self.store = store

    def list(self, project: str, *, status: str | None = "open") -> list[dict]:
        code = (project or "").strip().casefold()
        with self.store._lock:
            if status is None:
                rows = self.store.db.execute(
                    "SELECT * FROM project_items WHERE project=? ORDER BY id", (code,)
                ).fetchall()
            else:
                rows = self.store.db.execute(
                    "SELECT * FROM project_items WHERE project=? AND status=? ORDER BY id",
                    (code, status),
                ).fetchall()
        return [dict(r) for r in rows]

    def get(self, project: str, item_id: int) -> dict | None:
        code = (project or "").strip().casefold()
        with self.store._lock:
            row = self.store.db.execute(
                "SELECT * FROM project_items WHERE project=? AND id=?", (code, int(item_id))
            ).fetchone()
        return dict(row) if row else None

    def create(
        self,
        project: str,
        *,
        title: str,
        owner: str | None = None,
        waiting_for: str | None = None,
        due: date | str | None = None,
        details: str | None = None,
        opened_on: date | str | None = None,
        movement_ts: datetime | str | None = None,
        source_ref: str | None = None,
    ) -> dict:
        code = (project or "").strip().casefold()
        clean_title = " ".join((title or "").split()).strip(" .")[:120]
        if not code or not clean_title:
            raise ValueError("Нужны код проекта и название дела")
        now = datetime.now(timezone.utc)
        mv = movement_ts.isoformat() if isinstance(movement_ts, datetime) else (str(movement_ts) if movement_ts else now.isoformat())
        opened = _iso_date(opened_on) or now.date().isoformat()
        with self.store._lock, self.store.db:
            cur = self.store.db.execute(
                "INSERT INTO project_items "
                "(project, title, owner, waiting_for, due, details, status, opened_on, last_movement, source_ref, revision) "
                "VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, 1)",
                (
                    code,
                    clean_title,
                    (owner or "").strip()[:40] or None,
                    (waiting_for or "").strip()[:40] or None,
                    _iso_date(due),
                    (details or "").strip()[:1500] or None,
                    opened,
                    mv,
                    (source_ref or "").strip()[:240] or None,
                ),
            )
            iid = int(cur.lastrowid)
        return self.get(code, iid) or {}

    def update(
        self,
        project: str,
        item_id: int,
        *,
        title: str | None = ...,  # type: ignore[assignment]
        owner: str | None = ...,  # type: ignore[assignment]
        waiting_for: str | None = ...,  # type: ignore[assignment]
        due: date | str | None = ...,  # type: ignore[assignment]
        details: str | None = ...,  # type: ignore[assignment]
        movement_ts: datetime | str | None = None,
    ) -> dict | None:
        code = (project or "").strip().casefold()
        row = self.get(code, item_id)
        if not row:
            return None
        changes: dict[str, object] = {}
        if title is not ...:
            val = " ".join((title or "").split()).strip(" .")[:120]
            if val and val != row.get("title"):
                changes["title"] = val
        if owner is not ...:
            val = (owner or "").strip()[:40] or None
            if val != row.get("owner"):
                changes["owner"] = val
        if waiting_for is not ...:
            val = (waiting_for or "").strip()[:40] or None
            if val != row.get("waiting_for"):
                changes["waiting_for"] = val
        if due is not ...:
            val = _iso_date(due)
            if val != row.get("due"):
                changes["due"] = val
        if details is not ...:
            val = (details or "").strip()[:1500] or None
            if val != row.get("details"):
                changes["details"] = val
        if not changes:
            return row
        now = datetime.now(timezone.utc)
        mv = movement_ts.isoformat() if isinstance(movement_ts, datetime) else (str(movement_ts) if movement_ts else now.isoformat())
        prev_mv = str(row.get("last_movement") or "")
        changes["last_movement"] = max(prev_mv, mv) if prev_mv else mv
        changes["revision"] = int(row["revision"]) + 1
        cols = ", ".join(f"{k}=?" for k in changes)
        with self.store._lock, self.store.db:
            self.store.db.execute(
                f"UPDATE project_items SET {cols} WHERE project=? AND id=?",
                (*changes.values(), code, int(item_id)),
            )
        return self.get(code, item_id)

    def close(self, project: str, item_id: int, *, reason: str = "Закрыто",
              status: str = "closed", movement_ts: datetime | str | None = None) -> dict | None:
        code = (project or "").strip().casefold()
        row = self.get(code, item_id)
        if not row or row["status"] != "open":
            return row
        now = datetime.now(timezone.utc)
        mv = movement_ts.isoformat() if isinstance(movement_ts, datetime) else (str(movement_ts) if movement_ts else now.isoformat())
        with self.store._lock, self.store.db:
            self.store.db.execute(
                "UPDATE project_items SET status=?, reason=?, last_movement=?, revision=revision+1 "
                "WHERE project=? AND id=?",
                (status, (reason or "Закрыто").strip()[:200], mv, code, int(item_id)),
            )
        return self.get(code, item_id)

    def reopen(self, project: str, item_id: int) -> dict | None:
        code = (project or "").strip().casefold()
        row = self.get(code, item_id)
        if not row or row["status"] == "open":
            return row
        now = datetime.now(timezone.utc).isoformat()
        with self.store._lock, self.store.db:
            self.store.db.execute(
                "UPDATE project_items SET status='open', reason=NULL, last_movement=?, revision=revision+1 "
                "WHERE project=? AND id=?",
                (now, code, int(item_id)),
            )
        return self.get(code, item_id)
