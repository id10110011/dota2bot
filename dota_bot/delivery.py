"""Per-recipient delivery and retries for the durable match outbox."""

import asyncio
import logging
import sqlite3
from math import ceil
from time import monotonic

from .errors import ApiError
from .storage import Store
from .telegram import Telegram

LOG = logging.getLogger(__name__)
TELEGRAM_RETRY_SECONDS = 15


class Delivery:
    def __init__(self, store: Store, telegram: Telegram):
        self.store = store
        self.telegram = telegram
        self.ready = asyncio.Event()
        self._retry_at: dict[int, float] = {}

    def forget_chat(self, chat_id: int):
        self._retry_at.pop(chat_id, None)
        self.ready.set()

    async def _send(self, event: str, chat_id: int, *args, **kwargs):
        try:
            await self.telegram.send(*args, chat_id=chat_id, **kwargs)
        except ApiError as exc:
            LOG.warning("Уведомление %s, чат %s: %s", event, chat_id, exc)
            raise
        self.store.acknowledge(event, chat_id)

    async def broadcast(self, event: str, message: str):
        """Rank and presence checks retry on the next observation of the same state."""
        if not self.store.chats():
            raise ApiError("Нет подключённых чатов. Добавьте группу через /addchat.")
        failure = None
        for chat_id in self.store.recipients(event):
            if not self.store.has_chat(chat_id):
                continue
            try:
                await self._send(event, chat_id, message)
            except ApiError as exc:
                failure = exc
        if failure is not None:
            raise failure

    async def deliver(self, only_match: int | None = None) -> int | None:
        if not self.store.chats():
            return None
        # Keep each chat in order, even if a large batch outlasts its retry delay.
        blocked = set()
        for match_id, key in self.store.queued_keys(only_match):
            event = f"match:{match_id}:{key}"
            card = None
            pending = False
            for chat_id in self.store.recipients(event):
                if not self.store.has_chat(chat_id):
                    continue
                if chat_id in blocked or self._retry_at.get(chat_id, 0) > monotonic():
                    blocked.add(chat_id)
                    pending = True
                    continue
                if card is None:
                    card = self.store.card(match_id, key)
                    if card is None:
                        break
                try:
                    await self._send(event, chat_id, *card, quick_retry=False)
                except ApiError as exc:
                    delay = 300 if exc.status in (400, 403) else TELEGRAM_RETRY_SECONDS
                    self._retry_at[chat_id] = monotonic() + max(delay, exc.retry_after)
                    blocked.add(chat_id)
                    pending = True
                else:
                    self._retry_at.pop(chat_id, None)
            if not pending:
                self.store.finish_card(match_id, key)
                LOG.info("Матч %s обработан", match_id)
        await self._cleanup_photos()
        if blocked:
            now = monotonic()
            return max(1, ceil(min(self._retry_at.get(chat, now) for chat in blocked) - now))
        return None

    async def _cleanup_photos(self):
        # Also sweep legacy images when the first startup pass has nothing to send.
        try:
            cleared = 0
            while count := self.store.clear_obsolete_photos():
                cleared += count
                await asyncio.sleep(0)
            if cleared:
                LOG.info("Очищено старых изображений матчей: %s", cleared)
            self.store.compact_if_needed()
        except (sqlite3.Error, OSError) as exc:
            LOG.warning("Не удалось завершить очистку SQLite: %s", exc)

    async def wait_for_work(self, delay: int | None):
        try:
            await asyncio.wait_for(self.ready.wait(), timeout=delay)
        except TimeoutError:
            pass

    async def poll(self):
        while True:
            self.ready.clear()
            delay = await self.deliver()
            if delay is not None:
                LOG.info("Повтор отправки в Telegram через %s сек.", delay)
            await self.wait_for_work(delay)
