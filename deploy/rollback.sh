#!/usr/bin/env bash
# Откат кода Сириуса на последнюю сохранённую точку возврата (база не затрагивается).
set -euo pipefail

APP_DIR="${APP_DIR:-/home/sirius/sirius-agent}"
BACKUP_ROOT="${BACKUP_ROOT:-/home/sirius/backups}"
SERVICE="${SERVICE:-sirius}"

LATEST="$(ls -1dt "${BACKUP_ROOT}"/20* 2>/dev/null | head -n 1 || true)"
if [ -z "$LATEST" ] || [ ! -f "${LATEST}/commit.txt" ]; then
  echo "❌ Точки возврата в ${BACKUP_ROOT} не найдены."
  exit 1
fi

TARGET_COMMIT="$(cat "${LATEST}/commit.txt")"
cd "$APP_DIR"
git checkout -q "$TARGET_COMMIT"
systemctl restart "$SERVICE"
sleep 3
systemctl is-active "$SERVICE"
echo "↩️ Откат выполнен на коммит ${TARGET_COMMIT} (из точки ${LATEST})."
