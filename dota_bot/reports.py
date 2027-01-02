"""Read-only reports. No changes to the polling checkpoints or delivery queue."""

import asyncio
import logging
import re
from datetime import datetime
from html import escape

from .artwork import ArtworkError
from .cards import render_card, render_history, render_report
from .errors import ApiError
from .matches import MATCH_TIMEZONE, history_row, is_event, notifications
from .steam import STEAM_ID_BASE
from .telegram import Reply

LOG = logging.getLogger(__name__)
ARTWORK_UNAVAILABLE = "Не удалось загрузить все изображения Valve. Повторите команду позже."
REPORT_COMMANDS = {"/rank", "/today", "/stratz", "/info", "/match", "/status"}


class Reports:
    def __init__(self, monitor, steam):
        self.monitor = monitor
        self.steam = steam

    async def handle(self, command, arguments, reply: Reply):
        if command == "/info":
            await self.info(arguments, reply)
        elif command == "/match":
            await self.match(arguments.strip(), reply)
        elif command == "/stratz":
            await self.links(reply)
        elif command == "/status":
            await self.status(reply)
        elif command in {"/rank", "/today"}:
            await self.report(command, reply)

    async def report(self, command, reply):
        if not self.monitor.players:
            await reply.text("Пока нет отслеживаемых игроков.")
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
                    results = [
                        history_row(m, account).won for m in matches if m["start_time"] < since + 86400
                    ]
                    value = (len(results), results.count(True), results.count(False))
            except ApiError as exc:
                LOG.warning("%s для игрока %s: %s", command, account, exc)
                if exc.status == 429:
                    await reply.text("STRATZ ограничил частоту запросов. Попробуйте позже.")
                    return
                value = None
            rows.append((name, value))
        if ranks:
            rows.sort(key=lambda row: (-(row[1] or 0), row[0].casefold()))
        else:
            rows.sort(key=lambda row: (-(row[1][1] if row[1] else -1), row[0].casefold()))
        for start in range(0, len(rows), 20):
            photo = await asyncio.to_thread(
                render_report, rows[start : start + 20], day=None if ranks else day, offset=start
            )
            await reply.photo(command[1:] + ".png", photo)

    async def links(self, reply):
        if not self.monitor.players:
            await reply.text("Пока нет отслеживаемых игроков.")
            return
        lines = [
            f'<a href="https://stratz.com/players/{account}">{escape(name)}</a>'
            for account, name in sorted(self.monitor.players.items(), key=lambda player: player[1].casefold())
        ]
        await reply.lines(lines, parse_mode="HTML", link_preview_options={"is_disabled": True})

    async def resolve_player(self, name, reply):
        query = " ".join(name.split())
        if not query:
            await reply.text("Укажите имя игрока или его Steam ID. Например, /info Данек.")
            return
        if re.fullmatch(r"[0-9]+", query):
            digits = query.lstrip("0")
            account = int(digits) if 0 < len(digits) <= 17 else 0
            if STEAM_ID_BASE < account < STEAM_ID_BASE + 2**32:
                account -= STEAM_ID_BASE
            if not 0 < account < 2**32:
                await reply.text("Укажите корректный числовой Steam ID игрока.")
                return
            label = self.monitor.players.get(account, f"Steam ID {account}")
        else:
            normalized = query.casefold()
            players = [
                (account, label)
                for account, label in self.monitor.players.items()
                if " ".join(label.split()).casefold() == normalized
            ]
            if not players:
                await reply.text(
                    "Игрок с таким именем не отслеживается. Проверьте имя через /status или укажите Steam ID."
                )
                return
            if len(players) > 1:
                await reply.text("Отслеживается несколько игроков с таким именем. Укажите Steam ID.")
                return
            account, label = players[0]
        return account, label

    async def info(self, name, reply):
        player = await self.resolve_player(name, reply)
        if player is None:
            return
        account, label = player
        try:
            matches = await self.monitor.dota.recent_matches(account)
            if matches:
                rows = [history_row(match, account) for match in matches]
                photo = await render_history(self.monitor.dota.client, label, rows)
                await reply.photo(
                    "history.png", photo, caption=f"Просмотр матча по номеру — /match {account} 1"
                )
                return
        except ApiError as exc:
            LOG.warning("История игрока %s: %s", account, exc)
            if isinstance(exc, ArtworkError):
                await reply.text(ARTWORK_UNAVAILABLE)
                return
            await reply.text("Не удалось загрузить или отправить историю матчей. Попробуйте позже.")
            return
        await reply.text("В истории STRATZ пока нет неивентовых матчей этого игрока.")

    async def match(self, arguments, reply):
        parts = arguments.rsplit(maxsplit=1)
        if len(parts) == 1 and re.fullmatch(r"[1-9][0-9]{2,18}", arguments) and int(arguments) < 2**63:
            await self.show_match(int(arguments), reply)
            return
        if len(parts) != 2 or not re.fullmatch(r"(?:[1-9]|1[0-9]|20)", parts[-1]):
            await reply.text(
                "Укажите номер от 1 до 20 после имени или Steam ID.\n"
                "/match Данек 5\n/match 412196175 1\n"
                "По ID матча — /match 9180705618."
            )
            return
        number = int(parts[-1])
        player = await self.resolve_player(parts[0], reply)
        if player is None:
            return
        account, label = player
        try:
            matches = await self.monitor.dota.recent_matches(account)
        except ApiError as exc:
            LOG.warning("История игрока %s: %s", account, exc)
            await reply.text("Не удалось загрузить историю STRATZ. Попробуйте позже.")
            return
        if number > len(matches):
            await reply.text(f"У игрока {label} доступно матчей: {len(matches)}.")
            return
        await self.show_match(matches[number - 1]["id"], reply, player=player, number=number)

    async def show_match(self, match_id, reply, *, player=None, number=None):
        dota = self.monitor.dota
        try:
            match = await dota.match(match_id)
            if is_event(match):
                await reply.text("STRATZ пометил матч как ивентовый. Обновите список через /info.")
                return
            if self.monitor.catalogs is None:
                self.monitor.catalogs = await dota.catalogs()
            tracked = self.monitor.players.copy()
            if player:
                tracked[player[0]] = player[1]
            result = next(
                notifications(
                    match,
                    tracked,
                    self.monitor.catalogs,
                    allow_untracked=player is None,
                    focus_account=player[0] if player else None,
                ),
                None,
            )
            if result is None:
                await reply.text("STRATZ не вернул игрока в составе этого матча.")
                return
            _, body, won, header, players, notification = result
            photo = await render_card(dota.client, won, header, players)
            count = sum(card.tracked for card in players)
            if count > 1 or (not player and count):
                reference = f"№{number} · " if player else ""
                caption = f"{notification}\n{reference}Матч {match_id}"
                await reply.photo("match.png", photo, caption=caption, parse_mode="HTML")
            else:
                if player:
                    title = f"№{number} · {player[1]} · {body.splitlines()[0]}"
                else:
                    title = "🏆 Победа сил Света" if won else "🏆 Победа сил Тьмы"
                caption = f"{title}\nМатч {match_id} · {header.start}"
                await reply.photo("match.png", photo, caption=caption)
        except ApiError as exc:
            LOG.warning("Просмотр матча %s: %s", match_id, exc)
            if isinstance(exc, ArtworkError):
                await reply.text(ARTWORK_UNAVAILABLE)
                return
            await reply.text(f"Не удалось показать матч {match_id}. Попробуйте позже.")

    async def status(self, reply):
        if self.steam is None:
            await reply.text("Проверка статуса Steam пока отключена.")
            return
        lines = ["Статус Steam", ""]
        for account, name in self.monitor.players.items():
            label = self.steam.states.get(account, "⚪ Статус скрыт или недоступен")
            marker, _, description = label.partition(" ")
            line = f"{marker} {name}"
            lines.append(f"{line} · {description}" if description else line)
        await reply.lines(lines)
