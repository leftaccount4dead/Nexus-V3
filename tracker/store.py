"""SQLite storage for the standalone profile tracker.

Two tables:
  users      latest known state per user id
  snapshots  append-only change log (user_id, ts, kind, old, new)

Only hashes/URLs/text are stored — never image bytes.
"""

import os
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id     INTEGER PRIMARY KEY,
    username    TEXT,
    global_name TEXT,
    avatar      TEXT,
    banner      TEXT,
    first_seen  REAL NOT NULL,
    last_seen   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS nicks (
    user_id   INTEGER NOT NULL,
    guild_id  INTEGER NOT NULL,
    nick      TEXT,
    updated   REAL NOT NULL,
    PRIMARY KEY (user_id, guild_id)
);
CREATE TABLE IF NOT EXISTS snapshots (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id   INTEGER NOT NULL,
    ts        REAL NOT NULL,
    kind      TEXT NOT NULL,
    old       TEXT,
    new       TEXT
);
CREATE INDEX IF NOT EXISTS idx_snap_user ON snapshots (user_id, ts);
"""

TRACKED_USER_FIELDS = ("username", "global_name", "avatar", "banner")


class TrackerStore:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        with self._lock:
            self.db.executescript(SCHEMA)

    def close(self):
        with self._lock:
            self.db.commit()
            self.db.close()

    def record(self, user_id, now=None, **fields):
        """Diff fields against latest state; append snapshots for changes.

        Returns a list of (kind, old, new) that actually changed.
        Accepts username/global_name/avatar/banner plus nick/guild_id pair.
        """
        try:
            user_id = int(user_id)
        except (TypeError, ValueError):
            return []
        now = now if now is not None else time.time()
        changed = []
        with self._lock:
            cur = self.db.execute(
                "SELECT username, global_name, avatar, banner FROM users WHERE user_id = ?",
                (user_id,),
            )
            row = cur.fetchone()
            if row is None:
                current = {}
                self.db.execute(
                    "INSERT INTO users (user_id, username, global_name, avatar, banner, first_seen, last_seen)"
                    " VALUES (?, NULL, NULL, NULL, NULL, ?, ?)",
                    (user_id, now, now),
                )
            else:
                current = dict(zip(TRACKED_USER_FIELDS, row))
                self.db.execute(
                    "UPDATE users SET last_seen = ? WHERE user_id = ?",
                    (now, user_id),
                )
            for kind in TRACKED_USER_FIELDS:
                new = fields.get(kind)
                if new is None:
                    continue
                new = str(new)
                old = current.get(kind)
                if old != new:
                    self.db.execute(
                        "INSERT INTO snapshots (user_id, ts, kind, old, new) VALUES (?, ?, ?, ?, ?)",
                        (user_id, now, kind, old, new),
                    )
                    self.db.execute(
                        f"UPDATE users SET {kind} = ? WHERE user_id = ?",
                        (new, user_id),
                    )
                    changed.append((kind, old, new))
            nick = fields.get("nick")
            guild_id = fields.get("guild_id")
            if nick is not None and guild_id is not None:
                try:
                    guild_id = int(guild_id)
                except (TypeError, ValueError):
                    guild_id = None
                if guild_id is not None:
                    nick = str(nick)
                    cur = self.db.execute(
                        "SELECT nick FROM nicks WHERE user_id = ? AND guild_id = ?",
                        (user_id, guild_id),
                    )
                    row = cur.fetchone()
                    if row is None or row[0] != nick:
                        self.db.execute(
                            "INSERT OR REPLACE INTO nicks (user_id, guild_id, nick, updated)"
                            " VALUES (?, ?, ?, ?)",
                            (user_id, guild_id, nick, now),
                        )
                        changed.append((f"nick@{guild_id}", row[0] if row else None, nick))
            self.db.commit()
        return changed

    def history(self, user_id, limit: int = 50):
        with self._lock:
            cur = self.db.execute(
                "SELECT ts, kind, old, new FROM snapshots WHERE user_id = ? ORDER BY ts DESC LIMIT ?",
                (int(user_id), limit),
            )
            return cur.fetchall()

    def latest(self, user_id):
        with self._lock:
            cur = self.db.execute(
                "SELECT user_id, username, global_name, avatar, banner, first_seen, last_seen"
                " FROM users WHERE user_id = ?",
                (int(user_id),),
            )
            return cur.fetchone()

    def known_ids(self):
        with self._lock:
            return [row[0] for row in self.db.execute("SELECT user_id FROM users")]
