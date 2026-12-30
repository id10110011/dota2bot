import asyncio
import io
import json
import sqlite3
from collections import Counter
from contextlib import closing

import httpx
import pytest
from PIL import Image

from dota_bot.errors import ApiError
from dota_bot.schema import open_database
from dota_bot.steam import SteamStatus
from dota_bot.stratz import Stratz
from dota_bot.telegram import Telegram

from .helpers import make_monitor, player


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
            return httpx.Response(
                200,
                json={"data": {"player": {"matches": [{"id": match_id} for match_id in match_ids[:take]]}}},
            )
        if "GameCatalogs" in body["query"]:
            return httpx.Response(200, json={"data": {"constants": catalogs}})
        assert "MatchDetails" in body["query"]
        assert body["variables"]["id"] == 11
        fetches["match 11"] += 1
        return httpx.Response(
            200,
            json={
                "data": {
                    "match": {
                        "match_id": 11,
                        "radiant_win": True,
                        "game_mode": "TURBO",
                        "lobby_type": "UNRANKED",
                        "start_time": 1704060000,
                        "players": [
                            {
                                **player(1, 0, party),
                                "isRadiant": True,
                                "steamAccount": {"name": "Danya <mid>&"},
                            },
                            {**player(2, 1, party, 450), "isRadiant": True},
                            {**player(3, 2, party), "isRadiant": True},
                            *({**player(slot + 1, slot, None), "isRadiant": True} for slot in (3, 4)),
                            *(
                                {**player(slot + 1, slot, party if slot < 7 else None), "isRadiant": False}
                                for slot in range(5, 10)
                            ),
                        ],
                    }
                }
            },
        )

    async def scenario():
        players = {1: "Данек", 2: "Саша"}
        database = tmp_path / "bot.sqlite3"
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            dota, telegram = Stratz(client, "test-stratz-token"), Telegram(client, "fake")
            with closing(open_database(database)) as db:
                monitor = make_monitor(db, dota, telegram, players, chat_id=-123)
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
                assert await monitor.delivery.deliver() == 15
                sent, card, caption = db.execute("SELECT sent, photo, caption FROM outbox").fetchone()
                assert sent == 0
                assert (
                    caption
                    == "🏆 Победа\n🎮 Danya &lt;mid&gt;&amp;  <b>Данек</b>\n🎮 <b>Саша</b>\n🕒 01.01.2024 01:00"
                )
                with Image.open(io.BytesIO(card)) as rendered:
                    assert rendered.size == (1720, 1540)
                    assert rendered.getpixel((1410, 159)) == (19, 92, 181)
                    assert rendered.getpixel((550, 159)) == (19, 92, 181)
                    assert rendered.getpixel((510, 294)) == (19, 92, 181)
            with closing(open_database(database)) as db:
                monitor = make_monitor(db, dota, telegram, players, chat_id=-123)
                await monitor.cycle()
                assert await monitor.delivery.deliver() is None
                await monitor.cycle()
                assert await monitor.delivery.deliver() is None
                assert db.execute("SELECT sent FROM outbox").fetchall() == [(1,)]
                with db:
                    db.execute("UPDATE checkpoints SET match_id = 10")
                await monitor.cycle()
                assert len(telegram_calls) == 2

                await monitor.replay(11)
                assert len(telegram_calls) == 3
                assert db.execute("SELECT sent FROM outbox").fetchall() == [(1,)]
                assert db.execute("SELECT DISTINCT match_id FROM checkpoints").fetchall() == [(11,)]

    asyncio.run(scenario())
    assert fetches == {
        "match 11": 2,
        "/apps/dota2/images/dota_react/heroes/antimage.png": 2,
        "/apps/dota2/images/dota_react/items/blink.png": 2,
    }
    assert len(telegram_calls) == 3
    for call in telegram_calls:
        assert b'filename="match.png"' in call
        assert b'name="parse_mode"\r\n\r\nHTML' in call
        assert b"\x89PNG\r\n\x1a\n" in call
    for call in telegram_calls:
        message = call.decode(errors="replace")
        assert (
            "🏆 Победа\n🎮 Danya &lt;mid&gt;&amp;  <b>Данек</b>\n🎮 <b>Саша</b>\n🕒 01.01.2024 01:00"
            in message
        )
        for unwanted in ("Турбо", "GPM", "Blink Dagger", "Матч #11", "UTC+3"):
            assert unwanted not in message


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
            "old notification",
            0,
            None,
            None,
        )


