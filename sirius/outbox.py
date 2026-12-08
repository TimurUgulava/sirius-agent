"""Единая точка отправки в Telegram, журнал исходящих и поддержка стриминга."""
from __future__ import annotations

import asyncio
import contextvars
import html
import logging
import re
import time
from contextlib import contextmanager
from types import SimpleNamespace

from . import fmt, modes as modes_mod, rich

log = logging.getLogger("sirius.outbox")

MARK_PREFIX = "mark"
MARK_USEFUL, MARK_NOISE = "useful", "noise"

_NOT_MODIFIED = "message is not modified"
_PARSE_WORDS = (
    "can't parse entities",
    "can't parse",
    "can't find end of",
    "unsupported start tag",
    "unexpected end tag",
    "unclosed start tag",
)
_NETWORK_TYPES = (
    "TelegramNetworkError",
    "TelegramServerError",
    "TelegramRetryAfter",
    "TimeoutError",
    "ClientError",
    "OSError",
)


class Captured(list):
    def __init__(self):
        super().__init__()
        self.pairs: list[tuple[int, int]] = []

    def add(self, chat_id, message_id) -> None:
        try:
            pair = (int(chat_id), int(message_id))
        except (TypeError, ValueError):
            return
        if pair not in self.pairs:
            self.pairs.append(pair)
            self.append(pair[1])


_capture: contextvars.ContextVar = contextvars.ContextVar("outbox_capture", default=None)


@contextmanager
def capture():
    box = Captured()
    tok = _capture.set(box)
    try:
        yield box
    finally:
        _capture.reset(tok)


def not_modified(err: BaseException) -> bool:
    return _NOT_MODIFIED in str(err).lower()


def parse_error(err: BaseException) -> bool:
    low = str(err).lower()
    return any(w in low for w in _PARSE_WORDS)


def network_error(err: BaseException) -> bool:
    """Сетевой сбой или тайм-аут: сообщение могло уже дойти до Telegram, повтор дал бы дубль."""
    if isinstance(err, (TimeoutError, OSError)):
        return True
    name = type(err).__name__
    if any(t in name for t in _NETWORK_TYPES):
        return True
    low = str(err).lower()
    return any(w in low for w in ("timed out", "timeout", "retry after", "flood", "bad gateway", "service unavailable"))


def with_pilot_marks(markup, feature: str):
    """Добавляет ряд кнопок «👍 По делу / 👎 Лишнее» в режиме «Только мне»."""
    try:
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    except ImportError:
        return markup
    row = [
        InlineKeyboardButton(text="👍 По делу", callback_data=f"{MARK_PREFIX}:{feature}:ok"),
        InlineKeyboardButton(text="👎 Лишнее", callback_data=f"{MARK_PREFIX}:{feature}:no"),
    ]
    rows = list(markup.inline_keyboard) if markup and getattr(markup, "inline_keyboard", None) else []
    rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def without_marks(markup):
    if not markup or not getattr(markup, "inline_keyboard", None):
        return None
    try:
        from aiogram.types import InlineKeyboardMarkup
    except ImportError:
        return None
    rows = [
        [b for b in row if not (getattr(b, "callback_data", "") or "").startswith(MARK_PREFIX + ":")]
        for row in markup.inline_keyboard
    ]
    rows = [r for r in rows if r]
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


