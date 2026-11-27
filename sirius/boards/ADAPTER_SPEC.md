# Спецификация адаптера доски задач (`BoardAdapter`) для AI-агента

Этот документ предназначен для **Codex / Antigravity / Claude Code** на этапе онбординга, когда команда использует систему ведения задач, отличную от встроенного YouGile (например: **Kaiten, Яндекс Трекер, Linear, Trello, Jira, Notion, Asana, ClickUp, Bitrix24** или внутренний REST/GraphQL API).

## Что должен сделать агент при подключении другого трекера

1. Узнать название трекера у пользователя (или попросить ссылку на документацию его API).
2. Найти официальную документацию REST/GraphQL API этого трекера (через веб-поиск или ссылку пользователя) и коротко объяснить пользователю, где в интерфейсе сервиса выпустить API-токен.
3. Записать токен и базовые параметры (URL, ID доски/очереди/пространства) в `.env` и выставить в `config.env`:
   ```ini
   BOARD_PROVIDER=custom
   ```
4. Создать файл `sirius/boards/custom.py` с классом `CustomBoardAdapter(BoardAdapter)` (наследник `sirius.boards.base.BoardAdapter`), используя только стандартную библиотеку Python (`urllib.request`, `json`) — никаких лишних внешних пакетов ставить не нужно.
5. Проверить работу коннектора командой:
   ```bash
   .venv/bin/python scripts/check_board.py
   ```

## Контракт `CustomBoardAdapter`

```python
from __future__ import annotations
from datetime import date
from .base import BoardAdapter, BoardColumn, BoardSnapshot, TaskItem, classify_column


class CustomBoardAdapter(BoardAdapter):
    provider_name = "custom"

    def __init__(self, cfg, store=None):
        self.cfg = cfg
        self.store = store
        # Читайте свои ключи из os.environ или load_env_file(PROJECT_DIR / ".env")

    def is_configured(self) -> bool:
        """True, если токен и идентификатор доски/проекта заданы."""
        ...

    def test_connection(self) -> dict:
        """Делает реальный лёгкий запрос к API трекера и возвращает словарь с ok=True
        и списком доступных досок/колонок."""
        ...

    def load_snapshot(self, today: date) -> BoardSnapshot:
        """Читает колонки/статусы и активные задачи доски и возвращает BoardSnapshot.
        Для каждой колонки вызовите classify_column(title, self.cfg.board_backlog_columns, self.cfg.board_done_columns),
        либо явно проставьте kind = 'work' | 'backlog' | 'done'."""
        ...

    def apply_action(self, action: dict, actor: str) -> str:
        """Выполняет одну подтверждённую пользователем операцию и возвращает короткую
        человеческую строку результата (начиная с ✅ при успехе или 🤔/💥 при отказе).

        Поддерживаемые поля action['op']:
        - 'create': title, column, assign, deadline (YYYY-MM-DD), description
        - 'complete': task (id или short_id)
        - 'reopen': task
        - 'move': task, column
        - 'set_deadline': task, value (YYYY-MM-DD)
        - 'clear_deadline': task
        - 'assign': task, value (имя участника)
        - 'append_description': task, value (текст)
        """
        ...
```

## Важные правила безопасности

- Никогда не меняйте и не удаляйте реальные задачи пользователя во время `check_board.py`: скрипт вызывает только чтение (`test_connection` и `load_snapshot`).
- Сохраняйте текст описания задачи, написанный людьми: при `append_description` дописывайте новый блок ниже существующего текста, а не затирайте его.
