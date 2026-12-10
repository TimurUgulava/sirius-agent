"""Оформление ответов для Telegram: лёгкий markdown от модели → HTML."""
from __future__ import annotations

import html
import re

from . import names

_UNDER_SPAN = re.compile(r"__(.+?)__")
_UNDER_SKIP = re.compile(r"(\s*[^\w\s.,:;!?()«»\"'\-–—/%№+&]+\s*|^\s+|\s+$)")


def under_words(text: str) -> str:
    def one(m: re.Match) -> str:
        inner = m.group(1)
        if any(ch in inner for ch in "*=`") or "://" in inner:
            return m.group(0)
        out = []
        for i, part in enumerate(_UNDER_SKIP.split(inner)):
            if not part:
                continue
            out.append(part if i % 2 else f"__{part}__")
        return "".join(out)

    return _UNDER_SPAN.sub(one, text or "")


_MD_LINK_HTML = re.compile(
    r"\[([^\]\n]+)\]\((https?://[^\s<>()]+(?:\([^\s<>()]*\)[^\s<>()]*)*)\)"
)


def _inline_html(t: str) -> str:
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t, flags=re.S)
    t = re.sub(r"(?<!\w)\*(?!\s)(.+?)(?<!\s)\*(?!\w)", r"<i>\1</i>", t)
    t = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", t)
    t = re.sub(r"==(.+?)==", r"<b>\1</b>", t)
    t = re.sub(r"__(.+?)__", r"<u>\1</u>", t)
    return t


def to_html(text: str) -> str:
    t = html.escape(names.brand(under_words(text or "")), quote=False)
    links: list[str] = []

    def _stash_link(m: re.Match) -> str:
        label = _inline_html(m.group(1))
        url = m.group(2).replace('"', "&quot;")
        links.append(f'<a href="{url}">{label}</a>')
        return f"\x00LINK{len(links) - 1}\x00"

    t = _MD_LINK_HTML.sub(_stash_link, t)
    t = _inline_html(t)
    for i, a_tag in enumerate(links):
        t = t.replace(f"\x00LINK{i}\x00", a_tag)
    t = re.sub(r"^\s*[▴▾▸]\s*", "", t, flags=re.M)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


LIMIT = 3500


def _hlen(s: str) -> int:
    return len(to_html(s))


def split(text: str, limit: int = LIMIT) -> list[str]:
    text = (text or "").strip()
    if not text:
        return []
    if _hlen(text) <= limit:
        return [text]
    chunks: list[str] = []
    for para in re.split(r"\n{2,}", text):
        for piece in _pieces(para, limit):
            if chunks and _hlen(chunks[-1] + "\n\n" + piece) <= limit:
                chunks[-1] += "\n\n" + piece
            else:
                chunks.append(piece)
    return chunks


def _pieces(para: str, limit: int) -> list[str]:
    if _hlen(para) <= limit:
        return [para]
    raw_limit = int(limit * 0.8)
    out: list[str] = []
    cur = ""
    for line in para.split("\n"):
        while len(line) > raw_limit:
            cut = line.rfind(" ", 0, raw_limit)
            cut = cut if cut > raw_limit // 2 else raw_limit
            if cur:
                out.append(cur)
                cur = ""
            out.append(line[:cut].rstrip())
            line = line[cut:].lstrip()
        if cur and _hlen(cur + "\n" + line) > limit:
            out.append(cur)
            cur = line
        else:
            cur = line if not cur else cur + "\n" + line
    if cur:
        out.append(cur)
    return out


_HEADER = re.compile(
    r"^(?P<lead>[🎙✅📋❓🧵]\s*)(?P<body>[^*\n:]{2,120}:?)(?P<rest>[^\n]*)$", re.M
)


def bold_headers(text: str) -> str:
    return _HEADER.sub(
        lambda m: f"{m.group('lead')}**{m.group('body').strip()}**{m.group('rest')}",
        text or "",
    )
