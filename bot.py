"""Poll STRATZ and deliver Dota 2 match notifications to Telegram."""

import argparse
import asyncio
import logging
import os
import re
import sqlite3
import tomllib
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path

import httpx
from dotenv import dotenv_values

from cards import HistoryRow, MatchHeader, PlayerCard, rank_badge, render_card, render_history, render_report

LOG = logging.getLogger(__name__)
STRATZ_URL = "https://api.stratz.com/graphql"
PAGE_SIZE = 50
INFO_MATCH_LIMIT = 20
MIN_POLL_SECONDS = 180
MAX_POLL_SECONDS = 600
STEAM_SUMMARIES = "https://api.steampowered.com/ISteamUser/GetPlayerSummaries/v2/"
STEAM_ID_BASE = 76561197960265728
STEAM_BATCH_SIZE = 100
DEFAULT_STATUS_SECONDS = 30
TELEGRAM_RETRY_SECONDS = 15
MAX_STATUS_SECONDS = 3600
MATCH_TIMEZONE = timezone(timedelta(hours=3))
ITEM_SLOTS = (
    *(f"item_{slot}" for slot in range(6)),
    *(f"backpack_{slot}" for slot in range(3)),
    "item_neutral",
)


class ApiError(Exception):
    def __init__(self, message, status=None, *, connection_failed=False, retry_after=0):
        super().__init__(message)
        self.status = status
        self.connection_failed = connection_failed
        self.retry_after = retry_after


@dataclass(frozen=True)
class Settings:
    players: dict[int, str]
    chat_id: int
    token: str
    database: Path
    interval: int
    admin_user_id: int | None = None
    steam_api_key: str = ""
    stratz_token: str = ""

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
        admin = (os.environ.get("ADMIN_USER_ID") or local_env.get("ADMIN_USER_ID") or "").strip()
        if admin and not re.fullmatch(r"[1-9][0-9]{0,15}", admin):
            raise ValueError("ADMIN_USER_ID должен быть числовым ID пользователя Telegram")
        database = path.parent / config.get("database", "data/bot.sqlite3")
        steam_key = (os.environ.get("STEAM_API_KEY") or local_env.get("STEAM_API_KEY") or "").strip()
        return cls(
            players, int(chat), token, database, interval, int(admin) if admin else None, steam_key,
            stratz_token(path, local_env),
        )


def stratz_token(config_path, local_env=None):
    if local_env is None:
        local_env = dotenv_values(config_path.with_name(".env"), encoding="utf-8-sig", interpolate=False)
    return (os.environ.get("STRATZ_API_TOKEN") or local_env.get("STRATZ_API_TOKEN") or "").strip()


async def json_request(client, service, method, url, **kwargs):
    try:
        response = await client.request(method, url, **kwargs)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        detail = ""
        retry_after = 0
        if service == "Telegram":
            try:
                payload = exc.response.json()
            except ValueError:
                payload = None
            if status == 429 and isinstance(payload, dict):
                parameters = payload.get("parameters")
                delay = parameters.get("retry_after") if isinstance(parameters, dict) else None
                if type(delay) is int and delay > 0:
                    retry_after = delay
            if isinstance(payload, dict) and isinstance(payload.get("description"), str):
                token = url.split("/bot", 1)[1].split("/", 1)[0]
                description = payload["description"].replace(token, "[скрыто]")
                detail = ": " + " ".join(description.split())[:200]
        raise ApiError(f"{service}: HTTP {status}{detail}", status, retry_after=retry_after) from None
    except (httpx.RequestError, httpx.InvalidURL, ValueError) as exc:
        raise ApiError(
            f"{service}: {type(exc).__name__}",
            connection_failed=isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)),
        ) from None


