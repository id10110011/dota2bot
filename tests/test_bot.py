import json
import asyncio
import io
import sqlite3
from collections import Counter
from contextlib import closing

import httpx
import pytest
from PIL import Image

from bot import (
    PAGE_SIZE, Catalogs, Monitor, Stratz, Telegram, match_type, notifications,
    open_database,
)


def player(account, slot, party, gpm=600):
    return {
        "account_id": account, "player_slot": slot, "party_id": party,
        "hero_id": 1, "gold_per_min": gpm, "item_0": 1,
    }


@pytest.mark.parametrize(
    ("game_mode", "lobby_type", "label"),
    [(23, 0, "Турбо"), (22, 7, "Рейтинг"), (22, 0, "Без рейтинга"),
     (19, 0, "Ивент"), (22, 12, "Ивент"),
     ("ALL_PICK_RANKED", "RANKED", "Рейтинг"), ("ALL_PICK", "UNRANKED", "Без рейтинга"),
     ("TURBO", "UNRANKED", "Турбо"), ("THE_DIRETIDE", "UNRANKED", "Ивент"),
     ("ALL_PICK", "EVENT", "Ивент"), ("UNKNOWN", "UNKNOWN", "Тип матча неизвестен")],
)
def test_match_type(game_mode, lobby_type, label):
    assert match_type({"game_mode": game_mode, "lobby_type": lobby_type}) == label


def test_combines_teammates_even_if_party_unknown_and_separates_opposing_teams():
    match = {
        "match_id": 10, "radiant_win": False,
        "players": [
            player(1, 0, None), player(2, 1, None),
            player(3, 2, 9), player(4, 128, 9),
        ],
    }
    names = {1: "A", 2: "B", 3: "C", 4: "D"}
    [(_, _, _, _, cards, caption)] = notifications(match, names, Catalogs({}, {}, {}))
    assert [(card.radiant, card.party_number) for card in cards] == [
        (True, None), (True, None), (True, 1), (False, 2),
    ]
    assert "<b>C</b> · поражение" in caption
    assert "<b>D</b> · победа" in caption



def test_pagination_fetches_every_new_match():
    ids = list(range(2 * PAGE_SIZE + 10, 0, -1))
    cursors = []

    def respond(request):
        assert request.url.host == "api.stratz.com"
        assert request.headers["Authorization"] == "Bearer test-stratz-token"
        body = json.loads(request.content)
        assert body["variables"]["id"] == 1
        page = body["variables"]["page"]
        before = page.get("before")
        cursors.append(before)
        batch = [i for i in ids if before is None or i < before][:page["take"]]
        return httpx.Response(200, json={"data": {"player": {"matches": [
            {"id": match_id} for match_id in batch
        ]}}})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            assert await Stratz(client, "test-stratz-token").history(1, 3) == ids[:-3]

    asyncio.run(scenario())
    assert cursors == [None, ids[PAGE_SIZE - 1], ids[2 * PAGE_SIZE - 1]]


