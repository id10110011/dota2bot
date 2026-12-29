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
    PAGE_SIZE, Catalogs, Monitor, SteamDota, Telegram, match_type, notifications,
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
        assert request.url.host == "api.steampowered.com"
        assert request.url.path == "/IDOTA2Match_570/GetMatchHistory/v1/"
        page = request.url.params
        assert page["key"] == "test-key" and page["account_id"] == "1"
        before = int(page["start_at_match_id"]) if "start_at_match_id" in page else None
        cursors.append(before)
        batch = [i for i in ids if before is None or i <= before][:int(page["matches_requested"])]
        return httpx.Response(200, json={"result": {"status": 1, "matches": [
            {"match_id": mid} for mid in batch
        ]}})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            assert await SteamDota(client, "test-key").history(1, 3) == ids[:-3]

    asyncio.run(scenario())
    assert cursors == [None, ids[PAGE_SIZE], ids[2 * PAGE_SIZE]]


@pytest.mark.parametrize("party", [0, None])
def test_group_notification_survives_telegram_failure_and_restart(tmp_path, party):
    match_ids = []
    fetches = Counter()
    telegram_calls = []
    photo = io.BytesIO()
    Image.new("RGB", (240, 120), "#135cb5").save(photo, "PNG")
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
        if "GetMatchHistory" in path:
            take = int(request.url.params["matches_requested"])
            return httpx.Response(200, json={"result": {"matches": [
                {"match_id": mid} for mid in match_ids[:take]
            ]}})
        if "GetPlayerSummaries" in path:
            assert "76561197960265729" not in request.url.params["steamids"].split(",")
            return httpx.Response(200, json={"response": {"players": []}})
        assert "GetMatchDetails" in path
        assert request.url.params["match_id"] == "11"
        fetches["match 11"] += 1
        return httpx.Response(200, json={"result": {
            "match_id": 11, "radiant_win": True, "game_mode": "TURBO", "lobby_type": "UNRANKED",
            "start_time": 1704060000,
            "players": [
                {**player(1, 0, party), "isRadiant": True, "persona_name": "Danya <mid>&"},
                {**player(2, 1, party, 450), "isRadiant": True},
                {**player(3, 2, party), "isRadiant": True},
                *({**player(slot + 1, slot, None), "isRadiant": True} for slot in (3, 4)),
                *({**player(slot + 1, slot + 123, party if slot < 7 else None), "isRadiant": False}
                  for slot in range(5, 10)),
            ],
        }})

    async def scenario():
        players = {1: "Данек", 2: "Саша"}
        database = tmp_path / "bot.sqlite3"
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            dota, telegram = SteamDota(client, "test-key"), Telegram(client, "fake", -123)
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
        assert request.url.params["account_id"] == "456"
        histories.append(request.url)
        return httpx.Response(200, json={"result": {"matches": []}})

    def update(text, user=123, chat_id=123, chat_type="private"):
        return {"message": {
            "from": {"id": user},
            "chat": {"id": chat_id, "type": chat_type},
            "text": text,
        }}

    async def scenario():
        database = tmp_path / "bot.sqlite3"
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            dota, telegram = SteamDota(client, "test-key"), Telegram(client, "fake", -100)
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
def test_steam_party_zero_and_solo_are_distinct(tmp_path, monkeypatch, party, manual, numbers):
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
        if "GetPlayerSummaries" in request.url.path:
            assert request.url.params["steamids"] == str(76561197960265728 + 9)
            return httpx.Response(200, json={"response": {"players": [
                {"steamid": request.url.params["steamids"], "personaname": "Enemy"}
            ]}})
        assert request.url.path == "/IDOTA2Match_570/GetMatchDetails/v1/"
        assert request.url.params["match_id"] == str(match_id)
        assert request.url.params["include_persona_names"] == "1"
        return httpx.Response(200, json={"result": {
            "match_id": match_id, "radiant_win": True, "duration": 2254,
            "players": [
                {
                    **player(index + 1, index, party),
                    "isRadiant": True,
                    "persona_name": f"Nick{index + 1}", "season_rank": 34 + index,
                    **role_data[index],
                    "networth": 25340 + index * 500,
                }
                for index in range(5)
            ] + [{**player(9, 128, party), "isRadiant": False}],
        }})

    async def render(client, won, subtitle, cards):
        rendered.append((subtitle, cards))
        return b"photo"

    monkeypatch.setattr(bot, "render_card", render)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with closing(open_database(tmp_path / "party.sqlite3")) as db:
                monitor = Monitor(db, SteamDota(client, "test-key"), None, players)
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
    assert cards[-1].name == "Enemy"
    assert cards[-1].role == ""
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


