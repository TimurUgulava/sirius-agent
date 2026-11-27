"""Профиль команды: имя руководителя, название команды, термины, расписание.

Заполняется во время онбординга через Codex / Antigravity (или вручную в
`team_profile.json`) и подставляется в промпты, памятку `/help` и ответы.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "team_profile.json"


@dataclass
class TeamProfile:
    bot_name: str = "Сириус"
    team_name: str = "Команда"
    team_description: str = ""
    owner_name: str = "руководитель"
    owner_username: str = ""
    timezone: str = "Europe/Moscow"
    morning_time: str = "09:00"
    evening_time: str = "19:00"
    wiki_ingest_time: str = "19:05"
    brand_terms: list[str] = field(default_factory=list)
    aliases: dict[str, str] = field(default_factory=dict)

    @property
    def is_customized(self) -> bool:
        return self.team_name not in ("", "Команда") or self.owner_name not in ("", "руководитель")


def load(path: Path | None = None) -> TeamProfile:
    target = path or DEFAULT_PATH
    if not target.exists():
        return TeamProfile()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return TeamProfile()
    if not isinstance(raw, dict):
        return TeamProfile()
    fields = TeamProfile.__dataclass_fields__.keys()
    clean = {k: v for k, v in raw.items() if k in fields}
    if "brand_terms" in clean and not isinstance(clean["brand_terms"], list):
        clean["brand_terms"] = []
    if "aliases" in clean and not isinstance(clean["aliases"], dict):
        clean["aliases"] = {}
    return TeamProfile(**clean)


def save(profile: TeamProfile, path: Path | None = None) -> Path:
    target = path or DEFAULT_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(asdict(profile), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target
