"""Show which party data OpenDota provides and what the bot will put on cards."""

import argparse
import asyncio
import sqlite3
import tomllib
from contextlib import closing
from pathlib import Path

import httpx

from bot import ApiError, Catalogs, OpenDota, load_tracked_players, notifications, player_nickname


async def inspect(match_id, tracked, dota):
    match = await dota.get(f"matches/{match_id}")
    if not isinstance(match, dict) or match.get("match_id") != match_id:
        raise ApiError("OpenDota: неожиданный идентификатор матча")
    players = match.get("players")
    if not isinstance(players, list) or any(not isinstance(player, dict) for player in players):
        raise ApiError("OpenDota: список игроков недоступен")

    original_sizes = [player.get("party_size") for player in players]
    await dota.enrich_party_sizes(match, tracked)

    print(f"Матч {match_id}")
    print(f"{'Слот':>4} {'Steam ID':>10} {'party_id':>16} {'Размер API':>10} {'После проверки':>14}  Игрок")
    for player, raw_size in zip(players, original_sizes, strict=True):
        account = player.get("account_id")
        values = (
            player.get("player_slot"), account, player.get("party_id"),
            raw_size, player.get("party_size"),
        )
        slot, account_id, party, raw, effective = (str(value) if value is not None else "—" for value in values)
        name = " / ".join(part for part in (tracked.get(account), player_nickname(None, player)) if part)
        print(f"{slot:>4} {account_id:>10} {party:>16} {raw:>10} {effective:>14}  {name or '—'}")

    print("\nЧто покажет бот")
    cards = list(notifications(match, tracked, Catalogs({}, {}, {})))
    if not cards:
        print("В матче нет игроков из списка мониторинга.")
    for _, _, _, subtitle, players_on_card, _ in cards:
        print(f"{subtitle} · строк на карточке: {len(players_on_card)}")
        for player in players_on_card:
            print("  " + " · ".join(filter(None, (player.name, player.nickname, player.party_note))))


async def run(match_id, config_path):
    with config_path.open("rb") as file:
        config = tomllib.load(file)
    tracked = {player["account_id"]: player["name"] for player in config.get("players", [])}
    database = config_path.parent / config.get("database", "data/bot.sqlite3")
    if database.exists():
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            tracked = load_tracked_players(db, tracked)
    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
        await inspect(match_id, tracked, OpenDota(client))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("match_id", type=int)
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    args = parser.parse_args()
    if args.match_id <= 0:
        parser.error("ID матча должен быть положительным")
    try:
        asyncio.run(run(args.match_id, args.config))
    except (ApiError, OSError, sqlite3.Error, ValueError, KeyError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
