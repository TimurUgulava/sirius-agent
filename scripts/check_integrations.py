#!/usr/bin/env python3
"""Проверка ключей и внешних интеграций Сириуса во время онбординга."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import urllib.error
import urllib.request

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from sirius import config, fireflies, llm, zoom
from sirius.boards.yougile import YouGileBoardAdapter


def check_telegram(cfg: config.Config) -> dict:
    if not cfg.tg_bot_token:
        return {"ok": False, "error": "TELEGRAM_BOT_TOKEN пуст"}
    url = f"https://api.telegram.org/bot{cfg.tg_bot_token}/getMe"
    try:
        with urllib.request.urlopen(url, timeout=15) as r:
            body = json.load(r)
        if not body.get("ok"):
            return {"ok": False, "error": str(body)}
        res = body["result"]
        return {
            "ok": True,
            "bot_id": res.get("id"),
            "username": res.get("username"),
            "first_name": res.get("first_name"),
            "can_read_all_group_messages": bool(res.get("can_read_all_group_messages")),
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def check_deepseek(cfg: config.Config) -> dict:
    if not cfg.deepseek_key:
        return {"ok": False, "error": "DEEPSEEK_API_KEY пуст"}
    engine = llm.LLM(cfg.deepseek_key, base_url=cfg.llm_base_url, fast_model=cfg.llm_fast_model)
    try:
        import asyncio
        reply = asyncio.run(engine.run("Ответь одним словом: готов", task_class="prep", timeout=25))
        return {"ok": True, "model": cfg.llm_fast_model, "reply": reply[:60]}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def check_yougile(cfg: config.Config) -> dict:
    if not cfg.yougile_key:
        return {"ok": False, "error": "YOUGILE_API_KEY пуст"}
    try:
        adapter = YouGileBoardAdapter(cfg)
        return adapter.test_connection()
    except Exception as e:
        return {"ok": False, "error": str(e)}


def check_deepgram(cfg: config.Config) -> dict:
    if not cfg.deepgram_key:
        return {"ok": False, "error": "DEEPGRAM_API_KEY пуст"}
    req = urllib.request.Request(
        "https://api.deepgram.com/v1/projects",
        headers={"Authorization": f"Token {cfg.deepgram_key}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            body = json.load(r)
        projs = body.get("projects") or []
        return {"ok": True, "projects_count": len(projs)}
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"HTTP {e.code}: {e.read()[:160].decode('utf-8', 'replace')}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def check_fireflies(cfg: config.Config) -> dict:
    if not cfg.fireflies_key:
        return {"ok": False, "error": "FIREFLIES_API_KEY пуст"}
    try:
        ff = fireflies.Fireflies(cfg.fireflies_key)
        u = ff.test_auth()
        return {"ok": True, "name": u.get("name"), "email": u.get("email")}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def check_zoom(cfg: config.Config) -> dict:
    if not cfg.zoom_ready:
        return {"ok": False, "error": "Не заполнены ZOOM_ACCOUNT_ID / ZOOM_CLIENT_ID / ZOOM_CLIENT_SECRET"}
    try:
        zm = zoom.Zoom(cfg.zoom_account_id or "", cfg.zoom_client_id or "", cfg.zoom_secret or "")
        tok = zm.token()
        intervals = zm.list_upcoming_intervals()
        return {"ok": True, "token_ok": bool(tok), "upcoming_checked": len(intervals)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def main() -> int:
    p = argparse.ArgumentParser(description="Проверка интеграций Сириуса")
    p.add_argument("--telegram", action="store_true")
    p.add_argument("--deepseek", action="store_true")
    p.add_argument("--yougile", action="store_true")
    p.add_argument("--deepgram", action="store_true")
    p.add_argument("--fireflies", action="store_true")
    p.add_argument("--zoom", action="store_true")
    p.add_argument("--all", action="store_true")
    args = p.parse_args()

    cfg = config.load(PROJECT_DIR, require_token=False)
    results: dict[str, dict] = {}
    run_all = args.all or not any((args.telegram, args.deepseek, args.yougile, args.deepgram, args.fireflies, args.zoom))

    if args.telegram or run_all:
        results["telegram"] = check_telegram(cfg)
    if args.deepseek or run_all:
        results["deepseek"] = check_deepseek(cfg)
    if args.yougile or (run_all and cfg.yougile_key):
        results["yougile"] = check_yougile(cfg)
    if args.deepgram or (run_all and cfg.deepgram_key):
        results["deepgram"] = check_deepgram(cfg)
    if args.fireflies or (run_all and cfg.fireflies_key):
        results["fireflies"] = check_fireflies(cfg)
    if args.zoom or (run_all and cfg.zoom_ready):
        results["zoom"] = check_zoom(cfg)

    print(json.dumps(results, ensure_ascii=False, indent=2))
    failed = any(not v.get("ok") for v in results.values())
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