def test_outbox_retries_without_polling_steam_and_respects_telegram_limit(tmp_path, monkeypatch):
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
                "account_id": 7, "player_slot": 128, "hero_id": 63, "kills": 6, "deaths": 2, "assists": 23,
                "gold_per_min": 555, "position": "POSITION_2",
                "hero": {"name": "npc_dota_hero_weaver", "displayName": "Weaver"},
            }] if index != 21 else [{"account_id": 8}],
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
        assert rows[0].gpm == 555
        assert rows[1].won is None
        assert rows[1].role == ""
        photo = await render_history(client, name, rows)
        with Image.open(io.BytesIO(photo)) as image:
            assert image.height >= 20 * 68
            assert image.getpixel((100, 155)) == (120, 219, 195)
        return photo

    monkeypatch.setattr("bot.render_history", inspect_render)

    def transport(request):
        requests.append(request.url.path)
        if request.url.path.endswith("/GetMatchHistory/v1/"):
            assert request.url.params["account_id"] == "7"
            assert request.url.params["matches_requested"] == "20"
            return httpx.Response(200, json={"result": {"matches": [
                {"match_id": mid, "match_seq_num": 9000 + mid} for mid in range(22, 2, -1)
            ]}})
        if "GetMatchHistoryBySequenceNum" in request.url.path:
            mid = int(request.url.params["start_at_match_seq_num"]) - 9000
            return httpx.Response(200, json={"result": {"matches": [{**matches[mid - 1], "match_id": mid}]}})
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
                monitor = Monitor(db, SteamDota(client, "test"), telegram, tracked)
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
                    "/IDOTA2Match_570/GetMatchHistory/v1/",
                    *(["/IDOTA2Match_570/GetMatchHistoryBySequenceNum/v1/"] * 20),
                    "/apps/dota2/images/dota_react/heroes/weaver.png", "/bottest/sendPhoto",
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


def mock_steam_pages(dota, pages, expected):
    details = {row["id"]: row for page in pages for row in page}

    async def request(method, **params):
        if method == "GetMatchDetails":
            mid = params["match_id"]
            return {**details[mid], "match_id": mid, "radiant_win": True, "players": [{}]}
        assert params.get("start_at_match_id") == next(expected)
        return {"matches": [{"match_id": row["id"]} for row in pages.pop(0)]}

    dota.request = request


def test_recent_matches_skips_event_pages_and_fills_twenty():
    dota = SteamDota(None, "test")
    pages = [
        [{"id": i, "lobby_type": "EVENT"} for i in range(60, 40, -1)],
        [{"id": i, "game_mode": "TURBO" if i != 33 else "MUTATION"}
         for i in range(40, 20, -1)],
        [{"id": i, "lobby_type": "RANKED"} for i in range(20, 0, -1)],
    ]

    expected = iter([None, 40, 20])
    mock_steam_pages(dota, pages, expected)
    matches = asyncio.run(dota.recent_matches(7))
    assert [m["id"] for m in matches] == [i for i in range(40, 19, -1) if i != 33]


def test_short_event_only_history_is_empty():
    dota = SteamDota(None, "test")

    mock_steam_pages(dota, [[{"id": 8, "game_mode": 19}]], iter([None]))
    assert asyncio.run(dota.recent_matches(7)) == []


