"""STRATZ GraphQL queries and pagination."""

import asyncio
import logging
import re
from math import ceil
from time import monotonic

from .errors import ApiError
from .graphql import query_data
from .http import request
from .matches import is_event
from .models import Catalogs

LOG = logging.getLogger(__name__)
RETRY_DELAYS = (1, 3)
MAX_INLINE_DELAY = 10
STRATZ_URL = "https://api.stratz.com/graphql"
PAGE_SIZE = 50
INFO_MATCH_LIMIT = 20


class Stratz:
    def __init__(self, client, token):
        if not token:
            raise ApiError("Укажите STRATZ_API_TOKEN в .env или переменных окружения")
        self.client = client
        self.token = token
        self._retry_at = 0.0

    async def query(self, query, **variables):
        name = re.match(r"\s*query\s+(\w+)", query)
        operation = name[1] if name else "query"
        for attempt in range(len(RETRY_DELAYS) + 1):
            remaining = self._retry_at - monotonic()
            if remaining > 0:
                raise ApiError(
                    f"STRATZ {operation}: пауза ещё {ceil(remaining)} сек.", 429, retry_after=ceil(remaining)
                )
            try:
                response = await request(
                    self.client,
                    f"STRATZ {operation}",
                    "POST",
                    STRATZ_URL,
                    headers={"Authorization": f"Bearer {self.token}", "User-Agent": "STRATZ_API"},
                    json={"query": query, "variables": variables},
                )
                return query_data(response, operation, self.token)
            except ApiError as exc:
                if exc.status == 429 or (exc.transient and exc.retry_after > MAX_INLINE_DELAY):
                    # Share long pauses across the menu and background jobs.
                    self._retry_at = max(self._retry_at, monotonic() + (exc.retry_after or 60))
                    raise
                if not exc.transient or attempt == len(RETRY_DELAYS):
                    raise
                delay = max(RETRY_DELAYS[attempt], exc.retry_after)
                LOG.warning("%s. Повтор %s из %s через %s сек.", exc, attempt + 1, len(RETRY_DELAYS), delay)
                await asyncio.sleep(delay)

    async def current_rank(self, account_id):
        data = await self.query(
            """query PlayerRank($id: Long!) {
                 player(steamAccountId: $id) { steamAccount { seasonRank } }
               }""",
            id=account_id,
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
                id=account_id,
                page=pagination,
            )
            player = data.get("player")
            page = player.get("matches") if isinstance(player, dict) else None
            if not isinstance(page, list) or any(
                not isinstance(row, dict) or type(row.get("id")) is not int or not 0 < row["id"] < 2**63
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
            id=account_id,
            page=pagination,
        )
        player = data.get("player")
        matches = player.get("matches") if isinstance(player, dict) else None
        if not isinstance(matches, list):
            raise ApiError("STRATZ: история матчей аккаунта недоступна")
        matches_by_id = {
            match["id"]: match
            for match in matches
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
                     hero_damage: heroDamage hero_healing: heroHealing award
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
