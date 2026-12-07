# Dota 2 Telegram-бот

Python-бот проверяет публичную историю матчей OpenDota и отправляет результаты в Telegram. По умолчанию он запускает проверку каждые 4 минуты. При первом запуске для каждого аккаунта бот запоминает последний матч без рассылки старых результатов.

## Запуск

Нужны Python 3.12+, доступ к `api.opendota.com` и `api.telegram.org`, токен Telegram-бота и чат, в котором бот может отправлять сообщения. В Dota 2 у отслеживаемых аккаунтов должен быть включён экспорт общедоступных данных о матчах.

Клонируйте репозиторий и скопируйте шаблон настроек.

**Linux и macOS**

```bash
git clone https://github.com/id10110011/dota2bot.git
cd dota2bot
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp config.example.toml config.toml
```

**Windows PowerShell**

```powershell
git clone https://github.com/id10110011/dota2bot.git
cd dota2bot
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item config.example.toml config.toml
```

В `config.toml` укажите имя и числовой 32-битный Steam Account ID каждого игрока в отдельном блоке `[[players]]`. Получите токен у @BotFather. Для личного чата нажмите **Start** у бота. Для группы добавьте бота и разрешите ему отправлять сообщения. Подготовьте числовой ID выбранного чата.

Введите токен и ID чата в том же терминале, где будете запускать бота.

**Linux и macOS (Bash или Zsh)**

```bash
printf 'BOT_TOKEN: '
read -rs BOT_TOKEN
printf '\nCHAT_ID: '
read -r CHAT_ID
export BOT_TOKEN CHAT_ID
.venv/bin/python bot.py
```

**Windows PowerShell**

```powershell
$token = Read-Host "BOT_TOKEN" -AsSecureString
$env:BOT_TOKEN = [System.Net.NetworkCredential]::new("", $token).Password
$env:CHAT_ID = Read-Host "CHAT_ID"
.\.venv\Scripts\python.exe bot.py
```

Оставьте терминал открытым для мониторинга. Для остановки нажмите **Ctrl+C**.

Параметр `--config` позволяет выбрать другой TOML-файл. Запускайте один экземпляр бота на базу и храните её на постоянном диске. По умолчанию путь к базе — `data/bot.sqlite3` относительно конфига.

Матчи классифицируются по режиму и типу лобби. Пати объединяются по идентификатору группы и команде. Если OpenDota не вернёт идентификатор группы, бот покажет игрока отдельно. При отсутствии и идентификатора, и размера пати бот отметит, что состав неизвестен.

SQLite хранит позиции опроса и очередь сообщений. После сбоя Telegram бот повторит отправку в следующем цикле. Редкий повтор возможен, если Telegram принял сообщение, а процесс прервался до записи подтверждения в SQLite.

## Тесты

```bash
.venv/bin/python -m pip install pytest
.venv/bin/python -m pytest -q
```
