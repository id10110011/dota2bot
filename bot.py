"""Poll OpenDota and deliver Dota 2 match notifications to Telegram."""

import argparse
import asyncio
import logging
import os
import re
import sqlite3
import tomllib
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import httpx
from dotenv import dotenv_values

from cards import PlayerCard, render_card

LOG = logging.getLogger(__name__)
OPENDOTA = "https://api.opendota.com/api"
PAGE_SIZE = 50
ITEM_SLOTS = (
    *(f"item_{slot}" for slot in range(6)),
    *(f"backpack_{slot}" for slot in range(3)),
    "item_neutral",
)


class ApiError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Settings:
    players: dict[int, str]
    chat_id: int
    token: str
    database: Path
    interval: int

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
        if not players:
            raise ValueError("Добавьте хотя бы одного игрока в конфигурацию")
        interval = config.get("poll_seconds", 240)
        if type(interval) is not int or not 180 <= interval <= 300:
            raise ValueError("poll_seconds должен быть от 180 до 300")

        local_env = dotenv_values(
            path.with_name(".env"), encoding="utf-8-sig", interpolate=False
        )
        token = (os.environ.get("BOT_TOKEN") or local_env.get("BOT_TOKEN") or "").strip()
        chat = (os.environ.get("CHAT_ID") or local_env.get("CHAT_ID") or "").strip()
        # Cloud secret proxies may supply a URL-safe placeholder.
        if not re.fullmatch(r"[A-Za-z0-9_:.~%-]+", token):
            raise ValueError("Задайте BOT_TOKEN в .env или переменных окружения")
        if not re.fullmatch(r"-?[0-9]+", chat) or not int(chat):
            raise ValueError("Задайте числовой CHAT_ID в .env или переменных окружения")
        database = path.parent / config.get("database", "data/bot.sqlite3")
        return cls(players, int(chat), token, database, interval)


async def json_request(client, service, method, url, **kwargs):
    try:
        response = await client.request(method, url, **kwargs)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        detail = ""
        if service == "Telegram":
            try:
                payload = exc.response.json()
            except ValueError:
                payload = None
            if isinstance(payload, dict) and isinstance(payload.get("description"), str):
                token = url.split("/bot", 1)[1].split("/", 1)[0]
                description = payload["description"].replace(token, "[скрыто]")
                detail = ": " + " ".join(description.split())[:200]
        raise ApiError(f"{service}: HTTP {status}{detail}", status) from None
    except (httpx.RequestError, httpx.InvalidURL, ValueError) as exc:
        raise ApiError(f"{service}: {type(exc).__name__}") from None


class OpenDota:
    def __init__(self, client):
        self.client = client

    async def get(self, endpoint, **params):
        return await json_request(
            self.client, "OpenDota", "GET", f"{OPENDOTA}/{endpoint}", params=params
        )

    async def history(self, account_id, checkpoint):
        found = []
        limit = 1 if checkpoint is None else PAGE_SIZE
        while True:
            page = await self.get(
                f"players/{account_id}/matches",
                significant=0,
                sort="match_id",
                project="match_id",
                limit=limit,
                offset=len(found),
            )
            if not isinstance(page, list) or any(
                not isinstance(row, dict)
                or type(row.get("match_id")) is not int
                or row["match_id"] <= 0
                for row in page
            ):
                raise ApiError("OpenDota: некорректный список матчей")
            ids = [row["match_id"] for row in page]
            if ids != sorted(set(ids), reverse=True) or (
                ids and found and ids[0] >= found[-1]
            ):
                raise ApiError("OpenDota: список матчей изменился во время чтения")
            newer = ids if checkpoint is None else [i for i in ids if i > checkpoint]
            found.extend(newer)
            if checkpoint is None or len(ids) < limit or len(newer) < len(ids):
                return found

    async def catalogs(self):
        heroes, ids, items = await asyncio.gather(
            *(self.get(f"constants/{resource}") for resource in ("heroes", "item_ids", "items"))
        )
        if not all(isinstance(catalog, dict) and catalog for catalog in (heroes, ids, items)):
            raise ApiError("OpenDota: справочники недоступны")
        return Catalogs(heroes, ids, items)


class Telegram:
    def __init__(self, client, token, chat_id):
        self.client = client
        self.url = f"https://api.telegram.org/bot{token}"
        self.chat_id = chat_id

    async def send(self, message, photo=None):
        if photo is not None:
            try:
                await self.request(
                    "sendPhoto",
                    data={"chat_id": str(self.chat_id), "caption": message[:500]},
                    files={"photo": ("match.png", photo, "image/png")},
                )
                return "карточка"
            except ApiError as exc:
                if exc.status not in (400, 413):
                    raise
                LOG.warning("Telegram отклонил карточку, пробую отправить текст: %s", exc)
        await self.request("sendMessage", json={"chat_id": self.chat_id, "text": message})
        return "текст"

    async def request(self, method, **kwargs):
        response = await json_request(
            self.client, "Telegram", "POST", f"{self.url}/{method}", **kwargs
        )
        if not isinstance(response, dict) or response.get("ok") is not True:
            raise ApiError("Telegram отклонил сообщение")


