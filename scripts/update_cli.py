#!/usr/bin/env python3
"""Безопасное обновление публичного Сириуса одной командой (локально и на VPS).

Команды:
  python3 scripts/update_cli.py check
  python3 scripts/update_cli.py update [--to v0.50.0] [--no-restart]
  python3 scripts/update_cli.py rollback
"""
from __future__ import annotations

import argparse
import gzip
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKUP_ROOT = ROOT / "var" / "backups"
VERSION_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


def _run(cmd: list[str], cwd: Path = ROOT, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd), text=True, capture_output=True, check=check)


def _python_bin() -> str:
    venv_py = ROOT / ".venv" / "bin" / "python"
    return str(venv_py) if venv_py.exists() else sys.executable


def _current_ref() -> tuple[str, str]:
    commit = _run(["git", "rev-parse", "--short", "HEAD"]).stdout.strip()
    tag = _run(["git", "describe", "--tags", "--exact-match"]).stdout.strip()
    if not tag:
        tag = _run(["git", "describe", "--tags", "--abbrev=0"]).stdout.strip() or commit
    return tag, commit


def _latest_tag() -> str | None:
    res = _run(["git", "tag", "--list", "v*"])
    tags = []
    for t in res.stdout.splitlines():
        t = t.strip()
        m = VERSION_RE.match(t)
        if m:
            tags.append((tuple(int(x) for x in m.groups()), t))
    if not tags:
        return None
    tags.sort()
    return tags[-1][1]


def _backup_state() -> Path:
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    snap = BACKUP_ROOT / stamp
    BACKUP_ROOT.mkdir(parents=True, exist_ok=True)
    snap.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(BACKUP_ROOT, 0o700)
        os.chmod(snap, 0o700)
    except OSError:
        pass

    full_commit = _run(["git", "rev-parse", "HEAD"]).stdout.strip()
    (snap / "commit.txt").write_text(full_commit + "\n", encoding="utf-8")

    for name in (".env", "config.env", "team_profile.json"):
        src = ROOT / name
        if src.exists():
            dst = snap / name
            shutil.copy2(src, dst)
            try:
                os.chmod(dst, 0o600)
            except OSError:
                pass

    db_path = ROOT / "var" / "sirius.sqlite3"
    if db_path.exists():
        raw_copy = snap / "sirius.sqlite3"
        src_conn = sqlite3.connect(str(db_path))
        dst_conn = sqlite3.connect(str(raw_copy))
        try:
            src_conn.backup(dst_conn)
            check = dst_conn.execute("PRAGMA integrity_check").fetchone()[0]
            if check != "ok":
                raise RuntimeError(f"integrity_check failed: {check}")
        finally:
            dst_conn.close()
            src_conn.close()
        gz_path = snap / "sirius.sqlite3.gz"
        with raw_copy.open("rb") as f_in, gzip.open(gz_path, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out)
        raw_copy.unlink()
        try:
            os.chmod(gz_path, 0o600)
        except OSError:
            pass
    return snap


def _env_keys(path: Path) -> set[str]:
    if not path.exists():
        return set()
    keys = set()
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k = s.split("=", 1)[0].strip()
        if k:
            keys.add(k)
    return keys


def _new_config_keys() -> dict[str, list[str]]:
    out = {}
    for cur_name, ex_name in ((".env", ".env.example"), ("config.env", "config.env.example")):
        cur, ex = ROOT / cur_name, ROOT / ex_name
        if cur.exists() and ex.exists():
            missing = sorted(_env_keys(ex) - _env_keys(cur))
            if missing:
                out[cur_name] = missing
    return out


def _restart_bot() -> bool:
    # На VPS с systemd
    if shutil.which("systemctl"):
        r = _run(["systemctl", "is-active", "sirius"])
        if r.stdout.strip() == "active":
            rr = _run(["systemctl", "restart", "sirius"])
            return rr.returncode == 0
    # Локально через scripts/bot_ctl.py
    bot_ctl = ROOT / "scripts" / "bot_ctl.py"
    if bot_ctl.exists():
        st = _run([_python_bin(), str(bot_ctl), "status"])
        if "работает" in st.stdout.lower() or "running" in st.stdout.lower():
            rr = _run([_python_bin(), str(bot_ctl), "restart"])
            return rr.returncode == 0
    return True


def cmd_check(_args) -> int:
    _run(["git", "fetch", "--all", "--tags", "-q"])
    cur_tag, cur_commit = _current_ref()
    latest = _latest_tag()
    print(f"Текущая версия: {cur_tag} ({cur_commit})")
    print(f"Последний релиз: {latest or 'тегов пока нет'}")
    if latest and latest != cur_tag:
        print("✨ Доступно обновление! Запусти: python3 scripts/update_cli.py update")
    else:
        print("✅ Установлена актуальная версия.")
    return 0


