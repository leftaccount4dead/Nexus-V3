"""Standalone Discord profile tracker.

Runs on your own machine under your own account token(s) and records
PUBLIC profile changes it already receives over the gateway:

  usernames, display names, avatar hashes, banner hashes, server nicknames

Storage is local SQLite (tracker/history.db). Nothing is uploaded anywhere.

Run it, leave it on, stop it with Ctrl+C. Start it again any time —
tracking resumes and only NEW changes are appended.

Tokens (accounts you own):
  tracker/tokens.txt          one token per line (# = comment), or
  TRACKER_TOKENS env var      comma-separated tokens

Optional watchlist (track ONLY these user ids, one per line):
  tracker/watch.txt            (these are profile-fetched at startup,
                                even if never seen on the gateway)

Usage:
  python tracker/track.py
  python tracker/track.py --db tracker/history.db --refresh 60
  python tracker/track.py --history 1474837366094172281   (print + exit)
"""

import argparse
import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import discord  # noqa: E402

from store import TrackerStore  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB = os.path.join(HERE, "history.db")
DEFAULT_TOKENS_FILE = os.path.join(HERE, "tokens.txt")
DEFAULT_WATCH_FILE = os.path.join(HERE, "watch.txt")

PROFILE_API = "https://discord.com/api/v9"
PROFILE_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)


def load_tokens(path: str):
    tokens = []
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip().strip("\"'")
                if line and not line.startswith("#"):
                    tokens.append(line)
    env = os.environ.get("TRACKER_TOKENS", "")
    for part in env.replace(";", ",").split(","):
        part = part.strip().strip("\"'")
        if part:
            tokens.append(part)
    seen, out = set(), []
    for token in tokens:
        if token not in seen:
            seen.add(token)
            out.append(token)
    return out


def load_watchlist(path: str):
    ids = set()
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line and not line.startswith("#") and line.isdigit():
                    ids.add(int(line))
    return ids


def avatar_url(user_id, avatar_hash: str) -> str:
    if not avatar_hash:
        return ""
    ext = "gif" if avatar_hash.startswith("a_") else "png"
    return f"https://cdn.discordapp.com/avatars/{user_id}/{avatar_hash}.{ext}?size=1024"


def harvest(obj, found: dict):
    """Collect {user_id: {username, global_name, avatar}} from a raw payload."""
    try:
        if isinstance(obj, dict):
            uid = obj.get("id")
            if uid is not None and any(k in obj for k in ("username", "global_name", "avatar")):
                try:
                    uid = int(uid)
                except (TypeError, ValueError):
                    uid = None
                if uid is not None:
                    entry = found.setdefault(uid, {})
                    for key in ("username", "global_name", "avatar"):
                        if obj.get(key):
                            entry[key] = str(obj[key])
            for value in obj.values():
                harvest(value, found)
        elif isinstance(obj, list):
            for value in obj:
                harvest(value, found)
    except Exception:
        pass
    return found


def harvest_nicks(payload: dict):
    """Yield (user_id, guild_id, nick) pairs from a MESSAGE_CREATE-ish payload."""
    try:
        if not isinstance(payload, dict):
            return
        guild_id = payload.get("guild_id")
        member = payload.get("member")
        author = payload.get("author")
        if isinstance(member, dict) and isinstance(author, dict) and guild_id:
            nick = member.get("nick")
            if nick:
                yield int(author["id"]), int(guild_id), str(nick)
    except Exception:
        return