@dataclass(frozen=True)
class Catalogs:
    heroes: dict
    item_ids: dict
    items: dict

    def hero_name(self, hero_id):
        return self.heroes.get(str(hero_id), {}).get("localized_name") or f"Герой #{hero_id}"

    def item_info(self, item_id):
        return self.items.get(self.item_ids.get(str(item_id), ""), {})

    def hero_art(self, hero_id):
        return self.heroes.get(str(hero_id), {}).get("img")

    def item_name(self, item_id):
        key = self.item_ids.get(str(item_id), "")
        return self.item_info(item_id).get("dname") or key.replace("_", " ") or f"#{item_id}"


def match_type(match):
    mode, lobby = match.get("game_mode"), match.get("lobby_type")
    if mode == 23:
        return "Турбо"
    if lobby == 12 or mode in {7, 9, 19, 24}:
        return "Ивент"
    if lobby in {5, 6, 7}:
        return "Рейтинг"
    return "Без рейтинга" if lobby is not None else "Тип матча неизвестен"


def party_key(player):
    slot = player.get("player_slot")
    party = player.get("party_id")
    if type(party) is int and party > 0 and type(slot) is int:
        return slot >= 128, party
    return None


def notifications(match, tracked, sources, catalogs):
    players = match.get("players")
    if (
        not isinstance(players, list)
        or any(not isinstance(player, dict) for player in players)
        or type(match.get("radiant_win")) is not bool
        or not sources.issubset({player.get("account_id") for player in players})
    ):
        raise ApiError("OpenDota: детали матча ещё неполные")

    sizes = Counter(party for player in players if (party := party_key(player)) is not None)
    groups = defaultdict(list)
    for player in players:
        account = player.get("account_id")
        if account not in tracked:
            continue
        slot = player.get("player_slot")
        if type(slot) is not int or not 0 <= slot <= 255:
            raise ApiError("OpenDota: команда игрока неизвестна")
        party = party_key(player)
        groups[party if party is not None else (account,)].append(player)

    for group in groups.values():
        group.sort(key=lambda player: player["account_id"])
        leader = group[0]
        party = party_key(leader)
        count = sizes[party]
        reported = [
            p["party_size"] for p in group if type(p.get("party_size")) is int
        ]
        size = max([count, *reported])
        if size > 1:
            party_label = f"Пати: {size} чел."
        elif size == 1:
            party_label = "Соло"
        else:
            party_label = "Состав пати неизвестен"
        won = (leader["player_slot"] < 128) == match["radiant_win"]
        names = ", ".join(tracked[p["account_id"]] for p in group)
        lines = [
            f"{names} — {'победа' if won else 'поражение'}",
            f"{match_type(match)} · {party_label} · Матч #{match['match_id']}",
        ]
        cards = []
        for player in group:
            items = [
                catalogs.item_name(player[slot]) for slot in ITEM_SLOTS if player.get(slot)
            ]
            gpm = player.get("gold_per_min")
            stats = f"{gpm} GPM" if gpm is not None else "GPM неизвестен"
            name = tracked[player["account_id"]]
            hero = catalogs.hero_name(player.get("hero_id"))
            kda = " / ".join(
                str(player[field]) if player.get(field) is not None else "–"
                for field in ("kills", "deaths", "assists")
            )
            cards.append(PlayerCard(
                name, hero, catalogs.hero_art(player.get("hero_id")), stats,
                f"K / D / A   {kda}",
                tuple(catalogs.item_info(player.get(slot)).get("img") for slot in ITEM_SLOTS),
            ))
            item_list = ", ".join(items) or "нет данных"
            lines.append(f"{name} — {hero} · {stats}\nПредметы: {item_list}")
        key = ",".join(str(p["account_id"]) for p in group)
        body = "\n\n".join(lines)
        yield key, body, won, lines[1], cards


