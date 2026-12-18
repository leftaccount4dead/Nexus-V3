import asyncio
import json
import random
import re
import time
from datetime import datetime, timedelta

import aiohttp
import discord
from discord.ext import commands

from core import api, store, ui

AWAY_MARK = "-# 💤 stepped away"

# Used by the optional anti-GC DM warning when no custom text is set.
DM_WARNING_DEFAULTS = [
    "dont add me to gcs",
    "why did you add me",
    "caught in 4K",
    "i dont know you",
    "leave me alone",
]


def away_line(since: int, reason: str = "") -> str:
    line = f"{AWAY_MARK} <t:{since}:R>"
    if reason:
        line += f" — {reason[:80]}"
    return line


def _afk_cfg() -> dict:
    """AFK state persisted in config so hot-reloads/restarts can't wipe it."""
    cfg = store.section("afk") or {}
    return {
        "enabled": bool(cfg.get("enabled", False)),
        "reason": str(cfg.get("reason", "") or ""),
        "eta": str(cfg.get("eta", "") or ""),
        "since": int(cfg.get("since", 0) or 0),
    }


class User(commands.Cog):
    category = "user"

    def __init__(self, bot):
        self.bot = bot
        self._purge_stale_listeners(bot)
        saved = _afk_cfg()
        self._afk = saved["enabled"]
        self._afk_reason = saved["reason"] or None
        self._afk_eta = saved["eta"] or None
        self._afk_since_unix = saved["since"]
        self._afk_last_reply = {}
        self._afk_sent = set()  # ids of reply lines we sent (echo guard)
        self._afk_cooldown = timedelta(seconds=15)  # per-user reply throttle
        self._rpc_task = None
        self._rpc_running = False
        if self._afk:
            print(f"[afk] restored from config · {self._afk_reason or 'no reason'}")

    def _purge_stale_listeners(self, bot):
        """Drop zombie listeners left behind by past hot-reloads.

        Listeners registered manually with bot.add_listener are NOT removed
        by remove_cog — only @Cog.listener ones are — so every reload used
        to leave the old bound method listening forever (with its old AFK
        state).  Identify strays by their cog's class name/module.
        """
        def stale(fn):
            inst = getattr(fn, "__self__", None)
            if inst is None or inst is self:
                return False
            cls = type(inst)
            return cls.__name__ == "User" and cls.__module__ == "cogs.user"

        events = getattr(bot, "extra_events", None)
        if not isinstance(events, dict):
            return
        for event in ("on_message", "on_private_channel_create"):
            pool = events.get(event)
            if isinstance(pool, list):
                kept = [fn for fn in pool if not stale(fn)]
                removed = len(pool) - len(kept)
                if removed:
                    events[event] = kept
                    print(f"[afk] purged {removed} stale listener(s) · {event}")

    def _agc(self):
        return store.section("antigc")

    def _afk_on_cooldown(self, user_id):
        last = self._afk_last_reply.get(user_id)
        if not last:
            return False
        return datetime.now() - last < self._afk_cooldown

    def _afk_log(self, author, channel, content):
        try:
            data = store.load_json(store.DATA_DIR / "afk_log.json", [])
            data.append({
                "who": str(author),
                "who_id": author.id,
                "channel_id": getattr(channel, "id", None),
                "content": (content or "")[:200],
                "time": datetime.now().isoformat(),
            })
            store.save_json(store.DATA_DIR / "afk_log.json", data[-100:])
        except Exception:
            pass

    @commands.Cog.listener()
    async def on_message(self, message):
        if message.author.bot:
            return
        if message.author.id == self.bot.user.id:
            self._afk_check_self_message(message)
            return
        dm = isinstance(message.channel, discord.DMChannel)
        mentioned = self.bot.user in message.mentions
        # @everyone/@here is not a direct mention of you
        if getattr(message, "mention_everyone", False) and not mentioned:
            return
        if not (dm or mentioned):
            return
        if not self._afk:
            return
        uid = message.author.id
        if self._afk_on_cooldown(uid):
            print(f"[afk] throttled {uid}")
            return
        self._afk_log(message.author, message.channel, message.content)
        since = self._afk_since_unix or int(time.time())
        try:
            msg = await message.channel.send(
                away_line(since, self._afk_reason or ""), delete_after=12)
            self._afk_sent.add(msg.id)
            self._afk_last_reply[uid] = datetime.now()
            print(f"[afk] replied to {uid} in {getattr(message.channel, 'id', '?')}")
        except Exception as exc:
            print(f"[afk] reply failed: {type(exc).__name__}: {exc}")

    def _afk_check_self_message(self, message):
        """Silently end AFK the moment you send a real message anywhere."""
        try:
            if not self._afk:
                return
            content = message.content or ""
            if not content.strip():
                return  # forwards / embed-only echoes carry no content
            if message.id in self._afk_sent:
                self._afk_sent.discard(message.id)
                return  # our own away line
            if content.startswith(AWAY_MARK):
                return  # race: away line echo before _sent registration
            # bot-output echoes below must never count as "you talking":
            if "\x1b" in content:
                return  # ansi menus
            if "```" in content:
                return  # fenced panels — ui.ok echoes have no ANSI, only backticks (used to kill AFK instantly)
            try:
                prefixes = tuple(store.get_prefixes())
            except Exception:
                prefixes = ("!",)
            if prefixes and content.startswith(prefixes):
                return  # command invocations aren't chatting
            self._afk = False
            self._afk_reason = None
            self._afk_eta = None
            store.update_section("afk", {"enabled": False})
            print("[afk] ended · you sent a message")
        except Exception:
            pass

    @commands.command(name="afk", description="Smart AFK — stepped-away auto-reply + digest")
    async def user_afk(self, ctx, *, reason: str = None):
        low = (reason or "").strip().lower()
        if low in ("off", "disable"):
            self._afk = False
            self._afk_reason = None
            self._afk_eta = None
            self._afk_last_reply.clear()
            store.update_section("afk", {"enabled": False})
            print("[afk] off · manual")
            await ui.send(ctx, ui.ok("afk off"))
            return
        if low in ("on", "enable"):
            reason = None  # keyword, not a reason
        reason, _, eta = (reason or "").partition("|")
        since = int(time.time())
        self._afk = True
        self._afk_reason = reason.strip() or None
        self._afk_eta = eta.strip() or None
        self._afk_since_unix = since
        self._afk_last_reply.clear()
        store.save_json(store.DATA_DIR / "afk_log.json", [])
        store.update_section("afk", {
            "enabled": True,
            "reason": self._afk_reason or "",
            "eta": self._afk_eta or "",
            "since": since,
        })
        print(f"[afk] on · {self._afk_reason or 'no reason'}"
              + (f" · back {self._afk_eta}" if self._afk_eta else ""))
        await ui.send(ctx, ui.ok(f"afk set · {self._afk_reason or 'no reason'}"
                                 + (f" · back {self._afk_eta}" if self._afk_eta else "")))

    @commands.command(name="unafk", description="Come back from AFK")
    async def unafk(self, ctx):
        self._afk = False
        self._afk_reason = None
        self._afk_eta = None
        self._afk_last_reply.clear()
        store.update_section("afk", {"enabled": False})
        print("[afk] off · manual")
        await ui.send(ctx, ui.ok("welcome back · check afklog for what you missed"))

    @commands.command(name="afklog", aliases=["afkdigest"], description="Show what you missed while AFK")
    async def afklog(self, ctx):
        data = store.load_json(store.DATA_DIR / "afk_log.json", [])
        if not data:
            await ui.send(ctx, ui.note("nothing missed while afk"))
            return
        lines = [f"{e.get('who')}: {(e.get('content') or '')[:80]}" for e in data[-15:]]
        await ui.send(ctx, ui.panel(f"missed while afk ({len(data)})", lines), 20)

    @commands.Cog.listener()
    async def on_private_channel_create(self, channel):
        cfg = self._agc()
        if not cfg.get("enabled"):
            return
        if not isinstance(channel, discord.GroupChannel):
            return
        owner_id = channel.owner.id if channel.owner else None
        wl = [int(x) for x in cfg.get("whitelist", [])]
        bl = [int(x) for x in cfg.get("blacklist", [])]
        if owner_id in wl:
            return
        if owner_id in bl or owner_id not in wl:
            # Rename before leaving if configured
            rename_text = cfg.get("rename_on_leave", "").strip()
            if rename_text:
                try:
                    await channel.edit(name=rename_text)
                except Exception:
                    pass
            
            # Leave text (optional — only fires when enabled AND set)
            msg = (cfg.get("leave_message", "") or "").strip()
            if cfg.get("send_leave_msg") and msg and not cfg.get("silent"):
                try:
                    await channel.send(msg[:200])
                except Exception:
                    pass

            # DM warning (optional): DM the owner a random/custom warning
            if cfg.get("dm_warning"):
                owner = getattr(channel, "owner", None)
                if (owner is not None
                        and getattr(owner, "id", None) != getattr(self.bot.user, "id", None)):
                    dm_text = ((cfg.get("dm_warning_text", "") or "").strip()
                               or random.choice(DM_WARNING_DEFAULTS))
                    try:
                        await owner.send(dm_text)
                    except Exception:
                        pass

            await api.leave_group_silent(self.bot.http.token, channel.id)
            if cfg.get("webhook_url"):
                try:
                    async with aiohttp.ClientSession() as session:
                        await session.post(
                            cfg["webhook_url"],
                            json={"content": f"left gc {channel.id} from {owner_id}"},
                        )
                except Exception:
                    pass

    @commands.group(name="antigc", aliases=["agc"], invoke_without_command=True, description="Anti group-chat invite settings")
    async def antigc(self, ctx):
        c = self._agc()
        leave = (c.get("leave_message", "") or "").strip()
        leave_on = bool(c.get("send_leave_msg") and leave and not c.get("silent"))
        dm_custom = (c.get("dm_warning_text", "") or "").strip()
        if c.get("dm_warning"):
            dm = dm_custom or "(random default messages)"
        else:
            dm = "off"
        wl_n = len(c.get("whitelist", []))
        bl_n = len(c.get("blacklist", []))
        lines = [
            f"{'Status':<13}| {'Enabled' if c.get('enabled') else 'Disabled'}",
            f"{'Leave text':<13}| {leave if leave_on else 'off'}",
            f"{'DM warning':<13}| {dm}",
            f"{'Whitelisted':<13}| {wl_n} {'user' if wl_n == 1 else 'users'}",
            f"{'Tracking':<13}| {bl_n} {'user' if bl_n == 1 else 'users'}",
        ]
        await ui.send(ctx, ui.panel("Anti-GC Status", lines))

    @antigc.command(name="on", aliases=["enable"], description="Enable anti group-chat invites")
    async def antigc_on(self, ctx):
        store.update_section("antigc", {"enabled": True})
        await ui.send(ctx, ui.ok("antigc on"))

    @antigc.command(name="off", aliases=["disable"], description="Disable anti group-chat invites")
    async def antigc_off(self, ctx):
        store.update_section("antigc", {"enabled": False})
        await ui.send(ctx, ui.ok("antigc off"))

    @antigc.command(name="msg", aliases=["message"], description="Set anti-GC leave message mode")
    async def antigc_msg(self, ctx, mode: str = None):
        cfg = self._agc()
        if mode is None:
            enabled = cfg.get("send_leave_msg", True)
            await ui.send(ctx, ui.note(f"send message: {'enabled' if enabled else 'disabled'}"))
            return
        val = mode.lower().strip()
        if val in ("on", "1", "true", "yes", "enable"):
            store.update_section("antigc", {"send_leave_msg": True})
            await ui.send(ctx, ui.ok("leave message enabled"))
        elif val in ("off", "0", "false", "no", "disable"):
            store.update_section("antigc", {"send_leave_msg": False})
            await ui.send(ctx, ui.ok("leave message disabled"))
        else:
            await ui.send(ctx, ui.err("use on/off"))

    @antigc.command(name="rename", description="Set rename text for blacklisted leavers")
    async def antigc_rename(self, ctx, *, text: str = None):
        if text is None or text.strip() == "":
            store.update_section("antigc", {"rename_on_leave": ""})
            await ui.send(ctx, ui.ok("rename on leave disabled"))
            return
        if len(text) > 100:
            await ui.send(ctx, ui.err("max 100 characters"))
            return
        store.update_section("antigc", {"rename_on_leave": text[:100]})
        await ui.send(ctx, ui.ok(f"will rename gc to: {text[:30]}"))

    @antigc.command(name="leavetext", aliases=["leave_text", "lt"],
                    description="Leave text (optional): set text, on, or off")
    async def antigc_leavetext(self, ctx, *, text: str = None):
        cfg = self._agc()
        low = (text or "").strip().lower()
        if not text:
            cur = (cfg.get("leave_message", "") or "").strip()
            state = cur if (cfg.get("send_leave_msg") and cur) else "off"
            await ui.send(ctx, ui.note(f"leave text: {state}"))
            return
        if low in ("off", "disable", "none", "clear"):
            store.update_section("antigc", {"send_leave_msg": False})
            await ui.send(ctx, ui.ok("leave text off"))
            return
        if low in ("on", "enable"):
            if not (cfg.get("leave_message", "") or "").strip():
                await ui.send(ctx, ui.err("no text saved yet: antigc leavetext <text>"))
                return
            store.update_section("antigc", {"send_leave_msg": True})
            await ui.send(ctx, ui.ok("leave text on"))
            return
        store.update_section("antigc",
                             {"leave_message": text.strip()[:200], "send_leave_msg": True})
        await ui.send(ctx, ui.ok(f"leave text set · {text.strip()[:60]}"))

    @antigc.command(name="dmwarning", aliases=["dmw", "dm_warn"],
                    description="DM the GC owner when leaving: on / off / custom text")
    async def antigc_dmwarning(self, ctx, *, text: str = None):
        cfg = self._agc()
        low = (text or "").strip().lower()
        if not text:
            cur = (cfg.get("dm_warning_text", "") or "").strip()
            state = (cur or "random default messages") if cfg.get("dm_warning") else "off"
            await ui.send(ctx, ui.note(f"dm warning: {state}"))
            return
        if low in ("off", "disable"):
            store.update_section("antigc", {"dm_warning": False})
            await ui.send(ctx, ui.ok("dm warning off"))
            return
        if low in ("on", "enable"):
            store.update_section("antigc", {"dm_warning": True})
            await ui.send(ctx, ui.ok("dm warning on · random default messages"))
            return
        store.update_section("antigc",
                             {"dm_warning": True, "dm_warning_text": text.strip()[:200]})
        await ui.send(ctx, ui.ok(f"dm warning set · {text.strip()[:60]}"))

    _REMOVERS = ("remove", "rm", "del", "delete", "un")

    async def _agc_list(self, ctx, name: str, user_id: str, action: str):
        """!antigc whitelist/blacklist <user id> [remove]"""
        other = "blacklist" if name == "whitelist" else "whitelist"
        verb = "whitelisted" if name == "whitelist" else "blacklisted"
        first = (user_id or "").strip()
        second = (action or "").strip()
        if first.lower() in ("add", *self._REMOVERS) and second:
            first, second = second, first
        uid = re.sub(r"[^\d]", "", first)  # accepts raw ids and <@!id> mentions
        cfg = self._agc()
        cur = [int(x) for x in cfg.get(name, [])]
        if not uid:
            if not first:
                ids = [str(x) for x in cur]
                if not ids:
                    await ui.send(ctx, ui.note(f"{name} is empty"))
                else:
                    await ui.send(ctx, ui.panel(f"{name} ({len(ids)})", ids[:20]), 15)
                return
            await ui.send(ctx, ui.err(f"user id required: antigc {name} <user id>"))
            return
        if len(uid) < 5:
            await ui.send(ctx, ui.err("that doesn't look like a user id"))
            return
        uid_int = int(uid)
        if second.lower() in self._REMOVERS:
            if uid_int not in cur:
                await ui.send(ctx, ui.note(f"not in {name}"))
                return
            store.update_section("antigc", {name: [x for x in cur if x != uid_int]})
            await ui.send(ctx, ui.ok(f"removed from {name}"))
            return
        if uid_int in cur:
            await ui.send(ctx, ui.note(f"already in {name}"))
            return
        moved = ""
        oth = [int(x) for x in cfg.get(other, [])]
        if uid_int in oth:
            store.update_section("antigc", {other: [x for x in oth if x != uid_int]})
            moved = f" · dropped from {other}"
        store.update_section("antigc", {name: cur + [uid_int]})
        await ui.send(ctx, ui.ok(f"{verb} {uid}{moved}"))

    @antigc.command(name="whitelist", aliases=["wl"],
                    description="Whitelist a user id (never leave their GCs)")
    async def antigc_whitelist(self, ctx, user_id: str = "", action: str = ""):
        await self._agc_list(ctx, "whitelist", user_id, action)

    @antigc.command(name="blacklist", aliases=["bl", "tracking"],
                    description="Blacklist a user id (auto-leave their GCs)")
    async def antigc_blacklist(self, ctx, user_id: str = "", action: str = ""):
        await self._agc_list(ctx, "blacklist", user_id, action)

    @commands.command(name="gcwhitelist", aliases=["gwl"], description="Whitelist a user for group chats")
    async def gcwhitelist(self, ctx, user: discord.User):
        cfg = self._agc()
        wl = list(cfg.get("whitelist", []))
        if user.id not in wl:
            wl.append(user.id)
        store.update_section("antigc", {"whitelist": wl})
        await ui.send(ctx, ui.ok(f"whitelisted {user.name}"))

    @commands.command(name="gcunwhitelist", aliases=["gcuwl"], description="Remove a user from the GC whitelist")
    async def gcunwhitelist(self, ctx, user: discord.User):
        cfg = self._agc()
        wl = [x for x in cfg.get("whitelist", []) if int(x) != user.id]
        store.update_section("antigc", {"whitelist": wl})
        await ui.send(ctx, ui.ok("removed from whitelist"))

    @commands.command(name="gcblacklist", aliases=["gcbl"], description="Blacklist a user from group chats")
    async def gcblacklist(self, ctx, user: discord.User):
        cfg = self._agc()
        bl = list(cfg.get("blacklist", []))
        if user.id not in bl:
            bl.append(user.id)
        store.update_section("antigc", {"blacklist": bl})
        await ui.send(ctx, ui.ok(f"blacklisted {user.name}"))

    @commands.command(name="gcunblacklist", aliases=["gcubl"], description="Remove a user from the GC blacklist")
    async def gcunblacklist(self, ctx, user: discord.User):
        cfg = self._agc()
        bl = [x for x in cfg.get("blacklist", []) if int(x) != user.id]
        store.update_section("antigc", {"blacklist": bl})
        await ui.send(ctx, ui.ok("removed from blacklist"))

    @commands.command(name="gclist", aliases=["gcl"], description="List GC whitelist/blacklist")
    async def gclist(self, ctx):
        c = self._agc()
        wl_count = len(c.get('whitelist', []))
        bl_count = len(c.get('blacklist', []))
        await ui.send(
            ctx,
            ui.panel(
                "gc config",
                [
                    f"{ui.G}whitelist{ui.R} · {wl_count} users",
                    f"{ui.G}blacklist{ui.R}  · {bl_count} users",
                    f"{ui.G}send msg{ui.R}   · {'on' if c.get('send_leave_msg', True) else 'off'}",
                    f"{ui.G}message{ui.R}    · {c.get('leave_message', '')[:40]}",
                    f"{ui.G}rename{ui.R}     · {c.get('rename_on_leave', '') or 'none'}",
                ],
            ),
        )

    @commands.command(name="gcmsg", description="Set the group-chat leave message")
    async def gcmsg(self, ctx, *, text: str):
        if len(text) > 200:
            await ui.send(ctx, ui.err("max 200 characters"))
            return
        store.update_section("antigc", {"leave_message": text[:200]})
        await ui.send(ctx, ui.ok(f"leave message set"))

    @commands.command(name="avatar", aliases=["av"], description="Show a user's avatar (!pfp opens the profile menu)")
    async def avatar(self, ctx, user: discord.User = None):
        u = user or self.bot.user
        await ctx.send(ui.avatar_url(u, size=1024, fmt=None))

    @commands.command(name="setbio", description="Set your profile bio")
    async def setbio(self, ctx, *, text: str):
        status, body = await api.request(
            "PATCH",
            "/users/@me/profile",
            self.bot.http.token,
            data=json.dumps({"bio": text[:190]}),
        )
        await ui.send(ctx, ui.ok("bio updated") if status == 200 else ui.err(str(body)))

    @commands.command(name="setpronoun", description="Set your pronouns")
    async def setpronoun(self, ctx, *, text: str):
        status, body = await api.request(
            "PATCH",
            "/users/@me/profile",
            self.bot.http.token,
            data=json.dumps({"pronouns": text[:40]}),
        )
        await ui.send(ctx, ui.ok("pronouns updated") if status == 200 else ui.err(str(body)))

    @commands.command(name="setglobalname", description="Set your display name")
    async def setglobalname(self, ctx, *, name: str):
        status, body = await api.request(
            "PATCH",
            "/users/@me",
            self.bot.http.token,
            data=json.dumps({"global_name": name[:32]}),
        )
        await ui.send(ctx, ui.ok("name updated") if status == 200 else ui.err(str(body)))

    @commands.command(name="stealpfp", aliases=["stealavatar"], description="Copy someone's avatar onto your account")
    async def stealpfp(self, ctx, user: discord.User):
        url = ui.avatar_url(user, size=1024)
        async with aiohttp.ClientSession() as session:
            async with session.get(url) as resp:
                data = await resp.read()
        # upload avatar via base64
        import base64

        b64 = base64.b64encode(data).decode()
        status, body = await api.request(
            "PATCH",
            "/users/@me",
            self.bot.http.token,
            data=json.dumps({"avatar": f"data:image/png;base64,{b64}"}),
        )
        await ui.send(ctx, ui.ok("avatar copied") if status == 200 else ui.err(str(body)))

    @commands.command(name="mutualservers", aliases=["mutuals", "sharedservers"], description="List mutual servers with a user")
    async def mutualservers(self, ctx, user: discord.User):
        if user.id == self.bot.user.id:
            await ui.send(ctx, ui.panel("guilds", [str(g.name) for g in self.bot.guilds[:10]]), 10)
            return
        mutual = [g for g in self.bot.guilds if g.get_member(user.id)]
        if not mutual:
            await ui.send(ctx, ui.note(f"no mutual servers with {user.name}"))
            return
        lines = [g.name for g in mutual[:15]]
        await ui.send(ctx, ui.panel(f"mutual servers ({len(mutual)})", lines), 10)

    @commands.command(name="accountage", aliases=["age"], description="Show account creation age")
    async def accountage(self, ctx, user: discord.User = None):
        target = user or self.bot.user
        created = target.created_at
        now = datetime.now(created.tzinfo)
        age = now - created
        days = age.days
        years, remainder = divmod(days, 365)
        months, days = divmod(remainder, 30)
        lines = [
            f"user {target.name}",
            f"created {created.strftime('%Y-%m-%d %H:%M:%S UTC')}",
            f"age {years}y {months}m {days}d",
            f"total days {age.days}",
        ]
        await ui.send(ctx, ui.panel("account age", lines))

    # --- mutualfriends ---
    @commands.command(name="mutualfriends", aliases=["mf"], description="List mutual friends with a user")
    async def mutualfriends(self, ctx, user: discord.User):
        # Discord doesn't expose mutual friends via API
        await ui.send(ctx, ui.note("Friends list not accessible via API"), 6)

    @staticmethod
    def _tracker_rows(user_id, limit: int = 200):
        """Read-only pull from the standalone tracker's SQLite DB."""
        import sqlite3

        path = store.ROOT / "tracker" / "history.db"
        if not path.exists():
            return None
        uri = f"file:{path}?mode=ro"
        try:
            con = sqlite3.connect(uri, uri=True)
            try:
                cur = con.execute(
                    "SELECT ts, kind, old, new FROM snapshots"
                    " WHERE user_id = ? ORDER BY ts DESC LIMIT ?",
                    (int(user_id), limit),
                )
                return cur.fetchall()
            finally:
                con.close()
        except Exception:
            return None

    @staticmethod
    def _avatar_url(user_id, avatar_hash: str) -> str:
        if not avatar_hash:
            return "none"
        ext = "gif" if avatar_hash.startswith("a_") else "png"
        return f"https://cdn.discordapp.com/avatars/{user_id}/{avatar_hash}.{ext}?size=1024"

    @commands.command(name="who", aliases=["wh"],
                       description="Deep lookup: live profile plus recorded name/avatar history")
    async def who(self, ctx, user: discord.User = None):
        target = user or ctx.author
        try:
            created = target.created_at.strftime("%Y-%m-%d")
        except Exception:
            created = "?"
        await ctx.send(ui.panel(f"who · {target}", [
            f"username {target.name}",
            f"id {target.id}",
            f"created {created}",
            f"bot {'yes' if target.bot else 'no'}",
            f"avatar {target.avatar_url if target.avatar else 'none'}",
        ]))
        rows = self._tracker_rows(target.id)
        if rows is None:
            await ctx.send(ui.panel("history", ["tracker DB not found — run tracker/track.py first"]))
            return
        if not rows:
            await ctx.send(ui.panel("history", ["no changes recorded yet (clock starts on first sight)"]))
            return
        seen, lines = set(), []
        for _ts, kind, old, new in rows:
            if kind.startswith("nick@"):
                label = f"nick {kind.split('@', 1)[1]}"
            elif kind in ("username", "global_name", "avatar", "banner"):
                label = kind
            else:
                continue
            key = (label, new)
            if key in seen:
                continue
            seen.add(key)
            if kind == "avatar" and new:
                new = self._avatar_url(target.id, new)
            lines.append(f"{label}: {old or '?'} -> {new or '?'}")
            if len(lines) >= 12:
                break
        await ctx.send(ui.panel(f"history ({len(rows)} changes)", lines or ["nothing to show"]))

    # --- collectibles (ported from zipp plugins/user/profile.py) ---
    @staticmethod
    def _collectible_type(item: dict) -> str:
        items = item.get("items", []) or []
        if not items:
            return "Unknown"
        kind = (items[0] or {}).get("type")
        return {0: "Decoration", 1: "Profile Effect", 2: "Nameplate"}.get(kind, "Unknown")

    async def _fetch_collectibles(self, token: str):
        status, body = await api.request(
            "GET", "/users/@me/collectibles-purchases?variants_return_style=2", token
        )
        if status != 200:
            return None
        return body if isinstance(body, list) else []

    @commands.command(name="listdecos", aliases=["collectibles", "decos", "listowned"],
                      description="List owned avatar decorations / effects / nameplates")
    async def listdecos(self, ctx):
        items = await self._fetch_collectibles(self.bot.http.token)
        if items is None:
            await ui.send(ctx, ui.err("could not fetch collectibles"))
            return
        if not items:
            await ui.send(ctx, ui.note("no collectibles owned"))
            return
        order = {"Decoration": 0, "Profile Effect": 1, "Nameplate": 2}
        items.sort(key=lambda c: order.get(self._collectible_type(c), 99))
        lines = [f"{i}. {c.get('name', '?')[:40]} · {self._collectible_type(c)}"
                 for i, c in enumerate(items[:20], 1)]
        lines.append("use changedeco/changeprofile/changenameplate <index>")
        await ui.send(ctx, ui.panel(f"collectibles ({len(items)})", lines), 20)

    async def _apply_collectible(self, ctx, index: int, want: str):
        items = await self._fetch_collectibles(self.bot.http.token)
        if items is None:
            await ui.send(ctx, ui.err("could not fetch collectibles"))
            return
        order = {"Decoration": 0, "Profile Effect": 1, "Nameplate": 2}
        items.sort(key=lambda c: order.get(self._collectible_type(c), 99))
        if index < 1 or index > len(items):
            await ui.send(ctx, ui.err(f"index 1-{len(items)} · see listdecos"))
            return
        picked = items[index - 1]
        if self._collectible_type(picked) != want:
            await ui.send(ctx, ui.err(f"#{index} is {self._collectible_type(picked)}, not {want}"))
            return
        sku = picked.get("sku_id")
        if not sku:
            await ui.send(ctx, ui.err("item has no sku_id"))
            return
        if want == "Profile Effect":
            status, body = await api.request(
                "PATCH", "/users/@me/profile", self.bot.http.token,
                data=json.dumps({"profile_effect_sku_id": str(sku)}),
            )
        elif want == "Nameplate":
            status, body = await api.request(
                "PATCH", "/users/@me", self.bot.http.token,
                data=json.dumps({"nameplate_sku_id": str(sku)}),
            )
        else:
            status, body = await api.request(
                "PATCH", "/users/@me", self.bot.http.token,
                data=json.dumps({"avatar_decoration_sku_id": str(sku)}),
            )
        if status in (200, 204):
            await ui.send(ctx, ui.ok(f"{want} set · {picked.get('name', '?')[:40]}"))
        else:
            await ui.send(ctx, ui.err(f"failed HTTP {status}"))

    @commands.command(name="changedeco", aliases=["setdeco", "setavatardecoration"],
                      description="Equip an avatar decoration by listdecos index")
    async def changedeco(self, ctx, index: int = 0):
        await self._apply_collectible(ctx, index, "Decoration")

    @commands.command(name="changeprofile", aliases=["changeeffect", "setprofile"],
                      description="Equip a profile effect by listdecos index")
    async def changeprofile(self, ctx, index: int = 0):
        await self._apply_collectible(ctx, index, "Profile Effect")

    @commands.command(name="changenameplate", aliases=["setplate", "setnameplate"],
                      description="Equip a nameplate by listdecos index")
    async def changenameplate(self, ctx, index: int = 0):
        await self._apply_collectible(ctx, index, "Nameplate")

    @commands.command(name="cleardeco", aliases=["cleardecor"], description="Remove avatar decoration")
    async def cleardeco(self, ctx):
        status, _ = await api.request(
            "PATCH", "/users/@me", self.bot.http.token,
            data=json.dumps({"avatar_decoration_sku_id": None}),
        )
        await ui.send(ctx, ui.ok("decoration cleared") if status in (200, 204) else ui.err(f"HTTP {status}"))

    @commands.command(name="clearprofile", aliases=["cleareffect"], description="Remove profile effect")
    async def clearprofile(self, ctx):
        status, _ = await api.request(
            "PATCH", "/users/@me/profile", self.bot.http.token,
            data=json.dumps({"profile_effect_sku_id": None}),
        )
        await ui.send(ctx, ui.ok("effect cleared") if status in (200, 204) else ui.err(f"HTTP {status}"))

    @commands.command(name="clearnameplate", aliases=["clearplate"], description="Remove nameplate")
    async def clearnameplate(self, ctx):
        status, _ = await api.request(
            "PATCH", "/users/@me", self.bot.http.token,
            data=json.dumps({"nameplate_sku_id": None}),
        )
        await ui.send(ctx, ui.ok("nameplate cleared") if status in (200, 204) else ui.err(f"HTTP {status}"))

    @commands.command(name="clearall", aliases=["clearcollectibles"], description="Remove all equipped collectibles")
    async def clearall(self, ctx):
        s1, _ = await api.request(
            "PATCH", "/users/@me", self.bot.http.token,
            data=json.dumps({"avatar_decoration_sku_id": None, "nameplate_sku_id": None}),
        )
        s2, _ = await api.request(
            "PATCH", "/users/@me/profile", self.bot.http.token,
            data=json.dumps({"profile_effect_sku_id": None}),
        )
        ok = s1 in (200, 204) and s2 in (200, 204)
        await ui.send(ctx, ui.ok("all collectibles cleared") if ok else ui.err("clear failed"))

    @commands.command(name="setbanner", description="Set your banner from an image URL")
    async def setbanner(self, ctx, url: str = ""):
        if not url:
            await ui.send(ctx, ui.err("setbanner <image url>"))
            return
        import base64 as _b64

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as resp:
                    if resp.status != 200:
                        await ui.send(ctx, ui.err("download failed"))
                        return
                    data = await resp.read()
                    ctype = resp.headers.get("Content-Type", "")
            fmt = "gif" if "gif" in ctype else "png"
            payload = {"banner": f"data:image/{fmt};base64,{_b64.b64encode(data).decode()}"}
            status, body = await api.request(
                "PATCH", "/users/@me", self.bot.http.token, data=json.dumps(payload)
            )
            await ui.send(ctx, ui.ok("banner updated") if status == 200 else ui.err(str(body)[:120]))
        except Exception as exc:
            await ui.send(ctx, ui.err(str(exc)[:120]))

    @commands.command(name="stealbanner", description="Copy someone's banner onto your account")
    async def stealbanner(self, ctx, user: discord.User = None):
        if user is None:
            await ui.send(ctx, ui.err("stealbanner <@user>"))
            return
        import base64 as _b64

        status, profile = await api.request("GET", f"/users/{user.id}/profile", self.bot.http.token)
        banner_hash = ((profile or {}).get("user") or {}).get("banner") if status == 200 else None
        if not banner_hash:
            await ui.send(ctx, ui.note("user has no banner"))
            return
        fmt = "gif" if str(banner_hash).startswith("a_") else "png"
        url = f"https://cdn.discordapp.com/banners/{user.id}/{banner_hash}.{fmt}?size=1024"
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as resp:
                    data = await resp.read()
            payload = {"banner": f"data:image/{fmt};base64,{_b64.b64encode(data).decode()}"}
            ok, body = await api.request(
                "PATCH", "/users/@me", self.bot.http.token, data=json.dumps(payload)
            )
            await ui.send(ctx, ui.ok("banner copied") if ok == 200 else ui.err(str(body)[:120]))
        except Exception as exc:
            await ui.send(ctx, ui.err(str(exc)[:120]))

    @commands.command(name="stealbio", description="Copy someone's bio")
    async def stealbio(self, ctx, user: discord.User = None):
        if user is None:
            await ui.send(ctx, ui.err("stealbio <@user>"))
            return
        status, profile = await api.request("GET", f"/users/{user.id}/profile", self.bot.http.token)
        bio = ((profile or {}).get("user") or {}).get("bio") if status == 200 else None
        if not bio:
            await ui.send(ctx, ui.note("user has no bio"))
            return
        ok, body = await api.request(
            "PATCH", "/users/@me/profile", self.bot.http.token,
            data=json.dumps({"bio": str(bio)[:190]}),
        )
        await ui.send(ctx, ui.ok("bio copied") if ok == 200 else ui.err(str(body)[:120]))

    @commands.command(name="stealpronoun", aliases=["stealpronouns"], description="Copy someone's pronouns")
    async def stealpronoun(self, ctx, user: discord.User = None):
        if user is None:
            await ui.send(ctx, ui.err("stealpronoun <@user>"))
            return
        status, profile = await api.request("GET", f"/users/{user.id}/profile", self.bot.http.token)
        pronouns = ((profile or {}).get("user") or {}).get("pronouns") if status == 200 else None
        if not pronouns:
            await ui.send(ctx, ui.note("user has no pronouns"))
            return
        ok, body = await api.request(
            "PATCH", "/users/@me/profile", self.bot.http.token,
            data=json.dumps({"pronouns": str(pronouns)[:40]}),
        )
        await ui.send(ctx, ui.ok("pronouns copied") if ok == 200 else ui.err(str(body)[:120]))

    @commands.command(name="copyprofile", aliases=["cloneprofile"], description="Copy avatar + banner + bio + pronouns from a user")
    async def copyprofile(self, ctx, user: discord.User = None):
        if user is None:
            await ui.send(ctx, ui.err("copyprofile <@user>"))
            return
        import base64 as _b64

        # avatar
        try:
            url = ui.avatar_url(user, size=1024)
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as resp:
                    data = await resp.read()
            await api.request(
                "PATCH", "/users/@me", self.bot.http.token,
                data=json.dumps({"avatar": f"data:image/png;base64,{_b64.b64encode(data).decode()}"}),
            )
        except Exception:
            pass
        # profile fields
        status, profile = await api.request("GET", f"/users/{user.id}/profile", self.bot.http.token)
        if status == 200:
            src = (profile or {}).get("user") or {}
            patch = {}
            if src.get("bio"):
                patch["bio"] = str(src["bio"])[:190]
            if src.get("pronouns"):
                patch["pronouns"] = str(src["pronouns"])[:40]
            if patch:
                await api.request("PATCH", "/users/@me/profile", self.bot.http.token,
                                  data=json.dumps(patch))
        await ui.send(ctx, ui.ok(f"copied profile from {user.name} (avatar+bio+pronouns)"))

    @commands.command(name="bio", description="Show a user's bio")
    async def bio(self, ctx, user: discord.User = None):
        target = user or self.bot.user
        status, profile = await api.request("GET", f"/users/{target.id}/profile", self.bot.http.token)
        text = ((profile or {}).get("user") or {}).get("bio") if status == 200 else None
        await ui.send(ctx, ui.panel("bio", [str(text or "no bio")[:400]]))

    @commands.command(name="pronouns", aliases=["pronoun"], description="Show a user's pronouns")
    async def pronouns(self, ctx, user: discord.User = None):
        target = user or self.bot.user
        status, profile = await api.request("GET", f"/users/{target.id}/profile", self.bot.http.token)
        text = ((profile or {}).get("user") or {}).get("pronouns") if status == 200 else None
        await ui.send(ctx, ui.panel("pronouns", [str(text or "none")[:100]]))

    @commands.command(name="displayname", aliases=["globalname"], description="Show a user's display name")
    async def displayname(self, ctx, user: discord.User = None):
        target = user or self.bot.user
        info = await api.get_user(self.bot.http.token, target.id) or {}
        await ui.send(ctx, ui.panel("display name", [str(info.get("global_name") or target.name)[:100]]))

    @commands.command(name="setdisplayname", aliases=["setname"], description="Set your display name")
    async def setdisplayname(self, ctx, *, name: str = ""):
        if not name:
            await ui.send(ctx, ui.err("setdisplayname <name>"))
            return
        status, body = await api.request(
            "PATCH", "/users/@me", self.bot.http.token,
            data=json.dumps({"global_name": name[:32]}),
        )
        await ui.send(ctx, ui.ok("name updated") if status == 200 else ui.err(str(body)[:120]))

    @commands.command(name="stealname", aliases=["copyname"], description="Copy someone's display name")
    async def stealname(self, ctx, user: discord.User = None):
        if user is None:
            await ui.send(ctx, ui.err("stealname <@user>"))
            return
        info = await api.get_user(self.bot.http.token, user.id) or {}
        name = info.get("global_name") or user.name
        status, body = await api.request(
            "PATCH", "/users/@me", self.bot.http.token,
            data=json.dumps({"global_name": str(name)[:32]}),
        )
        await ui.send(ctx, ui.ok("name copied") if status == 200 else ui.err(str(body)[:120]))


def setup(bot):
    bot.add_cog(User(bot))