def test_photo_rejection_logs_redacted_reason_and_sends_text(caplog):
    methods = []
    token = "123:secret-token"

    def respond(request):
        method = request.url.path.rsplit("/", 1)[-1]
        methods.append(method)
        if method == "sendPhoto":
            return httpx.Response(
                400,
                json={
                    "ok": False,
                    "description": f"Bad Request: invalid photo {token}",
                },
            )
        return httpx.Response(200, json={"ok": True})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            assert await Telegram(client, token).send("Match", b"PNG", chat_id=-123) == "текст"

    asyncio.run(scenario())
    assert methods == ["sendPhoto", "sendMessage"]
    assert "invalid photo" in caplog.text
    assert token not in caplog.text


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


def test_telegram_retries_only_failures_to_establish_connection(monkeypatch, caplog):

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
            telegram = Telegram(client, "123:test-token")
            assert await telegram.send("Match", b"picture", chat_id=-123) == "карточка"
            with pytest.raises(ApiError, match="ReadTimeout"):
                await telegram.send("Match", b"picture", chat_id=-123)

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
            if seconds is None:
                await monitor.delivery.ready.wait()
                return
            delays.append(seconds)
            assert db.execute("SELECT sent FROM outbox").fetchone() == (0,)

        def respond(request):
            assert request.url.host == "api.telegram.org"
            assert request.url.path.endswith("/sendPhoto")
            attempts.append(request)
            if len(attempts) == 1:
                raise httpx.ConnectError("unavailable", request=request)
            if len(attempts) == 2:
                return httpx.Response(
                    429,
                    json={
                        "ok": False,
                        "description": "Too Many Requests",
                        "parameters": {"retry_after": 25},
                    },
                )
            sent.set()
            return httpx.Response(200, json={"ok": True})

        monkeypatch.setattr("dota_bot.delivery.monotonic", lambda: sum(delays))
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with closing(open_database(tmp_path / "outbox.sqlite3")) as db:
                with db:
                    db.execute(
                        "INSERT INTO outbox (match_id, group_key, body, photo) VALUES (42, 'match', 'Match', ?)",
                        (b"png",),
                    )
                monitor = make_monitor(db, None, Telegram(client, "test-token"), {}, chat_id=-123)
                monkeypatch.setattr(monitor.delivery, "wait_for_work", record_delay)
                worker = asyncio.create_task(monitor.delivery.poll())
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
            telegram = Telegram(client, "test")
            with closing(open_database(path)) as db, db:
                db.execute("INSERT INTO extra_chats VALUES (-200, 'Friends')")
                db.execute(
                    "INSERT INTO outbox (match_id, group_key, body, photo) VALUES (9, 'match', 'GG', ?)",
                    (b"photo-bytes",),
                )
                assert await make_monitor(db, None, telegram, {}).delivery.deliver() == 15
            with closing(open_database(path)) as db:
                assert await make_monitor(db, None, telegram, {}).delivery.deliver() is None
                assert calls == [-100, -200, -200]
                assert db.execute("SELECT sent, photo FROM outbox").fetchone() == (1, None)
                assert not db.execute("SELECT * FROM delivery_receipts").fetchall()

    asyncio.run(scenario())


def test_rank_and_steam_alerts_reach_extra_chat(tmp_path):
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
                monitor = make_monitor(db, Dota(), Telegram(client, "test"), {7: "Name"})
                await monitor.check_ranks()
                await SteamStatus(client, "test", monitor).notify_sessions({7: True})
        assert [chat for chat, text in calls] == [-100, -200, -100, -200]
        assert "Повышение" in calls[1][1] and "запустил" in calls[3][1]

    asyncio.run(scenario())


