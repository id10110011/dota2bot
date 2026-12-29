"""Read and validate local settings. Environment variables override the adjacent .env file."""

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

MIN_POLL_SECONDS = 180
MAX_POLL_SECONDS = 600
DEFAULT_STATUS_SECONDS = 30
MAX_STATUS_SECONDS = 3600


@dataclass(frozen=True)
class Settings:
    players: dict[int, str]
    token: str = field(repr=False)
    database: Path
    interval: int
    chat_id: int | None = None
    admin_user_id: int | None = None
    steam_api_key: str = field(default="", repr=False)
    stratz_token: str = field(default="", repr=False)

    @classmethod
    def load(cls, path: Path):
        with path.open("rb") as file:
            config = tomllib.load(file)
        players = {}
        for player in config.get("players", []):
            account_id = player["account_id"]
            name = player["name"].strip()
            if type(account_id) is not int or not 0 < account_id < 2**32:
                raise ValueError("account_id должен быть положительным Steam Account ID (32 бита)")
            if account_id in players or not name or len(name) > 64 or not name.isprintable():
                raise ValueError("Укажите уникальные аккаунты и имена длиной от 1 до 64 символов")
            players[account_id] = name
        interval = config.get("poll_seconds", 240)
        if type(interval) is not int or not MIN_POLL_SECONDS <= interval <= MAX_POLL_SECONDS:
            raise ValueError(f"poll_seconds должен быть от {MIN_POLL_SECONDS} до {MAX_POLL_SECONDS}")

        local_env = dotenv_values(path.with_name(".env"), encoding="utf-8-sig", interpolate=False)
        token = (os.environ.get("BOT_TOKEN") or local_env.get("BOT_TOKEN") or "").strip()
        chat = (os.environ.get("CHAT_ID") or local_env.get("CHAT_ID") or "").strip()
        # Cloud secret proxies may supply a URL-safe placeholder.
        if not re.fullmatch(r"[A-Za-z0-9_:.~%-]+", token):
            raise ValueError("Задайте BOT_TOKEN в .env или переменных окружения")
        if chat and not re.fullmatch(r"-?[1-9][0-9]{0,15}", chat):
            raise ValueError("Задайте числовой CHAT_ID в .env или переменных окружения")
        admin = (os.environ.get("ADMIN_USER_ID") or local_env.get("ADMIN_USER_ID") or "").strip()
        if admin and not re.fullmatch(r"[1-9][0-9]{0,15}", admin):
            raise ValueError("ADMIN_USER_ID должен быть числовым ID пользователя Telegram")
        filename = config.get("database", "data/bot.sqlite3")
        if not isinstance(filename, str) or not filename.strip():
            raise ValueError("Укажите файл SQLite в database")
        database = path.parent / filename
        steam_key = (os.environ.get("STEAM_API_KEY") or local_env.get("STEAM_API_KEY") or "").strip()
        return cls(
            players=players,
            token=token,
            database=database,
            interval=interval,
            chat_id=int(chat) if chat else None,
            admin_user_id=int(admin) if admin else None,
            steam_api_key=steam_key,
            stratz_token=(
                os.environ.get("STRATZ_API_TOKEN") or local_env.get("STRATZ_API_TOKEN") or ""
            ).strip(),
        )
