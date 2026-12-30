"""Interpret match data and build the content of notifications without I/O."""

import re
from datetime import datetime, timedelta, timezone
from html import escape

from .errors import ApiError
from .models import HistoryRow, MatchHeader, PlayerCard

MATCH_TIMEZONE = timezone(timedelta(hours=3))
ITEM_SLOTS = (
    *(f"item_{slot}" for slot in range(6)),
    *(f"backpack_{slot}" for slot in range(3)),
    "item_neutral",
)


def is_event(match):
    mode, lobby = match.get("game_mode"), match.get("lobby_type")
    if mode in {23, "TURBO"}:
        return False
    return lobby in {12, "EVENT", "DIRE_TIDE"} or mode in {
        7,
        9,
        19,
        24,
        "EVENT",
        "THE_DIRETIDE",
        "THE_GREEVILING",
        "MUTATION",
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
        "CORE": 0,
        "LIGHT_SUPPORT": 1,
        "HARD_SUPPORT": 2,
        0: 0,
        1: 1,
        2: 2,
    }
    role = roles.get(player.get("role"))
    if role is None:
        role = roles.get(player.get("roleBasic"))
    if role == 0:
        core_lanes = {
            "SAFE_LANE": "Керри",
            "MID_LANE": "Мидер",
            "OFF_LANE": "Офлейнер",
            1: "Керри",
            2: "Мидер",
            3: "Офлейнер",
        }
        return core_lanes.get(player.get("lane"), "Кор")
    return {1: "Саппорт", 2: "Хард-саппорт"}.get(role, "")


def history_row(match, account_id):
    player = next(
        (
            row
            for row in match.get("players") or []
            if isinstance(row, dict) and row.get("account_id") == account_id
        ),
        {},
    )
    hero = player.get("hero") or {}
    asset = (hero.get("name") or hero.get("shortName") or "").removeprefix("npc_dota_hero_")
    portrait = (
        f"/apps/dota2/images/dota_react/heroes/{asset}.png" if re.fullmatch(r"[a-z0-9_]+", asset) else None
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
        role=player_role(player),
        won=won,
        kda=kda,
        impact=player.get("imp"),
        mode=match_type(match),
        duration=f"{duration // 60}:{duration % 60:02d}" if type(duration) is int and duration > 0 else "—",
        start=match_start_label(match.get("start_time")),
    )


def kill_score(roster) -> tuple[int, int] | None:
    """Return Radiant and Dire kills only for a complete five-on-five scoreboard."""
    if len(roster) != 10 or len({p["player_slot"] for p in roster}) != 10:
        return None
    if any(type(p.get("kills")) is not int or p["kills"] < 0 for p in roster):
        return None
    radiant = [p["kills"] for p in roster if p["player_slot"] < 128]
    dire = [p["kills"] for p in roster if p["player_slot"] >= 128]
    if len(radiant) != 5:
        return None
    return sum(radiant), sum(dire)


def notifications(match, tracked, catalogs, *, full_party=False, allow_untracked=False, focus_account=None):
    players = match.get("players")
    if (
        not isinstance(players, list)
        or any(not isinstance(player, dict) for player in players)
        or type(match.get("radiant_win")) is not bool
    ):
        raise ApiError("STRATZ: детали матча ещё неполные")

    if focus_account is not None:
        focus = next((p for p in players if p.get("account_id") == focus_account), None)
        if focus is None:
            return
        party = party_key(focus)
        tracked = {
            p["account_id"]: tracked[p["account_id"]]
            for p in players
            if p.get("account_id") in tracked
            and (p is focus or (party is not None and party_key(p) == party))
        }

    full_team = None
    if full_party:
        tracked_slots = [
            player.get("player_slot") for player in players if player.get("account_id") in tracked
        ]
        tracked_teams = {slot < 128 for slot in tracked_slots if type(slot) is int and 0 <= slot <= 255}
        if len(tracked_teams) != 1:
            raise ApiError("Для --full-party нужна одна полная команда с отслеживаемыми игроками")
        full_team = tracked_teams.pop()
        slots = [
            slot
            for player in players
            if type(slot := player.get("player_slot")) is int
            and 0 <= slot <= 255
            and (slot < 128) == full_team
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
    if not roster or (not watched and not allow_untracked):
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
    header = MatchHeader(start_label, match_type(match), duration_label, kill_score(roster))
    if len(watched_teams) == 1:
        result = "🏆 Победа" if radiant_win in watched_teams else "🔻 Поражение"
    else:
        winner = "Radiant" if radiant_win else "Dire"
        result = f"🏆 Победа {winner}"
    lines = [result, header.summary()]
    caption_lines = [result]
    budget = 390 // max(1, len(watched))
    for player in watched:
        name = tracked[player["account_id"]]
        nickname = player_nickname(name, player)
        name_limit = budget * 2 // 3 if nickname else budget
        short_name = name if len(name) <= name_limit else name[: name_limit - 1] + "…"
        label = f"<b>{escape(short_name, quote=False)}</b>"
        if nickname:
            nick_limit = budget - len(short_name)
            short_nick = nickname if len(nickname) <= nick_limit else nickname[: nick_limit - 1] + "…"
            label = f"{escape(short_nick, quote=False)}  {label}"
        outcome = ""
        if len(watched_teams) > 1:
            outcome = " · победа" if (player["player_slot"] < 128) == radiant_win else " · поражение"
        caption_lines.append(f"🎮 {label}{outcome}")

        stats = player.get("gold_per_min")
        hero = catalogs.hero_name(player.get("hero_id"))
        name_label = f"{nickname}  {name}" if nickname else name
        items = [catalogs.item_name(player[slot]) for slot in ITEM_SLOTS if player.get(slot)]
        lines.append(
            f"{name_label}{outcome} — {hero} · {stats if stats is not None else '–'} GPM\n"
            f"Предметы: {', '.join(items) or 'нет данных'}"
        )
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
        cards.append(
            PlayerCard(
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
                hero_damage=player.get("hero_damage"),
                hero_healing=player.get("hero_healing"),
                award=player.get("award"),
            )
        )
    yield "match", "\n\n".join(lines), radiant_win, header, cards, "\n".join(caption_lines)
