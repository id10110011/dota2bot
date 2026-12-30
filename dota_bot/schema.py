"""SQLite initialization. Schema 2 was also used by an earlier release."""

import sqlite3
from pathlib import Path

SCHEMA_VERSION = 3


def open_database(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    try:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise ValueError(f"База SQLite версии {version} новее этой версии бота")
        db.execute("PRAGMA journal_mode=WAL")
        with db:
            _migrate(db, version)
    except Exception:
        db.close()
        raise
    return db


def _migrate(db, version):
    # Explicit BEGIN keeps DDL, data conversions and user_version atomic.
    db.executescript("""
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS delivery_targets (
            event TEXT NOT NULL,
            chat_id INTEGER NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (event, chat_id)
        );
        CREATE TABLE IF NOT EXISTS extra_chats (
            chat_id INTEGER PRIMARY KEY,
            title TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS delivery_receipts (
            event TEXT NOT NULL,
            chat_id INTEGER NOT NULL,
            PRIMARY KEY (event, chat_id)
        );
        CREATE TABLE IF NOT EXISTS bot_settings (
            name TEXT PRIMARY KEY,
            value INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS notified_steam_sessions (
            account_id INTEGER PRIMARY KEY
        );
        CREATE TABLE IF NOT EXISTS removed_players (
            account_id INTEGER PRIMARY KEY
        );
        CREATE TABLE IF NOT EXISTS admin_players (
            account_id INTEGER PRIMARY KEY,
            name TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS player_ranks (
            account_id INTEGER PRIMARY KEY,
            rank INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS checkpoints (
            account_id INTEGER PRIMARY KEY,
            match_id INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS held_matches (match_id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS matches (
            match_id INTEGER PRIMARY KEY,
            processed INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS outbox (
            match_id INTEGER NOT NULL,
            group_key TEXT NOT NULL,
            body TEXT NOT NULL,
            photo BLOB,
            caption TEXT,
            sent INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (match_id, group_key)
        );
        CREATE INDEX IF NOT EXISTS pending_messages ON outbox (match_id, group_key) WHERE sent = 0;
        CREATE INDEX IF NOT EXISTS pending_matches ON matches (match_id) WHERE processed = 0;
    """)
    columns = {column[1] for column in db.execute("PRAGMA table_info(outbox)")}
    if "photo" not in columns:
        db.execute("ALTER TABLE outbox ADD COLUMN photo BLOB")
    if "caption" not in columns:
        db.execute("ALTER TABLE outbox ADD COLUMN caption TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS stored_photos ON outbox(match_id) WHERE photo IS NOT NULL")
    if version == 0:
        # Captions queued by older versions were plain text.
        db.execute("""
            UPDATE outbox SET caption = replace(replace(replace(caption,
                '&', '&amp;'), '<', '&lt;'), '>', '&gt;')
            WHERE sent = 0 AND caption IS NOT NULL
        """)
    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