def test_auto_event_is_processed_without_notification(tmp_path):
    async def match(match_id):
        return {"match_id": match_id, "lobby_type": "EVENT"}

    with closing(open_database(tmp_path / "events.sqlite3")) as db:
        dota = SteamDota(None, "test")
        dota.match = match
        monitor = Monitor(db, dota, None, {7: "Player"})
        db.execute("INSERT INTO matches (match_id) VALUES (42)")
        asyncio.run(monitor.prepare(42))
        assert db.execute("SELECT processed FROM matches WHERE match_id = 42").fetchone() == (1,)
        assert not db.execute("SELECT * FROM outbox").fetchall()
        assert not monitor.outbox_ready.is_set()


def test_recent_matches_counts_raw_page_before_deduplication():
    dota = SteamDota(None, "test")

    page = [{"id": i} for i in range(20, 1, -1)] + [{"id": 2}]
    mock_steam_pages(dota, [page, [{"id": 1}]], iter([None, 1]))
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
        params = request.url.params
        if "GetMatchDetails" in request.url.path:
            mid = int(params["match_id"])
            return httpx.Response(200, json={"result": {
                "match_id": mid, "game_mode": 19 if mid == 4001 else 23,
                "radiant_win": True, "players": [{"account_id": 7, "player_slot": 0}],
            }})
        take = int(params["matches_requested"])
        start = int(params.get("start_at_match_id", 4001))
        pages.append((take, start))
        return httpx.Response(200, json={"result": {"matches": [
            {"match_id": mid} for mid in range(start, start - take, -1)
        ]}})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with closing(open_database(tmp_path / "history.sqlite3")) as db:
                if checkpoint is not None:
                    db.execute("INSERT INTO checkpoints VALUES (7, ?)", (checkpoint,))
                monitor = Monitor(db, SteamDota(client, "test"), None, {7: "Player"})
                await monitor.discover(7)
                assert pages == [(1, 4001), (PAGE_SIZE, 4000)]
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


@pytest.mark.parametrize(("http_status", "result", "message"), [
    (200, {"status": 15}, "закрыл историю"),
    (403, {}, "HTTP 403"),
    (429, {}, "HTTP 429"),
    (200, {"status": 1, "matches": [{"match_id": 0}]}, "некорректная история"),
])
def test_steam_errors_keep_checkpoint_and_hide_key(tmp_path, http_status, result, message):
    from bot import ApiError

    def respond(request):
        return httpx.Response(http_status, json={"result": result})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with closing(open_database(tmp_path / "steam.sqlite3")) as db:
                db.execute("INSERT INTO checkpoints VALUES (7, 42)")
                monitor = Monitor(db, SteamDota(client, "secret-key"), None, {7: "Name"})
                with pytest.raises(ApiError, match=message) as error:
                    await monitor.discover(7)
                assert "secret-key" not in str(error.value)
                assert db.execute("SELECT match_id FROM checkpoints").fetchall() == [(42,)]
                assert not db.execute("SELECT * FROM matches").fetchall()

    asyncio.run(scenario())


