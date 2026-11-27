# Перенос Сириуса с локального компьютера на Linux VPS (`docs/DEPLOY-VPS.md`)

Когда Сириус уже настроен и проверен локально, его можно за 5 минут перевезти на любой недорогой сервер с **Ubuntu 22.04 / 24.04 или Debian 12** (достаточно 1 vCPU и 1–2 ГБ RAM), чтобы он работал 24/7 и не зависел от ноутбука.

Эту инструкцию выполняет ваш ИИ-агент (**Codex / Antigravity / Claude Code**), когда вы пишете ему:
> *«Перенеси Сириуса на VPS, IP: `<IP_СЕРВЕРА>`»*

---

## Главное правило перед стартом переезда

> **Один токен Telegram = один запущенный процесс бота.**
> Перед запуском сервиса на VPS обязательно остановите локальную копию на компьютере, иначе Telegram вернёт ошибку `409 Conflict`!

```bash
python3 scripts/bot_ctl.py stop
```

---

## Шаги переноса на чистый Ubuntu / Debian VPS

### 1. Подготовка пользователя и пакетов на сервере (от `root`)
```bash
ssh root@<VPS_IP> '
  apt-get update -qq &&
  apt-get install -y -qq git python3 python3-venv rsync sqlite3 &&
  id -u sirius >/dev/null 2>&1 || useradd -m -s /bin/bash sirius
'
```
*(Если на сервере меньше 1.5 ГБ оперативной памяти и планируется включать векторный поиск `semantic_search`, рекомендуется также добавить 1–2 ГБ swap-файла.)*

### 2. Копирование кода, настроек, базы данных и вики
Выполняется с локального компьютера (после остановки `bot_ctl.py stop`):
```bash
# Создаём каталоги на сервере
ssh root@<VPS_IP> 'mkdir -p /home/sirius/sirius-agent/var /home/sirius/sirius-wiki'

# Копируем код (без локального .venv)
rsync -az --exclude '.venv' --exclude '__pycache__' ./ root@<VPS_IP>:/home/sirius/sirius-agent/

# Копируем базу знаний (Obsidian-вики)
rsync -az ../sirius-wiki/ root@<VPS_IP>:/home/sirius/sirius-wiki/

# Выставляем владельца и закрываем права на секреты
ssh root@<VPS_IP> '
  chmod 600 /home/sirius/sirius-agent/.env &&
  chmod 700 /home/sirius/sirius-agent/var &&
  chown -R sirius:sirius /home/sirius/sirius-agent /home/sirius/sirius-wiki
'
```

### 3. Сборка окружения и самопроверка на сервере
```bash
ssh root@<VPS_IP> 'su - sirius -c "
  cd /home/sirius/sirius-agent &&
  python3 -m venv .venv &&
  .venv/bin/pip install -q --upgrade pip &&
  .venv/bin/pip install -q -r requirements.txt &&
  .venv/bin/python scripts/selftest.py
"'
```

### 4. Подключение `systemd` для автозапуска 24/7
```bash
ssh root@<VPS_IP> '
  cp /home/sirius/sirius-agent/deploy/sirius.service /etc/systemd/system/sirius.service &&
  systemctl daemon-reload &&
  systemctl enable --now sirius &&
  sleep 4 &&
  systemctl is-active sirius &&
  journalctl -u sirius -n 20 --no-pager
'
```

Убедитесь, что в выводе `journalctl` появилась строка `Запущен @...` и нет `Traceback` или `Conflict`.

---

## Обновление и откат на сервере

После переезда на VPS обновления накатываются безопасно со снятием точки возврата (горячая копия базы SQLite + `.env` + прогон `selftest.py` до рестарта + автооткат при сбое старта):

```bash
# Обновление до последнего коммита или тега:
ssh root@<VPS_IP> 'cd /home/sirius/sirius-agent && bash deploy/release.sh'

# Мгновенный откат кода на предыдущую точку возврата (база данных сохраняется):
ssh root@<VPS_IP> 'cd /home/sirius/sirius-agent && bash deploy/rollback.sh'
```