class _ScopedOutbox:
    def __init__(self, parent: Outbox, feature: str):
        self.p = parent
        self.feature = feature

    async def send(self, chat_id: int, text: str, *, parse_mode: str | None = "HTML",
                   reply_markup=None, reply_to_message_id: int | None = None,
                   disable_web_page_preview: bool = True):
        return await self.p._send(
            self.feature, chat_id, text,
            parse_mode=parse_mode, reply_markup=reply_markup,
            reply_to_message_id=reply_to_message_id,
            disable_web_page_preview=disable_web_page_preview,
        )

    async def say(self, message, text: str, **kwargs):
        return await self.send(message.chat.id, text, **kwargs)

    async def reply(self, message, text: str, **kwargs):
        return await self.send(
            message.chat.id, text,
            reply_to_message_id=message.message_id, **kwargs,
        )

    async def edit(self, message, text: str, *, parse_mode: str | None = "HTML",
                   reply_markup=None, disable_web_page_preview: bool = True):
        return await self.p._edit(
            self.feature, message, text,
            parse_mode=parse_mode, reply_markup=reply_markup,
            disable_web_page_preview=disable_web_page_preview,
        )

    async def deliver_markdown(self, chat_id: int, md_text: str, *,
                               reply_to_message_id: int | None = None,
                               reply_markup=None):
        """Отправляет markdown: Rich-сообщением (если доступно и без кнопок) или HTML частями."""
        if rich.AVAILABLE and reply_markup is None and self.p.modes.get("fast_answer") != modes_mod.OFF:
            send_rich = getattr(self.p.bot, "send_rich_message", None)
            if callable(send_rich):
                sent_any = False
                try:
                    from aiogram.types import ReplyParameters
                    parts = rich.build_parts(md_text)
                    last = None
                    for part in parts:
                        rp = (
                            ReplyParameters(message_id=reply_to_message_id, allow_sending_without_reply=True)
                            if reply_to_message_id else None
                        )
                        last = await send_rich(chat_id, part, reply_parameters=rp)
                        sent_any = True
                        reply_to_message_id = None
                        self.p._record(self.feature, chat_id, "rich", len(md_text), True, getattr(last, "message_id", None))
                    if last is not None:
                        return last
                except Exception as e:
                    if sent_any or network_error(e):
                        raise
                    log.info("Rich не принят Telegram, фолбэк в HTML: %s", e)
        pieces = fmt.split(md_text)
        last = None
        for idx, piece in enumerate(pieces):
            mk = reply_markup if idx == len(pieces) - 1 else None
            last = await self.send(
                chat_id,
                fmt.to_html(piece),
                parse_mode="HTML",
                reply_markup=mk,
                reply_to_message_id=reply_to_message_id if idx == 0 else None,
            )
        return last


class AnswerStream:
    """Показ ответа по мере генерации с защитой от лимитов Telegram."""

    def __init__(self, outbox: Outbox, feature: str, handle, *, is_group: bool = False, clean=None):
        self.outbox = outbox
        self.feature = feature
        self.handle = handle
        self.clean = clean
        self.interval = 3.0 if is_group else 1.2
        self.last_at = 0.0
        self.last_text = ""
        self.edits = 0
        self.first_push_at: float | None = None
        self.stopped = False

    async def push(self, raw_text: str) -> None:
        if self.stopped or not self.handle:
            return
        now = time.monotonic()
        if now - self.last_at < self.interval:
            return
        src = self.clean(raw_text) if callable(self.clean) else raw_text
        clean = rich.plain(src).strip()
        if not clean or clean == self.last_text:
            return
        preview = clean[:3800] + " ▍"
        try:
            await self.outbox.bot.edit_message_text(
                chat_id=self.handle.chat.id,
                message_id=self.handle.message_id,
                text=preview,
                disable_web_page_preview=True,
            )
            self.last_at = time.monotonic()
            self.last_text = clean
            self.edits += 1
            if self.first_push_at is None:
                self.first_push_at = self.last_at
            self.outbox._record(self.feature, self.handle.chat.id, "stream", len(preview), True, self.handle.message_id)
        except Exception as e:
            if "retry after" in str(e).lower() or "flood" in str(e).lower():
                self.stopped = True
            elif not not_modified(e):
                log.debug("Промежуточная правка потока пропущена: %s", e)

    async def finish(self, final_markdown: str, *, reply_markup=None):
        self.stopped = True
        pieces = fmt.split(final_markdown)
        if not pieces:
            return self.handle
        first_html = fmt.to_html(pieces[0])
        first_mk = reply_markup if len(pieces) == 1 else None
        last = self.handle
        if self.handle:
            try:
                last = await self.outbox.to(self.feature).edit(
                    self.handle, first_html, parse_mode="HTML", reply_markup=first_mk
                )
            except Exception as e:
                if network_error(e):
                    raise
                last = await self.outbox.to(self.feature).send(
                    self.handle.chat.id, first_html, parse_mode="HTML", reply_markup=first_mk
                )
        for idx, extra in enumerate(pieces[1:], 1):
            mk = reply_markup if idx == len(pieces) - 1 else None
            last = await self.outbox.to(self.feature).send(
                self.handle.chat.id, fmt.to_html(extra), parse_mode="HTML", reply_markup=mk
            )
        return last