def test_check_steam_cli_without_telegram_or_database(tmp_path, monkeypatch, capsys):
    import bot

    calls = []

    def respond(request):
        assert request.method == "GET"
        assert request.url.host == "api.steampowered.com"
        assert request.url.params["key"] == "test-key"
        calls.append(request.url.path)
        if request.url.path.endswith("/GetMatchHistory/v1/"):
            assert request.url.params["account_id"] == "7"
            return httpx.Response(200, json={"result": {
                "status": 1, "results_remaining": 0, "matches": [{"match_id": 8526162623}],
            }})
        return httpx.Response(200, json={"result": {
            "match_id": 8526162623, "radiant_win": False, "game_mode": 23, "duration": 1204,
            "players": [{"account_id": 7, "player_slot": 129, "kills": 6, "deaths": 2, "assists": 13}],
        }})

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("STEAM_API_KEY", "test-key")
    monkeypatch.setattr("sys.argv", ["bot.py", "--check-steam", "7"])
    bot.main()
    assert calls == ["/IDOTA2Match_570/GetMatchHistory/v1/", "/IDOTA2Match_570/GetMatchDetails/v1/"]
    assert capsys.readouterr().out.strip() == "Матч 8526162623 · Победа · Турбо · 20:04 · K/D/A 6 / 2 / 13"
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("fallback_id", [501, 502])
def test_steam_sequence_first_checks_match_id(monkeypatch, fallback_id):
    from bot import ApiError

    calls = []

    async def sleep(delay):
        assert delay > 0

    monkeypatch.setattr(asyncio, "sleep", sleep)

    def respond(request):
        method = request.url.path.split("/")[-3]
        params = request.url.params
        calls.append(method)
        if method == "GetMatchHistory":
            return httpx.Response(200, json={"result": {"matches": [
                {"match_id": 501, "match_seq_num": 9100000001}
            ]}})
        if method == "GetMatchDetails":
            assert params["match_id"] == "501"
            assert ("include_persona_names" in params) == (len(calls) == 3)
            return httpx.Response(500)
        assert method == "GetMatchHistoryBySequenceNum"
        assert params["start_at_match_seq_num"] == "9100000001"
        assert params["matches_requested"] == "1"
        return httpx.Response(200, json={"result": {"matches": [{
            "match_id": fallback_id, "radiant_win": False, "game_mode": 23,
            "duration": 900, "players": [{"account_id": 7, "player_slot": 128}],
        }]}})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            dota = SteamDota(client, "secret-key")
            if fallback_id != 501:
                with pytest.raises(ApiError, match="501") as error:
                    await dota.history(7, None)
                assert "secret-key" not in str(error.value)
                return
            assert await dota.history(7, None) == [501]
            detail = await dota.match(501)
            assert detail["duration_seconds"] == 900
            assert detail["players"][0]["isRadiant"] is False

    asyncio.run(scenario())
    expected = ["GetMatchHistory", "GetMatchHistoryBySequenceNum"]
    if fallback_id != 501:
        expected.extend(["GetMatchDetails", "GetMatchDetails"])
    assert calls == expected


@pytest.mark.parametrize("status", [500, 403, 429])
def test_steam_details_retry_only_server_errors(monkeypatch, status):
    from bot import ApiError
    calls = []

    async def sleep(delay):
        assert delay > 0

    monkeypatch.setattr(asyncio, "sleep", sleep)

    def respond(request):
        calls.append(request.url.params)
        if len(calls) == 1:
            return httpx.Response(status)
        assert "include_persona_names" not in request.url.params
        return httpx.Response(200, json={"result": {
            "match_id": 42, "radiant_win": True, "players": [{"player_slot": 0}],
        }})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            dota = SteamDota(client, "test")
            if status == 500:
                assert (await dota.match(42))["match_id"] == 42
                assert len(calls) == 2
            else:
                with pytest.raises(ApiError, match=f"HTTP {status}"):
                    await dota.match(42)
                assert len(calls) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("status", [200, 500, 401, 403, 429])
def test_sequence_fallback_respects_steam_limits(status):
    from bot import ApiError

    calls = []

    async def request(method, **params):
        calls.append(method)
        if method == "GetMatchHistoryBySequenceNum":
            if status != 200:
                raise ApiError("Steam error", status)
            return {"matches": [{"match_id": 42, "players": []}]}
        assert params["match_id"] == 42
        return {"match_id": 42, "radiant_win": True, "players": [{"player_slot": 0}]}

    dota = SteamDota(None, "test")
    dota._sequences[42] = 1234
    dota.request = request
    if status in (401, 403, 429):
        with pytest.raises(ApiError) as error:
            asyncio.run(dota.match(42))
        assert error.value.status == status
        assert calls == ["GetMatchHistoryBySequenceNum"]
    else:
        assert asyncio.run(dota.match(42))["radiant_win"] is True
        assert calls == ["GetMatchHistoryBySequenceNum", "GetMatchDetails"]


