"""Composition and lifecycle for one bot process."""

import asyncio
import logging
from contextlib import closing

import httpx

from .config import Settings
from .errors import ApiError
from .menu import AdminMenu
from .monitor import Monitor
from .schema import open_database
from .steam import SteamStatus
from .storage import Store
from .stratz import Stratz
from .telegram import Telegram

LOG = logging.getLogger(__name__)


async def _deliver_after_startup(monitor: Monitor):
    # First merge old and newly discovered matches before releasing the outbox.
    await monitor.startup_done.wait()
    await monitor.delivery.poll()


async def notifications(monitor: Monitor, steam: SteamStatus | None):
    """Sleep without an audience. Wake on /addchat without restarting Telegram."""
    while True:
        monitor.chats_changed.clear()
        if not monitor.store.chats():
            LOG.info("Рассылка приостановлена. Добавьте чат через /addchat.")
            await monitor.chats_changed.wait()
            continue

        monitor.startup_done.clear()
        monitor.polled.clear()
        async with asyncio.TaskGroup() as tasks:
            workers = [
                tasks.create_task(monitor.poll(), name="matches"),
                tasks.create_task(_deliver_after_startup(monitor), name="outbox"),
            ]
            if steam is not None:
                workers.append(tasks.create_task(steam.poll(), name="steam"))
            while monitor.store.chats():
                await monitor.chats_changed.wait()
                monitor.chats_changed.clear()
            for worker in workers:
                worker.cancel()
        if steam is not None:
            steam.states.clear()


async def run(settings: Settings, resend_match=None, *, full_party=False):
    if not settings.stratz_token:
        raise ApiError("Укажите STRATZ_API_TOKEN в .env или переменных окружения")
    with closing(open_database(settings.database)) as db:
        store = Store(db)
        store.initialize_chats(settings.chat_id)
        LOG.info("Чатов для уведомлений: %d", len(store.chats()))
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            telegram = Telegram(client, settings.token)
            monitor = Monitor(
                store, Stratz(client, settings.stratz_token), telegram, settings.players, settings.interval
            )
            if resend_match is not None:
                await monitor.replay(resend_match, full_party=full_party)
                return
            if settings.admin_user_id is None and (not monitor.players or not store.chats()):
                raise ApiError("Задайте ADMIN_USER_ID для добавления игроков и чатов в личном меню /admin")
            steam = SteamStatus(client, settings.steam_api_key, monitor) if settings.steam_api_key else None
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(notifications(monitor, steam), name="notifications")
                if settings.admin_user_id or any(chat < 0 for chat in store.chats()):
                    menu = AdminMenu(telegram, monitor, settings.admin_user_id, steam)
                    tasks.create_task(menu.poll(), name="telegram")
