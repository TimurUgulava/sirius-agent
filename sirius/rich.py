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
    try:
        from aiogram.types import RichTextUrl
    except ImportError:
        RichTextUrl = None
    AVAILABLE = True
except ImportError:
    RichTextUrl = None
    AVAILABLE = False

LIMIT = 30000
MAX_BLOCKS = 200
SPACER = "⠀"  # пустой абзац: соседние блоки Telegram Rich ставит вплотную

_INLINE = re.compile(
    r"`([^`\n]+)`"
    r"|\[([^\]\n]+)\]\((https?://[^\s<>()]+(?:\([^\s<>()]*\)[^\s<>()]*)*)\)"
    r"|\*\*(.+?)\*\*"
    r"|(?<!\w)\*(?!\s)(.+?)(?<!\s)\*(?!\w)"
    r"|==(.+?)=="
    r"|__(.+?)__"
    r"|(https?://[^\s<>\"«»]+)",
    re.S,
)
_MD_LINK_PLAIN = re.compile(
    r"\[([^\]\n]+)\]\((https?://[^\s<>()]+(?:\([^\s<>()]*\)[^\s<>()]*)*)\)"
)
_INLINE_PLAIN = re.compile(
    r"\*\*(.+?)\*\*|(?<!\w)\*(?!\s)(.+?)(?<!\s)\*(?!\w)|`([^`\n]+)`"
    r"|==(.+?)==|__(.+?)__",
    re.S,
)
_URL_TRAIL_CHARS = set(".,;:!?»\"'…")
_BRACKET_PAIRS = {")": "(", "]": "[", "}": "{"}
_HEADING = re.compile(r"^(?P<lead>[^\w\s*]{0,3}\s*)\*\*(?P<t>[^*\n]{2,160})\*\*\s*$")
_BULLET = re.compile(r"^(?P<indent>\s*)(?:[▪•\-–—*]|↳)\s+(?P<t>.+)$")
_NUMBERED = re.compile(r"^(?P<indent>\s*)(?P<n>\d{1,3})[.)]\s+(?P<t>.+)$")
_DIVIDER = re.compile(r"^\s*(?:-{3,}|—{3,}|_{3,}|\*{3,})\s*$")


def _split_url_tail(raw_url: str) -> tuple[str, str]:
    url = raw_url
    tail = ""
    while url:
        ch = url[-1]
        if ch in _URL_TRAIL_CHARS:
            tail = ch + tail
            url = url[:-1]
        elif ch in _BRACKET_PAIRS and url.count(ch) > url.count(_BRACKET_PAIRS[ch]):
            tail = ch + tail
            url = url[:-1]
        else:
            break
    return url, tail


def _is_valid_http_url(url: str) -> bool:
    idx = url.find("://")
    return idx > 0 and len(url) - (idx + 3) >= 3


def _append_str(parts: list, s: str) -> None:
    if not s:
        return
    if parts and isinstance(parts[-1], str):
        parts[-1] += s
    else:
        parts.append(s)


def plain(text: str) -> str:
    """Убирает markdown-разметку для промежуточных правок стриминга."""
    out = _MD_LINK_PLAIN.sub(
        lambda m: m.group(2) if m.group(1).strip() == m.group(2).strip()
        else f"{m.group(1)} ({m.group(2)})",
        text or "",
    )
    for _ in range(3):
        new = _INLINE_PLAIN.sub(lambda m: next(g for g in m.groups() if g is not None), out)
        if new == out:
            break
        out = new
    for mark in ("**", "==", "__", "`"):
        out = out.replace(mark, "")
    return out


def inline(text: str):
    if not AVAILABLE and RichTextUrl is None:
        return text
    text = fmt.under_words(names.brand(text or ""))
    parts: list = []
    pos = 0
    for m in _INLINE.finditer(text):
        if m.start() > pos:
            _append_str(parts, text[pos:m.start()])
        if m.group(1) is not None:
            parts.append(RichTextCode(text=m.group(1)))
        elif m.group(2) is not None:
            label, url = m.group(2), m.group(3)
            if RichTextUrl is not None and _is_valid_http_url(url):
                parts.append(RichTextUrl(text=inline(label), url=url))
            elif label.strip() == url.strip():
                _append_str(parts, url)
            else:
                _append_str(parts, f"{label} ({url})")
        elif m.group(4) is not None:
            parts.append(RichTextBold(text=inline(m.group(4))))
        elif m.group(5) is not None:
            parts.append(RichTextItalic(text=inline(m.group(5))))
        elif m.group(6) is not None:
            parts.append(RichTextMarked(text=inline(m.group(6))))
        elif m.group(7) is not None:
            parts.append(RichTextUnderline(text=inline(m.group(7))))
        else:
            url, tail = _split_url_tail(m.group(8))
            if RichTextUrl is not None and _is_valid_http_url(url):
                parts.append(RichTextUrl(text=url, url=url))
            else:
                _append_str(parts, url)
            if tail:
                _append_str(parts, tail)
        pos = m.end()
    if pos < len(text):
        _append_str(parts, text[pos:])
    if not parts:
        return ""
    return parts[0] if len(parts) == 1 and isinstance(parts[0], str) else parts