class Stratz:
    def __init__(self, client, token):
        if not token:
            raise ApiError("Укажите STRATZ_API_TOKEN в .env или переменных окружения")
        self.client = client
        self.token = token

    async def query(self, query, **variables):
        payload = await json_request(
            self.client, "STRATZ", "POST", STRATZ_URL,
            headers={"Authorization": f"Bearer {self.token}", "User-Agent": "STRATZ_API"},
            json={"query": query, "variables": variables},
        )
        if not isinstance(payload, dict) or payload.get("errors"):
            raise ApiError("STRATZ вернул ошибку GraphQL")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise ApiError("STRATZ: данные ответа недоступны")
        return data

    async def current_rank(self, account_id):
        data = await self.query(
            """query PlayerRank($id: Long!) {
                 player(steamAccountId: $id) { steamAccount { seasonRank } }
               }""", id=account_id,
        )
        player = data.get("player")
        profile = player.get("steamAccount") if isinstance(player, dict) else None
        rank = profile.get("seasonRank") if isinstance(profile, dict) else None
        if type(rank) is int:
            tier, stars = divmod(rank, 10)
            if tier == 8:
                return 80  # Immortal has no stars.
            if 1 <= tier <= 7 and 1 <= stars <= 5:
                return rank
        return None

    async def history(self, account_id, checkpoint):
        found = []
        limit = 1 if not checkpoint else PAGE_SIZE
        pagination = {"take": limit}
        while True:
            data = await self.query(
                """query PlayerMatches($id: Long!, $page: PlayerMatchesRequestType!) {
                     player(steamAccountId: $id) { matches(request: $page) { id game_mode: gameMode lobby_type: lobbyType } }
                   }""",
                id=account_id, page=pagination,
            )
            player = data.get("player")
            page = player.get("matches") if isinstance(player, dict) else None
            if not isinstance(page, list) or any(
                not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0
                for row in page
            ):
                raise ApiError("STRATZ: история матчей аккаунта недоступна")
            ids = [row["id"] for row in page]
            if ids != sorted(set(ids), reverse=True) or (
                ids and "before" in pagination and ids[0] >= pagination["before"]
            ):
                raise ApiError("STRATZ: неожиданный порядок матчей в истории")
            if not checkpoint:
                for row in page:
                    if not is_event(row):
                        return [row["id"]]
                if len(ids) < limit:
                    return []
                limit = PAGE_SIZE
                pagination = {"take": limit, "before": ids[-1]}
                continue
            newer = [match_id for match_id in ids if match_id > checkpoint]
            found.extend(newer)
            if len(ids) < limit or len(newer) < len(ids):
                return found
            pagination["before"] = ids[-1]

    async def recent_matches(self, account_id, *, since=None):
        matches_by_id = {}
        pagination = {"take": INFO_MATCH_LIMIT}
        while since is not None or len(matches_by_id) < INFO_MATCH_LIMIT:
            page, page_size = await self._recent_page(account_id, pagination)
            if not page:
                break
            oldest = min(page)
            if "before" in pagination and oldest >= pagination["before"]:
                raise ApiError("STRATZ: история матчей не продвигается")
            crossed_midnight = False
            for mid, match in page.items():
                if since is not None:
                    start = match.get("start_time")
                    if type(start) is not int:
                        raise ApiError("STRATZ: нет времени начала матча")
                    if start < since:
                        crossed_midnight = True
                        continue
                if not is_event(match):
                    matches_by_id.setdefault(mid, match)
            if crossed_midnight or page_size < INFO_MATCH_LIMIT:
                break
            pagination = {"take": INFO_MATCH_LIMIT, "before": oldest}
        ids = sorted(matches_by_id, reverse=True)
        if since is None:
            ids = ids[:INFO_MATCH_LIMIT]
        return [matches_by_id[mid] for mid in ids]

    async def _recent_page(self, account_id, pagination):
        data = await self.query(
            """query RecentMatches($id: Long!, $page: PlayerMatchesRequestType!) {
                 player(steamAccountId: $id) {
                   matches(request: $page) {
                     id start_time: startDateTime duration: durationSeconds
                     game_mode: gameMode lobby_type: lobbyType radiant_win: didRadiantWin
                     players(steamAccountId: $id) {
                       account_id: steamAccountId isRadiant isVictory kills deaths assists imp
                       position role roleBasic lane hero { name shortName displayName }
                     }
                   }
                 }
               }""",
            id=account_id, page=pagination,
        )
        player = data.get("player")
        matches = player.get("matches") if isinstance(player, dict) else None
        if not isinstance(matches, list):
            raise ApiError("STRATZ: история матчей аккаунта недоступна")
        matches_by_id = {
            match["id"]: match for match in matches
            if isinstance(match, dict) and type(match.get("id")) is int and match["id"] > 0
        }
        if matches and not matches_by_id:
            raise ApiError("STRATZ: история матчей аккаунта недоступна")
        return matches_by_id, len(matches)

    async def match(self, match_id):
        data = await self.query(
            """query MatchDetails($id: Long!) {
                 match(id: $id) {
                   match_id: id radiant_win: didRadiantWin start_time: startDateTime
                   game_mode: gameMode lobby_type: lobbyType duration_seconds: durationSeconds
                   players {
                     account_id: steamAccountId isRadiant player_slot: playerSlot
                     party_id: partyId steamAccount { name seasonRank }
                     hero_id: heroId gold_per_min: goldPerMinute kills deaths assists position role roleBasic lane networth
                     item_0: item0Id item_1: item1Id item_2: item2Id
                     item_3: item3Id item_4: item4Id item_5: item5Id
                     backpack_0: backpack0Id backpack_1: backpack1Id backpack_2: backpack2Id
                     item_neutral: neutral0Id
                   }
                 }
               }""",
            id=match_id,
        )
        match = data.get("match")
        if not isinstance(match, dict) or match.get("match_id") != match_id:
            raise ApiError("STRATZ: матч недоступен")
        if isinstance(match.get("players"), list):
            for player in match["players"]:
                if not isinstance(player, dict):
                    continue
                profile = player.get("steamAccount")
                if isinstance(profile, dict):
                    player["personaname"] = profile.get("name")
                    player["season_rank"] = profile.get("seasonRank")
                slot, radiant = player.get("player_slot"), player.get("isRadiant")
                if type(slot) is int and 0 <= slot <= 255 and type(radiant) is bool:
                    player["player_slot"] = (slot & 127) + (0 if radiant else 128)
        return match

    async def catalogs(self):
        data = await self.query(
            """query GameCatalogs {
                 constants {
                   heroes { id name shortName displayName }
                   items { id name shortName displayName }
                 }
               }"""
        )
        constants = data.get("constants")
        if not isinstance(constants, dict) or not all(
            isinstance(constants.get(key), list) and constants[key] for key in ("heroes", "items")
        ):
            raise ApiError("STRATZ: справочники недоступны")

        heroes, item_ids, items = {}, {}, {}
        asset_path = "/apps/dota2/images/dota_react"
        for hero in constants["heroes"]:
            if not isinstance(hero, dict) or hero.get("id") is None:
                continue
            name = (hero.get("name") or hero.get("shortName") or "").removeprefix("npc_dota_hero_")
            heroes[str(hero["id"])] = {
                "localized_name": hero.get("displayName"),
                "img": f"{asset_path}/heroes/{name}.png" if re.fullmatch(r"[a-z0-9_]+", name) else None,
            }
        for item in constants["items"]:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            name = (item.get("name") or item.get("shortName") or "").removeprefix("item_")
            if not name:
                continue
            item_ids[str(item["id"])] = name
            items[name] = {
                "dname": item.get("displayName"),
                "img": f"{asset_path}/items/{name}.png" if re.fullmatch(r"[a-z0-9_]+", name) else None,
            }
        return Catalogs(heroes, item_ids, items)


class Telegram:
    def __init__(self, client, token, chat_id):
        self.client = client
        self.url = f"https://api.telegram.org/bot{token}"
        self.chat_id = chat_id

    async def send(self, message, photo=None, caption=None, *, quick_retry=True, chat_id=None):
        chat_id = self.chat_id if chat_id is None else chat_id
        if photo is not None:
            try:
                data = {"chat_id": str(chat_id), "caption": message[:500]}
                if caption is not None:
                    data.update(caption=caption, parse_mode="HTML")
                await self.request(
                    "sendPhoto",
                    quick_retry=quick_retry,
                    data=data,
                    files={"photo": ("match.png", photo, "image/png")},
                )
                return "карточка"
            except ApiError as exc:
                if exc.status not in (400, 413):
                    raise
                LOG.warning("Telegram отклонил карточку, пробую отправить текст: %s", exc)
        await self.request(
            "sendMessage", quick_retry=quick_retry, json={"chat_id": chat_id, "text": message},
        )
        return "текст"

    async def request(self, method, *, quick_retry=True, **kwargs):
        sending = method in {"sendMessage", "sendPhoto"}
        delays = (1, 3, None) if sending and quick_retry else (None,)
        if sending:
            kwargs.setdefault("timeout", httpx.Timeout(20, connect=6))
        for delay in delays:
            try:
                response = await json_request(
                    self.client, "Telegram", "POST", f"{self.url}/{method}", **kwargs
                )
                break
            except ApiError as exc:
                if delay is None or not exc.connection_failed:
                    raise
                LOG.warning("%s при %s. Повтор подключения через %s сек.", exc, method, delay)
                await asyncio.sleep(delay)
        if not isinstance(response, dict) or response.get("ok") is not True:
            raise ApiError(f"Telegram отклонил запрос {method}")
        return response.get("result")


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


def is_event(match):
    mode, lobby = match.get("game_mode"), match.get("lobby_type")
    if mode in {23, "TURBO"}:
        return False
    return lobby in {12, "EVENT", "DIRE_TIDE"} or mode in {
        7, 9, 19, 24, "EVENT", "THE_DIRETIDE", "THE_GREEVILING", "MUTATION",
    }


