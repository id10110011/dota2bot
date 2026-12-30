"""Telegram Bot API transport, independent of chat subscriptions."""

import asyncio
import logging

import httpx

from .errors import ApiError
from .http import json_request

LOG = logging.getLogger(__name__)


class Telegram:
    def __init__(self, client, token):
        self.client = client
        self.url = f"https://api.telegram.org/bot{token}"

    async def send(self, message, photo=None, caption=None, *, chat_id: int, quick_retry=True):
        if chat_id is None:
            raise ApiError("Укажите чат для отправки")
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
            "sendMessage",
            quick_retry=quick_retry,
            json={"chat_id": chat_id, "text": message},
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


class Reply:
    """A response is scoped to the chat and optional topic that issued the command."""

    def __init__(self, telegram: Telegram, chat_id: int, topic: int | None = None):
        self.telegram = telegram
        self.options = {"chat_id": chat_id}
        if topic is not None:
            self.options["message_thread_id"] = topic

    async def text(self, text: str, **options):
        await self.telegram.request("sendMessage", json={**self.options, "text": text, **options})

    async def photo(
        self, filename: str, data: bytes, *, caption: str = "", parse_mode: str | None = None
    ) -> None:
        options = dict(self.options)
        if caption:
            options["caption"] = caption
            if parse_mode:
                options["parse_mode"] = parse_mode
        await self.telegram.request("sendPhoto", data=options, files={"photo": (filename, data, "image/png")})

    async def lines(self, lines, **options):
        chunk = ""
        for line in lines:
            if len(chunk) + len(line) > 1800:
                await self.text(chunk.rstrip(), **options)
                chunk = ""
            chunk += line + "\n"
        await self.text(chunk.rstrip(), **options)
