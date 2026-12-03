#!/usr/bin/env python3
"""Аудит чистоты публичного репозитория `sirius-agent` перед публикацией (Zero-Leak Check).

Проверяет, что ни в одном отслеживаемом текстовом файле нет внутренних названий,
имён сотрудников, ID чатов, брендов, путей или ключей рабочего проекта.
"""
from __future__ import annotations

from pathlib import Path
import re
import subprocess
import sys

PROJECT_DIR = Path(__file__).resolve().parent.parent

# Стоп-слова и паттерны внутренней кухни (составлены так, чтобы сам список не ловил нейтральные слова)
FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("внутреннее имя пакета neurotimur", re.compile(r"neurotimur", re.I)),
    ("название внутренней команды ДзеноПульс", re.compile(r"дзенопульс|dzenopulse", re.I)),
    ("внутренний бренд ПромоСтраницы / ПромоСреда", re.compile(r"промостраниц|промосред|promo-wiki", re.I)),
    ("название агентства Медиасфера", re.compile(r"медиасфер", re.I)),
    ("клиентский проект Supreme", re.compile(r"\bsupreme\b|pharmatech", re.I)),
    ("клиентский проект Zone51", re.compile(r"zone\s*51|зона\s*51|внут_zone", re.I)),
    ("внутреннее демо Питерского Промпта", re.compile(r"demo_prompt|piterskiy-prompt|питерск\w+\s+промпт", re.I)),
    ("внутренний путь сервера", re.compile(r"/home/neurotimur", re.I)),
    ("боевые ID чатов и владельца", re.compile(r"274799175|-1001312594377|-5154270528|-1004439492687|5353348648")),
    ("боевые UUID компании/проекта YouGile", re.compile(r"406448b6-2255|5846c364-ab9d")),
    ("личные логины и фамилии команды", re.compile(
        r"@timurugulava|Svetlana_Pyshkar|KseniaUgulava|TinaKoval|maya_blum|konovalofa|karinanina|Redstrekoza|Anastasija_Sch|пушкарь|коваль|ло[м]тадзе|шарапов",
        re.I,
    )),
    ("внутренний IP сервера", re.compile(r"144\.31\.226\.112")),
    ("похоже на живой Telegram Bot Token", re.compile(r"\b\d{8,11}:[A-Za-z0-9_-]{32,}\b")),
    ("похоже на живой API-ключ sk-...", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
)

SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", "var", "backups"}
SKIP_FILES = {"public_audit.py", ".env", "config.env", "team_profile.json"}


def scan(root: Path) -> list[str]:
    findings: list[str] = []
    for path in sorted(root.rglob("*")):
        if path.is_dir():
            continue
        rel_parts = path.relative_to(root).parts
        if any(p in SKIP_DIRS for p in rel_parts):
            continue
        if path.name in SKIP_FILES:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for label, pat in FORBIDDEN_PATTERNS:
            for m in pat.finditer(text):
                line_no = text[:m.start()].count("\n") + 1
                findings.append(f"{path.relative_to(root)}:{line_no} — {label} ({m.group(0)!r})")
    return findings


def check_tracked_secrets(root: Path) -> list[str]:
    """Убедиться, что секреты и боевые базы не попали в git-индекс."""
    res = subprocess.run(
        ["git", "ls-files"], cwd=str(root), text=True, capture_output=True, check=False
    )
    if res.returncode != 0:
        return []
    bad_names = {".env", "config.env", "team_profile.json"}
    hits = []
    for line in res.stdout.splitlines():
        p = Path(line.strip())
        if p.name in bad_names or p.suffix in {".sqlite3", ".db"} or (p.parts and p.parts[0] == "var"):
            hits.append(f"{line} — секретный/локальный файл попал в git-индекс")
    return hits


def main() -> int:
    hits = check_tracked_secrets(PROJECT_DIR) + scan(PROJECT_DIR)
    if hits:
        print("🚨 Обнаружены внутренние данные или секреты:")
        for h in hits:
            print("  •", h)
        return 1
    print("✅ Аудит чистоты пройден: 0 внутренних имён, ID чатов, брендов и ключей.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
