"""Telegram command routing and administrator operations."""

import asyncio
import logging
import re

from .config import MAX_POLL_SECONDS, MAX_STATUS_SECONDS, MIN_POLL_SECONDS
from .errors import ApiError
from .reports import REPORT_COMMANDS, Reports
from .telegram import Reply

LOG = logging.getLogger(__name__)


class AdminMenu:
    def __init__(self, telegram, monitor, user_id, steam=None):
        self.telegram = telegram
        self.monitor = monitor
        self.user_id = user_id
        self.steam = steam
        self.reports = Reports(monitor, steam)
        self.bot_username = None

    async def handle(self, update):
        message = update.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("text"), str):
            return
        chat = message.get("chat")
        if not isinstance(chat, dict) or type(chat.get("id")) is not int:
            return
        chat_id = chat["id"]
        parts = message["text"].strip().split(maxsplit=1)
        if not parts:
            return
        sender = message.get("from")
        topic = message.get("message_thread_id") if message.get("is_topic_message") else None
        sender_id = sender.get("id") if isinstance(sender, dict) else None
        scope = (chat_id, topic, sender_id)
        if parts[0].startswith("/"):
            command, _, recipient = parts[0].partition("@")
            arguments = parts[1] if len(parts) == 2 else ""
        elif len(parts) == 1 and re.fullmatch(r"[0-9]{1,2}", parts[0]):
            original = message.get("reply_to_message")
            if not isinstance(original, dict) or not self.reports.is_history_reply(
                scope, original.get("message_id")
            ):
                return
            command, recipient, arguments = "/match", "", parts[0]
        else:
            return
        private_admin = (
            self.user_id is not None
            and chat.get("type") == "private"
            and chat_id == self.user_id
            and isinstance(sender, dict)
            and sender.get("id") == self.user_id
        )
        if not private_admin and not (
            command in REPORT_COMMANDS
            and chat.get("type") in {"group", "supergroup"}
            and self.monitor.store.has_chat(chat_id)
        ):
            return
        if recipient:
            if self.bot_username is None:
                bot = await self.telegram.request("getMe")
                if not isinstance(bot, dict) or not isinstance(bot.get("username"), str):
                    raise ApiError("Telegram не вернул имя бота")
                self.bot_username = bot["username"].casefold()
            if recipient.casefold() != self.bot_username:
                return
        reply = Reply(self.telegram, chat_id, topic)
        if command in REPORT_COMMANDS:
            await self.reports.handle(command, arguments, reply, scope)
        elif private_admin:
            await self.admin(command, arguments.strip(), reply)

    async def admin(self, command, value, reply):
        if command in {"/admin", "/start"}:
            await reply.text(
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
            chats = self.monitor.store.chats()
            lines = [f"Чатов в рассылке: {len(chats)}"]
            lines.extend(f"{title} · {chat}" for chat, title in chats.items())
            if not chats:
                lines.append("Для подключения группы отправьте /addchat -1001234567890")
            await reply.lines(lines)
        elif command in {"/addchat", "/removechat"}:
            await self.manage_chat(command, value, reply)
        elif command == "/players":
            players = self.monitor.players
            lines = [f"Отслеживается игроков: {len(players)}"]
            lines.extend(f"{name} · {account}" for account, name in players.items())
            await reply.lines(lines)
        elif command in {"/interval", "/statusinterval"}:
            await self.change_interval(command, value, reply)
        elif command in {"/removeplayer", "/addplayer"}:
            await self.manage_player(command, value, reply)

    async def change_interval(self, command, value, reply):
        if command == "/interval":
            if not value:
                await reply.text(
                    f"Опрос истории STRATZ каждые {self.monitor.interval} сек.\n"
                    "Чтобы изменить интервал, отправьте /interval 180"
                )
                return
            if not re.fullmatch(r"[0-9]{3}", value) or not (
                MIN_POLL_SECONDS <= int(value) <= MAX_POLL_SECONDS
            ):
                await reply.text(f"Укажите интервал от {MIN_POLL_SECONDS} до {MAX_POLL_SECONDS} сек.")
                return
            self.monitor.set_interval(int(value))
            await reply.text(f"Интервал опроса установлен: {self.monitor.interval} сек.")
        elif command == "/statusinterval":
            if self.steam is None:
                await reply.text("Добавьте STEAM_API_KEY в .env и перезапустите бота.")
                return
            if not value:
                await reply.text(
                    f"Опрос Steam каждые {self.steam.effective_interval()} сек.\n"
                    "Чтобы изменить интервал, отправьте /statusinterval 30"
                )
                return
            if not re.fullmatch(r"[0-9]{1,4}", value) or not 1 <= int(value) <= MAX_STATUS_SECONDS:
                await reply.text(f"Укажите интервал Steam от 1 до {MAX_STATUS_SECONDS} сек.")
                return
            self.steam.set_interval(int(value))
            await reply.text(f"Интервал Steam: {self.steam.effective_interval()} сек.")

    async def manage_player(self, command, value, reply):
        if command == "/removeplayer":
            if not re.fullmatch(r"[0-9]{1,10}", value):
                await reply.text("Отправьте /removeplayer 412196175")
                return
            account = int(value)
            if account not in self.monitor.players:
                await reply.text(f"Аккаунт {account} не отслеживается.")
                return
            name = self.monitor.remove_player(account)
            if self.steam is not None:
                self.steam.states.pop(account, None)
            await reply.text(f"Игрок {name} · {account} удалён из мониторинга.")
        elif command == "/addplayer":
            parts = value.split(maxsplit=1)
            if not parts:
                await reply.text("Отправьте /addplayer 412196175 Имя игрока")
                return
            if len(parts) != 2 or not re.fullmatch(r"[0-9]{1,10}", parts[0]):
                await reply.text("Укажите 32-битный Steam Account ID и имя через пробел.")
                return
            account = int(parts[0])
            name = parts[1]
            if not 0 < account < 2**32 or len(name) > 64 or not name.isprintable():
                await reply.text("Нужен корректный Steam Account ID и имя до 64 символов.")
                return
            if account in self.monitor.players:
                await reply.text(f"Аккаунт {account} уже отслеживается.")
                return
            self.monitor.add_player(account, name)
            await reply.text(
                f"Добавлен игрок {name} · {account}. Первый опрос покажет последний неивентовый матч."
            )

    async def manage_chat(self, command, value, reply):
        if not re.fullmatch(r"-?[1-9][0-9]{0,15}", value):
            await reply.text(f"Укажите ID группы. Например, {command} -1001234567890")
            return
        chat_id = int(value)
        store = self.monitor.store
        if command == "/removechat":
            removed = store.remove_chat(chat_id)
            if removed:
                self.reports.forget_chat(chat_id)
                self.monitor.delivery.forget_chat(chat_id)
                self.monitor.chats_changed.set()
            await reply.text(f"Чат {chat_id} отключён." if removed else "Такого чата нет в рассылке.")
            return
        if store.has_chat(chat_id):
            await reply.text("Чат уже подключён.")
            return
        if chat_id > 0 and chat_id != self.user_id:
            await reply.text("Укажите отрицательный ID группы или свой личный ID.")
            return
        try:
            chat = await self.telegram.request("getChat", json={"chat_id": chat_id})
        except ApiError:
            await reply.text("Не удалось открыть чат. Проверьте ID и добавьте бота в группу.")
            return
        allowed = {"private"} if chat_id == self.user_id else {"group", "supergroup"}
        if not isinstance(chat, dict) or chat.get("id") != chat_id or chat.get("type") not in allowed:
            await reply.text("Укажите ID группы или свой личный ID.")
            return
        title = " ".join((chat.get("title") or "Личный чат").split())
        store.add_chat(chat_id, title)
        self.monitor.chats_changed.set()
        await reply.text(f"Чат «{title}» ({chat_id}) подключён. Разрешите боту отправлять сообщения и фото.")

    async def poll(self):
        offset = 0
        while True:
            try:
                updates = await self.telegram.request(
                    "getUpdates", json={"offset": offset, "timeout": 15, "allowed_updates": ["message"]}
                )
                if not isinstance(updates, list):
                    raise ApiError("Telegram вернул некорректный список обновлений")
                for update in updates:
                    if not isinstance(update, dict) or type(update.get("update_id")) is not int:
                        continue
                    try:
                        await self.handle(update)
                    except ApiError as exc:
                        LOG.warning("Ответ меню администратора: %s", exc)
                    offset = update["update_id"] + 1
            except ApiError as exc:
                LOG.warning("Опрос меню администратора: %s", exc)
                await asyncio.sleep(max(5, exc.retry_after))
