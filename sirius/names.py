"""Нормализация имён участников и брендов команды."""
from __future__ import annotations

import re
import unicodedata

_ALIASES: dict[str, str] = {}
_BRANDS: list[tuple[re.Pattern, str]] = []


def configure(aliases: dict[str, str] | None = None,
              brand_terms: list[str] | None = None) -> None:
    """Подключить алиасы имён и каноническое написание брендов из профиля команды."""
    global _ALIASES, _BRANDS
    _ALIASES = {
        unicodedata.normalize("NFKC", k).strip().lower(): v.strip()
        for k, v in (aliases or {}).items()
        if k and v
    }
    compiled: list[tuple[re.Pattern, str]] = []
    for term in brand_terms or []:
        t = term.strip()
        if len(t) >= 3:
            pat = re.compile(re.escape(t), re.IGNORECASE)
            compiled.append((pat, t))
    _BRANDS = compiled


def canon(name: str | None) -> str:
    if not name:
        return "?"
    flat = unicodedata.normalize("NFKC", name).strip()
    if not flat:
        return "?"
    return _ALIASES.get(flat.lower(), flat)


def brand(text: str) -> str:
    out = text or ""
    for pat, target in _BRANDS:
        out = pat.sub(target, out)
    return out


def is_placeholder(label: str) -> bool:
    low = (label or "").strip().lower()
    return low.startswith("speaker ") or low.startswith("спикер ")


def speaker_hints(transcript: str, known_names: list[str] | None = None,
                  min_hits: int = 2) -> list[str]:
    """Подсказки для протокола: если к спикеру обращались чужим именем."""
    if not known_names:
        return []
    lines = [ln for ln in (transcript or "").split("\n") if ":" in ln]
    patterns = {
        nm: re.compile(rf"(?:^|[\s,])\s*{re.escape(nm.split()[0])}(?=[,!?.…]|\s*$)", re.I)
        for nm in known_names if nm and nm.strip()
    }
    hits: dict[str, dict[str, int]] = {}
    prev_label, prev_text = None, ""
    for line in lines:
        label, _, text = line.partition(":")
        label = label.strip()
        if prev_label and prev_label != label:
            addressed_prev = {nm for nm, pat in patterns.items() if pat.search(prev_text)}
            addressed_now = {nm for nm, pat in patterns.items() if pat.search(text)}
            for nm in addressed_prev - addressed_now:
                hits.setdefault(label, {}).setdefault(nm, 0)
                hits[label][nm] += 1
        prev_label, prev_text = label, text

    out: list[str] = []
    for label, by_name in hits.items():
        own = None if is_placeholder(label) else canon(label).split()[0]
        foreign = {n: c for n, c in by_name.items() if n.split()[0] != own and c >= min_hits}
        if not foreign:
            continue
        who = ", ".join(f"«{n}» ({c})" for n, c in sorted(foreign.items(), key=lambda x: -x[1]))
        others = ", ".join(sorted(foreign))
        if own is None:
            out.append(f"«{label}» — нераспознанный голос; откликается на {who} (вероятно, {others})")
        else:
            out.append(f"под подписью «{label}» откликается {others}: обращения {who}")
    return out
