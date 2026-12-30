import asyncio
import io
import json
from contextlib import closing

import httpx
import pytest
from PIL import Image

from dota_bot import reports
from dota_bot.cards import render_history
from dota_bot.errors import ApiError
from dota_bot.menu import AdminMenu
from dota_bot.schema import open_database
from dota_bot.stratz import Stratz
from dota_bot.telegram import Telegram

from .helpers import make_monitor


def test_admin_menu_only_allows_configured_user_and_persists_players(tmp_path):
    replies = []
    histories = []

    def respond(request):
        if request.url.path.endswith("/sendMessage"):
            replies.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})
        assert json.loads(request.content)["variables"]["id"] == 456
        histories.append(request.url)
        return httpx.Response(200, json={"data": {"player": {"matches": []}}})

    def update(text, user=123, chat_id=123, chat_type="private"):
        return {
            "message": {
                "from": {"id": user},
                "chat": {"id": chat_id, "type": chat_type},
                "text": text,
            }
        }

    async def scenario():
        database = tmp_path / "bot.sqlite3"
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            dota, telegram = Stratz(client, "test-stratz-token"), Telegram(client, "fake")
            with closing(open_database(database)) as db:
                monitor = make_monitor(db, dota, telegram, {7: "Из конфига"})
                admin = AdminMenu(telegram, monitor, 123)
                await admin.handle(update("/addplayer 456 Новый игрок", user=999))
                await admin.handle(update("/addplayer 456 Новый игрок", chat_type="group"))
                await admin.handle(update("/players", chat_id=999))
                assert not replies
                assert monitor.players == {7: "Из конфига"}
                await admin.handle(update("/admin"))
                await admin.handle(update("/addplayer 4294967296 Слишком большой ID"))
                await admin.handle(update("/addplayer 456 Новый игрок"))
                await admin.handle(update("/addplayer 456 Другой ник"))
                await admin.handle(update("/players"))
                await admin.handle(update("/interval"))
                assert monitor.players == {7: "Из конфига", 456: "Новый игрок"}
                await monitor.discover(456)
                assert histories
            with closing(open_database(database)) as db:
                monitor = make_monitor(db, dota, telegram, {7: "Из конфига"})
                assert monitor.players == {7: "Из конфига", 456: "Новый игрок"}

    asyncio.run(scenario())
    assert all(reply["chat_id"] == 123 for reply in replies)
    assert "keyboard" in replies[0]["reply_markup"]
    assert "корректный" in replies[1]["text"]
    assert "уже отслеживается" in replies[3]["text"]
    assert "Отслеживается игроков: 2" in replies[4]["text"]
    assert "Из конфига · 7" in replies[4]["text"]
    assert "Новый игрок · 456" in replies[4]["text"]
    assert "240 сек." in replies[5]["text"]