@pytest.mark.parametrize("party", [0, None])
def test_group_notification_survives_telegram_failure_and_restart(tmp_path, party):
    match_ids = []
    fetches = Counter()
    telegram_calls = []
    photo = io.BytesIO()
    Image.new("RGB", (240, 120), "#135cb5").save(photo, "PNG")
    catalogs = {
        "heroes": [{"id": 1, "name": "npc_dota_hero_antimage", "displayName": "Anti-Mage"}],
        "items": [{"id": 1, "name": "item_blink", "displayName": "Blink Dagger"}],
    }

    def respond(request):
        path = request.url.path
        if path.startswith("/apps/dota2/images/"):
            fetches[path] += 1
            return httpx.Response(200, content=photo.getvalue())
        if path.endswith("/sendPhoto"):
            telegram_calls.append(request.content)
            if len(telegram_calls) == 1:
                return httpx.Response(503)
            return httpx.Response(200, json={"ok": True})
        body = json.loads(request.content)
        if "PlayerMatches" in body["query"]:
            take = body["variables"]["page"]["take"]
            return httpx.Response(200, json={"data": {"player": {"matches": [
                {"id": match_id} for match_id in match_ids[:take]
            ]}}})
        if "GameCatalogs" in body["query"]:
            return httpx.Response(200, json={"data": {"constants": catalogs}})
        assert "MatchDetails" in body["query"]
        assert body["variables"]["id"] == 11
        fetches["match 11"] += 1
        return httpx.Response(200, json={"data": {"match": {
            "match_id": 11, "radiant_win": True, "game_mode": "TURBO", "lobby_type": "UNRANKED",
            "start_time": 1704060000,
            "players": [
                {**player(1, 0, party), "isRadiant": True, "steamAccount": {"name": "Danya <mid>&"}},
                {**player(2, 1, party, 450), "isRadiant": True},
                {**player(3, 2, party), "isRadiant": True},
                *({**player(slot + 1, slot, None), "isRadiant": True} for slot in (3, 4)),
                *({**player(slot + 1, slot, party if slot < 7 else None), "isRadiant": False}
                  for slot in range(5, 10)),
            ],
        }}})

    async def scenario():
        players = {1: "Данек", 2: "Саша"}
        database = tmp_path / "bot.sqlite3"
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            dota, telegram = Stratz(client, "test-stratz-token"), Telegram(client, "fake", -123)
            with closing(open_database(database)) as db:
                monitor = Monitor(db, dota, telegram, players)
                await monitor.cycle()
                assert not telegram_calls
                # A database written by the previous version can contain
                # a discovery for a player whose ID is missing in match details.
                with db:
                    db.execute("""CREATE TABLE discoveries (
                        match_id INTEGER, account_id INTEGER,
                        PRIMARY KEY (match_id, account_id)
                    )""")
                    db.execute("INSERT INTO discoveries VALUES (11, 99)")
                match_ids.extend([11, 10])
                await monitor.cycle()
                assert await monitor.deliver() == 15
                sent, card, caption = db.execute("SELECT sent, photo, caption FROM outbox").fetchone()
                assert sent == 0
                assert caption == "🏆 Победа\n🎮 Danya &lt;mid&gt;&amp;  <b>Данек</b>\n🎮 <b>Саша</b>\n🕒 01.01.2024 01:00"
                with Image.open(io.BytesIO(card)) as rendered:
                    assert rendered.size == (1720, 1540)
                    assert rendered.getpixel((1410, 159)) == (19, 92, 181)
                    assert rendered.getpixel((550, 159)) == (19, 92, 181)
                    assert rendered.getpixel((510, 294)) == (19, 92, 181)
            with closing(open_database(database)) as db:
                monitor = Monitor(db, dota, telegram, players)
                await monitor.cycle()
                assert await monitor.deliver() is None
                await monitor.cycle()
                assert await monitor.deliver() is None
                assert db.execute("SELECT sent FROM outbox").fetchall() == [(1,)]
                with db:
                    db.execute("UPDATE checkpoints SET match_id = 10")
                await monitor.cycle()
                assert len(telegram_calls) == 2

                await monitor.replay(11)
                assert len(telegram_calls) == 3
                assert db.execute("SELECT sent FROM outbox").fetchall() == [(1,)]
                assert db.execute(
                    "SELECT DISTINCT match_id FROM checkpoints"
                ).fetchall() == [(11,)]

    asyncio.run(scenario())
    assert fetches == {
        "match 11": 2, "/apps/dota2/images/dota_react/heroes/antimage.png": 2,
        "/apps/dota2/images/dota_react/items/blink.png": 2,
    }
    assert len(telegram_calls) == 3
    for call in telegram_calls:
        assert b'filename="match.png"' in call
        assert b'name="parse_mode"\r\n\r\nHTML' in call
        assert b"\x89PNG\r\n\x1a\n" in call
    for call in telegram_calls:
        message = call.decode(errors="replace")
        assert "🏆 Победа\n🎮 Danya &lt;mid&gt;&amp;  <b>Данек</b>\n🎮 <b>Саша</b>\n🕒 01.01.2024 01:00" in message
        for unwanted in ("Турбо", "GPM", "Blink Dagger", "Матч #11", "UTC+3"):
            assert unwanted not in message


def test_settings_read_windows_dotenv_and_respect_environment(tmp_path, monkeypatch):
    from bot import Settings

    config = tmp_path / "config.toml"
    config.write_text('[[players]]\naccount_id = 1\nname = "Player"\n', encoding="utf-8")
    (tmp_path / ".env").write_bytes(
        '\ufeffBOT_TOKEN="123:local-token"\r\nCHAT_ID=-123\r\n'.encode("utf-8")
    )
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    monkeypatch.delenv("CHAT_ID", raising=False)
    settings = Settings.load(config)
    assert (settings.token, settings.chat_id) == ("123:local-token", -123)
    monkeypatch.setenv("BOT_TOKEN", "456:env-token")
    assert Settings.load(config).token == "456:env-token"



