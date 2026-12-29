import asyncio
from contextlib import closing

from dota_bot.errors import ApiError
from dota_bot.schema import open_database
from dota_bot.stratz import Stratz

from .helpers import make_monitor


def test_auto_event_is_processed_without_notification(tmp_path):
    async def match(match_id):
        return {"match_id": match_id, "lobby_type": "EVENT"}

    with closing(open_database(tmp_path / "events.sqlite3")) as db:
        dota = Stratz(None, "test")
        dota.match = match
        monitor = make_monitor(db, dota, None, {7: "Player"})
        db.execute("INSERT INTO matches (match_id) VALUES (42)")
        asyncio.run(monitor.prepare(42))
        assert db.execute("SELECT processed FROM matches WHERE match_id = 42").fetchone() == (1,)
        assert not db.execute("SELECT * FROM outbox").fetchall()
        assert not monitor.delivery.ready.is_set()


def test_legacy_flood_is_held_before_processing_or_delivery(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with closing(open_database(path)) as db, db:
        db.execute("PRAGMA user_version = 1")
        db.execute("INSERT INTO checkpoints VALUES (7, 4000)")
        db.executemany(
            "INSERT INTO matches VALUES (?, ?)", [(i, i <= 2 or i == 4000) for i in range(1, 4001)]
        )
        db.executemany(
            "INSERT INTO outbox (match_id, group_key, body) VALUES (?, 'match', ?)",
            [(1, "old"), (2, "old"), (4000, "latest")],
        )

    class Chat:
        chat_id = 1

        async def send(self, body, *args, **kwargs):
            assert body == "latest"

    with closing(open_database(path)) as db:
        monitor = make_monitor(db, None, Chat(), {})
        asyncio.run(monitor.cycle())
        asyncio.run(monitor.delivery.deliver())
        assert db.execute("SELECT count(*) FROM held_matches").fetchone() == (3999,)
        assert db.execute("SELECT match_id FROM outbox WHERE sent = 1").fetchall() == [(4000,)]


def test_startup_keeps_only_latest_across_players_and_both_queues(tmp_path):
    class Dota:
        async def history(self, account, cursor):
            return [account + 100] if cursor is None else []

    path = tmp_path / "small.sqlite3"
    with closing(open_database(path)) as db:
        db.execute("PRAGMA user_version = 2")
        db.executemany(
            "INSERT INTO outbox (match_id, group_key, body) VALUES (?, 'match', 'old')", [(97,), (99,)]
        )
        db.execute("INSERT INTO matches VALUES (100, 0)")
        monitor = make_monitor(db, Dota(), None, {1: "A", 2: "B"})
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
            (97,),
            (99,),
            (100,),
            (101,),
        ]
        db.executemany("INSERT INTO matches VALUES (?, 0)", [(103,), (104,)])
        asyncio.run(monitor.cycle())
        assert prepared == [102, 103, 104]
        db.commit()

    with closing(open_database(path)) as db:
        monitor = make_monitor(db, None, None, {})
        asyncio.run(monitor.cycle())
        assert db.execute(
            "SELECT match_id FROM outbox EXCEPT SELECT match_id FROM held_matches"
        ).fetchall() == [(104,)]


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
        db.executemany(
            "INSERT INTO outbox (match_id, group_key, body) VALUES (?, 'match', ?)",
            [(31, "old"), (32, "latest")],
        )
        monitor = make_monitor(db, Dota(), Chat(), {})
        monitor.catalogs = object()
        asyncio.run(monitor.cycle())
        asyncio.run(monitor.delivery.deliver())
        assert sent == ["latest"]


def test_rank_transitions_survive_restart_and_failed_delivery(tmp_path):

    ranks = iter([None, 0, 62, 62, 63, 63, 63, None, 60, 55, 80, 81])
    attempts = []

    async def query(document, **variables):
        assert "steamAccount { seasonRank }" in document
        assert variables == {"id": 7}
        return {"player": {"steamAccount": {"seasonRank": next(ranks)}}}

    class Chat:
        async def send(self, message, *, chat_id):
            attempts.append(message)
            if len(attempts) == 1:
                raise ApiError("Telegram unavailable")

    async def scenario():
        dota = Stratz(None, "test")
        dota.query = query
        path = tmp_path / "ranks.sqlite3"
        with closing(open_database(path)) as db:
            monitor = make_monitor(db, dota, Chat(), {7: "Данек"})
            for _ in range(4):
                await monitor.check_ranks()
            assert not attempts
            await monitor.check_ranks()
            assert db.execute("SELECT rank FROM player_ranks").fetchone() == (62,)
        with closing(open_database(path)) as db:
            monitor = make_monitor(db, dota, Chat(), {7: "Данек"})
            for _ in range(7):
                await monitor.check_ranks()
            assert db.execute("SELECT rank FROM player_ranks").fetchone() == (80,)

    asyncio.run(scenario())
    assert len(attempts) == 4
    assert attempts[0] == attempts[1] == "📈 Повышение звания · Данек\nВластелин 2 → Властелин 3"
    assert attempts[2] == "📉 Понижение звания · Данек\nВластелин 3 → Легенда 5"
    assert attempts[3].endswith("Легенда 5 → Титан")


def test_transient_error_during_startup_does_not_hide_last_non_event(tmp_path):
    class Dota:
        attempts = 0

        async def match(self, mid):
            assert mid == 33
            self.attempts += 1
            if self.attempts == 1:
                raise ApiError("STRATZ down", 503)
            return {"match_id": mid, "game_mode": "EVENT"}

    with closing(open_database(tmp_path / "event.sqlite3")) as db:
        db.execute("INSERT INTO matches VALUES (33, 0)")
        db.executemany(
            "INSERT INTO outbox (match_id, group_key, body) VALUES (?, 'match', ?)",
            [(31, "old"), (32, "latest")],
        )
        monitor = make_monitor(db, Dota(), None, {})
        monitor.catalogs = object()
        asyncio.run(monitor.cycle())
        assert not monitor.startup_done.is_set()
        assert monitor.store.queued_keys(None) == [(31, "match"), (32, "match")]
        asyncio.run(monitor.cycle())
        assert monitor.startup_done.is_set()
        assert monitor.store.queued_keys(None) == [(32, "match")]
