"""Match discovery, preparation, and polling of observed STRATZ ranks."""

import asyncio
import logging

from .cards import rank_badge, render_card
from .delivery import Delivery
from .errors import ApiError
from .matches import is_event, notifications
from .scheduling import wait_for_poll
from .storage import Store
from .stratz import Stratz
from .telegram import Telegram

LOG = logging.getLogger(__name__)


class Monitor:
    def __init__(self, store: Store, dota: Stratz, telegram: Telegram, players: dict[int, str], interval=240):
        self.store = store
        self.dota = dota
        self.delivery = Delivery(store, telegram)
        self.players = store.players(players)
        self.catalogs = None
        self.interval = store.setting("poll_seconds", interval)
        self.interval_changed = asyncio.Event()
        self.chats_changed = asyncio.Event()
        self.polled = set()
        self.startup_done = asyncio.Event()

    def add_player(self, account: int, name: str):
        self.store.add_player(account, name)
        self.players[account] = name

    def remove_player(self, account: int) -> str:
        self.store.remove_player(account)
        self.polled.discard(account)
        return self.players.pop(account)

    def set_interval(self, seconds):
        self.store.save_setting("poll_seconds", seconds)
        self.interval = seconds
        self.interval_changed.set()

    async def wait_for_next_poll(self, started):
        await wait_for_poll(started, lambda: self.interval, self.interval_changed)

    async def check_ranks(self):
        for account in tuple(self.players):
            try:
                rank = await self.dota.current_rank(account)
                if rank is None or account not in self.players:
                    continue
                old = self.store.previous_rank(account, rank)
                if old == rank:
                    continue
                if old is not None:
                    title = "📈 Повышение" if rank > old else "📉 Понижение"
                    await self.delivery.broadcast(
                        f"rank:{account}:{rank}",
                        f"{title} звания · {self.players[account]}\n"
                        f"{rank_badge(old)[0]} → {rank_badge(rank)[0]}",
                    )
                if account in self.players:
                    self.store.save_rank(account, rank)
            except ApiError as exc:
                LOG.warning("Звание игрока %s: %s", account, exc)
                if exc.status == 429:
                    break

    async def discover(self, account):
        checkpoint = self.store.checkpoint(account)
        # A first poll (including after restart) must never backfill history.
        cursor = checkpoint if account in self.polled and checkpoint > 0 else None
        found = await self.dota.history(account, cursor)
        if account not in self.players or not found:
            return
        self.polled.add(account)
        newer = [mid for mid in found if mid > checkpoint]
        if not newer:
            return
        queued = self.store.enqueue(account, newer)
        LOG.info("Аккаунт %s: добавлено в очередь: %s, последний ID: %s", account, queued, max(newer))

    async def prepare(self, match_id, *, replay=False, full_party=False):
        LOG.info("Матч %s: загружаю детали и собираю карточку", match_id)
        match = await self.dota.match(match_id)

        if not replay and is_event(match):
            self.store.mark_processed(match_id)
            return False

        messages = []
        for key, body, won, header, players, caption in notifications(
            match, self.players, self.catalogs, full_party=full_party
        ):
            photo = await render_card(self.dota.client, won, header, players)
            messages.append((key, body, photo, caption))
        if not messages:
            raise ApiError("В деталях STRATZ нет ни одного игрока из текущего конфига")
        self.store.queue_cards(match_id, messages, replay=replay)
        self.delivery.ready.set()
        return True

    async def cycle(self):
        for account in tuple(self.players):
            try:
                await self.discover(account)
            except ApiError as exc:
                LOG.warning("Аккаунт %s: %s", account, exc)
                if exc.status == 429:
                    break

        startup = not self.startup_done.is_set()
        pending = self.store.pending(startup)
        if pending and self.catalogs is None:
            LOG.info("STRATZ: загружаю справочники героев и предметов")
            try:
                self.catalogs = await self.dota.catalogs()
            except ApiError as exc:
                LOG.warning("%s", exc)
                return
        for match_id in pending:
            try:
                prepared = await self.prepare(match_id)
                if startup and prepared:
                    break
            except ApiError as exc:
                LOG.warning("Матч %s: %s", match_id, exc)
                # Until the newest match is classified it could be an event.
                # Preserve earlier candidates and keep the startup gate closed.
                if startup or exc.status == 429:
                    return
        if startup:
            count = self.store.hold_older_matches()
            if count:
                LOG.info("При запуске отложено старых матчей: %s", count)
            self.startup_done.set()

    async def replay(self, match_id, *, full_party=False):
        if not self.store.chats():
            raise ApiError("Нет подключённых чатов. Добавьте группу через /addchat.")
        self.catalogs = await self.dota.catalogs()
        await self.prepare(match_id, replay=True, full_party=full_party)
        if await self.delivery.deliver(match_id) is not None:
            raise ApiError("Отправка не завершена. Сообщение осталось в очереди")

    async def poll(self):
        LOG.info("Опрос %s аккаунтов каждые %s сек.", len(self.players), self.interval)
        loop = asyncio.get_running_loop()
        while True:
            started = loop.time()
            await self.cycle()
            await self.check_ranks()
            await self.wait_for_next_poll(started)