def match_type(match):
    mode, lobby = match.get("game_mode"), match.get("lobby_type")
    if mode in {23, "TURBO"}:
        return "Турбо"
    if is_event(match):
        return "Ивент"
    if lobby in {5, 6, 7, "RANKED", "TEAM_MATCH", "SOLO_QUEUE"}:
        return "Рейтинг"
    if lobby in {"UNRANKED", "PRACTICE", "TOURNAMENT", "TUTORIAL", "COOP_VS_BOTS", "SOLO_MID", "BATTLE_CUP"}:
        return "Без рейтинга"
    if type(lobby) is int and 0 <= lobby <= 15:
        return "Без рейтинга"
    return "Тип матча неизвестен"


def party_key(player):
    slot = player.get("player_slot")
    party = player.get("party_id")
    if type(party) is int and party >= 0 and type(slot) is int:
        return slot >= 128, party
    return None


def match_start_label(start_time):
    if type(start_time) is int and start_time > 0:
        try:
            started = datetime.fromtimestamp(start_time, MATCH_TIMEZONE)
            return started.strftime("%d.%m.%Y %H:%M")
        except (OverflowError, OSError, ValueError):
            pass
    return "Время начала неизвестно"


def player_nickname(name, player):
    for field in ("personaname", "name"):
        value = player.get(field)
        if isinstance(value, str):
            nickname = " ".join(value.split())
            nickname = "".join(char for char in nickname if char.isprintable())
            if nickname:
                if name is not None and nickname.casefold() == name.casefold():
                    return None
                if len(nickname) > 48:
                    nickname = nickname[:47] + "…"
                return nickname
    return None


def player_role(player):
    positions = {
        "POSITION_1": "Керри",
        "POSITION_2": "Мидер",
        "POSITION_3": "Офлейнер",
        "POSITION_4": "Саппорт",
        "POSITION_5": "Хард-саппорт",
    }
    position = positions.get(player.get("position"))
    if position:
        return position

    roles = {
        "CORE": 0, "LIGHT_SUPPORT": 1, "HARD_SUPPORT": 2,
        0: 0, 1: 1, 2: 2,
    }
    role = roles.get(player.get("role"))
    if role is None:
        role = roles.get(player.get("roleBasic"))
    if role == 0:
        core_lanes = {
            "SAFE_LANE": "Керри", "MID_LANE": "Мидер", "OFF_LANE": "Офлейнер",
            1: "Керри", 2: "Мидер", 3: "Офлейнер",
        }
        return core_lanes.get(player.get("lane"), "Кор")
    return {1: "Саппорт", 2: "Хард-саппорт"}.get(role, "Роль неизвестна")


def history_row(match, account_id):
    player = next(
        (row for row in match.get("players") or []
         if isinstance(row, dict) and row.get("account_id") == account_id),
        {},
    )
    hero = player.get("hero") or {}
    asset = (hero.get("name") or hero.get("shortName") or "").removeprefix("npc_dota_hero_")
    portrait = (
        f"/apps/dota2/images/dota_react/heroes/{asset}.png"
        if re.fullmatch(r"[a-z0-9_]+", asset) else None
    )
    won = player.get("isVictory")
    side, radiant_win = player.get("isRadiant"), match.get("radiant_win")
    if type(won) is not bool:
        won = side == radiant_win if type(side) is bool and type(radiant_win) is bool else None
    kda = " / ".join(
        str(player[field]) if type(player.get(field)) is int else "—"
        for field in ("kills", "deaths", "assists")
    )
    duration = match.get("duration")
    return HistoryRow(
        hero=hero.get("displayName") or asset.replace("_", " ").title() or "Герой неизвестен",
        portrait=portrait,
        role=player_role(player) if player else "—",
        won=won,
        kda=kda,
        impact=player.get("imp"),
        mode=match_type(match),
        duration=f"{duration // 60}:{duration % 60:02d}" if type(duration) is int and duration > 0 else "—",
        start=match_start_label(match.get("start_time")),
    )


def notifications(match, tracked, catalogs, *, full_party=False):
    players = match.get("players")
    if (
        not isinstance(players, list)
        or any(not isinstance(player, dict) for player in players)
        or type(match.get("radiant_win")) is not bool
    ):
        raise ApiError("STRATZ: детали матча ещё неполные")

    full_team = None
    if full_party:
        tracked_slots = [player.get("player_slot") for player in players if player.get("account_id") in tracked]
        tracked_teams = {slot < 128 for slot in tracked_slots if type(slot) is int and 0 <= slot <= 255}
        if len(tracked_teams) != 1:
            raise ApiError("Для --full-party нужна одна полная команда с отслеживаемыми игроками")
        full_team = tracked_teams.pop()
        slots = [
            slot for player in players if type(slot := player.get("player_slot")) is int
            and 0 <= slot <= 255 and (slot < 128) == full_team
        ]
        if len(slots) != 5 or len(set(slots)) != 5:
            raise ApiError("Для --full-party нужна одна полная команда с отслеживаемыми игроками")

    def effective_party(player):
        slot = player.get("player_slot")
        if full_team is not None and type(slot) is int and 0 <= slot <= 255 and (slot < 128) == full_team:
            return full_team, -1
        return party_key(player)

    roster = []
    watched = []
    for player in players:
        account = player.get("account_id")
        slot = player.get("player_slot")
        if type(slot) is not int or not 0 <= slot <= 255:
            if account in tracked:
                raise ApiError("STRATZ: команда игрока неизвестна")
            continue
        roster.append(player)
        if account in tracked:
            watched.append(player)
    if not watched:
        return

    roster.sort(key=lambda player: player["player_slot"])
    watched.sort(key=lambda player: player["account_id"])
    parties = sorted({party for player in roster if (party := effective_party(player)) is not None})
    party_numbers = {party: index for index, party in enumerate(parties, start=1)}
    radiant_win = match["radiant_win"]
    watched_teams = {player["player_slot"] < 128 for player in watched}
    start_label = match_start_label(match.get("start_time"))
    duration = match.get("duration_seconds")
    duration_label = None
    if type(duration) is int and duration > 0:
        minutes, seconds = divmod(duration, 60)
        duration_label = f"{minutes}:{seconds:02d}"
    header = MatchHeader(start_label, match_type(match), duration_label)
    if len(watched_teams) == 1:
        result = "🏆 Победа" if radiant_win in watched_teams else "🔻 Поражение"
    else:
        winner = "Radiant" if radiant_win else "Dire"
        result = f"🏆 Победа {winner}"
    lines = [result, header.summary()]
    caption_lines = [result]
    budget = 390 // len(watched)
    for player in watched:
        name = tracked[player["account_id"]]
        nickname = player_nickname(name, player)
        name_limit = budget * 2 // 3 if nickname else budget
        short_name = name if len(name) <= name_limit else name[:name_limit - 1] + "…"
        label = f"<b>{escape(short_name, quote=False)}</b>"
        if nickname:
            nick_limit = budget - len(short_name)
            short_nick = nickname if len(nickname) <= nick_limit else nickname[:nick_limit - 1] + "…"
            label = f"{escape(short_nick, quote=False)}  {label}"
        outcome = ""
        if len(watched_teams) > 1:
            outcome = " · победа" if (player["player_slot"] < 128) == radiant_win else " · поражение"
        caption_lines.append(f"🎮 {label}{outcome}")

        stats = player.get("gold_per_min")
        hero = catalogs.hero_name(player.get("hero_id"))
        name_label = f"{nickname}  {name}" if nickname else name
        items = [catalogs.item_name(player[slot]) for slot in ITEM_SLOTS if player.get(slot)]
        lines.append(f"{name_label}{outcome} — {hero} · {stats if stats is not None else '–'} GPM\n"
                     f"Предметы: {', '.join(items) or 'нет данных'}")
    caption_lines.append(f"🕒 {start_label}")

    cards = []
    for player in roster:
        name = tracked.get(player.get("account_id"))
        nickname = player_nickname(name, player)
        hero_id = player.get("hero_id")
        gpm = player.get("gold_per_min")
        kda = " / ".join(
            str(player[field]) if player.get(field) is not None else "–"
            for field in ("kills", "deaths", "assists")
        )
        cards.append(PlayerCard(
            name=nickname or name or "Игрок без ника",
            display_name=name if nickname else None,
            hero=catalogs.hero_name(hero_id),
            portrait=catalogs.hero_art(hero_id),
            gpm=gpm,
            kda=kda,
            slots=tuple(catalogs.item_info(player.get(slot)).get("img") for slot in ITEM_SLOTS),
            radiant=player["player_slot"] < 128,
            party_number=party_numbers.get(effective_party(player)),
            tracked=name is not None,
            season_rank=player.get("season_rank"),
            role=player_role(player),
            networth=player.get("networth"),
        ))
    yield "match", "\n\n".join(lines), radiant_win, header, cards, "\n".join(caption_lines)