def test_existing_text_outbox_is_preserved(tmp_path):
    path = tmp_path / "old.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE outbox (
            match_id INTEGER, group_key TEXT, body TEXT, sent INTEGER,
            PRIMARY KEY (match_id, group_key)
        )""")
        db.execute("INSERT INTO outbox VALUES (123, '1', 'old notification', 0)")
    with closing(open_database(path)) as db:
        assert db.execute("SELECT body, sent, photo, caption FROM outbox").fetchone() == (
            "old notification", 0, None, None,
        )



def test_photo_rejection_logs_redacted_reason_and_sends_text(caplog):
    methods = []
    token = "123:secret-token"

    def respond(request):
        method = request.url.path.rsplit("/", 1)[-1]
        methods.append(method)
        if method == "sendPhoto":
            return httpx.Response(400, json={
                "ok": False, "description": f"Bad Request: invalid photo {token}",
            })
        return httpx.Response(200, json={"ok": True})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            assert await Telegram(client, token, -123).send("Match", b"PNG") == "текст"

    asyncio.run(scenario())
    assert methods == ["sendPhoto", "sendMessage"]
    assert "invalid photo" in caplog.text
    assert token not in caplog.text


def test_admin_menu_only_allows_configured_user_and_persists_players(tmp_path):
    import json

    from bot import AdminMenu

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
        return {"message": {
            "from": {"id": user},
            "chat": {"id": chat_id, "type": chat_type},
            "text": text,
        }}

    async def scenario():
        database = tmp_path / "bot.sqlite3"
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            dota, telegram = Stratz(client, "test-stratz-token"), Telegram(client, "fake", -100)
            with closing(open_database(database)) as db:
                monitor = Monitor(db, dota, telegram, {7: "Из конфига"})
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
                monitor = Monitor(db, dota, telegram, {7: "Из конфига"})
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
    from bot import AdminMenu

    replies = []

    class MockTelegram:
        async def request(self, method, *, json):
            assert method == "sendMessage"
            replies.append(json["text"])

    async def scenario():
        database = tmp_path / "bot.sqlite3"
        telegram = MockTelegram()
        with closing(open_database(database)) as db:
            monitor = Monitor(db, None, telegram, {}, interval=240)
            admin = AdminMenu(telegram, monitor, 123)

            async def command(text, sender=123):
                await admin.handle({"message": {
                    "from": {"id": sender},
                    "chat": {"id": sender, "type": "private"},
                    "text": text,
                }})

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
            assert Monitor(db, None, telegram, {}, interval=240).interval == 180

    asyncio.run(scenario())



def test_card_subtitle_and_player_label_with_missing_fields():
    match = {
        "match_id": 60, "radiant_win": False, "game_mode": 23, "lobby_type": 0,
        "players": [{**player(1, 0, None), "personaname": " ", "name": "Alias"}],
    }
    _, body, won, subtitle, cards, caption = next(
        notifications(match, {1: "Игрок"}, Catalogs({}, {}, {}))
    )
    assert not won
    assert subtitle.summary().startswith("Время начала неизвестно · Турбо")
    assert "60" not in subtitle.summary()
    assert cards[0].name == "Alias"
    assert cards[0].display_name == "Игрок"
    assert caption == "🔻 Поражение\n🎮 Alias  <b>Игрок</b>\n🕒 Время начала неизвестно"
    assert "600 GPM" in body



def test_pending_plain_caption_is_escaped_once(tmp_path):
    path = tmp_path / "old.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE outbox (
            match_id INTEGER, group_key TEXT, body TEXT, sent INTEGER,
            photo BLOB, caption TEXT, PRIMARY KEY (match_id, group_key)
        )""")
        db.execute("INSERT INTO outbox VALUES (123, '1', 'body', 0, NULL, 'A < B & C')")
    for _ in range(2):
        with closing(open_database(path)) as db:
            assert db.execute("SELECT caption FROM outbox").fetchone() == ("A &lt; B &amp; C",)


def test_steam_status_batches_accounts_and_keeps_intervals_separate(tmp_path):
    from bot import STEAM_ID_BASE, AdminMenu, SteamStatus

    requests = []
    replies = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"response": {"players": [
            {"steamid": str(STEAM_ID_BASE + 1), "gameid": "570"},
            {"steamid": str(STEAM_ID_BASE + 2), "gameid": "440"},
            {"steamid": str(STEAM_ID_BASE + 3), "communityvisibilitystate": 1},
        ]}})

    class MockTelegram:
        async def send(self, message):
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
                monitor = Monitor(db, None, telegram, players, interval=240)
                steam = SteamStatus(client, "test-key", monitor)
                admin = AdminMenu(telegram, monitor, 123, steam)

                async def command(text, sender=123):
                    await admin.handle({"message": {
                        "from": {"id": sender},
                        "chat": {"id": sender, "type": "private"},
                        "text": text,
                    }})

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
                monitor = Monitor(db, None, telegram, players)
                assert monitor.players == {2: "B", 3: "C"}
                assert SteamStatus(client, "test-key", monitor).interval == 1
                admin = AdminMenu(telegram, monitor, 123)
                await admin.handle({"message": {
                    "from": {"id": 123}, "chat": {"id": 123, "type": "private"},
                    "text": "/addplayer 1 Новое имя",
                }})
            with closing(open_database(path)) as db:
                assert Monitor(db, None, telegram, players).players[1] == "Новое имя"

    asyncio.run(scenario())
    assert len(requests) == 2
    assert requests[0].url.params["steamids"] == ",".join(str(STEAM_ID_BASE + i) for i in (1, 2, 3))
    assert requests[1].url.params["steamids"] == ",".join(str(STEAM_ID_BASE + i) for i in (2, 3))


def test_steam_group_notice_once_per_observed_session(tmp_path):
    import json

    from bot import STEAM_ID_BASE, SteamStatus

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
            telegram = Telegram(client, "fake", -123)
            with closing(open_database(path)) as db:
                steam = SteamStatus(client, "test-key", Monitor(db, None, telegram, {1: "Данек"}))
                await steam.refresh()
                assert not messages
                await steam.refresh()
                await steam.refresh()
                assert len(messages) == 1
            with closing(open_database(path)) as db:
                steam = SteamStatus(client, "test-key", Monitor(db, None, telegram, {1: "Данек"}))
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

    from bot import AdminMenu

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
            monitor = Monitor(db, None, telegram, {7: "Данек", 9: "Егорчик"})
            steam = SimpleNamespace(states={7: "🟢 В Dota 2", 9: "🔴"})
            menu = AdminMenu(telegram, monitor, 123, steam, status_chat_id=-100)
            public_menu = AdminMenu(telegram, monitor, None, steam, status_chat_id=-100)

            async def command(text, chat=-100, sender=456, handler=menu):
                await handler.handle({"message": {
                    "text": text, "from": {"id": sender},
                    "chat": {"id": chat, "type": "supergroup"},
                    "is_topic_message": True, "message_thread_id": 25,
                }})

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
            assert replies == [{
                "chat_id": -100, "message_thread_id": 25,
                "text": "Статус Steam\n\n🟢 Данек · В Dota 2\n🔴 Егорчик",
            }] * 2

    asyncio.run(scenario())