def test_admin_interval_persists_and_reschedules_open_dota_poll(tmp_path):

    replies = []

    class MockTelegram:
        async def request(self, method, *, json):
            assert method == "sendMessage"
            replies.append(json["text"])

    async def scenario():
        database = tmp_path / "bot.sqlite3"
        telegram = MockTelegram()
        with closing(open_database(database)) as db:
            monitor = make_monitor(db, None, telegram, {}, interval=240)
            admin = AdminMenu(telegram, monitor, 123)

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

            await command("/interval 600")
            assert monitor.interval == 600
            await command("/interval 601")
            assert monitor.interval == 600
            replies.clear()
            started = asyncio.get_running_loop().time() - 200
            waiting = asyncio.create_task(monitor.wait_for_next_poll(started))
            await asyncio.sleep(0)
            await command("/interval 180", sender=456)
            assert not replies
            await command("/interval 179")
            assert monitor.interval == 600
            assert not waiting.done()
            await command("/interval 180")
            await asyncio.wait_for(waiting, timeout=1)
            await command("/interval")
            assert "180 сек." in replies[-1]
        with closing(open_database(database)) as db:
            assert make_monitor(db, None, telegram, {}, interval=240).interval == 180

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("argument", "tracked", "expected_name"),
    [
        ("дАНЕК", {7: "Данек"}, "Данек"),
        ("другой   игрок", {7: "Другой игрок"}, "Другой игрок"),
        ("7", {7: "Другой игрок"}, "Другой игрок"),
        ("76561197960265735", {}, "Steam ID 7"),
    ],
)
def test_group_info_sends_one_photo_with_twenty_recent_matches(
    tmp_path,
    monkeypatch,
    argument,
    tracked,
    expected_name,
):

    requests = []
    matches = [
        {
            "id": index,
            "duration": 2459,
            "game_mode": "TURBO",
            "start_time": 1760473860,
            "radiant_win": False,
            "players": [
                {
                    "account_id": 7,
                    "isRadiant": False,
                    "kills": 6,
                    "deaths": 2,
                    "assists": 23,
                    "imp": 0,
                    "position": "POSITION_2",
                    "hero": {"name": "npc_dota_hero_weaver", "displayName": "Weaver"},
                }
            ]
            if index != 21
            else None,
        }
        for index in range(1, 23)
    ]
    picture = io.BytesIO()
    Image.new("RGB", (110, 66), "#78dbc3").save(picture, "PNG")

    async def inspect_render(client, name, rows):
        assert name == expected_name
        assert len(rows) == 20
        assert rows[0].won is True
        assert rows[0].role == "Мидер"
        assert rows[0].duration == "40:59"
        assert rows[0].impact == 0
        assert rows[1].won is None
        photo = await render_history(client, name, rows)
        with Image.open(io.BytesIO(photo)) as image:
            assert image.height >= 20 * 68
            assert image.getpixel((100, 155)) == (120, 219, 195)
        return photo

    monkeypatch.setattr("dota_bot.reports.render_history", inspect_render)

    def transport(request):
        requests.append(request.url.path)
        if request.url.path == "/graphql":
            payload = json.loads(request.content)
            assert payload["variables"] == {"id": 7, "page": {"take": 20}}
            assert "players(steamAccountId: $id)" in payload["query"]
            assert "seasonRank" not in payload["query"]
            return httpx.Response(200, json={"data": {"player": {"matches": matches}}})
        if request.url.path.endswith("/heroes/weaver.png"):
            return httpx.Response(200, content=picture.getvalue())
        assert request.url.path.endswith("/sendPhoto")
        assert b'name="chat_id"\r\n\r\n-100' in request.content
        assert b'name="message_thread_id"\r\n\r\n25' in request.content
        assert b"\x89PNG\r\n\x1a\n" in request.content
        return httpx.Response(200, json={"ok": True})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            with closing(open_database(tmp_path / "info.sqlite3")) as db:
                telegram = Telegram(client, "test")
                monitor = make_monitor(db, Stratz(client, "test"), telegram, tracked)
                menu = AdminMenu(telegram, monitor, None)
                message = {
                    "text": f"/info   {argument}",
                    "chat": {"id": -999, "type": "supergroup"},
                    "is_topic_message": True,
                    "message_thread_id": 25,
                }
                await menu.handle({"message": message})
                assert requests == []
                message["chat"]["id"] = -100
                await menu.handle({"message": message})
                assert requests == [
                    "/graphql",
                    "/apps/dota2/images/dota_react/heroes/weaver.png",
                    "/bottest/sendPhoto",
                ]
                assert db.execute("SELECT COUNT(*) FROM outbox").fetchone() == (0,)

    asyncio.run(scenario())


def test_group_stratz_links_tracked_names_in_the_same_topic(tmp_path):

    replies = []

    class MockTelegram:
        async def request(self, method, **kwargs):
            if method == "getMe":
                return {"username": "DotaBot"}
            assert method == "sendMessage"
            replies.append(kwargs["json"])

    async def scenario():
        with closing(open_database(tmp_path / "stratz.sqlite3")) as db:
            telegram = MockTelegram()
            monitor = make_monitor(db, None, telegram, {7: "Данек & Ко", 9: "Егорчик"})
            menu = AdminMenu(telegram, monitor, None)
            message = {
                "text": "/stratz@DotaBot",
                "chat": {"id": -999, "type": "supergroup"},
                "is_topic_message": True,
                "message_thread_id": 25,
            }
            await menu.handle({"message": message})
            assert not replies
            message["chat"]["id"] = -100
            await menu.handle({"message": message})
            assert replies == [
                {
                    "chat_id": -100,
                    "message_thread_id": 25,
                    "parse_mode": "HTML",
                    "link_preview_options": {"is_disabled": True},
                    "text": '<a href="https://stratz.com/players/7">Данек &amp; Ко</a>\n'
                    '<a href="https://stratz.com/players/9">Егорчик</a>',
                }
            ]

    asyncio.run(scenario())