def open_database(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS checkpoints (
            account_id INTEGER PRIMARY KEY,
            match_id INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS matches (
            match_id INTEGER PRIMARY KEY,
            processed INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS discoveries (
            match_id INTEGER NOT NULL,
            account_id INTEGER NOT NULL,
            PRIMARY KEY (match_id, account_id)
        );
        CREATE TABLE IF NOT EXISTS outbox (
            match_id INTEGER NOT NULL,
            group_key TEXT NOT NULL,
            body TEXT NOT NULL,
            photo BLOB,
            sent INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (match_id, group_key)
        );
    """)
    if not any(column[1] == "photo" for column in db.execute("PRAGMA table_info(outbox)")):
        db.execute("ALTER TABLE outbox ADD COLUMN photo BLOB")
    return db


class Monitor:
    def __init__(self, db, dota, telegram, players):
        self.db = db
        self.dota = dota
        self.telegram = telegram
        self.players = players
        self.catalogs = None

    async def discover(self, account):
        row = self.db.execute(
            "SELECT match_id FROM checkpoints WHERE account_id = ?", (account,)
        ).fetchone()
        checkpoint = row[0] if row else None
        found = await self.dota.history(account, checkpoint)
        if not found and checkpoint is not None:
            return

        with self.db:
            if checkpoint is not None:
                self.db.executemany(
                    "INSERT OR IGNORE INTO matches (match_id) VALUES (?)",
                    ((match_id,) for match_id in found),
                )
                self.db.executemany(
                    "INSERT OR IGNORE INTO discoveries VALUES (?, ?)",
                    ((match_id, account) for match_id in found),
                )
            self.db.execute(
                """INSERT INTO checkpoints VALUES (?, ?)
                   ON CONFLICT(account_id) DO UPDATE SET match_id = excluded.match_id""",
                (account, max(found, default=0)),
            )

    async def prepare(self, match_id, *, replay=False):
        match = await self.dota.get(f"matches/{match_id}")
        if not isinstance(match, dict) or match.get("match_id") != match_id:
            raise ApiError("OpenDota: неожиданный идентификатор матча")
        sources = {
            account for (account,) in self.db.execute(
                "SELECT account_id FROM discoveries WHERE match_id = ?", (match_id,)
            )
        }
        messages = []
        for key, body, won, subtitle, players in notifications(
            match, self.players, set() if replay else sources, self.catalogs
        ):
            photo = await render_card(self.dota.client, won, subtitle, players)
            messages.append((match_id, key, body, photo))
        if not messages and replay:
            raise ApiError("В матче нет игроков из текущего конфига")
        with self.db:
            if replay:
                self.db.execute("DELETE FROM outbox WHERE match_id = ?", (match_id,))
            self.db.executemany(
                "INSERT OR IGNORE INTO outbox (match_id, group_key, body, photo) VALUES (?, ?, ?, ?)",
                messages,
            )
            self.db.execute(
                """INSERT INTO matches (match_id, processed) VALUES (?, 1)
                   ON CONFLICT(match_id) DO UPDATE SET processed = 1""",
                (match_id,),
            )

    async def cycle(self):
        for account in self.players:
            try:
                await self.discover(account)
            except ApiError as exc:
                LOG.warning("Аккаунт %s: %s", account, exc)

        pending = self.db.execute(
            "SELECT match_id FROM matches WHERE processed = 0 ORDER BY match_id"
        ).fetchall()
        if pending and self.catalogs is None:
            try:
                self.catalogs = await self.dota.catalogs()
            except ApiError as exc:
                LOG.warning("%s", exc)
        if self.catalogs is not None:
            for (match_id,) in pending:
                try:
                    await self.prepare(match_id)
                except ApiError as exc:
                    LOG.warning("Матч %s: %s", match_id, exc)

        await self.deliver()

    async def replay(self, match_id):
        self.catalogs = await self.dota.catalogs()
        await self.prepare(match_id, replay=True)
        if not await self.deliver(match_id):
            raise ApiError("Отправка не завершена. Сообщение осталось в очереди")

    async def deliver(self, only_match=None):
        query = "SELECT match_id, group_key, body, photo FROM outbox WHERE sent = 0"
        params = ()
        if only_match is not None:
            query += " AND match_id = ?"
            params = (only_match,)
        outbox = self.db.execute(query + " ORDER BY match_id, group_key", params).fetchall()
        delivered = True
        for match_id, key, body, photo in outbox:
            try:
                kind = await self.telegram.send(body, photo)
            except ApiError as exc:
                LOG.warning("Отправка матча %s: %s", match_id, exc)
                delivered = False
                if exc.status == 400:
                    continue
                break
            with self.db:
                self.db.execute(
                    "UPDATE outbox SET sent = 1, photo = NULL WHERE match_id = ? AND group_key = ?",
                    (match_id, key),
                )
            LOG.info("Матч %s отправлен (%s)", match_id, kind)
        return delivered


async def run(settings, resend_match=None):
    with closing(open_database(settings.database)) as db:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            monitor = Monitor(
                db, OpenDota(client), Telegram(client, settings.token, settings.chat_id),
                settings.players,
            )
            if resend_match is not None:
                await monitor.replay(resend_match)
                return
            LOG.info("Опрос %s аккаунтов каждые %s сек.", len(settings.players), settings.interval)
            loop = asyncio.get_running_loop()
            while True:
                next_poll = loop.time() + settings.interval
                await monitor.cycle()
                await asyncio.sleep(max(0, next_poll - loop.time()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--resend-match", type=int, help="Собрать и отправить карточку матча по ID")
    args = parser.parse_args()
    if args.resend_match is not None and not 0 < args.resend_match < 2**63:
        parser.error("--resend-match должен содержать положительный ID матча")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        settings = Settings.load(args.config)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        parser.exit(2, f"Ошибка конфигурации: {exc}\n")
    try:
        asyncio.run(run(settings, args.resend_match))
    except ApiError as exc:
        parser.exit(1, f"{exc}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