def test_card_includes_untracked_party_members_by_nickname_only():
    match = {
        "match_id": 60, "radiant_win": True, "game_mode": 23, "lobby_type": 0,
        "players": [
            {**player(1, 0, 7), "personaname": "Danya"},
            {**player(2, 1, 7), "personaname": "Sasha"},
            {**player(3, 2, 7), "personaname": "Guest"},
            {**player(4, 3, None), "personaname": "Random"},
            {**player(5, 128, 7), "personaname": "Enemy"},
        ],
    }
    [(key, body, won, subtitle, cards, caption)] = notifications(
        match, {1: "Данек", 2: "Саша"}, Catalogs({}, {}, {})
    )
    assert key == "match"
    assert won
    assert [(card.name, card.display_name, card.party_number) for card in cards] == [
        ("Danya", "Данек", 1), ("Sasha", "Саша", 1), ("Guest", None, 1),
        ("Random", None, None), ("Enemy", None, 2),
    ]
    assert "Guest" not in caption
    assert "Guest" not in body
    assert "Danya  <b>Данек</b>" in caption
    assert "Sasha  <b>Саша</b>" in caption


@pytest.mark.parametrize(("party", "manual", "numbers"), [
    (0, False, [1, 1, 1, 1, 1, 2]),
    (None, True, [1, 1, 1, 1, 1, None]),
    (None, False, [None] * 6),
])
def test_stratz_party_zero_and_solo_are_distinct(tmp_path, monkeypatch, party, manual, numbers):
    import bot

    rendered = []
    match_id = 8526162623
    players = {1: "Данек", 2: "Никитос"}
    role_data = [
        {"position": "POSITION_1", "role": "CORE", "lane": "MID_LANE"},
        {"position": "UNKNOWN", "role": "CORE", "lane": "MID_LANE"},
        {"role": 0, "lane": 3},
        {"position": "UNKNOWN", "role": "UNKNOWN", "roleBasic": "LIGHT_SUPPORT"},
        {"position": "POSITION_5"},
    ]

    def respond(request):
        body = json.loads(request.content)
        assert "party_id: partyId" in body["query"]
        assert "duration_seconds: durationSeconds" in body["query"]
        assert "position role roleBasic lane networth" in body["query"]
        assert body["variables"]["id"] == match_id
        return httpx.Response(200, json={"data": {"match": {
            "match_id": match_id, "radiant_win": True, "duration_seconds": 2254,
            "players": [
                {
                    **player(index + 1, index, party),
                    "isRadiant": True,
                    "steamAccount": {"name": f"Nick{index + 1}", "seasonRank": 34 + index},
                    **role_data[index],
                    "networth": 25340 + index * 500,
                }
                for index in range(5)
            ] + [{**player(9, 5, party), "isRadiant": False}],
        }}})

    async def render(client, won, subtitle, cards):
        rendered.append((subtitle, cards))
        return b"photo"

    monkeypatch.setattr(bot, "render_card", render)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with closing(open_database(tmp_path / "party.sqlite3")) as db:
                monitor = Monitor(db, Stratz(client, "test-stratz-token"), None, players)
                monitor.catalogs = Catalogs({}, {}, {})
                await monitor.prepare(match_id, replay=manual, full_party=manual)
                [(caption,)] = db.execute("SELECT caption FROM outbox").fetchall()
                assert "Данек" in caption and "Никитос" in caption
                assert "Nick3" not in caption

    asyncio.run(scenario())
    [(subtitle, cards)] = rendered
    assert subtitle.duration == "37:34"
    assert [card.role for card in cards[:5]] == [
        "Керри", "Мидер", "Офлейнер",
        "Саппорт", "Хард-саппорт",
    ]
    assert cards[-1].role == "Роль неизвестна"
    assert [card.networth for card in cards] == [25340, 25840, 26340, 26840, 27340, None]
    assert [card.party_number for card in cards] == numbers
    assert [card.season_rank for card in cards] == [34, 35, 36, 37, 38, None]
    assert [card.name for card in cards[2:5]] == ["Nick3", "Nick4", "Nick5"]



@pytest.mark.parametrize(("rank", "label"), [
    (34, "Рыцарь 4"), (62, "Властелин 2"), (80, "Титан"),
    (None, "Звание неизвестно"), (0, "Звание неизвестно"),
])
def test_rank_badge_uses_individual_season_tier(rank, label):
    from cards import rank_badge

    assert rank_badge(rank)[0] == label


def test_rank_medals_combine_original_tier_and_star_assets():
    from cards import rank_medal

    herald = rank_medal(11)
    knight_one = rank_medal(31)
    knight_four = rank_medal(34)
    assert all(medal is not None and medal.mode == "RGBA"
               for medal in (herald, knight_one, knight_four, rank_medal(80), rank_medal(None)))
    assert knight_one.tobytes() != knight_four.tobytes()
    assert herald.tobytes() != knight_one.tobytes()
    assert knight_four.getchannel("A").getextrema() == (0, 255)


def test_telegram_retries_only_failures_to_establish_connection(monkeypatch, caplog):
    from bot import ApiError

    delays = []
    attempts = []
    failures = [httpx.ConnectError, httpx.ConnectTimeout, None, httpx.ReadTimeout]

    async def skip_sleep(seconds):
        delays.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", skip_sleep)

    def respond(request):
        attempts.append(request.url.path.rsplit("/", 1)[-1])
        failure = failures.pop(0)
        if failure is not None:
            raise failure("connection to the Telegram API", request=request)
        return httpx.Response(200, json={"ok": True})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            telegram = Telegram(client, "123:test-token", -123)
            assert await telegram.send("Match", b"picture") == "карточка"
            with pytest.raises(ApiError, match="ReadTimeout"):
                await telegram.send("Match", b"picture")

    asyncio.run(scenario())
    assert attempts == ["sendPhoto"] * 4
    assert delays == [1, 3]
    assert "123:test-token" not in caplog.text


