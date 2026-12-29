"""Steam presence checks. Only explicit transitions end a notified session."""

import asyncio
import logging

from .config import DEFAULT_STATUS_SECONDS
from .errors import ApiError
from .http import json_request
from .scheduling import wait_for_poll

LOG = logging.getLogger(__name__)
STEAM_SUMMARIES = "https://api.steampowered.com/ISteamUser/GetPlayerSummaries/v2/"
STEAM_ID_BASE = 76561197960265728
STEAM_BATCH_SIZE = 100


class SteamStatus:
    def __init__(self, client, key, monitor):
        self.client = client
        self.key = key
        self.monitor = monitor
        self.interval = monitor.store.setting("status_seconds", DEFAULT_STATUS_SECONDS)
        self.changed = asyncio.Event()
        self.states = {}

    def set_interval(self, seconds):
        self.monitor.store.save_setting("status_seconds", seconds)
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
            batch = {
                str(STEAM_ID_BASE + account): account
                for account in accounts[start : start + STEAM_BATCH_SIZE]
            }
            payload = await json_request(
                self.client,
                "Steam",
                "GET",
                STEAM_SUMMARIES,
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
        notified = self.monitor.store.notified_sessions(sessions)
        for account, playing in sessions.items():
            name = self.monitor.players.get(account)
            if not playing or name is None or account in notified:
                continue
            try:
                await self.monitor.delivery.broadcast(f"steam:{account}", f"🎮 {name} запустил Dota 2")
            except ApiError as exc:
                LOG.warning("Уведомление Steam для %s: %s", account, exc)
                continue
            if account in self.monitor.players:
                self.monitor.store.save_session(account)

    async def poll(self):
        loop = asyncio.get_running_loop()
        while True:
            started = loop.time()
            try:
                await self.refresh()
            except ApiError as exc:
                self.states.clear()
                LOG.warning("Опрос статуса Steam: %s", exc)
                await asyncio.sleep(
                    max(60 if exc.status == 429 else 30, self.effective_interval(), exc.retry_after)
                )
                continue
            await wait_for_poll(started, self.effective_interval, self.changed)
