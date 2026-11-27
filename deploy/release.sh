#!/usr/bin/env bash
# Безопасное обновление Сириуса на VPS с точкой возврата, selftest и автооткатом.
set -euo pipefail

APP_DIR="${APP_DIR:-/home/sirius/sirius-agent}"
BACKUP_ROOT="${BACKUP_ROOT:-/home/sirius/backups}"
SERVICE="${SERVICE:-sirius}"
TARGET_REF="${1:-}"

cd "$APP_DIR"
PREV_COMMIT="$(git rev-parse HEAD)"
STAMP="$(date +%Y-%m-%d_%H%M%S)"
SNAP_DIR="${BACKUP_ROOT}/${STAMP}"
mkdir -p "$SNAP_DIR"
chmod 700 "$BACKUP_ROOT" "$SNAP_DIR"

echo "$PREV_COMMIT" > "${SNAP_DIR}/commit.txt"
[ -f .env ] && cp -p .env "${SNAP_DIR}/.env" && chmod 600 "${SNAP_DIR}/.env"
[ -f config.env ] && cp -p config.env "${SNAP_DIR}/config.env"
[ -f team_profile.json ] && cp -p team_profile.json "${SNAP_DIR}/team_profile.json"

if [ -f var/sirius.sqlite3 ]; then
  .venv/bin/python -c "
import gzip, pathlib, shutil, sqlite3
src = sqlite3.connect('var/sirius.sqlite3')
dst_raw = pathlib.Path('${SNAP_DIR}/sirius.sqlite3')
dst = sqlite3.connect(str(dst_raw))
src.backup(dst)
res = dst.execute('PRAGMA integrity_check').fetchone()[0]
dst.close(); src.close()
assert res == 'ok', f'integrity_check failed: {res}'
with dst_raw.open('rb') as f_in, gzip.open(str(dst_raw) + '.gz', 'wb') as f_out:
    shutil.copyfileobj(f_in, f_out)
dst_raw.unlink()
"
  chmod 600 "${SNAP_DIR}/sirius.sqlite3.gz"
fi

git fetch --all --tags -q
if [ -n "$TARGET_REF" ]; then
  git checkout -q "$TARGET_REF"
else
  git pull --ff-only -q
fi

.venv/bin/pip install -q -r requirements.txt
if ! .venv/bin/python scripts/selftest.py > "${SNAP_DIR}/selftest.log" 2>&1; then
  echo "❌ Самопроверка не прошла — возвращаю код на ${PREV_COMMIT}"
  cat "${SNAP_DIR}/selftest.log"
  git checkout -q "$PREV_COMMIT"
  exit 5
fi

systemctl restart "$SERVICE"
sleep 5

if ! systemctl is-active --quiet "$SERVICE" || journalctl -u "$SERVICE" --since "5 seconds ago" --no-pager | grep -q "Traceback"; then
  echo "❌ Дымовая проверка после рестарта не прошла — автооткат на ${PREV_COMMIT}"
  git checkout -q "$PREV_COMMIT"
  systemctl restart "$SERVICE"
  exit 6
fi

echo "✅ Обновление установлено ($(git rev-parse --short HEAD)). Точка возврата: ${SNAP_DIR}"