def test_outbox_retries_without_polling_stratz_and_respects_telegram_limit(tmp_path, monkeypatch):
    from contextlib import suppress

    delays = []
    attempts = []

    async def scenario():
        sent = asyncio.Event()

        async def record_delay(seconds):
            delays.append(seconds)
            assert db.execute("SELECT sent FROM outbox").fetchone() == (0,)

        def respond(request):
            assert request.url.host == "api.telegram.org"
            assert request.url.path.endswith("/sendPhoto")
            attempts.append(request)
            if len(attempts) == 1:
                raise httpx.ConnectError("unavailable", request=request)
            if len(attempts) == 2:
                return httpx.Response(429, json={
                    "ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 25},
                })
            sent.set()
            return httpx.Response(200, json={"ok": True})

        monkeypatch.setattr(asyncio, "sleep", record_delay)
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with closing(open_database(tmp_path / "outbox.sqlite3")) as db:
                with db:
                    db.execute("INSERT INTO outbox (match_id, group_key, body, photo) VALUES (42, 'match', 'Match', ?)",
                               (b"png",))
                monitor = Monitor(db, None, Telegram(client, "test-token", -123), {})
                worker = asyncio.create_task(monitor.poll_outbox())
                try:
                    await asyncio.wait_for(sent.wait(), timeout=1)
                    assert db.execute("SELECT sent FROM outbox").fetchone() == (1,)
                finally:
                    worker.cancel()
                    with suppress(asyncio.CancelledError):
                        await worker

    asyncio.run(scenario())
    assert len(attempts) == 3
    assert delays == [15, 25]