def cmd_update(args) -> int:
    # Не трогаем, если есть незакоммиченные правки кода (конфиги в .gitignore не мешают)
    dirty = _run(["git", "status", "--porcelain"]).stdout.strip()
    if dirty:
        print("⚠️  В репозитории есть незакоммиченные изменения. Сначала сохрани или откати их:")
        print(dirty)
        return 2

    prev_commit = _run(["git", "rev-parse", "HEAD"]).stdout.strip()
    snap = _backup_state()
    print(f"📦 Точка возврата создана: {snap}")

    if not args.offline:
        fetch = _run(["git", "fetch", "--all", "--tags", "-q"])
        if fetch.returncode != 0:
            print(f"❌ Не удалось связаться с GitHub: {fetch.stderr.strip()}")
            return 3

    target = args.to or _latest_tag()
    if target:
        co = _run(["git", "checkout", "-q", target])
    else:
        co = _run(["git", "pull", "--ff-only", "-q"])
    if co.returncode != 0:
        print(f"❌ Не удалось переключиться на {target or 'main'}: {co.stderr.strip()}")
        _run(["git", "checkout", "-q", prev_commit])
        return 4

    py = _python_bin()
    if not args.skip_pip and (ROOT / "requirements.txt").exists():
        pip_bin = ROOT / ".venv" / "bin" / "pip"
        if pip_bin.exists():
            pip_res = _run([str(pip_bin), "install", "-q", "-r", "requirements.txt"])
            if pip_res.returncode != 0:
                print(f"❌ Ошибка установки зависимостей — откатываю на {prev_commit[:7]}")
                _run(["git", "checkout", "-q", prev_commit])
                return 5

    test_res = _run([py, "scripts/selftest.py"])
    (snap / "selftest.log").write_text(test_res.stdout + "\n" + test_res.stderr, encoding="utf-8")
    if test_res.returncode != 0:
        print(f"❌ Самопроверка selftest.py не прошла — автооткат на {prev_commit[:7]}")
        print(test_res.stdout[-600:])
        print(test_res.stderr[-600:])
        _run(["git", "checkout", "-q", prev_commit])
        return 6

    if not args.no_restart:
        if not _restart_bot():
            print(f"❌ Перезапуск бота не удался — автооткат на {prev_commit[:7]}")
            _run(["git", "checkout", "-q", prev_commit])
            _restart_bot()
            return 7

    new_tag, new_commit = _current_ref()
    print(f"✅ Сириус обновлён до {new_tag} ({new_commit}).")
    missing = _new_config_keys()
    if missing:
        print("\nℹ️  В новой версии появились необязательные настройки:")
        for fname, keys in missing.items():
            print(f"  • {fname}: {', '.join(keys)}")
    return 0


def cmd_rollback(_args) -> int:
    if not BACKUP_ROOT.exists():
        print("❌ Нет точек возврата в var/backups.")
        return 1
    snaps = sorted([p for p in BACKUP_ROOT.iterdir() if p.is_dir() and (p / "commit.txt").exists()])
    if not snaps:
        print("❌ Нет точек возврата с commit.txt.")
        return 1
    last = snaps[-1]
    target_commit = (last / "commit.txt").read_text(encoding="utf-8").strip()
    co = _run(["git", "checkout", "-q", target_commit])
    if co.returncode != 0:
        print(f"❌ Не удалось откатиться на {target_commit}: {co.stderr.strip()}")
        return 2
    _restart_bot()
    print(f"✅ Откатил код на {target_commit[:7]} (точка {last.name}).")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Безопасное обновление Сириуса")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_chk = sub.add_parser("check", help="Проверить наличие новой версии")
    p_chk.set_defaults(func=cmd_check)

    p_upd = sub.add_parser("update", help="Обновить Сириуса с бэкапом и автооткатом")
    p_upd.add_argument("--to", default=None, help="Конкретный тег или ветка (по умолчанию последний тег vX.Y.Z)")
    p_upd.add_argument("--no-restart", action="store_true", help="Не перезапускать бота")
    p_upd.add_argument("--skip-pip", action="store_true", help="Не запускать pip install")
    p_upd.add_argument("--offline", action="store_true", help="Не делать git fetch (для локального теста)")
    p_upd.set_defaults(func=cmd_update)

    p_rb = sub.add_parser("rollback", help="Откатить код на последнюю точку возврата")
    p_rb.set_defaults(func=cmd_rollback)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
