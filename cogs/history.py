"""Passive profile-history tracking + message sniping + db tools.

Ports Nevermore's history.commands (and history_patch schema) onto the
existing tracker/history.db used by the standalone tracker — so
``!history start`` appends to the SAME database, and the standalone
``tracker/track.py`` keeps working alongside it (TrackerStore's
users/snapshots tables are untouched; we only add the extra
*_history tables from Nevermore's extended schema).

Commands (prefix ``!`` by default):
    history start / stop / status     toggle passive tracking
    history <@user>                   full recorded history for a user
    history watch/unwatch/watchlist   limit tracking to specific users
    histsnipe [channel]               last deleted message (per channel)
    histedit  [channel]               last pre-edit content
    db info|stats|user|search|top     inspect tracker/history.db
"""

import asyncio
import json
import os
import sqlite3
import time
from datetime import datetime

import discord
from discord.ext import commands, tasks

from core import api, handler, store, ui

DB_PATH = store.ROOT / "tracker" / "history.db"
WATCH_FILE = store.ROOT / "tracker" / "watch.txt"

# TrackerStore's base tables (kept byte-identical to tracker/store.py so the
# standalone tracker and this cog share the same history.db seamlessly) plus
# Nevermore's extended schema (history_patch.py).
EXTRA_SCHEMA = """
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
CREATE TABLE IF NOT EXISTS name_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL, username TEXT, global_name TEXT, seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_name_history_user ON name_history(user_id);
CREATE TABLE IF NOT EXISTS avatar_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL, avatar TEXT, seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_avatar_history_user ON avatar_history(user_id);
CREATE TABLE IF NOT EXISTS bio_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL, bio TEXT, seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bio_history_user ON bio_history(user_id);
CREATE TABLE IF NOT EXISTS banner_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL, banner TEXT, banner_color TEXT, seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_banner_history_user ON banner_history(user_id);
CREATE TABLE IF NOT EXISTS server_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL, guild_id TEXT NOT NULL,
    guild_name TEXT, action TEXT NOT NULL DEFAULT 'join',
    seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_server_history_user ON server_history(user_id);
"""


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def fmt_ts(value) -> str:
    """Normalize a timestamp to ISO-UTC — snapshots store epoch floats,
    the extended *_history tables store ISO strings; sort/format both."""
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(value)))
    except (TypeError, ValueError):
        return str(value or "")


def open_db(path=None) -> sqlite3.Connection:
    """RW connection with the full extended schema applied.

    TrackerStore's ``users`` table predates Nevermore's extended columns,
    so missing ones (bio/banner/...) are added with best-effort ALTERs —
    SQLite raises on duplicates which we swallow.
    """
    path = str(path or DB_PATH)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    con = sqlite3.connect(path, timeout=10)
    con.row_factory = sqlite3.Row
    con.executescript(EXTRA_SCHEMA)
    for column, kind in (("bio", "TEXT"), ("banner_color", "TEXT"),
                         ("accent_color", "TEXT"), ("avatar_decoration", "TEXT"),
                         ("badges", "TEXT"), ("bot", "INTEGER DEFAULT 0")):
        try:
            con.execute(f"ALTER TABLE users ADD COLUMN {column} {kind}")
        except sqlite3.OperationalError:
            pass
    con.commit()
    return con


def avatar_url(user_id, avatar_hash: str) -> str:
    if not avatar_hash:
        return ""
    ext = "gif" if avatar_hash.startswith("a_") else "png"
    return f"https://cdn.discordapp.com/avatars/{user_id}/{avatar_hash}.{ext}?size=1024"


def record_change(con: sqlite3.Connection, table: str, user_id, value,
                  extra: dict = None, *, changed: bool, seen_at: str = None):
    """Append a row to a *_history table when the value actually changed."""
    if not changed:
        return False
    seen_at = seen_at or now_iso()
    user_id = str(user_id)
    if table == "banner_history":
        con.execute(
            "INSERT INTO banner_history (user_id, banner, banner_color, seen_at) VALUES (?, ?, ?, ?)",
            (user_id, value, (extra or {}).get("banner_color"), seen_at),
        )
    else:
        column = {"name_history": "username", "avatar_history": "avatar",
                  "bio_history": "bio"}[table]
        con.execute(
            f"INSERT INTO {table} (user_id, {column}, seen_at) VALUES (?, ?, ?)",
            (user_id, value, seen_at),
        )
    return True