def build_parts(text: str) -> list:
    """Строит список `InputRichMessage` с компактными заголовками и воздухом между пунктами."""
    if not AVAILABLE or not (text or "").strip():
        return []
    blocks: list = []
    para: list[str] = []
    lines = (text or "").strip().splitlines()
    i = 0
    first_heading = True
    need_spacer = False

    def emit_spacer() -> None:
        nonlocal need_spacer
        if need_spacer:
            need_spacer = False
            if blocks and not isinstance(blocks[-1], (InputRichBlockSectionHeading, InputRichBlockDivider)):
                blocks.append(InputRichBlockParagraph(text=SPACER))

    def flush_para() -> None:
        if para:
            emit_spacer()
            blocks.append(InputRichBlockParagraph(text=inline("\n".join(para))))
            para.clear()

    while i < len(lines):
        ln = lines[i].rstrip()
        s = ln.strip()
        if not s:
            flush_para()
            if blocks:
                need_spacer = True
            i += 1
            continue
        if _DIVIDER.match(s):
            flush_para()
            need_spacer = False
            blocks.append(InputRichBlockDivider())
            i += 1
            continue
        hm = _HEADING.match(s)
        if hm:
            flush_para()
            emit_spacer()
            title = (hm.group("lead") + hm.group("t")).strip()
            blocks.append(InputRichBlockSectionHeading(
                text=inline(title),
                size=4 if first_heading else 5,
            ))
            first_heading = False
            i += 1
            continue
        first_heading = False
        bm = _BULLET.match(ln)
        if bm:
            nested = ln.lstrip().startswith("↳") or len(bm.group("indent")) >= 2
            if not nested and para:
                flush_para()
                need_spacer = True
            para.append(("   ↳ " if nested else "▪ ") + bm.group("t").strip())
            i += 1
            continue
        nm = _NUMBERED.match(ln)
        if nm:
            flush_para()
            items = []
            while i < len(lines):
                m = _NUMBERED.match(lines[i])
                if not m:
                    break
                items.append(InputRichBlockListItem(
                    blocks=[InputRichBlockParagraph(text=inline(m.group("t").strip()))],
                    value=int(m.group("n")),
                    type="1",
                ))
                i += 1
            emit_spacer()
            blocks.append(InputRichBlockList(items=items))
            continue
        if s.startswith(">"):
            flush_para()
            q_lines = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                q_lines.append(lines[i].strip().lstrip(">").strip())
                i += 1
            emit_spacer()
            blocks.append(InputRichBlockBlockQuotation(
                blocks=[InputRichBlockParagraph(text=inline("\n".join(q_lines)))]
            ))
            continue
        if s.startswith("```"):
            flush_para()
            lang = s[3:].strip()
            i += 1
            code_lines = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1
            emit_spacer()
            blocks.append(InputRichBlockPreformatted(text="\n".join(code_lines), language=lang or None))
            continue
        if para and para[0].lstrip().startswith(("▪ ", "↳ ")):
            flush_para()
            need_spacer = True
        para.append(s)
        i += 1

    flush_para()
    if not blocks:
        return []
    messages = []
    for start in range(0, len(blocks), MAX_BLOCKS):
        chunk = list(blocks[start:start + MAX_BLOCKS])
        while chunk and isinstance(chunk[0], InputRichBlockParagraph) and getattr(chunk[0], "text", None) == SPACER:
            chunk.pop(0)
        while chunk and isinstance(chunk[-1], InputRichBlockParagraph) and getattr(chunk[-1], "text", None) == SPACER:
            chunk.pop()
        if chunk:
            messages.append(InputRichMessage(blocks=chunk))
    return messages
