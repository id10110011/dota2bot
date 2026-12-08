# Запуск бота на сервере через Docker

Инструкция рассчитана на Linux, Docker Engine и Docker Compose v2. Бот сам подключается к Telegram, STRATZ, Steam и CDN по HTTPS. Публиковать порты контейнера не требуется.

## 1. Установите Docker на сервере

Установите Docker Engine, плагин Compose и Git для своего дистрибутива. Для Ubuntu и Debian есть инструкции Docker с пакетами и запуском службы.

- [Установка Docker Engine на Ubuntu](https://docs.docker.com/engine/install/ubuntu/)
- [Установка Docker Engine на Debian](https://docs.docker.com/engine/install/debian/)

Проверьте, что клиент видит работающий демон и доступен Compose v2:

```sh
docker info
docker compose version
git --version
```

Команды дальше предполагают, что у вашего серверного пользователя есть доступ к Docker. Способ настройки доступа зависит от выбранной установки.

## 2. Скачайте проект

```sh
git clone https://github.com/id10110011/dota2bot.git
cd dota2bot
cp config.example.toml config.toml
cp .env.example .env
chmod 600 .env
chmod 644 config.toml
```

Если проект уже клонирован, перейдите в его папку и выполните `git pull --ff-only`. Скопируйте шаблоны только для файлов, которых у вас ещё нет.

## 3. Настройте бота

Откройте `.env` в редакторе и заполните `BOT_TOKEN`, `CHAT_ID` и `STRATZ_API_TOKEN`. Для админ-меню укажите личный Telegram ID в `ADMIN_USER_ID`. Для проверки статусов Steam укажите `STEAM_API_KEY`. Обе последние переменные необязательны.

В `config.toml` укажите игроков и интервал по умолчанию. Если используете список из существующей SQLite или добавляете игроков через админ-меню, блоки `[[players]]` можно убрать. Если это существующая установка, перенесите свои значения из старого `config.toml`. Стандартный путь к базе должен быть внутри тома Docker:

```toml
poll_seconds = 240
database = "data/bot.sqlite3"
```

Храните токены в `.env`. Файл `config.toml` должен быть доступен для чтения пользователю контейнера. Файл `.env` передаётся контейнеру при запуске. `config.toml` подключается только на чтение. Оба файла исключены из контекста сборки и Git.

## 4. Соберите образ и запустите контейнер

Если нужен перенос существующей базы, сначала выполните шаг ниже про перенос. Остановите старый экземпляр бота, прежде чем поднимать новый на сервере. Два процесса с одним токеном могут конфликтовать при чтении команд Telegram и отправлять дубликаты.

```sh
docker compose config -q
docker compose up -d --build
docker compose ps
docker compose logs -f --tail=100 bot
```

`up -d --build` собирает образ и запускает сервис в фоне. В журнале проверьте строки «Чат для уведомлений» и «Опрос … аккаунтов». Затем отправьте `/status` в группе, если настроили Steam, или `/admin` в личном чате, если настроили администратора. Закрытие просмотра логов через Ctrl+C оставляет контейнер запущенным.

`Dockerfile` описывает образ: Python 3.12, зависимости, шрифты и файлы бота. Бот запускается от непривилегированного пользователя. `compose.yaml` описывает запуск, конфигурацию и постоянный том `bot-data` для `/app/data`. Контейнер автоматически перезапускается после сбоя или перезагрузки сервера, если вы не остановили его вручную.

## Как перенести существующую SQLite

Этот шаг нужен, если вы хотите сохранить игроков, интервалы из меню, очередь, историю отправок и отметки матчей с другого компьютера.

1. Остановите старого бота. В PowerShell из папки проекта сделайте резервную копию SQLite. Если у вас настроен иной путь, подставьте его вместо `data/bot.sqlite3`.

   ```powershell
   .\.venv\Scripts\python.exe -c "import sqlite3; src=sqlite3.connect('file:data/bot.sqlite3?mode=ro', uri=True); dst=sqlite3.connect('bot.sqlite3.backup'); src.backup(dst); dst.close(); src.close()"
   ```

2. Скопируйте `bot.sqlite3.backup` в папку проекта на сервере, например через `scp`. Запустите команды из этой папки при остановленном серверном боте:

   ```sh
   docker compose build
   docker compose run --rm -T --entrypoint python bot -c '
   import shutil
   import sys
   from pathlib import Path

   with Path("/app/data/bot.sqlite3").open("xb") as file:
       shutil.copyfileobj(sys.stdin.buffer, file)
   ' < bot.sqlite3.backup
   ```

   Импорт создаёт файл только при его отсутствии. Если серверный контейнер уже создал свою базу, команда остановится с ошибкой. Сначала сохраните серверную базу, если нужно решать, какую из двух оставить.

3. Запустите бота на сервере командами из шага 4.

## Как обновлять и останавливать

```sh
git pull --ff-only
docker compose up -d --build
docker compose logs --tail=100 bot
```

После изменения `.env` или `config.toml` примените настройки командой `docker compose up -d --force-recreate`. Сборка и пересоздание контейнера сохраняют том SQLite. Используйте тот же каталог проекта или то же имя проекта Compose, чтобы Compose подключал тот же том. Для остановки выполните `docker compose stop`, для повторного запуска — `docker compose start`. `docker compose down` удаляет контейнер, но оставляет том. Флаг `-v` у `down` удаляет том вместе с базой.
