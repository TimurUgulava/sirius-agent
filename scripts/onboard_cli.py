#!/usr/bin/env python3
"""Мастер состояния и быстрых операций онбординга для Codex / Antigravity."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))


def _find_python() -> str:
    for cand in (
        "/opt/homebrew/bin/python3.12",
        shutil.which("python3.12"),
        shutil.which("python3.13"),
        shutil.which("python3.11"),
        "/opt/homebrew/bin/python3",
        sys.executable,
    ):
        if cand and Path(cand).exists():
            try:
                out = subprocess.check_output(
                    [cand, "-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"],
                    text=True, timeout=5,
                ).strip()
                major, minor = map(int, out.split("."))
                if (major, minor) >= (3, 10):
                    return cand
            except Exception:
                continue
    return sys.executable


def _install_deps(venv_py: Path) -> None:
    """Установить зависимости из requirements.txt (с поддержкой локального PIP_FIND_LINKS)."""
    req_file = PROJECT_DIR / "requirements.txt"
    find_links = os.environ.get("PIP_FIND_LINKS", "").strip()
    if not find_links:
        local_wh = PROJECT_DIR.parent / ".wheelhouse"
        if local_wh.is_dir():
            find_links = str(local_wh.resolve())
    no_index = os.environ.get("PIP_NO_INDEX", "").strip().lower() in ("1", "true", "yes")

    if not find_links and not no_index:
        print("Устанавливаю зависимости (aiogram, APScheduler)...")
        subprocess.check_call([str(venv_py), "-m", "pip", "install", "-q", "--upgrade", "pip"])
        subprocess.check_call([str(venv_py), "-m", "pip", "install", "-q", "-r", str(req_file)])
        return

    print("Устанавливаю зависимости из локального кэша (aiogram, APScheduler)...")
    env = os.environ.copy()
    base_cmd = [str(venv_py), "-m", "pip", "install", "-q", "--disable-pip-version-check"]
    if find_links:
        fl_path = Path(find_links).expanduser()
        if fl_path.is_dir():
            base_cmd += ["--find-links", str(fl_path.resolve())]
            env.pop("PIP_FIND_LINKS", None)

    if no_index:
        subprocess.check_call([*base_cmd, "--no-index", "-r", str(req_file)], env=env)
        return

    try:
        subprocess.check_call([*base_cmd, "--no-index", "-r", str(req_file)], env=env)
    except subprocess.CalledProcessError:
        subprocess.check_call([*base_cmd, "-r", str(req_file)], env=env)


def cmd_init(args) -> int:
    venv_dir = PROJECT_DIR / ".venv"
    venv_py = venv_dir / "bin" / "python"
    if not venv_py.exists():
        base_py = _find_python()
        print(f"Создаю виртуальное окружение .venv ({base_py})...")
        subprocess.check_call([base_py, "-m", "venv", str(venv_dir)])

    if not args.skip_pip:
        _install_deps(venv_py)

    env_path = PROJECT_DIR / ".env"
    if not env_path.exists():
        shutil.copyfile(PROJECT_DIR / ".env.example", env_path)
        os.chmod(env_path, 0o600)

    cfg_path = PROJECT_DIR / "config.env"
    if not cfg_path.exists():
        shutil.copyfile(PROJECT_DIR / "config.env.example", cfg_path)

    (PROJECT_DIR / "var").mkdir(parents=True, exist_ok=True)

    from sirius import config, team_profile, wiki
    prof = team_profile.load(PROJECT_DIR / "team_profile.json")
    if not (PROJECT_DIR / "team_profile.json").exists():
        team_profile.save(prof, PROJECT_DIR / "team_profile.json")

    cfg = config.load(PROJECT_DIR, require_token=False)
    wm = wiki.WikiManager(cfg.wiki_dir)
    wm.ensure_initialized(prof.team_name)

    opened = False
    if not getattr(args, "no_open", False):
        opened = _open_env_file(env_path)

    print(json.dumps({
        "ok": True,
        "venv_python": str(venv_py),
        "env_file": str(env_path),
        "env_opened": opened,
        "config_file": str(cfg_path),
        "wiki_dir": str(cfg.wiki_dir),
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_status(_args) -> int:
    from sirius import config
    cfg = config.load(PROJECT_DIR, require_token=False)
    pid_file = PROJECT_DIR / "var" / "sirius.pid"
    running = False
    pid = None
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text().strip())
            os.kill(pid, 0)
            running = True
        except (ValueError, OSError):
            running = False

    data = {
        "venv_ready": (PROJECT_DIR / ".venv" / "bin" / "python").exists(),
        "env_exists": (PROJECT_DIR / ".env").exists(),
        "telegram_token_set": bool(cfg.tg_bot_token),
        "deepseek_key_set": cfg.llm_ready,
        "owner_paired": cfg.paired_owner,
        "owner_chat_id": cfg.owner_chat_id,
        "team_paired": cfg.paired_team,
        "team_chat_id": cfg.team_chat_id,
        "profile_customized": cfg.profile.is_customized,
        "team_name": cfg.profile.team_name,
        "owner_name": cfg.profile.owner_name,
        "timezone": cfg.timezone,
        "board_provider": cfg.board_provider,
        "board_ready": cfg.board_ready,
        "voice_ready": cfg.voice_ready,
        "fireflies_ready": cfg.fireflies_ready,
        "zoom_ready": cfg.zoom_ready,
        "wiki_dir": str(cfg.wiki_dir),
        "wiki_initialized": (cfg.wiki_dir / "index.md").exists(),
        "bot_running": running,
        "bot_pid": pid if running else None,
    }
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def _open_env_file(env_path: Path) -> bool:
    """Открывает локальный .env в текстовом редакторе поверх окон."""
    try:
        if sys.platform == "darwin":
            res = subprocess.run(
                ["open", "-a", "TextEdit", str(env_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            if res.returncode != 0:
                subprocess.Popen(
                    ["open", "-t", str(env_path)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            return True
        if sys.platform.startswith("linux") and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            opener = shutil.which("xdg-open")
            if opener:
                subprocess.Popen(
                    [opener, str(env_path)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True
        if sys.platform == "win32":
            os.startfile(str(env_path))  # type: ignore[attr-defined]
            return True
    except Exception:
        return False
    return False


def cmd_open_env(_args) -> int:
    env_path = PROJECT_DIR / ".env"
    if not env_path.exists():
        example = PROJECT_DIR / ".env.example"
        if example.exists():
            shutil.copyfile(example, env_path)
        else:
            env_path.write_text("", encoding="utf-8")
        os.chmod(env_path, 0o600)

    opened = _open_env_file(env_path)
    print(json.dumps({"ok": True, "opened": opened, "env_file": str(env_path)}, ensure_ascii=False))
    return 0


def cmd_set_key(args) -> int:
    from sirius import config
    secret_keys = {
        "TELEGRAM_BOT_TOKEN", "DEEPSEEK_API_KEY", "YOUGILE_API_KEY",
        "DEEPGRAM_API_KEY", "FIREFLIES_API_KEY",
        "ZOOM_ACCOUNT_ID", "ZOOM_CLIENT_ID", "ZOOM_CLIENT_SECRET",
    }
    target = PROJECT_DIR / (".env" if args.key in secret_keys or args.secret else "config.env")
    if not target.exists():
        example = PROJECT_DIR / (target.name + ".example")
        if example.exists():
            shutil.copyfile(example, target)
    config.save_env_key(target, args.key, args.value)
    if target.name == ".env":
        os.chmod(target, 0o600)
    print(json.dumps({"ok": True, "file": target.name, "key": args.key}, ensure_ascii=False))
    return 0


def cmd_set_profile(args) -> int:
    from sirius import config, team_profile, wiki
    prof = team_profile.load(PROJECT_DIR / "team_profile.json")
    if args.bot_name:
        prof.bot_name = args.bot_name.strip()
    if args.team_name:
        prof.team_name = args.team_name.strip()
    if args.description is not None:
        prof.team_description = args.description.strip()
    if args.owner_name:
        prof.owner_name = args.owner_name.strip()
    if args.owner_username:
        prof.owner_username = args.owner_username.strip().lstrip("@")
    if args.timezone:
        prof.timezone = args.timezone.strip()
        config.save_env_key(PROJECT_DIR / "config.env", "TIMEZONE", prof.timezone)
    if args.morning:
        prof.morning_time = args.morning.strip()
    if args.evening:
        prof.evening_time = args.evening.strip()
    if args.brands is not None:
        prof.brand_terms = [b.strip() for b in args.brands.split(",") if b.strip()]
    team_profile.save(prof, PROJECT_DIR / "team_profile.json")

    cfg = config.load(PROJECT_DIR, require_token=False)
    wiki.WikiManager(cfg.wiki_dir).ensure_initialized(prof.team_name)
    print(json.dumps({"ok": True, "team_name": prof.team_name, "owner_name": prof.owner_name}, ensure_ascii=False))
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="Sirius Onboarding Helper CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Создать .venv, .env, config.env и пустую вики")
    p_init.add_argument("--skip-pip", action="store_true", help="Не запускать pip install (для быстрых сухих тестов)")
    p_init.set_defaults(func=cmd_init)

    p_st = sub.add_parser("status", help="Показать статус шагов онбординга в JSON")
    p_st.set_defaults(func=cmd_status)

    p_open = sub.add_parser("open-env", help="Открыть локальный .env в текстовом редакторе для безопасного ввода ключей")
    p_open.set_defaults(func=cmd_open_env)

    p_key = sub.add_parser("set-key", help="Записать ключ в .env или config.env")
    p_key.add_argument("key")
    p_key.add_argument("value")
    p_key.add_argument("--secret", action="store_true")
    p_key.set_defaults(func=cmd_set_key)

    p_prof = sub.add_parser("set-profile", help="Сохранить профиль команды")
    p_prof.add_argument("--bot-name")
    p_prof.add_argument("--team-name")
    p_prof.add_argument("--description")
    p_prof.add_argument("--owner-name")
    p_prof.add_argument("--owner-username")
    p_prof.add_argument("--timezone")
    p_prof.add_argument("--morning")
    p_prof.add_argument("--evening")
    p_prof.add_argument("--brands", help="Список терминов/брендов через запятую")
    p_prof.set_defaults(func=cmd_set_profile)

    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
