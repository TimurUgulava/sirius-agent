#!/usr/bin/env python3
"""Автопривязка владельца и главного чата команды в Telegram без поиска числовых ID.

Использование:
  1) Шаг генерации ссылки привязки владельца:
     python3 scripts/pair_telegram.py --prepare-owner
     (печатает пин-код и прямую ссылку https://t.me/<bot>?start=SIRIUS-XXXX)

  2) Ожидание сообщения от владельца в личке:
     python3 scripts/pair_telegram.py --wait-owner --pin SIRIUS-XXXX --timeout 90

  3) Ожидание добавления бота в главный чат команды (или сообщения в группе):
     python3 scripts/pair_telegram.py --wait-team --timeout 120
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


def _tg_call(token: str, method: str, params: dict | None = None) -> dict:
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(params).encode("utf-8") if params else None
    with urllib.request.urlopen(url, data=data, timeout=35) as r:
        body = json.load(r)
    if not body.get("ok"):
        raise RuntimeError(f"Telegram {method}: {body}")
    return body["result"]


def prepare_owner(cfg: config.Config) -> int:
    me = _tg_call(cfg.tg_bot_token, "getMe")
    pin = f"SIRIUS-{secrets.randbelow(9000) + 1000}"
    st = store_mod.Store(cfg.db_path)
    st.kv_set("pair:pin", pin)
    st.close()
    username = me.get("username") or ""
    print(json.dumps({
        "ok": True,
        "bot_username": username,
        "pin": pin,
        "deep_link": f"https://t.me/{username}?start={pin}" if username else "",
        "can_read_all_group_messages": bool(me.get("can_read_all_group_messages")),
    }, ensure_ascii=False, indent=2))
    return 0


def wait_owner(cfg: config.Config, pin: str | None, timeout_sec: int) -> int:
    st = store_mod.Store(cfg.db_path)
    expected = (pin or st.kv_get("pair:pin") or "").strip()
    st.close()

    # Считываем хвост очереди, чтобы не подцепить старое событие
    updates = _tg_call(cfg.tg_bot_token, "getUpdates", {"timeout": 1})
    offset = (updates[-1]["update_id"] + 1) if updates else 0

    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        wait = min(20, max(1, int(deadline - time.monotonic())))
        batch = _tg_call(cfg.tg_bot_token, "getUpdates", {"offset": offset, "timeout": wait})
        for upd in batch:
            offset = upd["update_id"] + 1
            msg = upd.get("message") or {}
            chat = msg.get("chat") or {}
            user = msg.get("from") or {}
            text = (msg.get("text") or "").strip()
            if chat.get("type") != "private" or not user.get("id"):
                continue
            if expected and expected not in text and text != "/start":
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
            st.touch_person(uid, user.get("username"), full_name, private_ok=True)
            st.close()

            _tg_call(cfg.tg_bot_token, "sendMessage", {
                "chat_id": uid,
                "text": f"✅ Отлично, {full_name}! Я запомнил тебя как владельца Сириуса.",
            })
            # Подтверждаем offset
            _tg_call(cfg.tg_bot_token, "getUpdates", {"offset": offset, "timeout": 0})
            print(json.dumps({
                "ok": True,
                "owner_chat_id": uid,
                "owner_name": full_name,
                "owner_username": user.get("username") or "",
            }, ensure_ascii=False, indent=2))
            return 0

    print(json.dumps({"ok": False, "error": "Время ожидания сообщения в личке истекло"}, ensure_ascii=False))
    return 1


def wait_team(cfg: config.Config, timeout_sec: int) -> int:
    me = _tg_call(cfg.tg_bot_token, "getMe")
    updates = _tg_call(cfg.tg_bot_token, "getUpdates", {"timeout": 1})
    offset = (updates[-1]["update_id"] + 1) if updates else 0

    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        wait = min(20, max(1, int(deadline - time.monotonic())))
        batch = _tg_call(cfg.tg_bot_token, "getUpdates", {"offset": offset, "timeout": wait})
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

    print(json.dumps({"ok": False, "error": "Не увидел добавления в группу за отведённое время"}, ensure_ascii=False))
    return 1


def main() -> int:
    p = argparse.ArgumentParser(description="Привязка Telegram без ручного поиска ID")
    p.add_argument("--prepare-owner", action="store_true")
    p.add_argument("--wait-owner", action="store_true")
    p.add_argument("--wait-team", action="store_true")
    p.add_argument("--pin", default=None)
    p.add_argument("--timeout", type=int, default=90)
    args = p.parse_args()

    cfg = config.load(PROJECT_DIR, require_token=True)
    if args.prepare_owner:
        return prepare_owner(cfg)
    if args.wait_owner:
        return wait_owner(cfg, args.pin, args.timeout)
    if args.wait_team:
        return wait_team(cfg, args.timeout)
    p.error("Укажи --prepare-owner, --wait-owner или --wait-team")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
