import asyncio
import platform
import time
from datetime import datetime

import discord
import psutil
from discord.ext import commands

from core import api, store, ui

CATEGORIES = {
    "chatpack": "traps, replies, packing tools",
    "developer": "hosting, eval, system tools",
    "general": "prefix, info, away, persona",
    "misc": "reactions, voice, custom status",
    "user": "profile, friends, boost, presence",
    "utilities": "snipe, sniper, history, db, webhook, copy",
    "pfp": "server avatars, nicknames, names",
}

# Honest health tags. Default is stable; only exceptions are listed.
# beta  = known shaky, needs work
# bad   = destructive or spam-risky, think before running
# Everything else graduated: verified working by the owner.
COMMAND_HEALTH = {
    "vc join": "beta", "vc leave": "beta", "vc mute": "beta",
    "vc unmute": "beta", "vc deafen": "beta", "vc undeafen": "beta",
    "vc status": "beta",
    "badge time": "beta", "badge variety": "beta", "badge catalog": "beta",
    "badge games": "beta",
    "setstatusall": "beta", "reactdelay": "beta", "who": "beta",
    "calc": "beta", "calc solve": "beta", "calc factor": "beta",
    "calc expand": "beta", "calc diff": "beta", "calc integrate": "beta",
    "calc limit": "beta",
    "dmbomb": "bad", "massdm": "bad", "nukechannel": "bad",
    "autobeef": "bad", "outlast": "bad", "protect": "bad",
}

HEALTH_PATH = store.DATA_DIR / "cmd_health.json"