@pytest.mark.parametrize(("argument", "tracked", "expected_name"), [
    ("дАНЕК", {7: "Данек"}, "Данек"),
    ("другой   игрок", {7: "Другой игрок"}, "Другой игрок"),
    ("7", {7: "Другой игрок"}, "Другой игрок"),
    ("76561197960265735", {}, "Steam ID 7"),
])
def test_group_info_sends_one_photo_with_twenty_recent_matches(
    tmp_path, monkeypatch, argument, tracked, expected_name,
):
    from bot import AdminMenu, render_history

    requests = []
    matches = [
        {
            "id": index, "duration": 2459, "game_mode": "TURBO", "start_time": 1760473860,
            "radiant_win": False,
            "players": [{
                "account_id": 7, "isRadiant": False, "kills": 6, "deaths": 2, "assists": 23,
                "imp": 0, "position": "POSITION_2",
                "hero": {"name": "npc_dota_hero_weaver", "displayName": "Weaver"},
            }] if index != 21 else None,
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

    monkeypatch.setattr("bot.render_history", inspect_render)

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
                telegram = Telegram(client, "test", -100)
                monitor = Monitor(db, Stratz(client, "test"), telegram, tracked)
                menu = AdminMenu(telegram, monitor, None, status_chat_id=-100)
                message = {
                    "text": f"/info   {argument}", "chat": {"id": -999, "type": "supergroup"},
                    "is_topic_message": True, "message_thread_id": 25,
                }
                await menu.handle({"message": message})
                assert requests == []
                message["chat"]["id"] = -100
                await menu.handle({"message": message})
                assert requests == [
                    "/graphql", "/apps/dota2/images/dota_react/heroes/weaver.png", "/bottest/sendPhoto",
                ]
                assert db.execute("SELECT COUNT(*) FROM outbox").fetchone() == (0,)

    asyncio.run(scenario())


def test_group_stratz_links_tracked_names_in_the_same_topic(tmp_path):
    from bot import AdminMenu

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
            monitor = Monitor(db, None, telegram, {7: "Данек & Ко", 9: "Егорчик"})
            menu = AdminMenu(telegram, monitor, None, status_chat_id=-100)
            message = {
                "text": "/stratz@DotaBot", "chat": {"id": -999, "type": "supergroup"},
                "is_topic_message": True, "message_thread_id": 25,
            }
            await menu.handle({"message": message})
            assert not replies
            message["chat"]["id"] = -100
            await menu.handle({"message": message})
            assert replies == [{
                "chat_id": -100, "message_thread_id": 25, "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True},
                "text": '<a href="https://stratz.com/players/7">Данек &amp; Ко</a>\n'
                        '<a href="https://stratz.com/players/9">Егорчик</a>',
            }]

    asyncio.run(scenario())


@pytest.mark.parametrize(("results", "accent"), [
    ([True, False, False], (255, 118, 138)),
    ([True, False, None], (120, 219, 195)),
    ([True, True, False], (120, 219, 195)),
])
def test_history_card_accent_uses_win_rate(results, accent):
    from cards import HistoryRow, render_history

    rows = [
        HistoryRow("Weaver", None, "Мидер", won, "1 / 2 / 3", 0, "Рейтинг", "37:58", "13.10.2025 23:31")
        for won in results
    ]
    photo = asyncio.run(render_history(None, "Данек", rows))
    with Image.open(io.BytesIO(photo)) as image:
        assert image.getpixel((512, 2)) == accent


def test_recent_matches_skips_event_pages_and_fills_twenty():
    dota = Stratz(None, "test")
    pages = [
        [{"id": i, "lobby_type": "EVENT"} for i in range(60, 40, -1)],
        [{"id": i, "game_mode": "TURBO" if i != 33 else "MUTATION"}
         for i in range(40, 20, -1)],
        [{"id": i, "lobby_type": "RANKED"} for i in range(20, 0, -1)],
    ]

    expected = iter([{"take": 20}, {"take": 20, "before": 41}, {"take": 20, "before": 21}])

    async def query(query, id, page):
        assert page == next(expected)
        return {"player": {"matches": pages.pop(0)}}

    dota.query = query
    matches = asyncio.run(dota.recent_matches(7))
    assert [m["id"] for m in matches] == [i for i in range(40, 19, -1) if i != 33]


def test_short_event_only_history_is_empty():
    dota = Stratz(None, "test")

    async def query(query, id, page):
        assert page == {"take": 20}
        return {"player": {"matches": [{"id": 8, "game_mode": 19}]}}

    dota.query = query
    assert asyncio.run(dota.recent_matches(7)) == []


def test_auto_event_is_processed_without_notification(tmp_path):
    async def match(match_id):
        return {"match_id": match_id, "lobby_type": "EVENT"}

    with closing(open_database(tmp_path / "events.sqlite3")) as db:
        dota = Stratz(None, "test")
        dota.match = match
        monitor = Monitor(db, dota, None, {7: "Player"})
        db.execute("INSERT INTO matches (match_id) VALUES (42)")
        asyncio.run(monitor.prepare(42))
        assert db.execute("SELECT processed FROM matches WHERE match_id = 42").fetchone() == (1,)
        assert not db.execute("SELECT * FROM outbox").fetchall()
        assert not monitor.outbox_ready.is_set()


def test_recent_matches_counts_raw_page_before_deduplication():
    dota = Stratz(None, "test")

    async def query(query, id, page):
        if "before" in page:
            assert page["before"] == 2
            return {"player": {"matches": [{"id": 1}]}}
        matches = [{"id": i} for i in range(20, 1, -1)] + [{"id": 2}]
        return {"player": {"matches": matches}}

    dota.query = query
    matches = asyncio.run(dota.recent_matches(7))
    assert [m["id"] for m in matches] == list(range(20, 0, -1))


def test_card_role_rows_keep_both_sides_aligned():
    from cards import ROLE_ORDER, PlayerCard, team_rows

    def card(role, side):
        return PlayerCard(role, "Hero", None, None, "", (), side, role=role)

    for side, order in [(True, [3, 0, 4, 2, 1]), (False, [1, 4, 0, 3, 2])]:
        rows = team_rows([card(ROLE_ORDER[i], side) for i in order])
        assert [p.role for p in rows] == list(ROLE_ORDER)
    partial = [card("Мидер", True), card("Хард-саппорт", True)]
    assert team_rows(partial) == [None, partial[0], None, None, partial[1]]
    extra = [card("Мидер", True), card("Кор", True)]
    assert team_rows(partial + extra) == [extra[0], partial[0], extra[1], None, partial[1]]


@pytest.mark.parametrize("checkpoint", [None, 0, 15])
def test_first_poll_takes_only_latest_non_event(tmp_path, checkpoint):
    pages = []

    def respond(request):
        page = json.loads(request.content)["variables"]["page"]
        pages.append(page)
        before = page.get("before", 4002)
        matches = [{"id": i, "game_mode": "EVENT" if i == 4001 else "TURBO"}
                   for i in range(before - 1, max(0, before - 1 - page["take"]), -1)]
        return httpx.Response(200, json={"data": {"player": {"matches": matches}}})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with closing(open_database(tmp_path / "history.sqlite3")) as db:
                if checkpoint is not None:
                    db.execute("INSERT INTO checkpoints VALUES (7, ?)", (checkpoint,))
                monitor = Monitor(db, Stratz(client, "test"), None, {7: "Player"})
                await monitor.discover(7)
                assert pages == [{"take": 1}, {"take": PAGE_SIZE, "before": 4001}]
                assert db.execute("SELECT match_id FROM matches").fetchall() == [(4000,)]
                assert db.execute("SELECT match_id FROM checkpoints").fetchone() == (4000,)

    asyncio.run(scenario())


def test_legacy_flood_is_held_before_processing_or_delivery(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with closing(open_database(path)) as db, db:
        db.execute("PRAGMA user_version = 1")
        db.execute("INSERT INTO checkpoints VALUES (7, 4000)")
        db.executemany("INSERT INTO matches VALUES (?, ?)", [(i, i <= 2 or i == 4000) for i in range(1, 4001)])
        db.executemany("INSERT INTO outbox (match_id, group_key, body) VALUES (?, 'match', ?)",
                       [(1, "old"), (2, "old"), (4000, "latest")])

    class Chat:
        chat_id = 1

        async def send(self, body, *args, **kwargs):
            assert body == "latest"

    with closing(open_database(path)) as db:
        monitor = Monitor(db, None, Chat(), {})
        asyncio.run(monitor.cycle())
        asyncio.run(monitor.deliver())
        assert db.execute("SELECT count(*) FROM held_matches").fetchone() == (3999,)
        assert db.execute("SELECT match_id FROM outbox WHERE sent = 1").fetchall() == [(4000,)]


def test_startup_keeps_only_latest_across_players_and_both_queues(tmp_path):
    class Dota:
        async def history(self, account, cursor):
            return [account + 100] if cursor is None else []

    path = tmp_path / "small.sqlite3"
    with closing(open_database(path)) as db:
        db.execute("PRAGMA user_version = 2")
        db.executemany("INSERT INTO outbox (match_id, group_key, body) VALUES (?, 'match', 'old')",
                       [(97,), (99,)])
        db.execute("INSERT INTO matches VALUES (100, 0)")
        monitor = Monitor(db, Dota(), None, {1: "A", 2: "B"})
        monitor.catalogs = object()
        prepared = []

        async def prepare(mid):
            prepared.append(mid)
            db.execute("UPDATE matches SET processed = 1 WHERE match_id = ?", (mid,))
            db.execute("INSERT INTO outbox (match_id, group_key, body) VALUES (?, 'match', 'new')", (mid,))
            return True

        monitor.prepare = prepare
        asyncio.run(monitor.cycle())
        assert prepared == [102]
        assert db.execute("SELECT match_id FROM held_matches ORDER BY match_id").fetchall() == [
            (97,), (99,), (100,), (101,),
        ]
        db.executemany("INSERT INTO matches VALUES (?, 0)", [(103,), (104,)])
        asyncio.run(monitor.cycle())
        assert prepared == [102, 103, 104]
        db.commit()

    with closing(open_database(path)) as db:
        monitor = Monitor(db, None, None, {})
        asyncio.run(monitor.cycle())
        assert db.execute("SELECT match_id FROM outbox EXCEPT SELECT match_id FROM held_matches").fetchall() == [(104,)]


def test_startup_skips_event_before_latest_ready_card(tmp_path):
    class Dota:
        async def match(self, mid):
            assert mid == 33
            return {"match_id": mid, "game_mode": "EVENT"}

    sent = []

    class Chat:
        chat_id = 1

        async def send(self, body, *args, **kwargs):
            sent.append(body)

    with closing(open_database(tmp_path / "event.sqlite3")) as db:
        db.execute("INSERT INTO matches VALUES (33, 0)")
        db.executemany("INSERT INTO outbox (match_id, group_key, body) VALUES (?, 'match', ?)",
                       [(31, "old"), (32, "latest")])
        monitor = Monitor(db, Dota(), Chat(), {})
        monitor.catalogs = object()
        asyncio.run(monitor.cycle())
        asyncio.run(monitor.deliver())
        assert sent == ["latest"]


def test_rank_transitions_survive_restart_and_failed_delivery(tmp_path):
    from bot import ApiError

    ranks = iter([None, 0, 62, 62, 63, 63, 63, None, 60, 55, 80, 81])
    attempts = []

    async def query(document, **variables):
        assert "steamAccount { seasonRank }" in document
        assert variables == {"id": 7}
        return {"player": {"steamAccount": {"seasonRank": next(ranks)}}}

    class Chat:
        async def send(self, message):
            attempts.append(message)
            if len(attempts) == 1:
                raise ApiError("Telegram unavailable")

    async def scenario():
        dota = Stratz(None, "test")
        dota.query = query
        path = tmp_path / "ranks.sqlite3"
        with closing(open_database(path)) as db:
            monitor = Monitor(db, dota, Chat(), {7: "Данек"})
            for _ in range(4):
                await monitor.check_ranks()
            assert not attempts
            await monitor.check_ranks()
            assert db.execute("SELECT rank FROM player_ranks").fetchone() == (62,)
        with closing(open_database(path)) as db:
            monitor = Monitor(db, dota, Chat(), {7: "Данек"})
            for _ in range(7):
                await monitor.check_ranks()
            assert db.execute("SELECT rank FROM player_ranks").fetchone() == (80,)

    asyncio.run(scenario())
    assert len(attempts) == 4
    assert attempts[0] == attempts[1] == "📈 Повышение звания · Данек\nВластелин 2 → Властелин 3"
    assert attempts[2] == "📉 Понижение звания · Данек\nВластелин 3 → Легенда 5"
    assert attempts[3].endswith("Легенда 5 → Титан")


def test_today_includes_midnight_and_more_than_twenty_games():
    dota = Stratz(None, "test")
    pages = []
    midnight = 1767214800

    async def query(document, id, page):
        pages.append(page)
        if "before" not in page:
            rows = [{"id": i, "start_time": midnight + i, "game_mode": "TURBO"} for i in range(24, 4, -1)]
        else:
            rows = [
                {"id": 4, "start_time": midnight + 3, "lobby_type": "EVENT"},
                {"id": 3, "start_time": midnight + 2, "lobby_type": "RANKED"},
                {"id": 2, "start_time": midnight},
                {"id": 1, "start_time": midnight - 1},
            ]
        return {"player": {"matches": rows}}

    dota.query = query
    matches = asyncio.run(dota.recent_matches(7, since=midnight))
    assert [m["id"] for m in matches] == list(range(24, 4, -1)) + [3, 2]
    assert pages == [{"take": 20}, {"take": 20, "before": 5}]


@pytest.mark.parametrize("command", ["/rank", "/today"])
def test_group_report_photo_and_permissions(tmp_path, monkeypatch, command):
    import bot

    class Dota:
        async def current_rank(self, account):
            return {1: None, 2: 35, 3: 61}[account]

        async def recent_matches(self, account, *, since):
            assert (since + 3 * 3600) % 86400 == 0
            if account == 1:
                raise bot.ApiError("Private")
            if account == 2:
                return []
            return [
                {"start_time": since, "players": [{"account_id": 3, "isVictory": True}]},
                {"start_time": since, "players": [{"account_id": 3, "isRadiant": True}], "radiant_win": False},
            ]

    photos = []
    original = bot.render_report

    def inspect(rows, **kwargs):
        assert rows == ([("C", 61), ("B", 35), ("A", None)] if command == "/rank"
                        else [("C", (2, 1, 1)), ("B", (0, 0, 0)), ("A", None)])
        return original(rows, **kwargs)

    monkeypatch.setattr(bot, "render_report", inspect)

    class Chat:
        async def request(self, method, data, files):
            assert method == "sendPhoto"
            with Image.open(io.BytesIO(files["photo"][1])) as photo:
                photo.verify()
            photos.append(data)

    async def scenario():
        with closing(open_database(tmp_path / "reports.sqlite3")) as db:
            chat = Chat()
            monitor = Monitor(db, Dota(), chat, {1: "A", 2: "B", 3: "C"})
            menu = bot.AdminMenu(chat, monitor, 9, status_chat_id=-100)
            message = {"text": command, "chat": {"type": "supergroup", "id": -200},
                       "is_topic_message": True, "message_thread_id": 11}
            await menu.handle({"message": message})
            assert not photos
            message["chat"]["id"] = -100
            await menu.handle({"message": message})
            await menu.handle({"message": {"text": command, "chat": {"type": "private", "id": 9},
                                           "from": {"id": 9}}})
            assert photos == [{"chat_id": -100, "message_thread_id": 11}, {"chat_id": 9}]
            assert not db.execute("SELECT * FROM checkpoints").fetchall()

    asyncio.run(scenario())


def test_chat_management_is_private_and_persistent(tmp_path):
    from bot import AdminMenu, ApiError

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
            monitor = Monitor(db, None, Chat(), {})
            menu = AdminMenu(monitor.telegram, monitor, 7, status_chat_id=-100)
            await menu.handle(update("/addchat -200", user=8))
            await menu.handle(update("/addchat -200", group=-100))
            assert not replies and not lookups
            for value in ["123", "-100", "-404", "-200", "-200"]:
                await menu.handle(update("/addchat " + value))
            assert lookups == [-404, -200]
            assert monitor.extra_chats() == {-200: "Friends"}
            await menu.handle(update("/chats"))
            assert "Friends" in replies[-1]["text"] and "-100" in replies[-1]["text"]
        with closing(open_database(path)) as db:
            monitor = Monitor(db, None, Chat(), {})
            menu = AdminMenu(monitor.telegram, monitor, 7, status_chat_id=-100)
            await menu.handle(update("/rank", group=-200))
            assert replies[-1]["chat_id"] == -200
            await menu.handle(update("/removechat -200", group=-200))
            assert monitor.extra_chats() == {-200: "Friends"}
            await menu.handle(update("/removechat -200"))
            assert not monitor.extra_chats()
            count = len(replies)
            await menu.handle(update("/rank", group=-200))
            assert len(replies) == count

    asyncio.run(scenario())


def test_multichat_retry_after_restart_only_sends_missing_photo(tmp_path):
    calls = []

    def respond(request):
        assert request.url.path.endswith("/sendPhoto")
        assert b"photo-bytes" in request.content
        target = -200 if b"\r\n-200\r\n" in request.content else -100
        calls.append(target)
        if calls == [-100, -200]:
            return httpx.Response(503)
        return httpx.Response(200, json={"ok": True})

    async def scenario():
        path = tmp_path / "photos.sqlite3"
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            telegram = Telegram(client, "test", -100)
            with closing(open_database(path)) as db, db:
                db.execute("INSERT INTO extra_chats VALUES (-200, 'Friends')")
                db.execute("INSERT INTO outbox (match_id, group_key, body, photo) VALUES (9, 'match', 'GG', ?)",
                           (b"photo-bytes",))
                assert await Monitor(db, None, telegram, {}).deliver() == 15
            with closing(open_database(path)) as db:
                assert await Monitor(db, None, telegram, {}).deliver() is None
                assert calls == [-100, -200, -200]
                assert db.execute("SELECT sent, photo FROM outbox").fetchone() == (1, None)
                assert not db.execute("SELECT * FROM delivery_receipts").fetchall()

    asyncio.run(scenario())


def test_rank_and_steam_alerts_reach_extra_chat(tmp_path):
    from bot import SteamStatus
    calls = []

    class Dota:
        async def current_rank(self, account):
            return 52

    def respond(request):
        data = json.loads(request.content)
        calls.append((data["chat_id"], data["text"]))
        return httpx.Response(200, json={"ok": True})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with closing(open_database(tmp_path / "alerts.sqlite3")) as db:
                db.execute("INSERT INTO extra_chats VALUES (-200, 'Friends')")
                db.execute("INSERT INTO player_ranks VALUES (7, 51)")
                monitor = Monitor(db, Dota(), Telegram(client, "test", -100), {7: "Name"})
                await monitor.check_ranks()
                await SteamStatus(client, "test", monitor).notify_sessions({7: True})
        assert [chat for chat, text in calls] == [-100, -200, -100, -200]
        assert "Повышение" in calls[1][1] and "запустил" in calls[3][1]

    asyncio.run(scenario())