def test_local_hero_catalog_without_steam():
    catalogs = asyncio.run(SteamDota(None, "test").catalogs())
    assert len(catalogs.heroes) >= 128
    for hero_id, name, asset in [
        (39, "Queen of Pain", "queenofpain"),
        (21, "Windranger", "windrunner"),
        (120, "Pangolier", "pangolier"),
    ]:
        assert catalogs.hero_name(hero_id) == name
        assert catalogs.hero_art(hero_id) == f"/apps/dota2/images/dota_react/heroes/{asset}.png"
    assert catalogs.hero_name(99999) == "Герой #99999"
    assert catalogs.hero_art(99999) is None


@pytest.mark.parametrize("status", [200, 503])
def test_fill_nicknames_only_queries_missing_public_ids(status):
    from bot import STEAM_ID_BASE
    calls = []
    players = [
        {"account_id": 1, "personaname": "Known"}, {"account_id": 7}, {"account_id": 8},
        {"account_id": 0}, {"account_id": 4294967295}, {},
    ]

    def respond(request):
        calls.append(request.url.path)
        assert request.url.params["steamids"] == f"{STEAM_ID_BASE + 7},{STEAM_ID_BASE + 8}"
        return httpx.Response(status, json={"response": {"players": [
            {"steamid": str(STEAM_ID_BASE + 7), "personaname": "Guest"},
        ]}})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            await SteamDota(client, "test").fill_nicknames(players)

    asyncio.run(scenario())
    assert calls == ["/ISteamUser/GetPlayerSummaries/v2/"]
    assert players[0]["personaname"] == "Known"
    assert players[1].get("personaname") == ("Guest" if status == 200 else None)
    assert all(not p.get("personaname") for p in players[2:])


@pytest.mark.parametrize("global_hit", [True, False])
def test_resend_finds_exact_sequence_after_restart(tmp_path, monkeypatch, global_hit):
    mid = 9176349563
    calls = []

    def respond(request):
        method = request.url.path.split("/")[-3]
        calls.append(method)
        params = request.url.params
        if method == "GetMatchHistory":
            assert params["start_at_match_id"] == str(mid)
            assert params["matches_requested"] == "1"
            if not global_hit and "account_id" not in params:
                return httpx.Response(200, json={"result": {"matches": [
                    {"match_id": mid - 1, "match_seq_num": 123}
                ]}})
            if not global_hit:
                assert params["account_id"] == "7"
            return httpx.Response(200, json={"result": {"matches": [
                {"match_id": mid, "match_seq_num": 456}
            ]}})
        if method == "GetMatchHistoryBySequenceNum":
            assert params["start_at_match_seq_num"] == "456"
            return httpx.Response(200, json={"result": {"matches": [{
                "match_id": mid, "radiant_win": True,
                "players": [{**player(7, 0, None), "persona_name": "Guest"}],
            }]}})
        assert request.url.path.endswith("/sendPhoto")
        return httpx.Response(200, json={"ok": True})

    async def render(*args):
        return b"photo"

    monkeypatch.setattr("bot.render_card", render)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with closing(open_database(tmp_path / "replay.sqlite3")) as db:
                monitor = Monitor(db, SteamDota(client, "test"), Telegram(client, "test", -1), {7: "Name"})
                await monitor.replay(mid)
                assert db.execute("SELECT match_id, sent FROM outbox").fetchall() == [(mid, 1)]
                assert not db.execute("SELECT * FROM checkpoints").fetchall()

    asyncio.run(scenario())
    assert calls.count("GetMatchHistory") == (1 if global_hit else 2)
    assert calls.count("GetMatchHistoryBySequenceNum") == 1


@pytest.mark.parametrize("players", [[], [{"account_id": 7}], [{"account_id": 7, "position": "UNKNOWN"}]])
def test_history_omits_unknown_role(players):
    from bot import history_row

    assert history_row({"players": players}, 7).role == ""