@pytest.mark.parametrize("command", ["/rank", "/today"])
def test_group_report_photo_and_permissions(tmp_path, monkeypatch, command):

    class Dota:
        async def current_rank(self, account):
            return {1: None, 2: 35, 3: 61}[account]

        async def recent_matches(self, account, *, since):
            assert (since + 3 * 3600) % 86400 == 0
            if account == 1:
                raise ApiError("Private")
            if account == 2:
                return []
            return [
                {"start_time": since, "players": [{"account_id": 3, "isVictory": True}]},
                {
                    "start_time": since,
                    "players": [{"account_id": 3, "isRadiant": True}],
                    "radiant_win": False,
                },
            ]

    photos = []
    original = reports.render_report

    def inspect(rows, **kwargs):
        assert rows == (
            [("C", 61), ("B", 35), ("A", None)]
            if command == "/rank"
            else [("C", (2, 1, 1)), ("B", (0, 0, 0)), ("A", None)]
        )
        return original(rows, **kwargs)

    monkeypatch.setattr(reports, "render_report", inspect)

    class Chat:
        async def request(self, method, data, files):
            assert method == "sendPhoto"
            with Image.open(io.BytesIO(files["photo"][1])) as photo:
                photo.verify()
            photos.append(data)

    async def scenario():
        with closing(open_database(tmp_path / "reports.sqlite3")) as db:
            chat = Chat()
            monitor = make_monitor(db, Dota(), chat, {1: "A", 2: "B", 3: "C"})
            menu = AdminMenu(chat, monitor, 9)
            message = {
                "text": command,
                "chat": {"type": "supergroup", "id": -200},
                "is_topic_message": True,
                "message_thread_id": 11,
            }
            await menu.handle({"message": message})
            assert not photos
            message["chat"]["id"] = -100
            await menu.handle({"message": message})
            await menu.handle(
                {"message": {"text": command, "chat": {"type": "private", "id": 9}, "from": {"id": 9}}}
            )
            assert photos == [{"chat_id": -100, "message_thread_id": 11}, {"chat_id": 9}]
            assert not db.execute("SELECT * FROM checkpoints").fetchall()

    asyncio.run(scenario())


def test_chat_management_is_private_and_persistent(tmp_path):

    replies = []
    lookups = []

    class Chat:
        chat_id = -100

        async def request(self, method, json):
            if method == "getChat":
                lookups.append(json["chat_id"])
                if json["chat_id"] == -404:
                    raise ApiError("not found", 400)
                return {"id": json["chat_id"], "type": "supergroup", "title": "Friends"}
            assert method == "sendMessage"
            replies.append(json)

    def update(text, user=7, group=None):
        chat = {"type": "private", "id": user} if group is None else {"type": "group", "id": group}
        return {"message": {"text": text, "chat": chat, "from": {"id": user}}}

    async def scenario():
        path = tmp_path / "chats.sqlite3"
        with closing(open_database(path)) as db:
            monitor = make_monitor(db, None, Chat(), {})
            menu = AdminMenu(monitor.delivery.telegram, monitor, 7)
            await menu.handle(update("/addchat -200", user=8))
            await menu.handle(update("/addchat -200", group=-100))
            assert not replies and not lookups
            for value in ["123", "-100", "-404", "-200", "-200"]:
                await menu.handle(update("/addchat " + value))
            assert lookups == [-404, -200]
            assert monitor.store.chats() == {-100: "Из CHAT_ID", -200: "Friends"}
            await menu.handle(update("/chats"))
            assert "Friends" in replies[-1]["text"] and "-100" in replies[-1]["text"]
        with closing(open_database(path)) as db:
            monitor = make_monitor(db, None, Chat(), {})
            menu = AdminMenu(monitor.delivery.telegram, monitor, 7)
            await menu.handle(update("/rank", group=-200))
            assert replies[-1]["chat_id"] == -200
            await menu.handle(update("/removechat -200", group=-200))
            assert monitor.store.chats() == {-100: "Из CHAT_ID", -200: "Friends"}
            await menu.handle(update("/removechat -200"))
            assert monitor.store.chats() == {-100: "Из CHAT_ID"}
            count = len(replies)
            await menu.handle(update("/rank", group=-200))
            assert len(replies) == count

    asyncio.run(scenario())


