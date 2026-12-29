import asyncio
from contextlib import closing, suppress

import pytest

from dota_bot.app import run
from dota_bot.config import Settings
from dota_bot.errors import ApiError
from dota_bot.schema import open_database
from dota_bot.storage import Store
from dota_bot.stratz import Stratz
from dota_bot.telegram import Telegram


def test_admin_starts_without_chat_and_controls_background_polling(tmp_path, monkeypatch):
    settings = Settings(
        players={7: "Name"},
        token="test",
        database=tmp_path / "bot.sqlite3",
        interval=240,
        admin_user_id=123,
        stratz_token="test",
    )

    async def scenario():
        commands = asyncio.Queue()
        replies = asyncio.Queue()
        started = asyncio.Queue()
        cancelled = asyncio.Event()

        async def telegram(self, method, *, json):
            if method == "getUpdates":
                command = await commands.get()
                return [
                    {
                        "update_id": json["offset"],
                        "message": {
                            "text": command,
                            "from": {"id": 123},
                            "chat": {"id": 123, "type": "private"},
                        },
                    }
                ]
            if method == "getChat":
                assert json["chat_id"] == -200
                return {"id": -200, "type": "supergroup", "title": "Friends"}
            assert method == "sendMessage" and json["chat_id"] == 123
            replies.put_nowait(json["text"])

        async def history(self, account, checkpoint):
            started.put_nowait((account, checkpoint))
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        async def command(text):
            commands.put_nowait(text)
            return await asyncio.wait_for(replies.get(), timeout=2)

        monkeypatch.setattr(Telegram, "request", telegram)
        monkeypatch.setattr(Stratz, "history", history)
        task = asyncio.create_task(run(settings))
        try:
            assert "рассылке: 0" in await command("/chats")
            assert "свой личный ID" in await command("/addchat 999")
            assert started.empty()
            assert "подключён" in await command("/addchat -200")
            assert await asyncio.wait_for(started.get(), timeout=2) == (7, None)
            assert "Friends" in await command("/chats")
            assert "отключён" in await command("/removechat -200")
            await asyncio.wait_for(cancelled.wait(), timeout=2)
            assert "рассылке: 0" in await command("/chats")
            assert "подключён" in await command("/addchat -200")
            assert await asyncio.wait_for(started.get(), timeout=2) == (7, None)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())
    with closing(open_database(settings.database)) as db:
        assert Store(db).chats() == {-200: "Friends"}


def test_missing_recipients_have_actionable_startup_and_replay_errors(tmp_path):
    settings = Settings(
        players={7: "Name"},
        token="test",
        database=tmp_path / "bot.sqlite3",
        interval=240,
        stratz_token="test",
    )
    with pytest.raises(ApiError, match="ADMIN_USER_ID"):
        asyncio.run(run(settings))
    with pytest.raises(ApiError, match="/addchat"):
        asyncio.run(run(settings, resend_match=42))