def read_watchlist(path=None) -> set:
    path = path or WATCH_FILE
    ids = set()
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line and not line.startswith("#") and line.isdigit():
                    ids.add(int(line))
    return ids


class History(commands.Cog):
    category = "utilities"

    def __init__(self, bot):
        self.bot = bot
        self._snipe_cache = {}    # channel_id -> last deleted entry
        self._esnipe_cache = {}   # channel_id -> last edited entry
        self._msg_buffer = {}     # message_id -> raw dict (for delete/edit diffs)
        self._queue = asyncio.Queue()
        self._queued = set()
        self._handle = handler.get_handler(bot)
        self._handle.register("message", self._on_message)
        self._handle.register("message_update", self._on_message_update)
        self._handle.register("message_delete", self._on_message_delete)
        self.bot.add_listener(self._on_member_join, "on_member_join")
        self.bot.add_listener(self._on_member_remove, "on_member_remove")
        try:
            self._ensure_schema()
        except Exception as exc:
            print(f"[history] schema init failed: {exc}")
        # Background loops start from on_ready below — cogs load before
        # bot.run() starts the event loop, and tasks.Loop.start() needs a
        # running loop (newer Pythons raise "no running event loop").

    @commands.Cog.listener()
    async def on_ready(self):
        if not self._refresh_loop.is_running():
            self._refresh_loop.start()
        if store.section("history").get("tracking") and not self._worker.is_running():
            self._worker.start()

    def cog_unload(self):
        for task in (getattr(self, "_worker", None), getattr(self, "_refresh_loop", None)):
            try:
                if task and task.is_running():
                    task.cancel()
            except Exception:
                pass
        for kind, cb in (("message", self._on_message),
                         ("message_update", self._on_message_update),
                         ("message_delete", self._on_message_delete)):
            self._handle.unregister(kind, cb)

    # --- schema/db ----------------------------------------------------
    @staticmethod
    def _ensure_schema():
        con = open_db()
        con.close()

    def _tracking(self) -> bool:
        return bool(store.section("history").get("tracking"))

    def _wanted(self, user_id: int) -> bool:
        watch = read_watchlist()
        return not watch or user_id in watch

    # --- gateway hooks -----------------------------------------------
    async def _on_message(self, message):
        if message.author is None:
            return
        if not self._wanted(message.author.id):
            return
        self._msg_buffer[message.id] = {
            "content": (message.content or "")[:2000],
            "author_id": message.author.id,
            "channel_id": message.channel.id,
            "ts": time.time(),
        }
        if len(self._msg_buffer) > 2000:
            for key in list(self._msg_buffer)[:500]:
                self._msg_buffer.pop(key, None)
        if not self._tracking():
            return
        try:
            self._record_gateway(message)
            self._queue_user(message.author.id)
        except Exception as exc:
            print(f"[history] record failed: {exc}")

    async def _on_message_update(self, before, after):
        entry = self._msg_buffer.get(getattr(after, "id", 0))
        if not entry:
            return
        if entry["content"] == (after.content or ""):
            return
        self._esnipe_cache[after.channel.id] = {
            "before": entry["content"],
            "after": (after.content or "")[:500],
            "author": str(after.author),
            "channel_id": after.channel.id,
            "time": datetime.utcnow().isoformat(),
        }
        entry["content"] = (after.content or "")[:2000]

    async def _on_message_delete(self, message):
        entry = self._msg_buffer.pop(getattr(message, "id", 0), None)
        if not entry:
            return
        self._snipe_cache[entry["channel_id"]] = {
            "content": entry["content"],
            "author_id": entry["author_id"],
            "channel_id": entry["channel_id"],
            "time": datetime.utcnow().isoformat(),
        }

    async def _on_member_join(self, member):
        if not self._tracking() or not self._wanted(member.id):
            return
        self._track_server(member, "join")

    async def _on_member_remove(self, member):
        if not self._tracking() or not self._wanted(member.id):
            return
        self._track_server(member, "leave")

    def _track_server(self, member, action: str):
        try:
            con = open_db()
            try:
                con.execute(
                    "INSERT INTO server_history (user_id, guild_id, guild_name, action, seen_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (str(member.id), str(member.guild.id), member.guild.name, action, now_iso()),
                )
                con.commit()
            finally:
                con.close()
        except Exception:
            pass

    def _record_gateway(self, message):
        """Upsert latest state from a MESSAGE_CREATE payload we already have."""
        author = message.author
        member = getattr(message, "member", None)
        uid = str(author.id)
        username = getattr(author, "name", None)
        global_name = getattr(author, "global_name", None) or getattr(author, "display_name", None)
        avatar = str(getattr(getattr(author, "avatar", None), "key", None) or
                     getattr(author, "avatar", None) or "")
        nick = getattr(member, "nick", None) if member else None
        con = open_db()
        try:
            seen = now_iso()
            row = con.execute(
                "SELECT username, global_name, avatar FROM users WHERE user_id = ?", (uid,)
            ).fetchone()
            if row is None:
                con.execute(
                    "INSERT INTO users (user_id, username, global_name, avatar, first_seen, last_seen)"
                    " VALUES (?, ?, ?, NULL, ?, ?)",
                    (uid, username, global_name, seen, seen),
                )
            else:
                con.execute("UPDATE users SET last_seen = ? WHERE user_id = ?", (seen, uid))
                record_change(con, "name_history", uid, username,
                              changed=row["username"] != username, seen_at=seen)
                if (row["global_name"] or "") != (global_name or ""):
                    con.execute("UPDATE users SET global_name = ? WHERE user_id = ?",
                                (global_name, uid))
            if avatar and (row is None or row["avatar"] != avatar):
                con.execute("UPDATE users SET avatar = ? WHERE user_id = ?", (avatar, uid))
                record_change(con, "avatar_history", uid, avatar,
                              changed=True, seen_at=seen)
            if nick and isinstance(message.channel, discord.GroupChannel):
                con.execute(
                    "INSERT OR REPLACE INTO nicks (user_id, guild_id, nick, updated)"
                    " VALUES (?, ?, ?, ?)",
                    (uid, str(message.channel.id), nick, time.time()),
                )
            con.commit()
        finally:
            con.close()

    # --- background workers ------------------------------------------
    def _queue_user(self, user_id: int):
        if user_id in self._queued:
            return
        self._queued.add(user_id)
        self._queue.put_nowait(user_id)

    @tasks.loop(seconds=1.4)
    async def _worker(self):
        """Fetch full profiles (bio/banner/color) for queued users."""
        try:
            uid = await self._queue.get()
        except asyncio.CancelledError:
            raise
        try:
            status, body = await api.request("GET", f"/users/{uid}", self.bot.http.token)
            if status != 200 or not isinstance(body, dict):
                return
            con = open_db()
            try:
                seen = now_iso()
                uid_s = str(uid)
                for key, table, column in (("bio", "bio_history", "bio"),
                                           ("banner", "banner_history", "banner")):
                    value = body.get(key)
                    row = con.execute(
                        f"SELECT {column} FROM users WHERE user_id = ?", (uid_s,)
                    ).fetchone()
                    old = row[0] if row else None
                    if value and value != old:
                        con.execute(f"UPDATE users SET {column} = ? WHERE user_id = ?",
                                    (value, uid_s))
                        record_change(con, table, uid_s, value, changed=True, seen_at=seen)
                color = body.get("accent_color") or body.get("banner_color")
                if color is not None:
                    row = con.execute(
                        "SELECT banner_color FROM users WHERE user_id = ?", (uid_s,)
                    ).fetchone()
                    if row is None or row[0] != str(color):
                        con.execute("UPDATE users SET banner_color = ? WHERE user_id = ?",
                                    (str(color), uid_s))
                con.execute("UPDATE users SET last_seen = ? WHERE user_id = ?", (seen, uid_s))
                con.commit()
            finally:
                con.close()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    @tasks.loop(minutes=60.0)
    async def _refresh_loop(self):
        """Re-queue known users for a profile refresh (Nevermore's refresh)."""
        if not self._tracking():
            return
        try:
            con = open_db()
            try:
                ids = [r[0] for r in con.execute("SELECT user_id FROM users").fetchall()]
            finally:
                con.close()
            for uid in ids[:200]:
                try:
                    self._queue_user(int(uid))
                except (TypeError, ValueError):
                    continue
        except Exception:
            pass

    @_refresh_loop.before_loop
    async def _before_refresh(self):
        await self.bot.wait_until_ready()

    # --- commands -----------------------------------------------------
    @commands.group(name="history", aliases=["hist"], invoke_without_command=True,
                    description="Profile history — start tracking or view a user's log")
    async def history(self, ctx, user: discord.User = None):
        if user is None:
            await ui.send(ctx, ui.history_menu(self._tracking(), DB_PATH.exists()))
            return
        latest = self._latest_row(user.id)
        rows = self._user_history(user.id)
        if not latest and not rows:
            await ui.send(ctx, ui.note(f"no recorded history for {user} — turn on {ui.prefix()}history start"))
            return
        lines = []
        if latest:
            lines.append(f"id {latest.get('user_id')}")
            if latest.get("username"):
                lines.append(f"name {latest['username']}"
                             + (f" ({latest['global_name']})" if latest.get("global_name") else ""))
            if latest.get("avatar"):
                lines.append(f"avatar {avatar_url(user.id, latest['avatar'])[:90]}")
            if latest.get("bio"):
                lines.append(f"bio {latest['bio'][:60]}")
            if latest.get("banner_color") or latest.get("accent_color"):
                lines.append(f"color {latest.get('banner_color') or latest.get('accent_color')}")
            if latest.get("first_seen"):
                lines.append(f"first seen {fmt_ts(latest['first_seen'])}")
            if latest.get("last_seen"):
                lines.append(f"last seen {fmt_ts(latest['last_seen'])}")
        if rows:
            lines.append("— changes —")
            lines += [f"{r['seen_at'][:19]} {r['kind']}: "
                      f"{str(r['old'] or '')[:24]} → {str(r['new'] or '')[:40]}"
                      for r in rows[:15]]
        await ui.send(ctx, ui.panel(f"history · {user}", lines), 30)

    def _latest_row(self, user_id: int):
        con = open_db()
        try:
            row = con.execute("SELECT * FROM users WHERE user_id = ?",
                              (str(user_id),)).fetchone()
            return dict(row) if row else None
        finally:
            con.close()

    def _user_history(self, user_id: int, limit: int = 200) -> list:
        con = open_db()
        try:
            rows = []
            # The standalone tracker's change log (epoch ts, kind/old/new) —
            # this is where pre-existing recorded data lives.
            cur = con.execute(
                "SELECT ts, kind, old, new FROM snapshots WHERE user_id = ?"
                " ORDER BY ts DESC LIMIT ?", (int(user_id), limit))
            for r in cur.fetchall():
                rows.append({"seen_at": fmt_ts(r[0]), "kind": r[1],
                             "old": r[2], "new": r[3]})
            # Recorded server nicknames
            cur = con.execute(
                "SELECT nick, updated, guild_id FROM nicks WHERE user_id = ?"
                " ORDER BY updated DESC LIMIT 20", (int(user_id),))
            for r in cur.fetchall():
                rows.append({"seen_at": fmt_ts(r[1]), "kind": f"nick@{r[2]}",
                             "old": "", "new": r[0]})
            # Nevermore-style extended tables (ISO ts)
            for table, kind in (("name_history", "name"), ("avatar_history", "avatar"),
                                ("bio_history", "bio"), ("banner_history", "banner"),
                                ("server_history", "server")):
                if table == "server_history":
                    cur = con.execute(
                        "SELECT seen_at, action, guild_name, guild_id FROM server_history"
                        " WHERE user_id = ? ORDER BY seen_at DESC LIMIT ?",
                        (str(user_id), limit))
                elif table == "banner_history":
                    cur = con.execute(
                        "SELECT seen_at, banner, banner_color FROM banner_history"
                        " WHERE user_id = ? ORDER BY seen_at DESC LIMIT ?",
                        (str(user_id), limit))
                else:
                    column = {"name_history": "username", "avatar_history": "avatar",
                              "bio_history": "bio"}[table]
                    cur = con.execute(
                        f"SELECT seen_at, {column} FROM {table}"
                        " WHERE user_id = ? ORDER BY seen_at DESC LIMIT ?",
                        (str(user_id), limit))
                for row in cur.fetchall():
                    if table == "server_history":
                        rows.append({"seen_at": fmt_ts(row[0]), "kind": f"{kind}:{row[1]}",
                                     "old": row[2] or "", "new": row[3] or ""})
                    elif table == "banner_history":
                        rows.append({"seen_at": fmt_ts(row[0]), "kind": kind, "old": row[1] or "",
                                     "new": row[2] or ""})
                    else:
                        rows.append({"seen_at": fmt_ts(row[0]), "kind": kind, "old": "",
                                     "new": row[1] or ""})
            rows.sort(key=lambda r: r["seen_at"], reverse=True)
            return rows[:limit]
        finally:
            con.close()

    @history.command(name="start", description="Start tracking profiles into tracker/history.db")
    async def history_start(self, ctx):
        store.update_section("history", {"tracking": True})
        if not self._worker.is_running():
            self._worker.start()
        # Prime with everyone currently cached so history starts populated.
        for member in list(self.bot.get_all_members())[:100]:
            self._queue_user(member.id)
        await ui.send(ctx, ui.ok("history tracking on — writing to tracker/history.db"))

    @history.command(name="stop", description="Stop passive profile tracking")
    async def history_stop(self, ctx):
        store.update_section("history", {"tracking": False})
        if self._worker.is_running():
            self._worker.cancel()
        await ui.send(ctx, ui.ok("history tracking off — existing records kept"))

    @history.command(name="status", description="Show tracker status")
    async def history_status(self, ctx):
        con = open_db()
        try:
            users = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            snaps = con.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
            nicks = con.execute("SELECT COUNT(*) FROM nicks").fetchone()[0]
            names = con.execute("SELECT COUNT(*) FROM name_history").fetchone()[0]
            avatars = con.execute("SELECT COUNT(*) FROM avatar_history").fetchone()[0]
            bios = con.execute("SELECT COUNT(*) FROM bio_history").fetchone()[0]
            banners = con.execute("SELECT COUNT(*) FROM banner_history").fetchone()[0]
            servers = con.execute("SELECT COUNT(*) FROM server_history").fetchone()[0]
            latest = con.execute(
                "SELECT MAX(ts) FROM snapshots").fetchone()[0]
        finally:
            con.close()
        watch = read_watchlist()
        lines = [
            f"tracking {'on' if self._tracking() else 'off'}",
            f"users {users} · changes {snaps} · nicks {nicks}",
            f"names {names} · avatars {avatars} · bios {bios}",
            f"banners {banners} · servers {servers}",
            f"last recorded {fmt_ts(latest) if latest else 'never'}",
            f"queued {len(self._queued)}",
            f"watchlist {len(watch) or 'everyone'}",
        ]
        await ui.send(ctx, ui.panel("history status", lines))

    @history.command(name="watch", description="Only track these users (id, comma separated)")
    async def history_watch(self, ctx, *, ids: str = ""):
        new = {int(x) for x in ids.replace(",", " ").split() if x.strip().isdigit()}
        if not new:
            await ui.send(ctx, ui.err("history watch <id> [id...]"))
            return
        existing = read_watchlist()
        existing |= new
        WATCH_FILE.parent.mkdir(parents=True, exist_ok=True)
        WATCH_FILE.write_text("\n".join(str(i) for i in sorted(existing)) + "\n")
        await ui.send(ctx, ui.ok(f"watching {len(existing)} user(s)"))

    @history.command(name="unwatch", description="Remove a user from the watchlist")
    async def history_unwatch(self, ctx, *, ids: str = ""):
        drop = {int(x) for x in ids.replace(",", " ").split() if x.strip().isdigit()}
        existing = read_watchlist() - drop
        WATCH_FILE.write_text("\n".join(str(i) for i in sorted(existing)) + "\n")
        await ui.send(ctx, ui.ok(f"watchlist now {len(existing)} user(s)"))

    @history.command(name="watchlist", description="Show the watchlist")
    async def history_watchlist(self, ctx):
        watch = sorted(read_watchlist())
        await ui.send(ctx, ui.panel("watchlist", [str(i) for i in watch[:20]] or ["everyone"]))

    @commands.command(name="histsnipe", aliases=["hs"], description="Last deleted message (history buffer)")
    async def histsnipe(self, ctx, channel_id: int = None):
        cid = channel_id or ctx.channel.id
        entry = self._snipe_cache.get(cid)
        if not entry:
            await ui.send(ctx, ui.note("nothing deleted in this channel yet"))
            return
        author = entry.get("author") or str(entry.get("author_id"))
        lines = [f"author {author}", f"time {entry.get('time')}",
                 f"content {entry.get('content', '')[:300]}"]
        await ui.send(ctx, ui.panel("hist snipe", lines), 15)

    @commands.command(name="histedit", aliases=["he"], description="Last pre-edit message (history buffer)")
    async def histedit(self, ctx, channel_id: int = None):
        cid = channel_id or ctx.channel.id
        entry = self._esnipe_cache.get(cid)
        if not entry:
            await ui.send(ctx, ui.note("no edits recorded for this channel"))
            return
        lines = [f"author {entry.get('author')}", f"time {entry.get('time')}",
                 f"before {entry.get('before', '')[:300]}",
                 f"after {entry.get('after', '')[:300]}"]
        await ui.send(ctx, ui.panel("hist edit", lines), 15)

    # --- db tools -----------------------------------------------------
    @commands.group(name="db", invoke_without_command=True, description="tracker/history.db tools")
    async def db(self, ctx):
        await ui.send(ctx, ui.panel("db", [
            "info · file size, schema",
            "stats · row counts per table",
            "user <@u> · raw record",
            "search <text> · scan history values",
            "top [n] · most recorded users",
        ]))

    @db.command(name="info", description="Database file info")
    async def db_info(self, ctx):
        exists = DB_PATH.exists()
        size = f"{DB_PATH.stat().st_size / 1024:.1f} KB" if exists else "missing"
        tables = []
        if exists:
            con = open_db()
            try:
                tables = [r[0] for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            finally:
                con.close()
        lines = [f"path {DB_PATH}", f"size {size}", f"tables {', '.join(tables) or '-'}"]
        await ui.send(ctx, ui.panel("db info", lines))

    @db.command(name="stats", description="Row counts per table")
    async def db_stats(self, ctx):
        con = open_db()
        try:
            tables = [r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
            lines = [f"{t} {con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]}"
                     for t in sorted(tables)]
        finally:
            con.close()
        await ui.send(ctx, ui.panel("db stats", lines), 12)

    @db.command(name="user", description="Raw stored record for a user")
    async def db_user(self, ctx, user: discord.User = None):
        if user is None:
            await ui.send(ctx, ui.err("db user <@user|id>"))
            return
        con = open_db()
        try:
            row = con.execute("SELECT * FROM users WHERE user_id = ?", (str(user.id),)).fetchone()
        finally:
            con.close()
        if row is None:
            await ui.send(ctx, ui.note(f"{user} not in db — say something while tracking is on"))
            return
        lines = [f"{k} {row[k]}" for k in row.keys() if row[k] not in (None, "")]
        await ui.send(ctx, ui.panel(f"db · {user}", lines), 15)

    @db.command(name="search", description="Search recorded history values")
    async def db_search(self, ctx, *, term: str = ""):
        if not term:
            await ui.send(ctx, ui.err("db search <text>"))
            return
        like = f"%{term}%"
        hits = []
        con = open_db()
        try:
            for table, column in (("users", "username"), ("users", "global_name"),
                                  ("name_history", "username"), ("bio_history", "bio")):
                cur = con.execute(
                    f"SELECT user_id, {column} FROM {table} WHERE {column} LIKE ? LIMIT 10",
                    (like,))
                hits.extend(f"{table}: {r[0]} {r[1]}" for r in cur.fetchall())
        finally:
            con.close()
        await ui.send(ctx, ui.panel(f"search '{term}'", hits[:15] or ["no matches"]), 15)

    @db.command(name="top", description="Most recorded users")
    async def db_top(self, ctx, n: int = 10):
        con = open_db()
        try:
            cur = con.execute(
                "SELECT user_id, COUNT(*) AS c FROM snapshots GROUP BY user_id"
                " ORDER BY c DESC LIMIT ?", (max(1, min(n, 25)),))
            lines = [f"{r[0]} · {r[1]} changes" for r in cur.fetchall()]
        finally:
            con.close()
        await ui.send(ctx, ui.panel("most recorded", lines or ["no snapshots"]), 12)


def setup(bot):
    bot.add_cog(History(bot))