class General(commands.Cog):
    category = "general"

    def __init__(self, bot):
        self.bot = bot
        self._away = False
        self._away_reason = None
        self._away_since = None
        self._guild_rotation_task = None
        cfg = store.load_config().get("guild_rotation", {})
        self._guild_rotation_ids = list(cfg.get("guild_ids") or [])
        self._guild_rotation_delay = max(float(cfg.get("delay", 120) or 120), 1.0)
        self.bot.add_listener(self._away_listener, "on_message")

    def _save_guild_rotation(self, guild_ids=None, delay=None, enabled=None):
        cfg = store.load_config()
        block = cfg.setdefault("guild_rotation", {})
        if guild_ids is not None:
            block["guild_ids"] = [str(g).strip() for g in guild_ids if str(g).strip()]
        if delay is not None:
            block["delay"] = max(float(delay), 1.0)
        if enabled is not None:
            block["enabled"] = bool(enabled)
        cfg["guild_rotation"] = block
        store.save_config(cfg)

    async def _guild_identity_loop(self, guild_ids: list[str], delay: float):
        ids = [str(g).strip() for g in guild_ids if str(g).strip()]
        if not ids:
            return
        while True:
            try:
                for guild_id in ids:
                    await api.set_guild_identity(self.bot.http.token, guild_id)
                    await asyncio.sleep(max(float(delay), 1.0))
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(5)

    async def _stop_guild_rotation(self):
        if self._guild_rotation_task and not self._guild_rotation_task.done():
            self._guild_rotation_task.cancel()
        self._guild_rotation_task = None
        self._guild_rotation_ids = []
        self._save_guild_rotation(guild_ids=[], delay=self._guild_rotation_delay, enabled=False)

    def _cmds_for_category(self, cat: str):
        out = []
        for cmd in self.bot.commands:
            cog = cmd.cog
            if cog and getattr(cog, "category", None) == cat:
                desc = (cmd.help or cmd.description or "").split("\n")[0]
                out.append((cmd.name, desc[:60]))
        out.sort(key=lambda x: x[0])
        return out

    def _category_page(self, cat: str, page: int):
        cmds = self._cmds_for_category(cat)
        total = max(1, (len(cmds) + ui.PER_PAGE - 1) // ui.PER_PAGE)
        page = max(1, min(page, total))
        start = (page - 1) * ui.PER_PAGE
        chunk = cmds[start : start + ui.PER_PAGE]
        text = ui.help_menu_category(
            cat, CATEGORIES.get(cat, ""), chunk, page, total
        )
        return text, total

    async def _send_root_menu(self, ctx):
        name = self.bot.user.name if self.bot.user else "selfbot"
        try:
            await ctx.send(ui.help_menu_root(CATEGORIES, name))
        except Exception:
            await ctx.send(ui.panel("commands", [f"!user · !chatpack · !rpc · !menu"]))

    async def _send_category_menu(self, ctx, cat: str, page: int = 1):
        text, _ = self._category_page(cat, page)
        try:
            await ctx.send(text)
        except Exception:
            await ctx.send(ui.panel(cat, ["use !cmdinfo <name> for details"]))

    @commands.command(name="help", aliases=["h", "menu", "cmds"], description="Show command menus")
    async def help_cmd(self, ctx, *, arg: str = None):
        cat = None
        page = 1
        if arg:
            parts = arg.lower().split()
            if parts[0] in CATEGORIES:
                cat = parts[0]
                if len(parts) > 1 and parts[1].isdigit():
                    page = int(parts[1])
        if cat:
            await self._send_category_menu(ctx, cat, page)
        else:
            await self._send_root_menu(ctx)

    async def _category_shortcut(self, ctx, cat: str, page: int = 1):
        await self._send_category_menu(ctx, cat, page)

    @commands.command(name="cmdinfo", aliases=["cinfo", "hcmd"], description="Show what a command does (or bot health overview)")
    async def cmdinfo(self, ctx, *, name: str = None):
        if not name:
            await ctx.send(self._health_overview())
            return
        cmd = self.bot.get_command(name)
        if not cmd:
            await ui.send(ctx, ui.err("command not found"))
            return
        await ctx.send(ui.help_menu_command(cmd, self._health_of(cmd)))

    @staticmethod
    def _health_overrides() -> dict:
        data = store.load_json(HEALTH_PATH, {})
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _health_of(cmd, overrides: dict = None) -> str:
        key = cmd.qualified_name.lower()
        if overrides is None:
            overrides = General._health_overrides()
        if key in overrides:
            return overrides[key]
        if key in COMMAND_HEALTH:
            return COMMAND_HEALTH[key]
        name = cmd.name.lower()
        if name in overrides:
            return overrides[name]
        return COMMAND_HEALTH.get(name, "stable")

    def _health_overview(self) -> str:
        all_cmds = []

        def walk(cmds):
            for cmd in cmds:
                all_cmds.append(cmd)
                sub = getattr(cmd, "commands", None)
                if sub:
                    walk(sub)

        walk(self.bot.commands)
        overrides = self._health_overrides()
        buckets = {"stable": [], "beta": [], "bad": []}
        for cmd in all_cmds:
            buckets[self._health_of(cmd, overrides)].append(cmd.qualified_name)
        return ui.health_menu(len(all_cmds), len(buckets["stable"]),
                              buckets["beta"], buckets["bad"])

    def _is_dev(self, user_id: int) -> bool:
        if getattr(self.bot, "is_host_child", False):
            return False
        cfg = store.load_config()
        return user_id in cfg.get("developer_ids", []) or (
            self.bot.user is not None and user_id == self.bot.user.id
        )

    @commands.command(name="cmdhealth", aliases=["chealth", "markcmd"],
                       description="Label a command stable, beta, or bad")
    async def cmdhealth(self, ctx, target: str = None, *, status: str = ""):
        """Label a command's health: cmdhealth <command> <stable|beta|bad|reset>."""
        if not self._is_dev(ctx.author.id):
            await ui.send(ctx, ui.err("developer only"))
            return
        if not target or target.lower() == "list":
            overrides = self._health_overrides()
            lines = [f"{name} · {state}" for name, state in sorted(overrides.items())]
            await ui.send(ctx, ui.panel("health overrides", lines or ["none"]), 12)
            return
        cmd = self.bot.get_command(target)
        if not cmd:
            await ui.send(ctx, ui.err("command not found"))
            return
        status = status.lower().strip()
        overrides = self._health_overrides()
        key = cmd.qualified_name.lower()
        if status in ("reset", "clear", "default"):
            overrides.pop(key, None)
            store.save_json(HEALTH_PATH, overrides)
            await ui.send(ctx, ui.ok(f"'{key}' back to default ({self._health_of(cmd, overrides)})"))
            return
        if status not in ("stable", "beta", "bad"):
            await ui.send(ctx, ui.err("usage: cmdhealth <command> <stable|beta|bad|reset>"))
            return
        overrides[key] = status
        store.save_json(HEALTH_PATH, overrides)
        await ui.send(ctx, ui.ok(f"'{key}' marked {status}"))

    def _reload_prefix(self):
        self.bot.command_prefix = store.get_prefixes()

    @commands.command(name="prefix", aliases=["pref"], description="Show the current prefix")
    async def prefix_cmd(self, ctx):
        p = store.load_config()["prefix"]["main"]
        await ui.send(ctx, ui.note(f"main prefix is `{p}`"))

    @commands.command(name="setprefix", description="Set the main prefix")
    async def setprefix(self, ctx, new_prefix: str):
        if new_prefix.lower() == "none":
            store.set_main_prefix("")
            self._reload_prefix()
            await ui.send(ctx, ui.ok("prefix removed"))
            return
        if len(new_prefix) != 1:
            await ui.send(ctx, ui.err("single character only"))
            return
        store.set_main_prefix(new_prefix)
        self._reload_prefix()
        await ui.send(ctx, ui.ok(f"prefix is now `{new_prefix}`"))

    @commands.command(name="changeprefix", aliases=["cp"], description="Change the main prefix")
    async def changeprefix(self, ctx, p: str):
        if len(p) != 1:
            await ui.send(ctx, ui.err("single character only"))
            return
        store.set_main_prefix(p)
        self._reload_prefix()
        await ui.send(ctx, ui.ok(f"prefix is now `{p}`"))

    @commands.command(name="addprefix", aliases=["ap", "addsprefix", "asp"], description="Add a sub prefix")
    async def addprefix(self, ctx, p: str):
        if len(p) != 1:
            await ui.send(ctx, ui.err("single character only"))
            return
        if store.add_sub_prefix(p):
            self._reload_prefix()
            await ui.send(ctx, ui.ok(f"added `{p}`"))
        else:
            await ui.send(ctx, ui.err("could not add (duplicate or max 5)"))

    @commands.command(name="removeprefix", aliases=["rp", "removesprefix", "rsp"], description="Remove a sub prefix")
    async def removeprefix(self, ctx, p: str):
        if store.remove_sub_prefix(p):
            self._reload_prefix()
            await ui.send(ctx, ui.ok(f"removed `{p}`"))
        else:
            await ui.send(ctx, ui.warn("not in subprefixes"))

    @commands.command(name="listprefixes", aliases=["lp", "listsprefixes", "lsp"], description="List all prefixes")
    async def listprefixes(self, ctx):
        cfg = store.load_config()["prefix"]
        subs = ", ".join(f"`{s}`" for s in cfg["subs"]) or "none"
        await ui.send(ctx, ui.panel("prefixes", [f"main `{cfg['main']}`", f"subs {subs}"]))

    async def _away_listener(self, message):
        if message.author.bot:
            return
        if self._away and message.author.id == self.bot.user.id:
            self._away = False
            self._away_reason = None
            self._away_since = None
            return
        if self._away and message.author.id != self.bot.user.id:
            dm = isinstance(message.channel, discord.DMChannel)
            if dm or self.bot.user in message.mentions:
                reason = self._away_reason or "away"
                try:
                    await message.channel.send(
                        f"{self.bot.user.mention} is away — {reason}",
                        delete_after=12,
                    )
                except Exception:
                    pass

    @commands.command(name="away", aliases=["afkauto"], description="Simple away auto-reply")
    async def away(self, ctx, *, reason: str = None):
        self._away = True
        self._away_reason = reason
        self._away_since = datetime.now()
        await ui.send(ctx, ui.ok(f"away · {reason or 'no reason'}"), 6)

    def _status_map(self):
        return {
            "online": discord.Status.online,
            "idle": discord.Status.idle,
            "dnd": discord.Status.dnd,
            "invisible": discord.Status.invisible,
        }

    @commands.command(name="ram", description="Show bot RAM usage")
    async def ram(self, ctx):
        mem_mb = psutil.Process().memory_info().rss / (1024 ** 2)
        await ui.send(ctx, ui.panel("ram", [f"{mem_mb:.2f} MB used"]))

    @commands.command(name="info", description="Show uptime, latency, and system stats")
    async def info(self, ctx):
        mem = psutil.virtual_memory()
        swap = psutil.swap_memory()
        cpu = psutil.cpu_percent(interval=None)
        try:
            cpu_freq = psutil.cpu_freq().current
        except Exception:
            cpu_freq = None
        started = getattr(self.bot, "start_time", None)
        uptime_seconds = int(time.time() - started) if started else 0
        lines = [
            f"uptime {uptime_seconds}s",
            f"ws {int(self.bot.latency * 1000)}ms",
            f"guilds {len(self.bot.guilds)}",
            f"users {len(self.bot.users)}",
            f"memory {mem.used / (1024 ** 3):.2f} GB / {mem.total / (1024 ** 3):.2f} GB",
            f"swap {swap.used / (1024 ** 3):.2f} GB / {swap.total / (1024 ** 3):.2f} GB",
            f"cpu {cpu:.2f}%",
            f"clock {cpu_freq:.2f} MHz" if cpu_freq is not None else "clock n/a",
            f"platform {platform.system()} {platform.release()}",
        ]
        await ui.send(ctx, ui.panel("info", lines), 12)

    @commands.command(name="ping", aliases=["rtt", "latency", "ms"], description="Show gateway and API latency")
    async def ping(self, ctx):
        t0 = time.perf_counter()
        status, _ = await api.request("GET", "/gateway", self.bot.http.token)
        api_ms = int((time.perf_counter() - t0) * 1000)
        ws_ms = int(self.bot.latency * 1000)
        await ui.send(ctx, ui.panel("ping", [f"ws {ws_ms}ms", f"api {api_ms}ms"]))

    async def _send_rg_menu(self, ctx):
        status = "running" if self._guild_rotation_task and not self._guild_rotation_task.done() else "stopped"
        ids = self._guild_rotation_ids or []
        saved = store.load_config().get("guild_rotation", {})
        saved_ids = saved.get("guild_ids") or []
        body = [
            f"{ui.C}◆ GUILD ROTATION{ui.R}",
            f"{ui.M}├─ status{ui.R}    {status}",
            f"{ui.M}├─ delay{ui.R}     {self._guild_rotation_delay}s",
            f"{ui.M}├─ guilds{ui.R}    {len(ids) or len(saved_ids)}",
            f"{ui.M}└─ config{ui.R}    {saved_ids[:3] if saved_ids else 'empty'}",
            "",
            f"{ui.Y}✦ USAGE{ui.R}",
            f"  !rg <delay> <guild_id1> <guild_id2>",
            f"  !rg <guild_id1> <guild_id2>",
            f"  !rg delay <seconds>",
            f"  !rg stop",
            f"  !rg status",
            f"  !rg menu",
            "",
            f"{ui.D}note: Discord exposes guild badge/color via guild identity{ui.R}",
        ]
        await ui.send(ctx, ui.panel("rg menu", body), 12)

    @commands.group(name="rg", aliases=["guildrotate", "guildrot"], invoke_without_command=True, description="Cycle guild identity across servers on a timer")
    async def rg(self, ctx, *, arg: str = None):
        if arg is None or arg.strip().lower() in {"menu", "help"}:
            await self._send_rg_menu(ctx)
            return

        text = (arg or "").strip()
        guild_ids = []
        delay = self._guild_rotation_delay

        if text:
            parts = text.split()
            if len(parts) > 1 and parts[0].replace(".", "", 1).replace("-", "", 1).isdigit():
                try:
                    delay = max(float(parts[0]), 1.0)
                    guild_ids = api.parse_guild_ids(" ".join(parts[1:]))
                except ValueError:
                    guild_ids = api.parse_guild_ids(text)
            else:
                guild_ids = api.parse_guild_ids(text)

        if not guild_ids:
            if self._guild_rotation_task and not self._guild_rotation_task.done():
                await ui.send(ctx, ui.note(f"guild rotation active · delay {delay}s"))
                return
            await ui.send(ctx, ui.err("usage: !rg <delay> <guild_id1> <guild_id2> or !rg <guild_id1> <guild_id2>"))
            return

        if self._guild_rotation_task and not self._guild_rotation_task.done():
            await self._stop_guild_rotation()

        self._guild_rotation_delay = float(delay)
        self._guild_rotation_ids = guild_ids
        self._save_guild_rotation(guild_ids=guild_ids, delay=self._guild_rotation_delay, enabled=True)
        self._guild_rotation_task = asyncio.create_task(
            self._guild_identity_loop(guild_ids, self._guild_rotation_delay)
        )
        await ui.send(ctx, ui.ok(f"guild rotation started · {len(guild_ids)} ids · {self._guild_rotation_delay}s"), 8)

    @rg.command(name="menu", description="Show guild rotation menu")
    async def rg_menu(self, ctx):
        await self._send_rg_menu(ctx)

    @rg.command(name="stop", description="Stop guild rotation")
    async def rg_stop(self, ctx):
        await self._stop_guild_rotation()
        await ui.send(ctx, ui.ok("guild rotation stopped"), 6)

    @rg.command(name="delay", description="Set guild rotation delay")
    async def rg_delay(self, ctx, seconds: float):
        try:
            value = max(float(seconds), 1.0)
        except ValueError:
            await ui.send(ctx, ui.err("delay must be a number"))
            return
        self._guild_rotation_delay = value
        self._save_guild_rotation(guild_ids=self._guild_rotation_ids, delay=value, enabled=bool(self._guild_rotation_task and not self._guild_rotation_task.done()))
        await ui.send(ctx, ui.ok(f"guild rotation delay set to {value}s"), 6)

    @rg.command(name="status", description="Show guild rotation status")
    async def rg_status(self, ctx):
        status = "running" if self._guild_rotation_task and not self._guild_rotation_task.done() else "stopped"
        ids = self._guild_rotation_ids or []
        await ui.send(
            ctx,
            ui.panel("guild rotation", [f"status {status}", f"delay {self._guild_rotation_delay}s", f"guilds {len(ids)}"]),
            8,
        )

    @commands.command(name="userinfo", aliases=["ui", "whois"], description="Show a user's account info")
    async def userinfo(self, ctx, member: discord.Member = None):
        target = member or self.bot.user
        lines = [
            f"name {target.name}",
            f"id {target.id}",
            f"created {target.created_at.strftime('%Y-%m-%d')}",
        ]
        if hasattr(target, "joined_at") and target.joined_at:
            lines.append(f"joined {target.joined_at.strftime('%Y-%m-%d')}")
        await ui.send(ctx, ui.panel("user", lines), 10)

    @commands.command(name="about", aliases=["vesta", "botinfo", "bi"], description="Show bot info")
    async def about(self, ctx):
        n = len(self.bot.commands)
        await ui.send(
            ctx,
            ui.panel("about", [f"commands {n}", f"latency {int(self.bot.latency*1000)}ms"]),
        )

    # --- nuke ---
    @commands.command(name="nukechannel", aliases=["nukech"], description="Clone then delete this channel (fresh reset)")
    async def nukechannel(self, ctx):
        ch = ctx.channel
        pos = ch.position
        new = await ch.clone()
        await ch.delete()
        await new.edit(position=pos)
        await new.send(ui.panel("done", ["channel reset"]))

    # --- stats ---
    @commands.command(name="stats", description="Show uptime, memory, and cache stats")
    async def stats(self, ctx):
        uptime = int(time.time() - getattr(self.bot, "start_time", time.time()))
        hours, remainder = divmod(uptime, 3600)
        minutes, seconds = divmod(remainder, 60)
        uptime_str = f"{hours}h {minutes}m {seconds}s"
        mem = psutil.virtual_memory()
        lines = [
            f"uptime {uptime_str}",
            f"memory {psutil.Process().memory_info().rss / (1024 ** 2):.1f} MB",
            f"cogs loaded {len(self.bot.cogs)}",
            f"guilds {len(self.bot.guilds)}",
            f"channels {sum(len(g.channels) for g in self.bot.guilds)}",
            f"users cached {len(self.bot.users)}",
            f"latency {int(self.bot.latency * 1000)}ms",
        ]
        await ui.send(ctx, ui.panel("stats", lines))

    # --- guildinfo ---
    @commands.command(name="guildinfo", aliases=["gi", "serverinfo", "si"], description="Show server details")
    async def guildinfo(self, ctx, guild_id: int = None):
        if guild_id:
            guild = self.bot.get_guild(guild_id) or await self.bot.fetch_guild(guild_id)
        else:
            guild = ctx.guild
        if not guild:
            await ui.send(ctx, ui.err("guild not found"))
            return
        owner = await self.bot.fetch_user(guild.owner_id) if guild.owner_id else None
        lines = [
            f"name {guild.name}",
            f"id {guild.id}",
            f"owner {owner.name if owner else 'unknown'} ({guild.owner_id})",
            f"created {guild.created_at.strftime('%Y-%m-%d')}",
            f"members {guild.member_count or 'unknown'}",
            f"channels {len(guild.channels)}",
            f"roles {len(guild.roles)}",
            f"emojis {len(guild.emojis)}",
            f"region {guild.region or 'auto'}",
        ]
        await ui.send(ctx, ui.panel("guild", lines), 12)

    # --- memberinfo ---
    @commands.command(name="memberinfo", aliases=["mi", "member", "minfo"], description="Show detailed member info")
    async def memberinfo(self, ctx, user: discord.User = None):
        if not user:
            user = ctx.author
        lines = [
            f"name {user.name}#{user.discriminator}",
            f"id {user.id}",
            f"avatar {user.avatar_url if user.avatar else 'none'}",
            f"created {user.created_at.strftime('%Y-%m-%d')}",
            f"bot {user.bot}",
            f"system {user.system}",
        ]
        if isinstance(user, discord.Member) and ctx.guild:
            member = ctx.guild.get_member(user.id)
            if member:
                lines.insert(2, f"joined {member.joined_at.strftime('%Y-%m-%d')}")
                lines.append(f"roles {len(member.roles)}")
                lines.append(f"top_role {member.top_role.name if member.top_role else 'none'}")
        await ui.send(ctx, ui.panel("member", lines), 12)

    @commands.command(name="urban", aliases=["ud"], description="Look up a word on Urban Dictionary")
    async def urban(self, ctx, *, term: str = ""):
        """Ported from zipp plugins/general/information.py."""
        import aiohttp as _aio

        if not term:
            await ui.send(ctx, ui.err("urban <word>"))
            return
        try:
            async with _aio.ClientSession() as session:
                async with session.get(
                    "https://api.urbandictionary.com/v0/define",
                    params={"term": term},
                ) as resp:
                    if resp.status != 200:
                        await ui.send(ctx, ui.err("lookup failed"))
                        return
                    data = await resp.json()
        except Exception as exc:
            await ui.send(ctx, ui.err(f"lookup failed: {exc}"[:100]))
            return
        items = (data or {}).get("list") or []
        if not items:
            await ui.send(ctx, ui.note(f"no results for '{term[:60]}'"))
            return
        top = items[0]
        definition = str(top.get("definition", "")).replace("[", "").replace("]", "")
        example = str(top.get("example", "")).replace("[", "").replace("]", "")
        lines = [
            f"word {top.get('word', term)[:60]}",
            f"def {definition[:400]}",
            f"ex {example[:250]}" if example.strip() else "ex none",
            f"+{top.get('thumbs_up', 0)} / -{top.get('thumbs_down', 0)}",
        ]
        await ui.send(ctx, ui.panel("urban", lines), 20)

    @commands.command(name="define", aliases=["def", "dict"],
                      description="Urban Dictionary lookup: define <word> [short|long] [page]")
    async def define(self, ctx, *, text: str = ""):
        """Urban Dictionary lookup as a boxed menu (no key needed).

        !define hello        → top definition card (default)
        !define hello long   → page through every definition + example
        !define hello long 3 → jump to page 3
        The flag is optional and stripped from the end, so multi-word
        phrases work: !define take out long
        """
        import aiohttp as _aio
        import re as _re

        short_flags = {"short", "s", "summary", "sum"}
        long_flags = {"long", "l", "full", "detailed"}
        words = (text or "").split()
        mode = "short"
        page = 1
        if len(words) > 1 and words[-1].isdigit():
            page = max(1, int(words[-1]))
            mode = "long"
            words = words[:-1]
        if words and words[-1].lower() in short_flags | long_flags:
            last = words[-1].lower()
            mode = "short" if last in short_flags else "long"
            words = words[:-1]
        phrase = " ".join(words).strip()
        if not phrase:
            await ui.send(ctx, ui.err("define <word> [short|long]"))
            return

        def _clean(raw):
            # UD markup: [linked text](url) → linked text; squash newlines
            s = _re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", str(raw or ""))
            s = s.replace("[", "").replace("]", "")
            return " ".join(s.split())

        try:
            async with _aio.ClientSession() as session:
                async with session.get(
                        "https://api.urbandictionary.com/v0/define",
                        params={"term": phrase.lower()},
                        timeout=_aio.ClientTimeout(total=15)) as resp:
                    status = resp.status
                    data = await resp.json() if resp.status == 200 else None
        except Exception as exc:
            await ui.send(ctx, ui.err(f"lookup failed: {exc}"[:100]))
            return
        if status != 200:
            await ui.send(ctx, ui.err("lookup failed"))
            return
        items = [item for item in ((data or {}).get("list") or [])
                 if _clean(item.get("definition"))]
        if not items:
            await ui.send(ctx, ui.note(f"no definition for '{phrase[:60]}'"))
            return
        word = str(items[0].get("word") or phrase)[:60]
        if mode == "short":
            rows = [("def", _clean(items[0].get("definition"))[:280]),
                    ("votes", f"+{items[0].get('thumbs_up', 0)}"
                              f" / -{items[0].get('thumbs_down', 0)}")]
            footer = None
            if len(items) > 1:
                footer = [f"define {phrase} long"
                          f" · +{len(items) - 1} more definitions"]
            text_out = ui.define_menu(word[:26], rows, footer)
        else:
            total = len(items)
            if page > total:
                page = total
            item = items[page - 1]
            rows = [("def", _clean(item.get("definition"))[:300])]
            example = _clean(item.get("example"))[:200]
            if example:
                rows.append(("ex", example))
            rows.append(("votes", f"+{item.get('thumbs_up', 0)}"
                                  f" / -{item.get('thumbs_down', 0)}"))
            nxt = page + 1 if page < total else 1
            text_out = ui.define_menu(f"{word[:24]} · {page}/{total}",
                                      rows, [f"define {phrase} long {nxt}"])
        if len(text_out) > 1900:
            text_out = text_out[:1900] + "\n> ```"
        await ui.send(ctx, text_out, 60)


def setup(bot):
    cog = General(bot)
    bot.add_cog(cog)
    bot.remove_command("session")

    # !user, !misc, etc. — open that category's menu directly
    for cat_name in CATEGORIES:

        async def _shortcut(ctx, page: int = 1, _cat=cat_name):
            await cog._category_shortcut(ctx, _cat, page)

        bot.add_command(
            commands.Command(
                _shortcut,
                name=cat_name,
                help=f"Open the {cat_name} command menu",
            )
        )
