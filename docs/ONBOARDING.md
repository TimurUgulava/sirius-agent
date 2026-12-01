# Справочник по подключению интеграций (`docs/ONBOARDING.md`)

Этот гид содержит точные инструкции, которые ИИ-агент выдаёт пользователю на каждом шаге онбординга, чтобы получение ключей занимало минимум времени и не вызывало ошибок.

---

## 1. Telegram (`@BotFather`) и настройка видимости в группах

1. Откройте в Telegram официального бота [@BotFather](https://t.me/BotFather) и отправьте команду `/newbot`.
2. Укажите отображаемое имя (например, `Сириус`) и уникальный username, оканчивающийся на `bot`.
3. Скопируйте выданный **HTTP API Token** и вставьте его в строку `TELEGRAM_BOT_TOKEN=` в локальном файле `.env` (агент откроет его сам — отправлять токен в чат не нужно).
4. **Важно для работы в групповом чате команды:** чтобы Сириус видел рабочую переписку и мог собирать вечерние итоги и вики:
   - либо в `@BotFather` отправьте `/mybots` → выберите бота → **Bot Settings** → **Group Privacy** → нажмите **Turn off**;
   - либо сделайте бота администратором в групповом чате команды.

*(Примечание: если вы меняли Group Privacy уже после того, как добавили бота в группу, удалите бота из группы и добавьте заново — иначе Telegram кэширует старую настройку.)*

---

## 2. DeepSeek API (языковая модель по умолчанию)

1. Перейдите на [platform.deepseek.com/api_keys](https://platform.deepseek.com/api_keys).
2. Пополните баланс на минимальную сумму (\$2–\$5 хватает команде на недели активной работы за счёт кэширования контекста) и нажмите **Create new API key**.
3. Вставьте ключ `sk-...` в строку `DEEPSEEK_API_KEY=` в локальном `.env` (агент откроет файл сам, без отправки ключа в чат), сохраните и напишите «готово» — агент проверит ответ модели.

*(Продвинутая опция: в `config.env` можно указать любой OpenAI-совместимый `LLM_BASE_URL`, `LLM_FAST_MODEL` и `LLM_DEEP_MODEL`.)*

---

## 3. Доска задач: YouGile или любая другая система

### Вариант А: YouGile (поддерживается из коробки)
Чтобы выпустить `YOUGILE_API_KEY`:
- В веб-интерфейсе YouGile откройте профиль/настройки интеграций API v2, либо агент может помочь получить ключ стандартным запросом к `POST https://ru.yougile.com/api-v2/auth/keys` (потребуются логин, пароль и `companyId` из `POST /api-v2/auth/companies` — пароль нигде не сохраняется, сохраняется только выпущенный ключ).
- После записи `YOUGILE_API_KEY` запустите:
  ```bash
  .venv/bin/python scripts/check_integrations.py --yougile
  ```
  Скрипт вернёт список всех проектов и досок. Запишите `YOUGILE_PROJECT_ID` и `YOUGILE_BOARD_ID` в `config.env` (или `YOUGILE_BOARD_MODE=monthly`, если команда каждый месяц заводит новую доску с названием месяца: «Январь», «Февраль»…).

### Вариант Б: Другая доска задач (Kaiten, Яндекс Трекер, Linear, Trello, Jira, Notion…)
1. Назовите агенту вашу систему или дайте ссылку на документацию её API.
2. Агент найдёт раздел авторизации в документации, подскажет, где скопировать API-токен, и сгенерирует файл `sirius/boards/custom.py` по спецификации [`sirius/boards/ADAPTER_SPEC.md`](../sirius/boards/ADAPTER_SPEC.md).
3. Проверка чтения реальных колонок и карточек:
   ```bash
   .venv/bin/python scripts/check_board.py
   ```

### Вариант В: Без доски задач
Оставьте `BOARD_PROVIDER=none` в `config.env`. Сириус будет вести память чатов, базу знаний Obsidian, голосовые сообщения и созвоны без привязки к таск-трекеру.

---

## 4. Deepgram (распознавание голосовых сообщений)

1. Зарегистрируйтесь на [console.deepgram.com](https://console.deepgram.com/) (новым аккаунтам начисляется стартовый кредит, которого хватает на тысячи голосовых).
2. Нажмите **Create a New API Key** и скопируйте ключ.
3. Вставьте ключ в строку `DEEPGRAM_API_KEY=` в локальном `.env` и сохраните. Проверка:
   ```bash
   .venv/bin/python scripts/check_integrations.py --deepgram
   ```

---

## 5. Fireflies.ai (запись созвонов и умные протоколы)

1. Откройте [app.fireflies.ai/integrations/custom/fireflies](https://app.fireflies.ai/integrations/custom/fireflies) (или *Integrations → Fireflies API*).
2. Скопируйте ваш **API Key** и вставьте его в строку `FIREFLIES_API_KEY=` в локальном `.env`.
3. Проверка:
   ```bash
   .venv/bin/python scripts/check_integrations.py --fireflies
   ```

---

## 6. Zoom (создание встреч прямо из чата по просьбе к Сириусу)

Чтобы Сириус по фразе *«Сириус, создай зум сейчас»* или *«сделай зум завтра в 15:00»* сам поднимал комнату и выдавал ссылку, создайте внутреннее приложение **Server-to-Server OAuth** в вашем аккаунте Zoom (занимает ~3 минуты):

1. Зайдите на [marketplace.zoom.us](https://marketplace.zoom.us/) под тем аккаунтом Zoom, от имени которого должны создаваться встречи.
2. В верхнем правом углу нажмите **Develop** → **Build App**.
3. Выберите тип **Server-to-Server OAuth** → нажмите **Create** и назовите приложение `Sirius`.
4. На вкладке **App Credentials** вы увидите три значения — они понадобятся для `.env`:
   - `Account ID` → `ZOOM_ACCOUNT_ID`
   - `Client ID` → `ZOOM_CLIENT_ID`
   - `Client Secret` → `ZOOM_CLIENT_SECRET`
5. Заполните обязательные поля контакта во вкладке **Information**, затем перейдите во вкладку **Scopes** → **Add Scopes** → раздел **Meeting** и включите галочки на права создания и чтения встреч:
   - `meeting:write:meeting:admin` (или `meeting:write:meeting:master` / пользовательский эквивалент *Create a meeting for a user*)
   - `meeting:read:meeting:admin` (*View a meeting*)
   - `meeting:read:list_meetings:admin` (*View a user's meetings* — нужно, чтобы Сириус проверял, не занят ли слот другой встречей)
6. Перейдите на вкладку **Activation** и нажмите **Activate your app**.
7. Вставьте три значения в локальный `.env`, сохраните файл и проверьте подключение:
   ```bash
   .venv/bin/python scripts/check_integrations.py --zoom
   ```
