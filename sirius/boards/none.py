"""Режим работы без подключённой доски задач (`BOARD_PROVIDER=none`)."""
from __future__ import annotations

from datetime import date

from .base import BoardAdapter, BoardSnapshot


class NullBoardAdapter(BoardAdapter):
    provider_name = "none"

    def is_configured(self) -> bool:
        return False

    def test_connection(self) -> dict:
        return {"ok": True, "provider": "none", "note": "Работа без доски задач"}

    def load_snapshot(self, today: date) -> BoardSnapshot:
        return BoardSnapshot(provider="none", board_title="Доска не подключена")

    def apply_action(self, action: dict, actor: str) -> str:
        return "🤷 Доска задач ещё не подключена."
