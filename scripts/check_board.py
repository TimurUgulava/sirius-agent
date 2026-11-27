#!/usr/bin/env python3
"""Самопроверка подключённого адаптера доски задач (только чтение)."""
from __future__ import annotations

from datetime import date
import json
from pathlib import Path
import sys

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from sirius import config
from sirius.boards import analyze_snapshot, create_board_adapter


def main() -> int:
    cfg = config.load(PROJECT_DIR, require_token=False)
    adapter = create_board_adapter(cfg)
    conn = adapter.test_connection()
    if not adapter.is_configured():
        print(json.dumps({"ok": True, "provider": cfg.board_provider, "configured": False, "connection": conn}, ensure_ascii=False, indent=2))
        return 0

    snap = adapter.load_snapshot(date.today())
    b = analyze_snapshot(snap, date.today())
    summary = {
        "ok": True,
        "provider": snap.provider,
        "board_title": snap.board_title,
        "columns": [{"title": c.title, "kind": c.kind, "tasks": len(c.tasks)} for c in snap.columns],
        "total_tasks": len(snap.all_tasks()),
        "due_today": len(b.due_today),
        "overdue": len(b.overdue),
        "untidy": len(b.untidy),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
