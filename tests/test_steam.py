import asyncio
import json
from contextlib import closing

import httpx

from dota_bot.menu import AdminMenu
from dota_bot.schema import open_database
from dota_bot.steam import STEAM_ID_BASE, SteamStatus
from dota_bot.telegram import Telegram

from .helpers import make_monitor


def test_steam_status_batches_accounts_and_keeps_intervals_separate(tmp_path):

    requests = []
    replies = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "response": {
                    "players": [
                        {"steamid": str(STEAM_ID_BASE + 1), "gameid": "570"},
                        {"steamid": str(STEAM_ID_BASE + 2), "gameid": "440"},
                        {"steamid": str(STEAM_ID_BASE + 3), "communityvisibilitystate": 1},
                    ]
                }
            },
        )

    class MockTelegram:
        async def send(self, message, *, chat_id):
            assert message == "🎮 A запустил Dota 2"

        async def request(self, method, *, json):
            assert method == "sendMessage"
            replies.append(json["text"])

    async def scenario():
        path = tmp_path / "steam.sqlite3"
        players = {1: "A", 2: "B", 3: "C"}
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with closing(open_database(path)) as db:
                telegram = MockTelegram()
                monitor = make_monitor(db, None, telegram, players, interval=240)
                steam = SteamStatus(client, "test-key", monitor)
                admin = AdminMenu(telegram, monitor, 123, steam)

                async def command(text, sender=123):
                    await admin.handle(
                        {
                            "message": {
                                "from": {"id": sender},
                                "chat": {"id": sender, "type": "private"},
                                "text": text,
                            }
                        }
                    )

                await steam.refresh()
                await command("/status")
                assert "🟢 A · В Dota 2" in replies[-1]
                assert "🔴 B · В другой игре" in replies[-1]
                assert "⚪ C · Статус скрыт" in replies[-1]
                await command("/statusinterval 1")
                assert steam.interval == 1
                assert monitor.interval == 240
                await command("/statusinterval 0")
                assert steam.interval == 1
                await command("/removeplayer 1", sender=456)
                assert 1 in monitor.players
                await command("/removeplayer 1")
                assert 1 not in monitor.players
                assert 1 not in steam.states
                await steam.refresh()
            with closing(open_database(path)) as db:
                monitor = make_monitor(db, None, telegram, players)
                assert monitor.players == {2: "B", 3: "C"}
                assert SteamStatus(client, "test-key", monitor).interval == 1
                admin = AdminMenu(telegram, monitor, 123)
                await admin.handle(
                    {
                        "message": {
                            "from": {"id": 123},
                            "chat": {"id": 123, "type": "private"},
                            "text": "/addplayer 1 Новое имя",
                        }
                    }
                )
            with closing(open_database(path)) as db:
                assert make_monitor(db, None, telegram, players).players[1] == "Новое имя"

    asyncio.run(scenario())
    assert len(requests) == 2
    assert requests[0].url.params["steamids"] == ",".join(str(STEAM_ID_BASE + i) for i in (1, 2, 3))
    assert requests[1].url.params["steamids"] == ",".join(str(STEAM_ID_BASE + i) for i in (2, 3))


def test_steam_group_notice_once_per_observed_session(tmp_path):

    profile = {"gameid": "570"}
    messages = []
    fail_send = True

    def respond(request):
        nonlocal fail_send
        if request.url.host == "api.telegram.org":
            message = json.loads(request.content)
            assert message == {"chat_id": -123, "text": "🎮 Данек запустил Dota 2"}
            if fail_send:
                fail_send = False
                return httpx.Response(503)
            messages.append(message)
            return httpx.Response(200, json={"ok": True})
        players = [{"steamid": str(STEAM_ID_BASE + 1), **profile}] if profile else []
        return httpx.Response(200, json={"response": {"players": players}})

    async def scenario():
        nonlocal profile
        path = tmp_path / "sessions.sqlite3"
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            telegram = Telegram(client, "fake")
            with closing(open_database(path)) as db:
                steam = SteamStatus(
                    client, "test-key", make_monitor(db, None, telegram, {1: "Данек"}, chat_id=-123)
                )
                await steam.refresh()
                assert not messages
                await steam.refresh()
                await steam.refresh()
                assert len(messages) == 1
            with closing(open_database(path)) as db:
                steam = SteamStatus(
                    client, "test-key", make_monitor(db, None, telegram, {1: "Данек"}, chat_id=-123)
                )
                await steam.refresh()
                profile = {}
                await steam.refresh()
                profile = {"communityvisibilitystate": 1, "personastate": 1}
                await steam.refresh()
                profile = {"gameid": "570"}
                await steam.refresh()
                assert len(messages) == 1
                profile = {"communityvisibilitystate": 3, "personastate": 1}
                await steam.refresh()
                assert len(messages) == 1
                profile = {"gameid": "570"}
                await steam.refresh()
                await steam.refresh()
                assert len(messages) == 2

    asyncio.run(scenario())


def test_group_can_request_status_but_cannot_manage_players(tmp_path):
    from types import SimpleNamespace

    replies = []

    class MockTelegram:
        async def request(self, method, **kwargs):
            if method == "getMe":
                return {"username": "Dota_Updates_Bot"}
            assert method == "sendMessage"
            replies.append(kwargs["json"])

    async def scenario():
        with closing(open_database(tmp_path / "group.sqlite3")) as db:
            telegram = MockTelegram()
            monitor = make_monitor(db, None, telegram, {7: "Данек", 9: "Егорчик"})
            steam = SimpleNamespace(states={7: "🟢 В Dota 2", 9: "🔴"})
            menu = AdminMenu(telegram, monitor, 123, steam)
            public_menu = AdminMenu(telegram, monitor, None, steam)

            async def command(text, chat=-100, sender=456, handler=menu):
                await handler.handle(
                    {
                        "message": {
                            "text": text,
                            "from": {"id": sender},
                            "chat": {"id": chat, "type": "supergroup"},
                            "is_topic_message": True,
                            "message_thread_id": 25,
                        }
                    }
                )

            await command("/status", chat=-999)
            await command("/status@OtherBot")
            await command("/interval 180", sender=123)
            await command("/removeplayer 7", sender=123)
            await command("/addplayer 8 Someone")
            assert not replies
            assert monitor.players == {7: "Данек", 9: "Егорчик"}
            assert monitor.interval == 240
            await command("/status@dota_updates_bot")
            await command("/status", handler=public_menu)
            assert (
                replies
                == [
                    {
                        "chat_id": -100,
                        "message_thread_id": 25,
                        "text": "Статус Steam\n\n🟢 Данек · В Dota 2\n🔴 Егорчик",
                    }
                ]
                * 2
            )

    asyncio.run(scenario())