def test_match_ignores_previous_info_and_only_replies_in_original_topic(tmp_path, monkeypatch):
    from dota_bot.models import Catalogs

    calls = []
    photos = []
    messages = []
    ids = list(range(120, 100, -1))

    class Dota:
        client = None

        async def recent_matches(self, account):
            return [{"id": mid} for mid in ids]

        async def match(self, mid):
            calls.append(mid)
            return {
                "match_id": mid,
                "radiant_win": True,
                "players": [
                    {"account_id": 7, "player_slot": 0, "hero_id": 1},
                    {"account_id": 8, "player_slot": 128, "hero_id": 2},
                ],
            }

        async def catalogs(self):
            return Catalogs({}, {}, {})

    class Chat:
        async def request(self, method, **kwargs):
            if method == "sendMessage":
                messages.append(kwargs["json"]["text"])
                return
            assert method == "sendPhoto"
            options = kwargs["data"]
            assert (options["chat_id"], options["message_thread_id"]) == (-100, 25)
            filename, data, _ = kwargs["files"]["photo"]
            photos.append((filename, options["caption"]))
            if filename == "history.png":
                return {"message_id": 500}
            assert data == b"result"

    async def render(client, won, header, players):
        assert [p.tracked for p in players] == [True, False]
        return b"result"

    monkeypatch.setattr(reports, "render_card", render)

    async def scenario():
        with closing(open_database(tmp_path / "select.sqlite3")) as db:
            chat = Chat()
            monitor = make_monitor(db, Dota(), chat, {8: "Другой"})
            monitor.store.add_chat(-200, "B")
            menu = AdminMenu(chat, monitor, 1)

            async def command(text, user=9, group=-100, topic=25, reply_to=None):
                await menu.handle(
                    {
                        "message": {
                            "text": text,
                            "from": {"id": user},
                            "chat": {"id": group, "type": "supergroup"},
                            "is_topic_message": True,
                            "message_thread_id": topic,
                            "reply_to_message": {"message_id": reply_to},
                        }
                    }
                )

            await command("/info 7")
            assert "/match 7 1" in photos[0][1]
            await command("5")
            await command("5", reply_to=500)
            await command("/match 7 1", group=-300)
            assert not messages and not calls
            for text in ("/match", "/match 1", "/match 5", "/match 20", "/match 21", "/match abc"):
                await command(text)
            assert len(messages) == 6 and not calls
            assert all("/match Данек 5" in message for message in messages)

            ids.insert(0, 121)
            await command("/match 7 1")
            await command("/match 7 20")
            assert calls == [121, 102]
            assert all(filename == "match.png" for filename, _ in photos[1:])
            assert "Победа" in photos[1][1] and "Матч 121" in photos[1][1]
            assert not monitor.delivery.ready.is_set()
            assert monitor.players == {8: "Другой"}
            for table in ("matches", "outbox", "checkpoints", "delivery_targets"):
                assert not db.execute(f"SELECT * FROM {table}").fetchall()

            ids[:] = [121]
            await command("/match 7 2")
            assert "доступно матчей: 1" in messages[-1]
            assert calls == [121, 102]

    asyncio.run(scenario())