class Outbox:
    def __init__(self, bot, store, modes: modes_mod.Modes, *, dev_mode: bool = False,
                 team_chat_id: int = 0):
        self.bot = bot
        self.store = store
        self.modes = modes
        self.dev_mode = dev_mode
        self.team_chat_id = team_chat_id

    def to(self, feature: str) -> _ScopedOutbox:
        return _ScopedOutbox(self, feature)

    def _record(self, feature: str, chat_id: int, kind: str, length: int,
                ok: bool, msg_id: int | None = None, reason: str | None = None) -> None:
        if msg_id is not None and ok:
            box = _capture.get()
            if box is not None:
                box.add(chat_id, msg_id)
        try:
            self.store.log_outbox(chat_id, feature, self.modes.get(feature), kind, length, ok, msg_id, reason)
        except Exception as e:
            log.debug("Не записалась строка outbox: %s", e)

    async def _send(self, feature: str, chat_id: int, text: str, *,
                    parse_mode: str | None = "HTML", reply_markup=None,
                    reply_to_message_id: int | None = None,
                    disable_web_page_preview: bool = True):
        mode = self.modes.get(feature)
        if mode in (modes_mod.OFF, modes_mod.DRY):
            self._record(feature, chat_id, "send", len(text or ""), False, None, mode)
            return None

        # В DEV-режиме никогда не пишем в групповые чаты
        if self.dev_mode and chat_id < 0:
            log.info("[DEV] Подавлена отправка в чат %s (%s): %s", chat_id, feature, (text or "")[:120])
            self._record(feature, chat_id, "send", len(text or ""), False, None, "dev_suppressed")
            return None

        # Режим «Только мне» (owner): перенаправляем чужие/групповые отправки владельцу
        if mode == modes_mod.OWNER:
            recipients = self.modes.recipients(feature)
            if not recipients:
                self._record(feature, chat_id, "send", len(text or ""), False, None, "no_owner")
                return None
            if chat_id not in recipients:
                spec = modes_mod.SPEC_BY_KEY.get(feature)
                label = spec.title if spec else feature
                prefix = f"<i>👤 Проверка «{html.escape(label)}» (ушло бы в чат {chat_id}):</i>\n\n"
                marked = with_pilot_marks(reply_markup, feature)
                last = None
                for rid in recipients:
                    last = await self._raw_send(
                        feature, rid, prefix + (text or ""),
                        parse_mode="HTML" if parse_mode == "HTML" else None,
                        reply_markup=marked,
                        disable_web_page_preview=disable_web_page_preview,
                    )
                return last

        return await self._raw_send(
            feature, chat_id, text,
            parse_mode=parse_mode, reply_markup=reply_markup,
            reply_to_message_id=reply_to_message_id,
            disable_web_page_preview=disable_web_page_preview,
        )

    async def _raw_send(self, feature: str, chat_id: int, text: str, *,
                        parse_mode: str | None = "HTML", reply_markup=None,
                        reply_to_message_id: int | None = None,
                        disable_web_page_preview: bool = True):
        try:
            msg = await self.bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                reply_to_message_id=reply_to_message_id,
                disable_web_page_preview=disable_web_page_preview,
            )
            self._record(feature, chat_id, "send", len(text or ""), True, getattr(msg, "message_id", None))
            return msg
        except Exception as e:
            if parse_mode and parse_error(e):
                plain_text = re.sub(r"<[^>]+>", "", text or "")
                msg = await self.bot.send_message(
                    chat_id=chat_id,
                    text=html.unescape(plain_text),
                    reply_markup=reply_markup,
                    reply_to_message_id=reply_to_message_id,
                    disable_web_page_preview=disable_web_page_preview,
                )
                self._record(feature, chat_id, "send_plain", len(plain_text), True, getattr(msg, "message_id", None))
                return msg
            self._record(feature, chat_id, "send", len(text or ""), False, None, str(e)[:120])
            raise

    async def _edit(self, feature: str, message, text: str, *,
                    parse_mode: str | None = "HTML", reply_markup=None,
                    disable_web_page_preview: bool = True):
        mode = self.modes.get(feature)
        if mode in (modes_mod.OFF, modes_mod.DRY):
            self._record(feature, message.chat.id, "edit", len(text or ""), False, message.message_id, mode)
            return message
        try:
            res = await self.bot.edit_message_text(
                chat_id=message.chat.id,
                message_id=message.message_id,
                text=text,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                disable_web_page_preview=disable_web_page_preview,
            )
            self._record(feature, message.chat.id, "edit", len(text or ""), True, message.message_id)
            return res
        except Exception as e:
            if not_modified(e):
                return message
            if parse_mode and parse_error(e):
                plain_text = html.unescape(re.sub(r"<[^>]+>", "", text or ""))
                res = await self.bot.edit_message_text(
                    chat_id=message.chat.id,
                    message_id=message.message_id,
                    text=plain_text,
                    reply_markup=reply_markup,
                    disable_web_page_preview=disable_web_page_preview,
                )
                self._record(feature, message.chat.id, "edit_plain", len(plain_text), True, message.message_id)
                return res
            self._record(feature, message.chat.id, "edit", len(text or ""), False, message.message_id, str(e)[:120])
            raise

    async def toast(self, cb, text: str | None = None, *, show_alert: bool = False) -> None:
        try:
            await cb.answer(text=text, show_alert=show_alert)
        except Exception:
            pass
