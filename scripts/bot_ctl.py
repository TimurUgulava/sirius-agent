#!/usr/bin/env python3
"""Управление локальным фоновым процессом Сириуса: start | stop | restart | status | logs."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

PROJECT_DIR = Path(__file__).resolve().parent.parent
VAR_DIR = PROJECT_DIR / "var"
PID_FILE = VAR_DIR / "sirius.pid"
LOG_FILE = VAR_DIR / "sirius.log"


def _running_pid() -> int | None:
    if not PID_FILE.exists():
        return None
    try:
        pid = int(PID_FILE.read_text().strip())
        os.kill(pid, 0)
        return pid
    except (ValueError, OSError):
        return None


def _python_bin() -> str:
    venv_py = PROJECT_DIR / ".venv" / "bin" / "python"
    return str(venv_py) if venv_py.exists() else sys.executable


def do_stop() -> bool:
    pid = _running_pid()
    if not pid:
        if PID_FILE.exists():
            PID_FILE.unlink(missing_ok=True)
        return False
    os.kill(pid, signal.SIGTERM)
    for _ in range(25):
        time.sleep(0.2)
        try:
            os.kill(pid, 0)
        except OSError:
            PID_FILE.unlink(missing_ok=True)
            return True
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    PID_FILE.unlink(missing_ok=True)
    return True


def do_start() -> int:
    existing = _running_pid()
    if existing:
        print(json.dumps({"ok": True, "already_running": True, "pid": existing}, ensure_ascii=False))
        return 0
    VAR_DIR.mkdir(parents=True, exist_ok=True)
    log_fh = open(LOG_FILE, "a", encoding="utf-8")
    proc = subprocess.Popen(
        [_python_bin(), str(PROJECT_DIR / "bot" / "main.py")],
        cwd=str(PROJECT_DIR),
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    PID_FILE.write_text(str(proc.pid) + "\n", encoding="utf-8")
    time.sleep(2.5)
    if proc.poll() is not None:
        PID_FILE.unlink(missing_ok=True)
        tail = LOG_FILE.read_text(encoding="utf-8")[-800:] if LOG_FILE.exists() else ""
        print(json.dumps({"ok": False, "error": "Процесс завершился сразу после старта", "log_tail": tail}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps({"ok": True, "pid": proc.pid, "log": str(LOG_FILE)}, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="Управление локальным процессом Сириуса")
    p.add_argument("action", choices=("start", "stop", "restart", "status", "logs"))
    p.add_argument("-n", type=int, default=40, help="Число строк лога")
    args = p.parse_args()

    if args.action == "start":
        return do_start()
    if args.action == "stop":
        stopped = do_stop()
        print(json.dumps({"ok": True, "stopped": stopped}, ensure_ascii=False))
        return 0
    if args.action == "restart":
        do_stop()
        return do_start()
    if args.action == "status":
        pid = _running_pid()
        print(json.dumps({"running": bool(pid), "pid": pid, "log": str(LOG_FILE)}, ensure_ascii=False))
        return 0
    if args.action == "logs":
        if LOG_FILE.exists():
            lines = LOG_FILE.read_text(encoding="utf-8").splitlines()[-args.n:]
            print("\n".join(lines))
        else:
            print("Лог пока пуст.")
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