def test_match_by_name_steam_id_or_match_id_without_info(tmp_path):
    from dota_bot.models import Catalogs

    histories, matches, captions, errors = [], [], [], []

    class Dota:
        client = None

        async def recent_matches(self, account):
            histories.append(account)
            return [{"id": account * 100 + i} for i in range(20, 0, -1)]

        async def match(self, mid):
            matches.append(mid)
            return {
                "match_id": mid,
                "radiant_win": False,
                "players": [{"account_id": mid // 100, "player_slot": 128, "hero_id": 1}],
            }

    class Chat:
        async def request(self, method, **kwargs):
            if method == "sendMessage":
                errors.append(kwargs["json"]["text"])
                return
            assert method == "sendPhoto"
            assert kwargs["data"]["chat_id"] == -100
            captions.append(kwargs["data"]["caption"])
            with Image.open(io.BytesIO(kwargs["files"]["photo"][1])) as photo:
                photo.verify()

    async def scenario():
        with closing(open_database(tmp_path / "direct.sqlite3")) as db:
            chat = Chat()
            monitor = make_monitor(db, Dota(), chat, {7: "Новый Игрок"})
            monitor.catalogs = Catalogs({}, {}, {})
            menu = AdminMenu(chat, monitor, None)
            for args in (
                "новый   игрок 5",
                "8 1",
                "76561197960265736 20",
                "9180705618",
                "Новый Игрок 21",
                "8 0",
                "Другой 1",
                "18446744073709551615",
                "1",
            ):
                await menu.handle(
                    {
                        "message": {
                            "chat": {"id": -100, "type": "group"},
                            "from": {"id": 12},
                            "text": "/match " + args,
                        }
                    }
                )
            assert histories == [7, 8, 8]
            assert matches == [716, 820, 801, 9180705618]
            assert "№5 · Новый Игрок" in captions[0]
            assert "№1 · Steam ID 8" in captions[1]
            assert "№20 · Steam ID 8" in captions[2]
            assert "Победа сил Тьмы" in captions[3]
            assert len(errors) == 5
            assert not db.execute("SELECT * FROM outbox").fetchall()
            assert monitor.players == {7: "Новый Игрок"}

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "args,party,expected",
    [
        ("Данек 1", 0, {"Данек", "Ванек"}),
        ("7 1", 0, {"Данек", "Ванек"}),
        ("7 1", None, {"Данек"}),
        ("9180705618", 0, {"Данек", "Ванек", "Союзник", "Соперник"}),
    ],
)
def test_match_highlights_tracked_party(tmp_path, monkeypatch, args, party, expected):
    from dota_bot.models import Catalogs
    from dota_bot.telegram import Reply

    from .helpers import player

    tracked = {7: "Данек", 8: "Ванек", 9: "Союзник", 10: "Соперник"}

    class Dota:
        client = None

        async def recent_matches(self, account):
            assert account == 7
            return [{"id": 9180705618}]

        async def match(self, mid):
            return {
                "match_id": mid,
                "radiant_win": False,
                "players": [
                    player(7, 128, party),
                    dict(player(8, 129, party), personaname="<B&>"),
                    player(9, 130, 1),
                    player(10, 0, party),
                    player(11, 131, party),
                ],
            }

    async def render(client, won, header, cards):
        assert len(cards) == 5
        assert {c.display_name or c.name for c in cards if c.tracked} == expected
        return b"png"

    photos = []

    class Chat:
        async def request(self, method, **kwargs):
            assert method == "sendPhoto"
            photos.append(kwargs["data"])

    monkeypatch.setattr(reports, "render_card", render)
    with closing(open_database(tmp_path / "party.sqlite3")) as db:
        chat = Chat()
        monitor = make_monitor(db, Dota(), chat, tracked.copy())
        monitor.catalogs = Catalogs({}, {}, {})
        asyncio.run(reports.Reports(monitor, None).match(args, Reply(chat, -100)))
        assert monitor.players == tracked
        (photo,) = photos
        caption = photo["caption"]
        assert {name for name in tracked.values() if name in caption} == expected
        if len(expected) > 1:
            assert photo["parse_mode"] == "HTML"
            assert "🎮 &lt;B&amp;&gt;  <b>Ванек</b>" in caption
            assert caption.count("🎮") == len(expected)
