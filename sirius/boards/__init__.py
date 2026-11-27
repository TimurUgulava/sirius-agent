"""Универсальный слой подключения доски задач (none | yougile | custom)."""
from __future__ import annotations

import importlib
import logging

from .base import BoardAdapter, BoardColumn, BoardSnapshot, Bottlenecks, TaskItem, analyze_snapshot
from .none import NullBoardAdapter
from .yougile import YouGileBoardAdapter

log = logging.getLogger("sirius.boards")

__all__ = [
    "BoardAdapter",
    "BoardColumn",
    "BoardSnapshot",
    "Bottlenecks",
    "NullBoardAdapter",
    "TaskItem",
    "YouGileBoardAdapter",
    "analyze_snapshot",
    "create_board_adapter",
]


def create_board_adapter(cfg, store=None) -> BoardAdapter:
    provider = (cfg.board_provider or "none").strip().lower()
    if provider == "none":
        return NullBoardAdapter()
    if provider == "yougile":
        if not cfg.yougile_key:
            return NullBoardAdapter()
        return YouGileBoardAdapter(cfg, store=store)
    if provider == "custom":
        try:
            mod = importlib.import_module("sirius.boards.custom")
            cls = getattr(mod, "CustomBoardAdapter")
            return cls(cfg, store=store)
        except Exception as e:
            log.error("Не удалось загрузить sirius.boards.custom (%s) — используется режим без доски", e)
            return NullBoardAdapter()
    log.warning("Неизвестный BOARD_PROVIDER=%r — используется режим без доски", provider)
    return NullBoardAdapter()
