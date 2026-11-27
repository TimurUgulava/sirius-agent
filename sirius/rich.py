"""Поддержка Rich Messages (Telegram Bot API 10.1+, aiogram >= 3.30) с фолбэком в HTML."""
from __future__ import annotations

import re

from . import fmt, names

try:
    from aiogram.types import (
        InputRichBlockBlockQuotation,
        InputRichBlockDetails,
        InputRichBlockDivider,
        InputRichBlockList,
        InputRichBlockListItem,
        InputRichBlockParagraph,
        InputRichBlockPreformatted,
        InputRichBlockSectionHeading,
        InputRichMessage,
        RichTextBold,
        RichTextCode,
        RichTextItalic,
        RichTextMarked,
        RichTextUnderline,
    )
    AVAILABLE = True
except ImportError:
    AVAILABLE = False

LIMIT = 30000
MAX_BLOCKS = 200

_INLINE = re.compile(
    r"\*\*(.+?)\*\*|(?<!\w)\*(?!\s)(.+?)(?<!\s)\*(?!\w)|`([^`\n]+)`"
    r"|==(.+?)==|__(.+?)__",
    re.S,
)
_HEADING = re.compile(r"^(?P<lead>[^\w\s*]{0,3}\s*)\*\*(?P<t>[^*\n]{2,160})\*\*\s*$")
_BULLET = re.compile(r"^(?P<indent>\s*)(?:[▪•\-–—*]|↳)\s+(?P<t>.+)$")
_NUMBERED = re.compile(r"^(?P<indent>\s*)(?P<n>\d{1,3})[.)]\s+(?P<t>.+)$")
_DIVIDER = re.compile(r"^\s*(?:-{3,}|—{3,}|_{3,}|\*{3,})\s*$")


def plain(text: str) -> str:
    """Убирает markdown-разметку для промежуточных правок стриминга."""
    out = text or ""
    for _ in range(3):
        new = _INLINE.sub(lambda m: next(g for g in m.groups() if g is not None), out)
        if new == out:
            break
        out = new
    for mark in ("**", "==", "__", "`"):
        out = out.replace(mark, "")
    return out


def inline(text: str):
    if not AVAILABLE:
        return text
    text = fmt.under_words(names.brand(text or ""))
    parts: list = []
    pos = 0
    for m in _INLINE.finditer(text):
        if m.start() > pos:
            parts.append(text[pos:m.start()])
        if m.group(1) is not None:
            parts.append(RichTextBold(text=inline(m.group(1))))
        elif m.group(2) is not None:
            parts.append(RichTextItalic(text=inline(m.group(2))))
        elif m.group(3) is not None:
            parts.append(RichTextCode(text=m.group(3)))
        elif m.group(4) is not None:
            parts.append(RichTextMarked(text=inline(m.group(4))))
        elif m.group(5) is not None:
            parts.append(RichTextUnderline(text=inline(m.group(5))))
        pos = m.end()
    if pos < len(text):
        parts.append(text[pos:])
    if not parts:
        return ""
    return parts[0] if len(parts) == 1 and isinstance(parts[0], str) else parts


def build_parts(text: str) -> list:
    """Строит список `InputRichMessage` или пустой список, если Rich недоступен."""
    if not AVAILABLE or not (text or "").strip():
        return []
    blocks: list = []
    lines = (text or "").strip().splitlines()
    i = 0
    first_heading = True
    while i < len(lines):
        ln = lines[i]
        s = ln.strip()
        if not s:
            i += 1
            continue
        if _DIVIDER.match(s):
            blocks.append(InputRichBlockDivider())
            i += 1
            continue
        hm = _HEADING.match(s)
        if hm:
            title = (hm.group("lead") + hm.group("t")).strip()
            blocks.append(InputRichBlockSectionHeading(text=title, level=1 if first_heading else 2))
            first_heading = False
            i += 1
            continue
        bm = _BULLET.match(ln)
        if bm:
            items = []
            while i < len(lines):
                m = _BULLET.match(lines[i])
                if not m:
                    break
                items.append(InputRichBlockListItem(text=inline(m.group("t").strip())))
                i += 1
            blocks.append(InputRichBlockList(items=items, ordered=False))
            continue
        nm = _NUMBERED.match(ln)
        if nm:
            items = []
            while i < len(lines):
                m = _NUMBERED.match(lines[i])
                if not m:
                    break
                items.append(InputRichBlockListItem(text=inline(m.group("t").strip())))
                i += 1
            blocks.append(InputRichBlockList(items=items, ordered=True))
            continue
        if s.startswith(">"):
            q_lines = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                q_lines.append(lines[i].strip().lstrip(">").strip())
                i += 1
            blocks.append(InputRichBlockBlockQuotation(text=inline("\n".join(q_lines))))
            continue
        if s.startswith("```"):
            lang = s[3:].strip()
            i += 1
            code_lines = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1
            blocks.append(InputRichBlockPreformatted(text="\n".join(code_lines), language=lang or None))
            continue
        blocks.append(InputRichBlockParagraph(text=inline(s)))
        i += 1

    if not blocks:
        return []
    messages = []
    for start in range(0, len(blocks), MAX_BLOCKS):
        messages.append(InputRichMessage(blocks=blocks[start:start + MAX_BLOCKS]))
    return messages
