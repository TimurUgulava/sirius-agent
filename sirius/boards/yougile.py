"""Универсальный коннектор YouGile API v2 для любой структуры колонок команды.

Поддерживает:
- выбор конкретной доски `YOUGILE_BOARD_ID`, первой доски проекта `YOUGILE_PROJECT_ID`
  или помесячных досок (`YOUGILE_BOARD_MODE=monthly` — по названию месяца);
- произвольные колонки команды (автоопределение рабочих колонок, бэклога и готового);
- чтение задач, сроков, ответственных и прямых ссылок;
- операции с подтверждением: create, complete, reopen, move, set_deadline,
  clear_deadline, assign, append_description.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request

from .. import names
from .base import BoardAdapter, BoardColumn, BoardSnapshot, TaskItem, classify_column

log = logging.getLogger("sirius.boards.yougile")

MONTHS_RU = (
    "январь", "февраль", "март", "апрель", "май", "июнь",
    "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
)


class YouGileError(RuntimeError):
    pass


class YouGileBoardAdapter(BoardAdapter):
    provider_name = "yougile"

    def __init__(self, cfg, store=None):
        self.cfg = cfg
        self.store = store
        self.base = (cfg.yougile_base or "https://ru.yougile.com/api-v2").rstrip("/")
        self.key = cfg.yougile_key or ""

    def is_configured(self) -> bool:
        return bool(self.key and (self.cfg.yougile_board_id or self.cfg.yougile_project_id))

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        url = self.base + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.key}",
                "Content-Type": "application/json",
            },
        )
        last_err = "?"
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    raw = r.read()
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < 2:
                    time.sleep(15)
                    continue
                if 500 <= e.code < 600 and attempt < 2:
                    time.sleep(3 * (attempt + 1))
                    continue
                raise YouGileError(
                    f"YouGile {method} {path}: HTTP {e.code} {e.read()[:200].decode('utf-8', 'replace')}"
                ) from None
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last_err = str(e)
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
                    continue
        raise YouGileError(f"YouGile недоступен: {last_err}")

    def _paged(self, path: str, **params) -> list[dict]:
        out: list[dict] = []
        offset = 0
        while True:
            q = urllib.parse.urlencode({**params, "limit": 100, "offset": offset})
            d = self._request("GET", f"{path}?{q}")
            out.extend(d.get("content") or [])
            if not (d.get("paging") or {}).get("next"):
                return out
            offset += 100

    def test_connection(self) -> dict:
        projects = self._paged("/projects")
        boards = self._paged("/boards")
        users = self._paged("/users")
        return {
            "ok": True,
            "provider": "yougile",
            "projects_count": len(projects),
            "boards_count": len(boards),
            "users_count": len(users),
            "projects": [{"id": p["id"], "title": p.get("title", "")} for p in projects[:20]],
            "boards": [
                {"id": b["id"], "title": b.get("title", ""), "projectId": b.get("projectId", "")}
                for b in boards[:30]
            ],
        }

    def _pick_board(self, today: date) -> dict:
        if self.cfg.yougile_board_id:
            return self._request("GET", f"/boards/{self.cfg.yougile_board_id}")

        boards = [
            b for b in self._paged("/boards")
            if not self.cfg.yougile_project_id or b.get("projectId") == self.cfg.yougile_project_id
        ]
        if not boards:
            raise YouGileError("В указанном проекте YouGile не найдено ни одной доски")

        if self.cfg.yougile_board_mode == "monthly":
            want = MONTHS_RU[today.month - 1]
            for b in boards:
                if want in (b.get("title") or "").strip().lower():
                    return b
        return boards[0]

    def load_snapshot(self, today: date) -> BoardSnapshot:
        board = self._pick_board(today)
        board_id = board["id"]
        users_raw = self._paged("/users")
        user_map = {
            u["id"]: names.canon(u.get("realName") or u.get("name") or u.get("email") or "?")
            for u in users_raw if u.get("id")
        }
        cols_raw = [c for c in self._paged("/columns", boardId=board_id) if not c.get("deleted")]

        columns: list[BoardColumn] = []
        company_tail = (self.cfg.yougile_company_id or "").split("-")[-1]
        for col in cols_raw:
            kind = classify_column(
                col.get("title", ""),
                self.cfg.board_backlog_columns,
                self.cfg.board_done_columns,
            )
            tasks_raw = self._paged("/task-list", columnId=col["id"])
            items: list[TaskItem] = []
            for t in tasks_raw:
                if t.get("deleted") or t.get("archived"):
                    continue
                dl_str: str | None = None
                dl_obj = t.get("deadline") or {}
                if isinstance(dl_obj, dict) and dl_obj.get("deadline"):
                    ts_ms = int(dl_obj["deadline"])
                    dl_str = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).date().isoformat()
                comp = bool(t.get("completed"))
                comp_date: str | None = None
                if comp and t.get("completedTimestamp"):
                    comp_date = datetime.fromtimestamp(
                        int(t["completedTimestamp"]) / 1000, tz=timezone.utc
                    ).date().isoformat()

                short_id = str(t.get("idTaskProject") or t.get("idTaskCommon") or t["id"][:8])
                url = f"https://ru.yougile.com/team/{company_tail}/#{short_id}" if company_tail else ""
                assignees = [user_map.get(uid, "?") for uid in (t.get("assigned") or [])]
                items.append(
                    TaskItem(
                        id=t["id"],
                        short_id=short_id,
                        title=(t.get("title") or "").strip(),
                        column_id=col["id"],
                        column_title=col.get("title") or "",
                        assignees=assignees,
                        deadline=dl_str,
                        completed=comp,
                        completed_date=comp_date,
                        description=(t.get("description") or "").strip(),
                        url=url,
                    )
                )
            columns.append(BoardColumn(id=col["id"], title=col.get("title") or "", kind=kind, tasks=items))

        return BoardSnapshot(
            provider="yougile",
            board_title=board.get("title") or "YouGile",
            columns=columns,
            users=user_map,
        )

    def _resolve_user_id(self, snap: BoardSnapshot, human_name: str) -> str | None:
        want = names.canon(human_name).lower()
        for uid, uname in snap.users.items():
            if uname.lower() == want or want in uname.lower():
                return uid
        return None

    def _resolve_column_id(self, snap: BoardSnapshot, col_name: str | None) -> str | None:
        if not snap.columns:
            return None
        if not col_name:
            work = [c for c in snap.columns if c.kind == "work"]
            return (work[0] if work else snap.columns[0]).id
        want = col_name.strip().lower()
        for c in snap.columns:
            if c.title.strip().lower() == want or want in c.title.strip().lower():
                return c.id
        return None

    def apply_action(self, action: dict, actor: str) -> str:
        op = str(action.get("op") or "").strip()
        snap = self.load_snapshot(date.today())

        if op == "create":
            title = str(action.get("title") or "").strip()
            if not title:
                return "🤔 Не указано название новой задачи."
            col_id = self._resolve_column_id(snap, action.get("column"))
            if not col_id:
                return "💥 На доске нет подходящей колонки."
            body: dict = {"title": title, "columnId": col_id}
            if action.get("description"):
                body["description"] = str(action["description"])
            if action.get("assign"):
                uid = self._resolve_user_id(snap, str(action["assign"]))
                if uid:
                    body["assigned"] = [uid]
            if action.get("deadline"):
                dt = datetime.fromisoformat(str(action["deadline"])[:10]).replace(
                    hour=18, minute=0, tzinfo=timezone.utc
                )
                body["deadline"] = {"deadline": int(dt.timestamp() * 1000)}
            self._request("POST", "/tasks", body)
            return f"✅ Создана задача «{title}»"

        task_ref = str(action.get("task") or "")
        task = snap.find_task(task_ref)
        if not task:
            return f"🤷 Карточка «{task_ref}» не найдена на доске."

        if op == "complete":
            self._request("PUT", f"/tasks/{task.id}", {"completed": True})
            return f"✅ Закрыта задача «{task.title}»"

        if op == "reopen":
            self._request("PUT", f"/tasks/{task.id}", {"completed": False})
            return f"↩️ Переоткрыта задача «{task.title}»"

        if op == "move":
            col_id = self._resolve_column_id(snap, str(action.get("column") or ""))
            if not col_id:
                return f"🤔 Колонка «{action.get('column')}» не найдена."
            self._request("PUT", f"/tasks/{task.id}", {"columnId": col_id})
            return f"➡️ «{task.title}» перенесена в «{action.get('column')}»"

        if op == "set_deadline":
            val = str(action.get("value") or "")[:10]
            dt = datetime.fromisoformat(val).replace(hour=18, minute=0, tzinfo=timezone.utc)
            self._request("PUT", f"/tasks/{task.id}", {"deadline": {"deadline": int(dt.timestamp() * 1000)}})
            return f"📅 Срок «{task.title}» → {val}"

        if op == "clear_deadline":
            self._request("PUT", f"/tasks/{task.id}", {"deadline": None})
            return f"📅 Снят срок у «{task.title}»"

        if op == "assign":
            who = str(action.get("value") or "")
            uid = self._resolve_user_id(snap, who)
            if not uid:
                return f"🤔 Участник «{who}» не найден в YouGile."
            self._request("PUT", f"/tasks/{task.id}", {"assigned": [uid]})
            return f"👤 Назначен {who} на «{task.title}»"

        if op == "append_description":
            extra = str(action.get("value") or "").strip()
            merged = (task.description + "\n\n" + extra).strip() if task.description else extra
            self._request("PUT", f"/tasks/{task.id}", {"description": merged})
            return f"📝 Дополнено описание «{task.title}»"

        return f"🤔 Неизвестная операция доски: {op}"
