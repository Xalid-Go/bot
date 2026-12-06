# Telegram Business AI Bot

Приватный Telegram Business чат-бот с жёстким белым списком из 4 собеседников, раздельными API-ключами CrowLLM, изолированной зашифрованной памятью (`AES-256-GCM`) и панелью управления в личке для владельца.

## Возможности
- **Строгий whitelist:** отвечает только на `business_message` в личных чатах от `@MyloveAdrianaLima_Player`, `@ddbbkkkk`, `@whymikedevil` и `@xaiid77`. Все остальные чаты игнорируются без записи в базу.
- **Изолированная память и разные ключи:** для каждого собеседника используется отдельный API-ключ CrowLLM и отдельная история переписки.
- **Шифрование базы данных (`AES-256-GCM`):** вся история переписок, кастомные промпты и настройки в SQLite зашифрованы мастер-ключом `DATA_ENCRYPTION_KEY`, а идентификаторы профилей защищены HMAC-SHA256.
- **Фильтр вывода и автофоллбэк:** каскад бесплатных моделей CrowLLM (`ernie-5.5-flash-preview:free` → `nemotron-3-ultra-550b-a55b-uncensored:free` → `nemotron-3.5-lightning-30b-a3b-uncensored:free`) с обрезкой мусорных тегов и блокировкой утечек токенов/CoT.
- **Команды управления в личке с ботом (только для владельца):**
  - `/status` — состояние Business-подключения, памяти и активных моделей
  - `/pause <adriana|ddbb|mike|xaiid|all>` и `/resume <...>` — пауза/возобновление
  - `/clear <adriana|ddbb|mike|xaiid|all>` — очистка памяти конкретного чата или всех
  - `/wipe` — полное удаление зашифрованных данных + `VACUUM`
  - `/prompt <target> [новый текст|reset]` — просмотр или смена системного промпта
  - `/rule <target> [указание|clear]` — добавление указания поверх текущего промпта
  - `/model <target> [model_id|reset]` — переключение модели на лету
  - `/say <target> <текст>` — отправить сообщение в чат от твоего имени

## Подготовка в Telegram
1. В `@BotFather` открой своего бота → **Bot Settings** → **Business Mode** → **Turn on**.
2. В приложении Telegram (нужен Telegram Premium): **Настройки → Telegram Business → Чат-боты** → добавь бота и выбери нужные чаты.

## Деплой на Infrlo (`dash.infrlo.com`)
1. Выбери репозиторий `https://github.com/Xalid-Go/bot.git`, ветка `main`.
2. **Build command:** `pip install -r requirements.txt`
3. **Start command:** `python3 main.py`
4. В разделе **Environment Variables** добавь переменные из `.env.example`:
   - `BOT_TOKEN`
   - `DATA_ENCRYPTION_KEY` (сгенерируй 32-байтный base64 ключ)
   - `KEY_ADRIANA`, `KEY_DDBB`, `KEY_MIKE`
   - `OWNER_ID` (опционально, либо закрепится при первом `business_connection`)

## Локальный запуск и тесты
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python3 main.py
```
