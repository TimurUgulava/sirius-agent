"""Контроль доступа: членство в командном чате (кэш 10 мин) и персональные допуски."""
from __future__ import annotations

import time

from .config import Config

MEMBER_STATUSES = {"creator", "administrator", "member", "restricted"}
TTL_SEC = 600


class AccessControl:
    def __init__(self, cfg: Config, store):
        self.cfg = cfg
        self.store = store
        self._cache: dict[tuple[int, int], tuple[bool, float]] = {}

    def is_owner(self, user) -> bool:
        if not user:
            return False
        if self.cfg.owner_chat_id and user.id == self.cfg.owner_chat_id:
            return True
        owner_uname = (self.cfg.profile.owner_username or "").lstrip("@").lower()
        if owner_uname and (getattr(user, "username", "") or "").lower() == owner_uname:
            return True
        return False

    async def is_team_member(self, bot, user) -> bool:
        if not user:
            return False
        if self.is_owner(user):
            return True
        if self.store.has_grant(user.id, getattr(user, "username", None)):
            return True
        team_chats = [c for c in (self.cfg.team_chat_id, *self.cfg.extra_team_chats) if c != 0]
        if not team_chats:
            return False
        now = time.monotonic()
        for chat_id in team_chats:
            cached = self._cache.get((chat_id, user.id))
            if cached and cached[1] > now:
                if cached[0]:
                    return True
                continue
            try:
                m = await bot.get_chat_member(chat_id=chat_id, user_id=user.id)
                status = getattr(m, "status", "")
                if hasattr(status, "value"):
                    status = status.value
                ok = str(status) in MEMBER_STATUSES and (
                    str(status) != "restricted" or bool(getattr(m, "is_member", True))
                )
                self._cache[(chat_id, user.id)] = (ok, now + TTL_SEC)
                if ok:
                    return True
            except Exception:
                continue
        return False

    def can_create_zoom(self, user) -> bool:
        if not user:
            return False
        if self.is_owner(user):
            return True
        if not self.cfg.zoom_allowed:
            return True   # если список не ограничен — может любой участник команды
        uname = (getattr(user, "username", "") or "").lstrip("@").lower()
        return bool(uname and uname in self.cfg.zoom_allowed)