def test_rate_limited_chat_cannot_delay_other_recipients_or_change_order(tmp_path, monkeypatch):
    now = 100
    monkeypatch.setattr("dota_bot.delivery.monotonic", lambda: now)
    sent = []

    class Chat:
        async def send(self, body, *args, chat_id, **kwargs):
            sent.append((chat_id, body))
            if len(sent) == 1:
                raise ApiError("Try later", 429, retry_after=60)

    with closing(open_database(tmp_path / "outbox.sqlite3")) as db:
        monitor = make_monitor(db, None, Chat(), {})
        store = monitor.store
        store.add_chat(-200, "B")
        store.queue_cards(1, [("match", "first", None, None)], replay=False)
        assert asyncio.run(monitor.delivery.deliver()) == 60
        store.add_chat(-300, "C")
        store.queue_cards(2, [("match", "second", None, None)], replay=False)
        now += 1
        assert asyncio.run(monitor.delivery.deliver()) == 59
        assert sent == [(-100, "first"), (-200, "first"), (-200, "second"), (-300, "second")]
        now += 59
        assert asyncio.run(monitor.delivery.deliver()) is None
        assert sent[4:] == [(-100, "first"), (-100, "second")]
        assert not store.queued_keys(None)


def test_removing_and_reconnecting_chat_does_not_restore_old_retries(tmp_path):
    sent = []

    class Chat:
        async def send(self, body, *args, chat_id, **kwargs):
            sent.append((chat_id, body))

    with closing(open_database(tmp_path / "outbox.sqlite3")) as db:
        monitor = make_monitor(db, None, Chat(), {})
        store = monitor.store
        store.queue_cards(1, [("match", "old", None, None)], replay=False)
        store.remove_chat(-100)
        store.add_chat(-100, "Reconnected")
        assert asyncio.run(monitor.delivery.deliver()) is None
        assert not sent
        store.add_chat(-200, "B")
        store.queue_cards(2, [("match", "stale", None, None)], replay=False)
        store.acknowledge("match:2:match", -100)
        store.queue_cards(2, [("match", "new", None, None)], replay=True)
        assert asyncio.run(monitor.delivery.deliver(2)) is None
        assert sent == [(-100, "new"), (-200, "new")]
        assert not store.queued_keys(None)


def test_cleanup_after_latest_delivery_preserves_retry_and_replay(tmp_path, monkeypatch):
    class Chat:
        async def send(self, body, photo, *args, chat_id, **kwargs):
            assert photo == b"latest"
            if chat_id == -200:
                raise ApiError("offline", 503)

    path = tmp_path / "backlog.sqlite3"
    with closing(open_database(path)) as db:
        monitor = make_monitor(db, None, Chat(), {})
        store = monitor.store
        store.add_chat(-200, "B")
        for mid in range(1, 41):
            store.queue_cards(mid, [("match", "old", b"x" * 32768, "caption")], replay=False)
        store.queue_cards(41, [("match", "last", b"latest", None)], replay=False)
        assert store.hold_older_matches() == 40
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        before = path.stat().st_size
        assert asyncio.run(monitor.delivery.deliver()) == 15
        assert store.card(41, "match")[1] == b"latest"
        assert store.recipients("match:41:match") == [-200]
        store.remove_chat(-200)
        monkeypatch.setattr("dota_bot.storage.MIN_RECLAIM_BYTES", 1)
        assert asyncio.run(monitor.delivery.deliver()) is None
        assert db.execute("SELECT COUNT(photo) FROM outbox").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM held_matches").fetchone() == (40,)
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert path.stat().st_size < before
        store.queue_cards(1, [("match", "replay", b"fresh", None)], replay=True)
        assert store.card(1, "match")[1] == b"fresh"


def test_cleanup_handles_existing_images_without_new_games(tmp_path):
    with closing(open_database(tmp_path / "old.sqlite3")) as db:
        monitor = make_monitor(db, None, None, {})
        with db:
            db.execute("INSERT INTO held_matches VALUES (1)")
            db.executemany(
                "INSERT INTO outbox (match_id, group_key, body, photo, sent) VALUES (?, 'match', 'body', ?, ?)",
                [(1, b"held", 0), (2, b"sent", 1)],
            )
        assert asyncio.run(monitor.delivery.deliver()) is None
        assert db.execute("SELECT COUNT(photo), SUM(sent) FROM outbox").fetchone() == (0, 1)
