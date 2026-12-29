import sqlite3
from contextlib import closing

import pytest

from dota_bot.schema import SCHEMA_VERSION, open_database
from dota_bot.storage import Store


@pytest.mark.parametrize("old_version", [1, 2])
def test_upgrade_preserves_state_and_imports_old_chat_once(tmp_path, old_version):
    path = tmp_path / "bot.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(f"""
            PRAGMA user_version = {old_version};
            CREATE TABLE extra_chats (chat_id INTEGER PRIMARY KEY, title TEXT NOT NULL);
            INSERT INTO extra_chats VALUES (-200, 'Existing');
            CREATE TABLE bot_settings (name TEXT PRIMARY KEY, value INTEGER NOT NULL);
            INSERT INTO bot_settings VALUES ('poll_seconds', 180);
            CREATE TABLE admin_players (account_id INTEGER PRIMARY KEY, name TEXT NOT NULL);
            INSERT INTO admin_players VALUES (1, 'Player');
            CREATE TABLE checkpoints (account_id INTEGER PRIMARY KEY, match_id INTEGER NOT NULL);
            INSERT INTO checkpoints VALUES (1, 12345);
        """)
    with closing(open_database(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        store = Store(db)
        store.initialize_chats(-100)
        assert store.chats() == {-100: "Из CHAT_ID", -200: "Existing"}
        assert store.setting("poll_seconds", 240) == 180
        assert store.players({}) == {1: "Player"}
        assert store.checkpoint(1) == 12345
    with closing(open_database(path)) as db:
        store = Store(db)
        store.initialize_chats(None)
        assert store.has_chat(-100)
        assert store.remove_chat(-100)
    with closing(open_database(path)) as db:
        store = Store(db)
        store.initialize_chats(-100)
        assert store.chats() == {-200: "Existing"}


def test_migration_rolls_back_if_old_schema_is_damaged(tmp_path):
    path = tmp_path / "broken.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("CREATE TABLE outbox (id INTEGER PRIMARY KEY); PRAGMA user_version = 1;")
    with pytest.raises(sqlite3.OperationalError):
        open_database(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [("outbox",)]


def test_future_database_is_never_downgraded(tmp_path):
    path = tmp_path / "future.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    with pytest.raises(ValueError, match="новее"):
        open_database(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION + 1
        assert not db.execute("SELECT name FROM sqlite_master").fetchall()


def test_old_pending_recipients_are_frozen_before_processing_admin_commands(tmp_path):
    with closing(open_database(tmp_path / "legacy.sqlite3")) as db:
        with db:
            db.execute("INSERT INTO extra_chats VALUES (-200, 'Friends')")
            db.execute("INSERT INTO delivery_receipts VALUES ('match:42:match', -200)")
            db.execute("INSERT INTO delivery_receipts VALUES ('steam:1', -100)")
            db.execute("INSERT INTO outbox (match_id, group_key, body) VALUES (42, 'match', 'Match')")
            db.execute("INSERT INTO outbox (match_id, group_key, body) VALUES (42, 'party', 'Party')")
        store = Store(db)
        store.initialize_chats(-100)
        store.add_chat(-300, "New")
        assert store.recipients("match:42:match") == [-100]
        assert store.recipients("match:42:party") == [-100, -200]
        assert store.recipients("steam:1") == [-200]
