#!/usr/bin/env python3
"""Автопривязка владельца и главного чата команды в Telegram без поиска числовых ID.

Работает пошагово (дружелюбно к диалоговым агентам Codex / Antigravity / Claude Code):
  1) --prepare-owner : сбрасывает webhook, запоминает текущий offset очереди и выдаёт
                       ссылку https://t.me/<bot>?start=SIRIUS-XXXX
  2) --wait-owner    : читает события начиная с сохранённого offset (мгновенно ловит
                       уже отправленный /start или ждёт до --timeout секунд)
  3) --prepare-team  : запоминает текущий offset перед добавлением бота в группу
  4) --wait-team     : читает события с сохранённого offset и записывает TEAM_CHAT_ID
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import secrets
import sys
import time
import urllib.parse
import urllib.request

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from sirius import config, store as store_mod, team_profile


def _tg_call(token: str, method: str, params: dict | None = None) -> object:
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(params).encode("utf-8") if params else None
    with urllib.request.urlopen(url, data=data, timeout=35) as r:
        body = json.load(r)
    if not body.get("ok"):
        raise RuntimeError(f"Telegram {method}: {body}")
    return body["result"]


def _snapshot_offset(token: str, *, keep_recent_private_start: bool = False) -> int:
    _tg_call(token, "deleteWebhook", {"drop_pending_updates": "false"})
    updates = _tg_call(token, "getUpdates", {"timeout": 0})
    assert isinstance(updates, list)
    if not updates:
        return 0
    if keep_recent_private_start:
        # Если пользователь уже открыл нового бота и нажал Start до генерации ссылки,
        # не «съедаем» это событие — оставляем offset прямо на нём.
        for upd in reversed(updates):
            msg = upd.get("message") or {}
            chat = msg.get("chat") or {}
            text = (msg.get("text") or "").strip()
            if chat.get("type") == "private" and text.startswith("/start"):
                return int(upd["update_id"])
    return int(updates[-1]["update_id"]) + 1


def _set_bot_avatar(token: str) -> bool:
    """Ставит боту аватарку Сириуса через Bot API setMyProfilePhoto (если файл на месте)."""
    avatar = PROJECT_DIR / "assets" / "sirius-avatar.jpg"
    if not avatar.exists():
        return False
    boundary = f"----SiriusAvatar{secrets.token_hex(8)}"
    photo_meta = json.dumps({"type": "static", "photo": "attach://avatar"})
    body = b"".join([
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="photo"\r\n\r\n'
        f"{photo_meta}\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="avatar"; filename="sirius-avatar.jpg"\r\n'
        f"Content-Type: image/jpeg\r\n\r\n".encode("utf-8"),
        avatar.read_bytes(),
        f"\r\n--{boundary}--\r\n".encode("utf-8"),
    ])
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/setMyProfilePhoto",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            resp = json.load(r)
        return bool(resp.get("ok"))
    except Exception:
        return False


def prepare_owner(cfg: config.Config) -> int:
    me = _tg_call(cfg.tg_bot_token, "getMe")
    assert isinstance(me, dict)
    avatar_set = _set_bot_avatar(cfg.tg_bot_token)
    offset = _snapshot_offset(cfg.tg_bot_token, keep_recent_private_start=True)
    pin = f"SIRIUS-{secrets.randbelow(9000) + 1000}"
    st = store_mod.Store(cfg.db_path)
    st.kv_set("pair:pin", pin)
    st.kv_set("pair:owner_offset", str(offset))
    st.close()
    username = me.get("username") or ""
    print(json.dumps({
        "ok": True,
        "bot_username": username,
        "pin": pin,
        "deep_link": f"https://t.me/{username}?start={pin}" if username else "",
        "can_read_all_group_messages": bool(me.get("can_read_all_group_messages")),
        "avatar_set": avatar_set,
    }, ensure_ascii=False, indent=2))
    return 0


def wait_owner(cfg: config.Config, pin: str | None, timeout_sec: int) -> int:
    st = store_mod.Store(cfg.db_path)
    expected = (pin or st.kv_get("pair:pin") or "").strip()
    saved_offset = st.kv_get("pair:owner_offset")
    st.close()

    offset = int(saved_offset) if (saved_offset and saved_offset.isdigit()) else 0
    deadline = time.monotonic() + max(2, timeout_sec)

    while time.monotonic() < deadline:
        # На первой итерации короткий timeout=1, чтобы мгновенно вернуть уже нажатый /start
        wait = 1 if offset and (deadline - time.monotonic() > timeout_sec - 1.5) else min(15, max(1, int(deadline - time.monotonic())))
        batch = _tg_call(cfg.tg_bot_token, "getUpdates", {"offset": offset, "timeout": wait})
        assert isinstance(batch, list)
        for upd in batch:
            offset = upd["update_id"] + 1
            msg = upd.get("message") or {}
            chat = msg.get("chat") or {}
            user = msg.get("from") or {}
            text = (msg.get("text") or "").strip()
            if chat.get("type") != "private" or not user.get("id"):
                continue
            if expected and expected not in text and not text.startswith("/start"):
                continue

            uid = int(user["id"])
            full_name = " ".join(p for p in (user.get("first_name"), user.get("last_name")) if p).strip() or user.get("username") or str(uid)
            config.save_env_key(PROJECT_DIR / "config.env", "OWNER_CHAT_ID", str(uid))
            prof = team_profile.load(PROJECT_DIR / "team_profile.json")
            if prof.owner_name == "руководитель":
                prof.owner_name = full_name
            if user.get("username"):
                prof.owner_username = user["username"]
            team_profile.save(prof, PROJECT_DIR / "team_profile.json")

            st = store_mod.Store(cfg.db_path)
            st.kv_set("pair:pin", "")
            st.kv_set("pair:team_offset", str(offset))
            st.touch_person(uid, user.get("username"), full_name, private_ok=True)
            st.close()

            _tg_call(cfg.tg_bot_token, "sendMessage", {
                "chat_id": uid,
                "text": (
                    f"👋 Привет, {full_name}! Я Сириус — твой нейро-тимлид.\n\n"
                    "Я запомнил тебя как владельца и уже связан с твоим компьютером. "
                    "Сейчас донастроим нейросеть и запустимся — как только я выйду на связь, "
                    "пришлю сюда короткий план, куда меня добавить и что я там буду делать."
                ),
            })
            _tg_call(cfg.tg_bot_token, "getUpdates", {"offset": offset, "timeout": 0})
            print(json.dumps({
                "ok": True,
                "owner_chat_id": uid,
                "owner_name": full_name,
                "owner_username": user.get("username") or "",
            }, ensure_ascii=False, indent=2))
            return 0

    print(json.dumps({"ok": False, "error": "Пока не увидел нажатия Start в личке бота"}, ensure_ascii=False))
    return 1


def prepare_team(cfg: config.Config) -> int:
    offset = _snapshot_offset(cfg.tg_bot_token)
    st = store_mod.Store(cfg.db_path)
    st.kv_set("pair:team_offset", str(offset))
    st.close()
    print(json.dumps({"ok": True, "team_offset": offset}, ensure_ascii=False))
    return 0


def wait_team(cfg: config.Config, timeout_sec: int) -> int:
    me = _tg_call(cfg.tg_bot_token, "getMe")
    assert isinstance(me, dict)
    st = store_mod.Store(cfg.db_path)
    saved_offset = st.kv_get("pair:team_offset")
    st.close()

    offset = int(saved_offset) if (saved_offset and saved_offset.isdigit()) else 0
    deadline = time.monotonic() + max(2, timeout_sec)

    while time.monotonic() < deadline:
        wait = 1 if (deadline - time.monotonic() > timeout_sec - 1.5) else min(15, max(1, int(deadline - time.monotonic())))
        batch = _tg_call(cfg.tg_bot_token, "getUpdates", {"offset": offset, "timeout": wait})
        assert isinstance(batch, list)
        for upd in batch:
            offset = upd["update_id"] + 1
            chat = None
            if upd.get("my_chat_member"):
                chat = upd["my_chat_member"].get("chat")
            elif upd.get("message"):
                chat = upd["message"].get("chat")
            if not chat or chat.get("type") not in ("group", "supergroup"):
                continue

            cid = int(chat["id"])
            title = chat.get("title") or str(cid)
            config.save_env_key(PROJECT_DIR / "config.env", "TEAM_CHAT_ID", str(cid))

            st = store_mod.Store(cfg.db_path)
            st.register_chat(cid, title, status="active")
            st.close()

            _tg_call(cfg.tg_bot_token, "sendMessage", {
                "chat_id": cid,
                "text": f"👋 Привет! Я {cfg.profile.bot_name} — командный ассистент. Чат «{title}» подключён как основной.",
            })
            _tg_call(cfg.tg_bot_token, "getUpdates", {"offset": offset, "timeout": 0})
            print(json.dumps({
                "ok": True,
                "team_chat_id": cid,
                "team_chat_title": title,
                "privacy_mode_disabled": bool(me.get("can_read_all_group_messages")),
            }, ensure_ascii=False, indent=2))
            return 0

    print(json.dumps({"ok": False, "error": "Пока не увидел добавления бота или сообщения в группе"}, ensure_ascii=False))
    return 1


def main() -> int:
    p = argparse.ArgumentParser(description="Привязка Telegram без ручного поиска ID")
    p.add_argument("--prepare-owner", action="store_true")
    p.add_argument("--wait-owner", action="store_true")
    p.add_argument("--prepare-team", action="store_true")
    p.add_argument("--wait-team", action="store_true")
    p.add_argument("--pin", default=None)
    p.add_argument("--timeout", type=int, default=30)
    args = p.parse_args()

    cfg = config.load(PROJECT_DIR, require_token=True)
    if args.prepare_owner:
        return prepare_owner(cfg)
    if args.wait_owner:
        return wait_owner(cfg, args.pin, args.timeout)
    if args.prepare_team:
        return prepare_team(cfg)
    if args.wait_team:
        return wait_team(cfg, args.timeout)
    p.error("Укажи --prepare-owner, --wait-owner, --prepare-team или --wait-team")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