def open_database(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS extra_chats (
            chat_id INTEGER PRIMARY KEY,
            title TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS delivery_receipts (
            event TEXT NOT NULL,
            chat_id INTEGER NOT NULL,
            PRIMARY KEY (event, chat_id)
        );
        CREATE TABLE IF NOT EXISTS bot_settings (
            name TEXT PRIMARY KEY,
            value INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS notified_steam_sessions (
            account_id INTEGER PRIMARY KEY
        );
        CREATE TABLE IF NOT EXISTS removed_players (
            account_id INTEGER PRIMARY KEY
        );
        CREATE TABLE IF NOT EXISTS admin_players (
            account_id INTEGER PRIMARY KEY,
            name TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS player_ranks (
            account_id INTEGER PRIMARY KEY,
            rank INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS checkpoints (
            account_id INTEGER PRIMARY KEY,
            match_id INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS held_matches (match_id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS matches (
            match_id INTEGER PRIMARY KEY,
            processed INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS outbox (
            match_id INTEGER NOT NULL,
            group_key TEXT NOT NULL,
            body TEXT NOT NULL,
            photo BLOB,
            caption TEXT,
            sent INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (match_id, group_key)
        );
    """)
    columns = {column[1] for column in db.execute("PRAGMA table_info(outbox)")}
    if "photo" not in columns:
        db.execute("ALTER TABLE outbox ADD COLUMN photo BLOB")
    if "caption" not in columns:
        db.execute("ALTER TABLE outbox ADD COLUMN caption TEXT")
    if db.execute("PRAGMA user_version").fetchone()[0] == 0:
        # Captions queued by older versions were plain text.
        with db:
            db.execute("""
                UPDATE outbox SET caption = replace(replace(replace(caption,
                    '&', '&amp;'), '<', '&lt;'), '>', '&gt;')
                WHERE sent = 0 AND caption IS NOT NULL
            """)
            db.execute("PRAGMA user_version = 1")
    return db


def read_interval(db, name, default):
    row = db.execute("SELECT value FROM bot_settings WHERE name = ?", (name,)).fetchone()
    return row[0] if row else default


def save_interval(db, name, seconds):
    with db:
        db.execute(
            """INSERT INTO bot_settings VALUES (?, ?)
               ON CONFLICT(name) DO UPDATE SET value = excluded.value""",
            (name, seconds),
        )


async def wait_for_poll(started, interval, changed):
    loop = asyncio.get_running_loop()
    while (remaining := started + interval() - loop.time()) > 0:
        try:
            await asyncio.wait_for(changed.wait(), timeout=remaining)
        except TimeoutError:
            return
        changed.clear()


def load_tracked_players(db, configured):
    players = dict(configured)
    players.update(db.execute("SELECT account_id, name FROM admin_players"))
    for (account,) in db.execute("SELECT account_id FROM removed_players"):
        players.pop(account, None)
    return players


class Monitor:
    def __init__(self, db, dota, telegram, players, interval=240):
        self.db = db
        self.dota = dota
        self.telegram = telegram
        self.players = load_tracked_players(db, players)
        self.catalogs = None
        self.interval = read_interval(db, "poll_seconds", interval)
        self.interval_changed = asyncio.Event()
        self.outbox_ready = asyncio.Event()
        self.polled = set()
        self.startup_done = asyncio.Event()

    def set_interval(self, seconds):
        save_interval(self.db, "poll_seconds", seconds)
        self.interval = seconds
        self.interval_changed.set()

    async def wait_for_next_poll(self, started):
        await wait_for_poll(started, lambda: self.interval, self.interval_changed)

    def extra_chats(self):
        return dict(self.db.execute("SELECT chat_id, title FROM extra_chats ORDER BY chat_id"))

    def has_extra_chat(self, chat_id):
        return self.db.execute("SELECT 1 FROM extra_chats WHERE chat_id = ?", (chat_id,)).fetchone() is not None

    async def broadcast(self, event, *args, **kwargs):
        # Record successful recipients until the caller commits the event.
        delivered = {row[0] for row in self.db.execute(
            "SELECT chat_id FROM delivery_receipts WHERE event = ?", (event,)
        )}
        extras = self.extra_chats()
        if not extras and not delivered:
            return await self.telegram.send(*args, **kwargs)
        failure = None
        for chat_id in dict.fromkeys([self.telegram.chat_id, *extras]):
            if chat_id in delivered:
                continue
            if chat_id != self.telegram.chat_id and not self.has_extra_chat(chat_id):
                continue
            try:
                await self.telegram.send(*args, chat_id=chat_id, **kwargs)
            except ApiError as exc:
                LOG.warning("Уведомление %s, чат %s: %s", event, chat_id, exc)
                if chat_id != self.telegram.chat_id and exc.status in (400, 403):
                    continue
                if failure is None or exc.retry_after > failure.retry_after:
                    failure = exc
                continue
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO delivery_receipts VALUES (?, ?)", (event, chat_id))
        if failure is not None:
            raise failure
        return "рассылка"

    async def check_ranks(self):
        for account in tuple(self.players):
            try:
                rank = await self.dota.current_rank(account)
                if rank is None or account not in self.players:
                    continue
                row = self.db.execute(
                    "SELECT rank FROM player_ranks WHERE account_id = ?", (account,)
                ).fetchone()
                # A reverted change must not leave receipts for a later promotion.
                with self.db:
                    self.db.execute(
                        "DELETE FROM delivery_receipts WHERE event LIKE ? AND event != ?",
                        (f"rank:{account}:%", f"rank:{account}:{rank}"),
                    )
                if row and row[0] == rank:
                    continue
                if row:
                    old = row[0]
                    title = "📈 Повышение" if rank > old else "📉 Понижение"
                    await self.broadcast(
                        f"rank:{account}:{rank}", f"{title} звания · {self.players[account]}\n"
                        f"{rank_badge(old)[0]} → {rank_badge(rank)[0]}"
                    )
                # Only acknowledge a change after Telegram accepts the message.
                if account in self.players:
                    with self.db:
                        self.db.execute("DELETE FROM delivery_receipts WHERE event LIKE ?", (f"rank:{account}:%",))
                        self.db.execute("INSERT OR REPLACE INTO player_ranks VALUES (?, ?)", (account, rank))
            except ApiError as exc:
                LOG.warning("Звание игрока %s: %s", account, exc)
                if exc.status == 429:
                    break

    async def discover(self, account):
        row = self.db.execute(
            "SELECT match_id FROM checkpoints WHERE account_id = ?", (account,)
        ).fetchone()
        checkpoint = row[0] if row else 0
        # A first poll (including after restart) must never backfill history.
        cursor = checkpoint if account in self.polled and checkpoint > 0 else None
        found = await self.dota.history(account, cursor)
        if account not in self.players or not found:
            return
        self.polled.add(account)
        newer = [mid for mid in found if mid > checkpoint]
        if not newer:
            return
        with self.db:
            queued = self.db.executemany(
                "INSERT OR IGNORE INTO matches (match_id) VALUES (?)",
                ((mid,) for mid in newer),
            ).rowcount
            self.db.execute(
                """INSERT INTO checkpoints VALUES (?, ?)
                   ON CONFLICT(account_id) DO UPDATE SET match_id = excluded.match_id""",
                (account, max(newer)),
            )
        LOG.info("Аккаунт %s: добавлено в очередь: %s, последний ID: %s", account, queued, max(newer))

    async def prepare(self, match_id, *, replay=False, full_party=False):
        LOG.info("Матч %s: загружаю детали и собираю карточку", match_id)
        match = await self.dota.match(match_id)

        if not replay and is_event(match):
            with self.db:
                self.db.execute("UPDATE matches SET processed = 1 WHERE match_id = ?", (match_id,))
            return False

        messages = []
        for key, body, won, header, players, caption in notifications(
            match, self.players, self.catalogs, full_party=full_party
        ):
            photo = await render_card(self.dota.client, won, header, players)
            messages.append((match_id, key, body, photo, caption))
        if not messages:
            raise ApiError("В деталях STRATZ нет ни одного игрока из текущего конфига")
        with self.db:
            if replay:
                self.db.execute("DELETE FROM held_matches WHERE match_id = ?", (match_id,))
                self.db.execute("DELETE FROM outbox WHERE match_id = ?", (match_id,))
            self.db.executemany(
                """INSERT OR IGNORE INTO outbox (match_id, group_key, body, photo, caption)
                   VALUES (?, ?, ?, ?, ?)""",
                messages,
            )
            self.db.execute(
                """INSERT INTO matches (match_id, processed) VALUES (?, 1)
                   ON CONFLICT(match_id) DO UPDATE SET processed = 1""",
                (match_id,),
            )
        self.outbox_ready.set()
        return True

    def keep_latest_pending(self):
        with self.db:
            self.db.execute("""
                WITH pending AS (
                    SELECT match_id FROM matches WHERE processed = 0
                    UNION SELECT match_id FROM outbox WHERE sent = 0
                    EXCEPT SELECT match_id FROM held_matches
                )
                INSERT INTO held_matches
                SELECT match_id FROM pending WHERE match_id < (SELECT MAX(match_id) FROM pending)
            """)
            count = self.db.execute("SELECT changes()").fetchone()[0]
            if count:
                LOG.info("При запуске отложено старых матчей: %s", count)

    async def cycle(self):
        for account in tuple(self.players):
            try:
                await self.discover(account)
            except ApiError as exc:
                LOG.warning("Аккаунт %s: %s", account, exc)

        pending = self.db.execute(
            """SELECT match_id FROM matches WHERE processed = 0
               AND match_id NOT IN (SELECT match_id FROM held_matches) ORDER BY match_id"""
        ).fetchall()
        startup = not self.startup_done.is_set()
        if startup:
            # A ready card takes precedence over any older unprocessed matches.
            ready_id = self.db.execute("""
                SELECT MAX(match_id) FROM outbox WHERE sent = 0
                AND match_id NOT IN (SELECT match_id FROM held_matches)
            """).fetchone()[0]
            pending = [(mid,) for (mid,) in reversed(pending) if ready_id is None or mid > ready_id]
        if pending and self.catalogs is None:
            LOG.info("STRATZ: загружаю справочники героев и предметов")
            try:
                self.catalogs = await self.dota.catalogs()
            except ApiError as exc:
                LOG.warning("%s", exc)
        if self.catalogs is not None:
            for (match_id,) in pending:
                try:
                    prepared = await self.prepare(match_id)
                    if startup and prepared:
                        break
                except ApiError as exc:
                    LOG.warning("Матч %s: %s", match_id, exc)
                    if startup:
                        break
        if startup:
            self.keep_latest_pending()
            self.startup_done.set()

    async def poll_outbox(self):
        while True:
            self.outbox_ready.clear()
            delay = await self.deliver()
            if delay is None:
                await self.outbox_ready.wait()
            else:
                LOG.info("Повтор отправки в Telegram через %s сек.", delay)
                await asyncio.sleep(delay)

    async def replay(self, match_id, *, full_party=False):
        self.catalogs = await self.dota.catalogs()
        await self.prepare(match_id, replay=True, full_party=full_party)
        if await self.deliver(match_id) is not None:
            raise ApiError("Отправка не завершена. Сообщение осталось в очереди")

    async def deliver(self, only_match=None):
        query = """SELECT match_id, group_key, body, photo, caption FROM outbox WHERE sent = 0
                   AND match_id NOT IN (SELECT match_id FROM held_matches)"""
        params = ()
        if only_match is not None:
            query += " AND match_id = ?"
            params = (only_match,)
        outbox = self.db.execute(query + " ORDER BY match_id, group_key", params).fetchall()
        retry_delay = None
        for match_id, key, body, photo, caption in outbox:
            event = f"match:{match_id}:{key}"
            try:
                kind = await self.broadcast(event, body, photo, caption, quick_retry=False)
            except ApiError as exc:
                LOG.warning("Отправка матча %s: %s", match_id, exc)
                retry_delay = max(TELEGRAM_RETRY_SECONDS, exc.retry_after)
                if exc.status == 400:
                    continue
                break
            with self.db:
                self.db.execute("DELETE FROM delivery_receipts WHERE event = ?", (event,))
                self.db.execute(
                    "UPDATE outbox SET sent = 1, photo = NULL WHERE match_id = ? AND group_key = ?",
                    (match_id, key),
                )
            LOG.info("Матч %s отправлен (%s)", match_id, kind)
        return retry_delay


class SteamStatus:
    def __init__(self, client, key, monitor):
        self.client = client
        self.key = key
        self.monitor = monitor
        self.interval = read_interval(monitor.db, "status_seconds", DEFAULT_STATUS_SECONDS)
        self.changed = asyncio.Event()
        self.states = {}

    def set_interval(self, seconds):
        save_interval(self.monitor.db, "status_seconds", seconds)
        self.interval = seconds
        self.changed.set()

    def effective_interval(self):
        # Limit the average to one request per second even with multiple batches.
        batches = (len(self.monitor.players) + STEAM_BATCH_SIZE - 1) // STEAM_BATCH_SIZE
        return max(self.interval, batches)

    async def refresh(self):
        accounts = tuple(self.monitor.players)
        states = {}
        sessions = {}
        for start in range(0, len(accounts), STEAM_BATCH_SIZE):
            batch = {str(STEAM_ID_BASE + account): account for account in accounts[start:start + STEAM_BATCH_SIZE]}
            payload = await json_request(
                self.client, "Steam", "GET", STEAM_SUMMARIES,
                params={"key": self.key, "steamids": ",".join(batch)},
            )
            root = payload.get("response") if isinstance(payload, dict) else None
            profiles = root.get("players") if isinstance(root, dict) else None
            if not isinstance(profiles, list):
                raise ApiError("Steam: некорректный список игроков")
            for profile in profiles:
                if not isinstance(profile, dict) or profile.get("steamid") not in batch:
                    continue
                account = batch[profile["steamid"]]
                game = profile.get("gameid")
                if game is not None:
                    sessions[account] = str(game) == "570"
                    label = "🟢 В Dota 2" if sessions[account] else "🔴 В другой игре"
                elif profile.get("communityvisibilitystate") == 3:
                    if type(profile.get("personastate")) is int:
                        sessions[account] = False
                        label = "🔴"
                    else:
                        label = "⚪ Статус скрыт или недоступен"
                else:
                    label = "⚪ Статус скрыт или недоступен"
                states[account] = label
        self.states = {account: label for account, label in states.items() if account in self.monitor.players}
        await self.notify_sessions(sessions)

    async def notify_sessions(self, sessions):
        db = self.monitor.db
        with db:
            db.executemany(
                "DELETE FROM delivery_receipts WHERE event = ?",
                ((f"steam:{account}",) for account, playing in sessions.items() if not playing),
            )
            db.executemany(
                "DELETE FROM notified_steam_sessions WHERE account_id = ?",
                ((account,) for account, playing in sessions.items() if not playing),
            )
        notified = {account for (account,) in db.execute("SELECT account_id FROM notified_steam_sessions")}
        for account, playing in sessions.items():
            name = self.monitor.players.get(account)
            if not playing or name is None or account in notified:
                continue
            try:
                await self.monitor.broadcast(f"steam:{account}", f"🎮 {name} запустил Dota 2")
            except ApiError as exc:
                LOG.warning("Уведомление Steam для %s: %s", account, exc)
                continue
            if account in self.monitor.players:
                with db:
                    db.execute("DELETE FROM delivery_receipts WHERE event = ?", (f"steam:{account}",))
                    db.execute("INSERT OR IGNORE INTO notified_steam_sessions VALUES (?)", (account,))

    async def poll(self):
        loop = asyncio.get_running_loop()
        while True:
            started = loop.time()
            try:
                await self.refresh()
            except ApiError as exc:
                self.states.clear()
                LOG.warning("Опрос статуса Steam: %s", exc)
                await asyncio.sleep(max(60 if exc.status == 429 else 30, self.effective_interval()))
                continue
            await wait_for_poll(started, self.effective_interval, self.changed)


class AdminMenu:
    def __init__(self, telegram, monitor, user_id, steam=None, *, status_chat_id=None):
        self.telegram = telegram
        self.monitor = monitor
        self.user_id = user_id
        self.steam = steam
        self.status_chat_id = status_chat_id
        self.bot_username = None

    async def reply(self, text, **options):
        await self.telegram.request(
            "sendMessage", json={"chat_id": self.user_id, "text": text, **options}
        )

    async def handle(self, update):
        message = update.get("message", {})
        sender = message.get("from", {})
        chat = message.get("chat", {})
        text = message.get("text", "").strip()
        parts = text.split(maxsplit=1)
        command = parts[0] if parts else ""
        arguments = parts[1] if len(parts) == 2 else ""
        command, _, recipient = command.partition("@")
        chat_id = chat.get("id")
        group_command = (
            command in {"/status", "/info", "/stratz", "/rank", "/today"}
            and chat.get("type") in {"group", "supergroup"}
            and (chat_id == self.status_chat_id or self.monitor.has_extra_chat(chat_id))
        )
        private_admin = (
            self.user_id is not None
            and chat.get("type") == "private"
            and chat_id == self.user_id
            and sender.get("id") == self.user_id
        )
        if not (group_command or private_admin):
            return
        if recipient:
            if self.bot_username is None:
                bot = await self.telegram.request("getMe")
                self.bot_username = bot["username"].casefold()
            if recipient.casefold() != self.bot_username:
                return
        topic = message.get("message_thread_id") if message.get("is_topic_message") else None
        if command in {"/rank", "/today"}:
            await self.reply_report(command, chat_id, topic)
            return
        if group_command:
            if command == "/info":
                await self.reply_info(arguments, chat_id, topic)
            elif command == "/stratz":
                await self.reply_stratz(chat_id, topic)
            else:
                await self.reply_status(chat_id=chat_id, message_thread_id=topic)
            return
        if command in {"/admin", "/start"}:
            await self.reply(
                "Меню администратора",
                reply_markup={
                    "keyboard": [
                        [{"text": "/addplayer"}, {"text": "/removeplayer"}, {"text": "/players"}],
                        [{"text": "/addchat"}, {"text": "/removechat"}, {"text": "/chats"}],
                        [{"text": "/rank"}, {"text": "/today"}],
                        [{"text": "/interval"}, {"text": "/status"}, {"text": "/statusinterval"}],
                    ],
                    "resize_keyboard": True,
                },
            )
        elif command == "/chats":
            lines = [f"Основной чат: {self.telegram.chat_id}"]
            lines.extend(f"{title} · {chat}" for chat, title in self.monitor.extra_chats().items()
                         if chat != self.telegram.chat_id)
            await self.reply_lines(lines)
        elif command in {"/addchat", "/removechat"}:
            await self.manage_chat(command, arguments.strip())
        elif command == "/players":
            players = self.monitor.players
            lines = [f"Отслеживается игроков: {len(players)}"]
            lines.extend(f"{name} · {account}" for account, name in players.items())
            await self.reply_lines(lines)
        elif command == "/interval":
            value = arguments.strip()
            if not value:
                await self.reply(
                    f"Опрос истории STRATZ каждые {self.monitor.interval} сек.\n"
                    "Чтобы изменить интервал, отправьте /interval 180"
                )
                return
            if not re.fullmatch(r"[0-9]{3}", value) or not (
                MIN_POLL_SECONDS <= int(value) <= MAX_POLL_SECONDS
            ):
                await self.reply(f"Укажите интервал от {MIN_POLL_SECONDS} до {MAX_POLL_SECONDS} сек.")
                return
            self.monitor.set_interval(int(value))
            await self.reply(f"Интервал опроса установлен: {self.monitor.interval} сек.")
        elif command == "/status":
            await self.reply_status()
        elif command == "/stratz":
            await self.reply_stratz(chat_id)
        elif command == "/statusinterval":
            if self.steam is None:
                await self.reply("Добавьте STEAM_API_KEY в .env и перезапустите бота.")
                return
            value = arguments.strip()
            if not value:
                await self.reply(f"Опрос Steam каждые {self.steam.effective_interval()} сек.\n"
                                 "Чтобы изменить интервал, отправьте /statusinterval 30")
                return
            if not re.fullmatch(r"[0-9]{1,4}", value) or not 1 <= int(value) <= MAX_STATUS_SECONDS:
                await self.reply(f"Укажите интервал Steam от 1 до {MAX_STATUS_SECONDS} сек.")
                return
            self.steam.set_interval(int(value))
            await self.reply(f"Интервал Steam: {self.steam.effective_interval()} сек.")
        elif command == "/removeplayer":
            value = arguments.strip()
            if not re.fullmatch(r"[0-9]{1,10}", value):
                await self.reply("Отправьте /removeplayer 412196175")
                return
            account = int(value)
            if account not in self.monitor.players:
                await self.reply(f"Аккаунт {account} не отслеживается.")
                return
            with self.monitor.db:
                self.monitor.db.execute("INSERT OR IGNORE INTO removed_players VALUES (?)", (account,))
                self.monitor.db.execute("DELETE FROM admin_players WHERE account_id = ?", (account,))
                self.monitor.db.execute(
                    "DELETE FROM delivery_receipts WHERE event = ? OR event LIKE ?",
                    (f"steam:{account}", f"rank:{account}:%"),
                )
                self.monitor.db.execute("DELETE FROM player_ranks WHERE account_id = ?", (account,))
                self.monitor.db.execute("DELETE FROM checkpoints WHERE account_id = ?", (account,))
                self.monitor.db.execute("DELETE FROM notified_steam_sessions WHERE account_id = ?", (account,))
            self.monitor.polled.discard(account)
            name = self.monitor.players.pop(account)
            if self.steam is not None:
                self.steam.states.pop(account, None)
            await self.reply(f"Игрок {name} · {account} удалён из мониторинга.")
        elif command == "/addplayer":
            parts = arguments.split(maxsplit=1)
            if not parts:
                await self.reply("Отправьте /addplayer 412196175 Имя игрока")
                return
            if len(parts) != 2 or not re.fullmatch(r"[0-9]{1,10}", parts[0]):
                await self.reply("Укажите 32-битный Steam Account ID и имя через пробел.")
                return
            account = int(parts[0])
            name = parts[1]
            if not 0 < account < 2**32 or len(name) > 64 or not name.isprintable():
                await self.reply("Нужен корректный Steam Account ID и имя до 64 символов.")
                return
            if account in self.monitor.players:
                await self.reply(f"Аккаунт {account} уже отслеживается.")
                return
            with self.monitor.db:
                self.monitor.db.execute("DELETE FROM removed_players WHERE account_id = ?", (account,))
                self.monitor.db.execute("INSERT INTO admin_players VALUES (?, ?)", (account, name))
            self.monitor.players[account] = name
            await self.reply(f"Добавлен игрок {name} · {account}. Первый опрос покажет последний неивентовый матч.")

    async def manage_chat(self, command, value):
        if not re.fullmatch(r"-[1-9][0-9]{0,15}", value):
            await self.reply(f"Укажите ID группы. Например, {command} -1001234567890")
            return
        chat_id = int(value)
        if chat_id == self.telegram.chat_id:
            await self.reply("Это основной чат. Его ID задаётся в CHAT_ID.")
            return
        db = self.monitor.db
        if command == "/removechat":
            with db:
                removed = db.execute("DELETE FROM extra_chats WHERE chat_id = ?", (chat_id,)).rowcount
                db.execute("DELETE FROM delivery_receipts WHERE chat_id = ?", (chat_id,))
            await self.reply(f"Чат {chat_id} отключён." if removed else "Такого чата нет в рассылке.")
            return
        if self.monitor.has_extra_chat(chat_id):
            await self.reply("Чат уже подключён.")
            return
        try:
            chat = await self.telegram.request("getChat", json={"chat_id": chat_id})
        except ApiError:
            await self.reply("Не удалось открыть группу. Проверьте ID и добавьте бота в группу.")
            return
        if not isinstance(chat, dict) or chat.get("id") != chat_id or chat.get("type") not in {"group", "supergroup"}:
            await self.reply("Укажите ID группы или супергруппы.")
            return
        title = " ".join((chat.get("title") or "Группа").split())
        with db:
            db.execute("INSERT INTO extra_chats VALUES (?, ?)", (chat_id, title))
        await self.reply(f"Группа «{title}» ({chat_id}) подключена. Разрешите боту отправлять сообщения и фото.")

    async def reply_report(self, command, chat_id, topic):
        options = {"chat_id": chat_id}
        if topic is not None:
            options["message_thread_id"] = topic
        if not self.monitor.players:
            await self.reply("Пока нет отслеживаемых игроков.", **options)
            return
        day = datetime.now(MATCH_TIMEZONE).replace(hour=0, minute=0, second=0, microsecond=0)
        since = int(day.timestamp())
        ranks = command == "/rank"
        rows = []
        for account, name in list(self.monitor.players.items()):
            try:
                if ranks:
                    value = await self.monitor.dota.current_rank(account)
                else:
                    matches = await self.monitor.dota.recent_matches(account, since=since)
                    results = [history_row(m, account).won for m in matches if m["start_time"] < since + 86400]
                    value = (len(results), results.count(True), results.count(False))
            except ApiError as exc:
                LOG.warning("%s для игрока %s: %s", command, account, exc)
                if exc.status == 429:
                    await self.reply("STRATZ ограничил частоту запросов. Попробуйте позже.", **options)
                    return
                value = None
            rows.append((name, value))
        if ranks:
            rows.sort(key=lambda row: (-(row[1] or 0), row[0].casefold()))
        else:
            rows.sort(key=lambda row: (-(row[1][1] if row[1] else -1), row[0].casefold()))
        for start in range(0, len(rows), 20):
            photo = render_report(rows[start:start + 20], day=None if ranks else day, offset=start)
            await self.telegram.request(
                "sendPhoto", data=options, files={"photo": (command[1:] + ".png", photo, "image/png")},
            )

    async def reply_stratz(self, chat_id, topic=None):
        options = {"chat_id": chat_id}
        if topic is not None:
            options["message_thread_id"] = topic
        if not self.monitor.players:
            await self.reply("Пока нет отслеживаемых игроков.", **options)
            return
        lines = [
            f'<a href="https://stratz.com/players/{account}">{escape(name)}</a>'
            for account, name in sorted(
                self.monitor.players.items(), key=lambda player: player[1].casefold()
            )
        ]
        await self.reply_lines(lines, parse_mode="HTML",
                               link_preview_options={"is_disabled": True}, **options)

    async def reply_info(self, name, chat_id, topic):
        options = {"chat_id": chat_id}
        if topic is not None:
            options["message_thread_id"] = topic
        query = " ".join(name.split())
        if not query:
            await self.reply("Укажите имя игрока или его Steam ID. Например, /info Данек.", **options)
            return
        if re.fullmatch(r"[0-9]+", query):
            digits = query.lstrip("0")
            account = int(digits) if 0 < len(digits) <= 17 else 0
            if STEAM_ID_BASE < account < STEAM_ID_BASE + 2**32:
                account -= STEAM_ID_BASE
            if not 0 < account < 2**32:
                await self.reply("Укажите корректный числовой Steam ID игрока.", **options)
                return
            label = self.monitor.players.get(account, f"Steam ID {account}")
        else:
            normalized = query.casefold()
            players = [
                (account, label) for account, label in self.monitor.players.items()
                if " ".join(label.split()).casefold() == normalized
            ]
            if not players:
                await self.reply("Игрок с таким именем не отслеживается. Проверьте имя через /status "
                                 "или укажите Steam ID.", **options)
                return
            if len(players) > 1:
                await self.reply("Отслеживается несколько игроков с таким именем. Укажите Steam ID.", **options)
                return
            account, label = players[0]
        try:
            matches = await self.monitor.dota.recent_matches(account)
            if matches:
                rows = [history_row(match, account) for match in matches]
                photo = await render_history(self.monitor.dota.client, label, rows)
                await self.telegram.request(
                    "sendPhoto", data=options, files={"photo": ("history.png", photo, "image/png")},
                )
                return
        except ApiError as exc:
            LOG.warning("История игрока %s: %s", account, exc)
            await self.reply("Не удалось загрузить или отправить историю матчей. Попробуйте позже.", **options)
            return
        await self.reply("В истории STRATZ пока нет неивентовых матчей этого игрока.", **options)

    async def reply_status(self, *, chat_id=None, message_thread_id=None):
        options = {}
        if chat_id is not None:
            options["chat_id"] = chat_id
        if message_thread_id is not None:
            options["message_thread_id"] = message_thread_id
        if self.steam is None:
            text = (
                "Добавьте STEAM_API_KEY в .env и перезапустите бота."
                if chat_id is None else "Проверка статуса Steam пока отключена."
            )
            await self.reply(text, **options)
            return
        lines = ["Статус Steam", ""]
        for account, name in self.monitor.players.items():
            label = self.steam.states.get(account, "⚪ Статус скрыт или недоступен")
            marker, _, description = label.partition(" ")
            line = f"{marker} {name}"
            lines.append(f"{line} · {description}" if description else line)
        await self.reply_lines(lines, **options)

    async def reply_lines(self, lines, **options):
        chunk = ""
        for line in lines:
            if len(chunk) + len(line) > 1800:
                await self.reply(chunk.rstrip(), **options)
                chunk = ""
            chunk += line + "\n"
        await self.reply(chunk.rstrip(), **options)

    async def poll(self):
        offset = 0
        while True:
            try:
                updates = await self.telegram.request(
                    "getUpdates", json={"offset": offset, "timeout": 15, "allowed_updates": ["message"]}
                )
                for update in updates:
                    try:
                        await self.handle(update)
                    except ApiError as exc:
                        LOG.warning("Ответ меню администратора: %s", exc)
                    offset = update["update_id"] + 1
            except ApiError as exc:
                LOG.warning("Опрос меню администратора: %s", exc)
                await asyncio.sleep(5)


async def poll_matches(monitor):
    LOG.info("Опрос %s аккаунтов каждые %s сек.", len(monitor.players), monitor.interval)
    loop = asyncio.get_running_loop()
    while True:
        started = loop.time()
        await monitor.cycle()
        await monitor.check_ranks()
        await monitor.wait_for_next_poll(started)


async def run(settings, resend_match=None, *, full_party=False):
    if not settings.stratz_token:
        raise ApiError("Укажите STRATZ_API_TOKEN в .env или переменных окружения")
    with closing(open_database(settings.database)) as db:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            monitor = Monitor(
                db, Stratz(client, settings.stratz_token), Telegram(client, settings.token, settings.chat_id),
                settings.players, settings.interval,
            )
            LOG.info("Чат для уведомлений: %s", settings.chat_id)
            if resend_match is not None:
                await monitor.replay(resend_match, full_party=full_party)
                return
            if settings.admin_user_id is None and not monitor.players:
                raise ApiError("Добавьте игрока в config.toml или настройте ADMIN_USER_ID для меню")
            steam = SteamStatus(client, settings.steam_api_key, monitor) if settings.steam_api_key else None
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(poll_matches(monitor))
                await monitor.startup_done.wait()
                tasks.create_task(monitor.poll_outbox())
                if steam is not None:
                    tasks.create_task(steam.poll())
                if settings.admin_user_id is not None or settings.chat_id < 0:
                    menu = AdminMenu(
                        monitor.telegram, monitor, settings.admin_user_id, steam,
                        status_chat_id=settings.chat_id,
                    )
                    tasks.create_task(menu.poll())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--resend-match", type=int, help="Собрать и отправить карточку матча по ID")
    parser.add_argument("--full-party", action="store_true", help="Подтвердить, что вся команда была одной пати")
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
    except ApiError as exc:
        parser.exit(1, f"{exc}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
