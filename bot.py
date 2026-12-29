"""Poll STRATZ and deliver Dota 2 match notifications to Telegram."""

import argparse
import asyncio
import logging
import sqlite3
from pathlib import Path

from dota_bot.app import run
from dota_bot.config import Settings
from dota_bot.errors import ApiError


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--resend-match", type=int, help="Собрать и отправить карточку матча по ID")
    parser.add_argument(
        "--full-party", action="store_true", help="Подтвердить, что вся команда была одной пати"
    )
    args = parser.parse_args()
    if args.full_party and args.resend_match is None:
        parser.error("--full-party используется вместе с --resend-match")
    if args.resend_match is not None and not 0 < args.resend_match < 2**63:
        parser.error("--resend-match должен содержать положительный ID матча")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        settings = Settings.load(args.config)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        parser.exit(2, f"Ошибка конфигурации: {exc}\n")
    try:
        asyncio.run(run(settings, args.resend_match, full_party=args.full_party))
    except (ApiError, sqlite3.Error, OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