def main():
    parser = argparse.ArgumentParser(description="Standalone Discord profile tracker")
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--tokens-file", default=DEFAULT_TOKENS_FILE)
    parser.add_argument("--watch-file", default=DEFAULT_WATCH_FILE)
    parser.add_argument("--refresh", type=float, default=60.0,
                        help="minutes between banner re-checks (0 = off)")
    parser.add_argument("--history", default=None,
                        help="print recorded history for a user id and exit")
    args = parser.parse_args()

    store = TrackerStore(args.db)

    if args.history:
        rows = store.history(args.history)
        latest = store.latest(args.history)
        print(f"latest: {latest}")
        for ts, kind, old, new in rows:
            print(f"[{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ts))}] {kind}: {old} -> {new}")
        store.close()
        return

    tokens = load_tokens(args.tokens_file)
    if not tokens:
        print("no tokens: fill tracker/tokens.txt or set TRACKER_TOKENS")
        store.close()
        sys.exit(1)
    watchlist = load_watchlist(args.watch_file)
    print(f"tracker on: {len(tokens)} token(s), db={args.db}"
          + (f", watching {len(watchlist)} user(s)" if watchlist else ", watching everyone seen"))

    profile_queue: asyncio.Queue = asyncio.Queue()

    def wanted(user_id: int) -> bool:
        return not watchlist or user_id in watchlist

    def note(label: str, user_id: int, changes):
        if not changes:
            return
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        for kind, old, new in changes:
            print(f"[{stamp}] [{label}] {user_id} {kind}: {old} -> {new}", flush=True)

    def make_client(label: str):
        intents = discord.Intents.default()
        try:
            intents.presences = True
            intents.members = True
        except Exception:
            pass
        try:
            client = discord.Client(
                intents=intents,
                member_cache_flags=discord.MemberCacheFlags.all(),
            )
        except TypeError:
            client = discord.Client()

        @client.event
        async def on_socket_response(msg):
            try:
                if not isinstance(msg, dict):
                    return
                data = msg.get("d") or {}
                for uid, fields in harvest(data, {}).items():
                    if wanted(uid):
                        note(label, uid, store.record(uid, **fields))
                        if "avatar" in fields:
                            profile_queue.put_nowait(uid)
                for uid, gid, nick in harvest_nicks(data):
                    if wanted(uid):
                        note(label, uid, store.record(uid, nick=nick, guild_id=gid))
            except Exception:
                pass

        @client.event
        async def on_member_update(before, after):
            try:
                nick = getattr(after, "nick", None)
                gid = getattr(getattr(after, "guild", None), "id", None)
                if nick and gid and wanted(after.id):
                    note(label, after.id, store.record(after.id, nick=nick, guild_id=gid))
            except Exception:
                pass

        @client.event
        async def on_user_update(before, after):
            try:
                if wanted(after.id):
                    fields = {}
                    if getattr(after, "name", None):
                        fields["username"] = after.name
                    avatar = getattr(after, "avatar", None)
                    if avatar:
                        fields["avatar"] = avatar
                    note(label, after.id, store.record(after.id, **fields))
            except Exception:
                pass

        @client.event
        async def on_ready():
            me = client.user
            print(f"tracker [{label}] online as {me} ({me.id})", flush=True)

        return client

    async def profile_worker(token_cycle):
        import aiohttp

        seen_queued = set()
        idx = 0
        while True:
            try:
                uid = await profile_queue.get()
            except asyncio.CancelledError:
                raise
            if uid in seen_queued:
                continue
            seen_queued.add(uid)
            token = token_cycle[idx % len(token_cycle)]
            idx += 1
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(
                        f"{PROFILE_API}/users/{uid}",
                        headers={"Authorization": token, "User-Agent": PROFILE_UA},
                        timeout=15,
                    ) as resp:
                        if resp.status != 200:
                            continue
                        body = json.loads(await resp.text())
                fields = {}
                for key in ("username", "global_name", "avatar", "banner"):
                    if body.get(key):
                        fields[key] = str(body[key])
                if wanted(uid):
                    note("profile", uid, store.record(uid, **fields))
            except Exception:
                pass
            await asyncio.sleep(1.2)

    async def refresh_loop(token_cycle):
        if args.refresh <= 0:
            return
        while True:
            await asyncio.sleep(args.refresh * 60)
            for uid in store.known_ids():
                if wanted(uid):
                    profile_queue.put_nowait(uid)

    async def runner():
        clients = [make_client(f"tok{i + 1}") for i in range(len(tokens))]
        for uid in watchlist:
            profile_queue.put_nowait(uid)
        worker = asyncio.create_task(profile_worker(tokens))
        refresher = asyncio.create_task(refresh_loop(tokens))
        try:
            await asyncio.gather(*(c.start(t, bot=False) for c, t in zip(clients, tokens)))
        finally:
            worker.cancel()
            refresher.cancel()
            store.close()

    try:
        asyncio.run(runner())
    except KeyboardInterrupt:
        print("\ntracker off")


if __name__ == "__main__":
    main()
