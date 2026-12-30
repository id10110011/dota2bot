"""Small transactional operations on the bot's single SQLite connection.

No transaction spans a network request. Player state and notification receipts
are committed together so completed deliveries can survive process restarts.
"""

import logging
import shutil
import sqlite3

LOG = logging.getLogger(__name__)
MIN_RECLAIM_BYTES = 64 * 1024 * 1024


class Store:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    def setting(self, name: str, default: int) -> int:
        row = self.db.execute("SELECT value FROM bot_settings WHERE name = ?", (name,)).fetchone()
        return row[0] if row else default

    def save_setting(self, name: str, value: int):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO bot_settings VALUES (?, ?)", (name, value))

    def initialize_chats(self, legacy_id: int | None):
        """Import CHAT_ID once, then bind pre-upgrade retries before accepting commands."""
        with self.db:
            if legacy_id is not None:
                inserted = self.db.execute(
                    "INSERT OR IGNORE INTO bot_settings VALUES ('legacy_chat_id', ?)", (legacy_id,)
                ).rowcount
                if inserted:
                    self.db.execute(
                        "INSERT OR IGNORE INTO extra_chats VALUES (?, ?)", (legacy_id, "Из CHAT_ID")
                    )

            # Only the newest ready match can be released at startup. Older
            # installations already recorded partially delivered rank / Steam alerts.
            for (event,) in self.db.execute(
                """SELECT 'match:' || match_id || ':' || group_key FROM outbox
                   WHERE match_id = ? AND sent = 0
                   UNION SELECT event FROM delivery_receipts
                   EXCEPT SELECT event FROM delivery_targets""",
                (self._latest_ready_id(),),
            ).fetchall():
                self._capture_targets(event)

    def chats(self) -> dict[int, str]:
        # Keep the original table for in-place upgrades.
        return dict(self.db.execute("SELECT chat_id, title FROM extra_chats ORDER BY chat_id DESC"))

    def has_chat(self, chat_id: int) -> bool:
        return (
            self.db.execute("SELECT 1 FROM extra_chats WHERE chat_id = ?", (chat_id,)).fetchone() is not None
        )

    def add_chat(self, chat_id: int, title: str):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO extra_chats VALUES (?, ?)", (chat_id, title))

    def remove_chat(self, chat_id: int) -> bool:
        with self.db:
            removed = self.db.execute("DELETE FROM extra_chats WHERE chat_id = ?", (chat_id,)).rowcount
            self.db.execute("UPDATE delivery_targets SET active = 0 WHERE chat_id = ?", (chat_id,))
            self.db.execute("DELETE FROM delivery_receipts WHERE chat_id = ?", (chat_id,))
        return bool(removed)

    def players(self, configured: dict[int, str]) -> dict[int, str]:
        players = dict(configured)
        players.update(self.db.execute("SELECT account_id, name FROM admin_players"))
        for (account,) in self.db.execute("SELECT account_id FROM removed_players"):
            players.pop(account, None)
        return players

    def add_player(self, account: int, name: str):
        with self.db:
            self.db.execute("DELETE FROM removed_players WHERE account_id = ?", (account,))
            self.db.execute("INSERT INTO admin_players VALUES (?, ?)", (account, name))

    def remove_player(self, account: int):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO removed_players VALUES (?)", (account,))
            self.db.execute("DELETE FROM admin_players WHERE account_id = ?", (account,))
            self.db.execute("DELETE FROM player_ranks WHERE account_id = ?", (account,))
            self.db.execute("DELETE FROM checkpoints WHERE account_id = ?", (account,))
            self.db.execute("DELETE FROM notified_steam_sessions WHERE account_id = ?", (account,))
            self._clear_event(f"steam:{account}")
            self._clear_ranks(account)

    def _clear_ranks(self, account, keep=""):
        args = (f"rank:{account}:%", keep)
        self.db.execute("DELETE FROM delivery_receipts WHERE event LIKE ? AND event != ?", args)
        self.db.execute("DELETE FROM delivery_targets WHERE event LIKE ? AND event != ?", args)

    def previous_rank(self, account: int, current: int) -> int | None:
        row = self.db.execute("SELECT rank FROM player_ranks WHERE account_id = ?", (account,)).fetchone()
        with self.db:
            self._clear_ranks(account, keep=f"rank:{account}:{current}")
        return row[0] if row else None

    def save_rank(self, account: int, rank: int):
        with self.db:
            self._clear_ranks(account)
            self.db.execute("INSERT OR REPLACE INTO player_ranks VALUES (?, ?)", (account, rank))

    def notified_sessions(self, sessions: dict[int, bool]) -> set[int]:
        with self.db:
            for account, playing in sessions.items():
                if not playing:
                    self._clear_event(f"steam:{account}")
                    self.db.execute("DELETE FROM notified_steam_sessions WHERE account_id = ?", (account,))
        return {row[0] for row in self.db.execute("SELECT account_id FROM notified_steam_sessions")}

    def save_session(self, account: int):
        with self.db:
            self._clear_event(f"steam:{account}")
            self.db.execute("INSERT OR IGNORE INTO notified_steam_sessions VALUES (?)", (account,))

    def checkpoint(self, account: int) -> int:
        row = self.db.execute("SELECT match_id FROM checkpoints WHERE account_id = ?", (account,)).fetchone()
        return row[0] if row else 0

    def enqueue(self, account: int, ids: list[int]) -> int:
        with self.db:
            count = self.db.executemany(
                "INSERT OR IGNORE INTO matches (match_id) VALUES (?)", ((mid,) for mid in ids)
            ).rowcount
            self.db.execute(
                """INSERT INTO checkpoints VALUES (?, ?)
                   ON CONFLICT(account_id) DO UPDATE SET match_id = MAX(match_id, excluded.match_id)""",
                (account, max(ids)),
            )
        return count

    def mark_processed(self, match_id: int):
        with self.db:
            self.db.execute("UPDATE matches SET processed = 1 WHERE match_id = ?", (match_id,))

    def pending(self, startup: bool) -> list[int]:
        rows = self.db.execute(
            """SELECT match_id FROM matches WHERE processed = 0
               AND match_id NOT IN (SELECT match_id FROM held_matches) ORDER BY match_id"""
        )
        ids = [row[0] for row in rows]
        if not startup:
            return ids
        ready_id = self._latest_ready_id()
        return [mid for mid in reversed(ids) if ready_id is None or mid > ready_id]

    def _latest_ready_id(self) -> int | None:
        return self.db.execute("""
            SELECT MAX(match_id) FROM outbox WHERE sent = 0
            AND match_id NOT IN (SELECT match_id FROM held_matches)
        """).fetchone()[0]

    def hold_older_matches(self) -> int:
        with self.db:
            self.db.execute("""
                WITH pending AS (
                    SELECT match_id FROM matches WHERE processed = 0
                    UNION SELECT match_id FROM outbox WHERE sent = 0
                    EXCEPT SELECT match_id FROM held_matches
                )
                INSERT INTO held_matches
                SELECT match_id FROM pending WHERE match_id < (SELECT MAX(match_id) FROM pending)
            """)
            return self.db.execute("SELECT changes()").fetchone()[0]

    def queue_cards(self, match_id, messages, *, replay):
        with self.db:
            if replay:
                for (key,) in self.db.execute("SELECT group_key FROM outbox WHERE match_id = ?", (match_id,)):
                    self._clear_event(f"match:{match_id}:{key}")
                self.db.execute("DELETE FROM held_matches WHERE match_id = ?", (match_id,))
                self.db.execute("DELETE FROM outbox WHERE match_id = ?", (match_id,))
            for key, body, photo, caption in messages:
                self.db.execute(
                    "INSERT OR IGNORE INTO outbox (match_id, group_key, body, photo, caption) VALUES (?, ?, ?, ?, ?)",
                    (match_id, key, body, photo, caption),
                )
                self._capture_targets(f"match:{match_id}:{key}")
            self.db.execute("INSERT OR REPLACE INTO matches (match_id, processed) VALUES (?, 1)", (match_id,))

    def queued_keys(self, only_match: int | None):
        # Do not load an entire backlog of PNGs into memory.
        query = """SELECT match_id, group_key FROM outbox WHERE sent = 0
                   AND match_id NOT IN (SELECT match_id FROM held_matches)"""
        if only_match is not None:
            query += " AND match_id = ?"
        return self.db.execute(
            query + " ORDER BY match_id, group_key", () if only_match is None else (only_match,)
        ).fetchall()

    def card(self, match_id, key):
        return self.db.execute(
            "SELECT body, photo, caption FROM outbox WHERE match_id = ? AND group_key = ? AND sent = 0",
            (match_id, key),
        ).fetchone()

    def finish_card(self, match_id, key):
        with self.db:
            self._clear_event(f"match:{match_id}:{key}")
            self.db.execute(
                "UPDATE outbox SET sent = 1, photo = NULL WHERE match_id = ? AND group_key = ?",
                (match_id, key),
            )

    def clear_obsolete_photos(self) -> int:
        """Bound each transaction so even a multi-GB backlog fits in a small WAL."""
        with self.db:
            return self.db.execute("""
                UPDATE outbox SET photo = NULL WHERE rowid IN (
                    SELECT rowid FROM outbox WHERE photo IS NOT NULL
                    AND (sent = 1 OR match_id IN (SELECT match_id FROM held_matches))
                    LIMIT 16
                )
            """).rowcount

    def compact_if_needed(self):
        """Reclaim large backlogs, leaving small amounts of space for SQLite to reuse."""
        free = self.db.execute("PRAGMA freelist_count").fetchone()[0]
        page_size = self.db.execute("PRAGMA page_size").fetchone()[0]
        if free * page_size < MIN_RECLAIM_BYTES:
            return
        total = self.db.execute("PRAGMA page_count").fetchone()[0]
        if free * 2 < total or self.queued_keys(None):
            return
        path = self.db.execute("PRAGMA database_list").fetchone()[2]
        if not path:
            return
        # VACUUM needs room for a compact copy and its journal.
        if shutil.disk_usage(path).free < 2 * (total - free) * page_size + MIN_RECLAIM_BYTES:
            LOG.warning("Недостаточно места для сжатия SQLite")
            return
        self.db.execute("VACUUM")
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        LOG.info("База SQLite уплотнена, свободных страниц до очистки: %s", free)

    def _capture_targets(self, event: str):
        # Freeze the audience once. A new group must not receive someone else's retries.
        if not self.db.execute("SELECT 1 FROM delivery_targets WHERE event = ?", (event,)).fetchone():
            self.db.execute(
                "INSERT INTO delivery_targets(event, chat_id) SELECT ?, chat_id FROM extra_chats", (event,)
            )

    def recipients(self, event: str) -> list[int]:
        with self.db:
            self._capture_targets(event)
        return [
            row[0]
            for row in self.db.execute(
                """
                SELECT chat_id FROM delivery_targets WHERE event = ? AND active = 1
                EXCEPT SELECT chat_id FROM delivery_receipts WHERE event = ?
                ORDER BY chat_id DESC
                """,
                (event, event),
            )
        ]

    def acknowledge(self, event: str, chat_id: int):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO delivery_receipts VALUES (?, ?)", (event, chat_id))

    def _clear_event(self, event: str):
        self.db.execute("DELETE FROM delivery_receipts WHERE event = ?", (event,))
        self.db.execute("DELETE FROM delivery_targets WHERE event = ?", (event,))
