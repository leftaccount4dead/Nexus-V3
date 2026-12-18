import asyncio
import json
import random
import re
import time

import aiohttp
import discord
from discord.ext import commands

from core import api, store, ui


class Chatpack(commands.Cog):
    category = "chatpack"

    def __init__(self, bot):
        self.bot = bot
        self.beef_task = None
        self.beef_running = False
        self.protect_task = None
        self.protect_running = False
        self.protect_target = None
        self.outlast_task = None
        self.outlast_running = False
        self.outlast_count = 0
        self.ar_rules = {}
        self.ar_last = {}
        self.trapped = {}
        self.afk_countdowns = {}
        self.bot.add_listener(self._on_message_ar, "on_message")
        self.bot.add_listener(self._on_message_antiafk, "on_message")

    async def _on_message_ar(self, message):
        if not self.ar_rules or message.author.bot or message.author.id == self.bot.user.id:
            return
        msg = self.ar_rules.get(message.author.id)
        if not msg:
            return
        last = self.ar_last.get(message.author.id, 0)
        if time.monotonic() - last < 3:
            return
        self.ar_last[message.author.id] = time.monotonic()
        try:
            await message.reply(msg, mention_author=False)
        except Exception:
            pass

    @commands.command(name="autoreply", aliases=["ar"], description="Auto-reply to a user's messages with custom text")
    async def autoreply(self, ctx, user: discord.User, *, text: str):
        self.ar_rules[user.id] = text
        await ui.send(ctx, ui.ok(f"auto reply set for {user.name}"))

    @commands.command(name="aroff", aliases=["stopar", "removear"], description="Remove someone's auto-reply rule")
    async def aroff(self, ctx, user: discord.User):
        if user.id in self.ar_rules:
            del self.ar_rules[user.id]
            await ui.send(ctx, ui.ok(f"removed auto reply for {user.name}"))
        else:
            await ui.send(ctx, ui.warn("nothing set for that user"))

    @commands.command(name="arlist", aliases=["autoreplies"], description="List all active auto-reply rules")
    async def arlist(self, ctx):
        if not self.ar_rules:
            await ui.send(ctx, ui.note("no auto replies active"))
            return
        lines = []
        for uid, text in self.ar_rules.items():
            u = self.bot.get_user(uid)
            name = u.name if u else str(uid)
            lines.append(f"{name}: {text[:60]}")
        await ui.send(ctx, ui.panel("auto replies", lines))

    @commands.command(name="arclear", description="Clear every auto-reply rule")
    async def arclear(self, ctx):
        n = len(self.ar_rules)
        self.ar_rules.clear()
        self.ar_last.clear()
        await ui.send(ctx, ui.ok(f"cleared {n} rule(s)"))

    async def _beef_loop(self, channel, messages):
        self.beef_running = True
        try:
            while self.beef_running:
                line = random.choice(messages)
                try:
                    await channel.send(line)
                except discord.HTTPException as e:
                    if e.status == 429:
                        await asyncio.sleep(getattr(e, "retry_after", 3))
                await asyncio.sleep(3)
        finally:
            self.beef_running = False
            self.beef_task = None

    @commands.command(name="autobeef", aliases=["ab"], description="Loop lines from a wordlist into a channel")
    async def autobeef(self, ctx, channel_id: int, *, target: discord.User = None):
        # Try to read from data/autobeef.txt first
        beef_file = store.DATA_DIR / "autobeef.txt"
        lines = []
        
        if beef_file.exists():
            try:
                with open(beef_file, "r", encoding="utf-8", errors="ignore") as f:
                    lines = [l.strip() for l in f.readlines() if l.strip()]
            except Exception as e:
                await ui.send(ctx, ui.err(f"failed to read autobeef.txt: {str(e)}"))
                return
        else:
            # Fallback to attachment if file doesn't exist
            att = next((a for a in ctx.message.attachments if a.filename.endswith(".txt")), None)
            if not att:
                await ui.send(ctx, ui.err("no autobeef.txt found in data folder and no .txt attachment"))
                return
            try:
                raw = await att.read()
                lines = [l for l in raw.decode("utf-8", errors="ignore").splitlines() if l.strip()]
            except Exception as e:
                await ui.send(ctx, ui.err(f"failed to read file: {str(e)}"))
                return
        
        if not lines:
            await ui.send(ctx, ui.err("no lines to send"))
            return
        
        # Add mention to each line if target is specified
        if target:
            lines = [f"{line} {target.mention}" for line in lines]
        
        try:
            channel = self.bot.get_channel(channel_id)
            if not channel:
                channel = await self.bot.fetch_channel(channel_id)
        except Exception as e:
            await ui.send(ctx, ui.err(f"invalid channel: {str(e)}"))
            return
        
        if self.beef_task and not self.beef_task.done():
            self.beef_running = False
            self.beef_task.cancel()
        
        self.beef_task = asyncio.create_task(self._beef_loop(channel, lines))
        target_info = f" targeting {target.name}" if target else ""
        await ui.send(
            ctx,
            ui.ok(f"beef running in {channel.name if hasattr(channel, 'name') else channel_id} · {len(lines)} lines{target_info} · aboff to stop"),
            8,
        )

    @commands.command(name="aboff", aliases=["stopbeef"], description="Stop the autobeef loop")
    async def aboff(self, ctx):
        if not self.beef_task or self.beef_task.done():
            await ui.send(ctx, ui.warn("beef is not running"))
            return
        self.beef_running = False
        self.beef_task.cancel()
        await ui.send(ctx, ui.ok("beef stopped"))

    def _load_protect_lines(self):
        return store.load_json(store.PROTECT_PATH, ["hold on "])

    async def _protect_loop(self, channel, target):
        lines = self._load_protect_lines()
        while self.protect_running:
            msg = random.choice(lines)
            try:
                await channel.send(f"{msg}{target}")
            except discord.HTTPException as e:
                if e.status == 429:
                    await asyncio.sleep(getattr(e, "retry_after", 1))
            await asyncio.sleep(0.12)

    @commands.command(name="protect", description="Shield-spam a target string in this channel")
    async def protect(self, ctx, *, target: str):
        if self.protect_task and not self.protect_task.done():
            self.protect_running = False
            self.protect_task.cancel()
        self.protect_running = True
        self.protect_target = target
        self.protect_task = asyncio.create_task(self._protect_loop(ctx.channel, target))
        await ui.send(ctx, ui.ok(f"protect started · target {target} · sprotect to stop"), 4)

    @commands.command(name="sprotect", description="Stop protect spam")
    async def sprotect(self, ctx):
        if not self.protect_running:
            await ui.send(ctx, ui.warn("protect is not running"))
            return
        self.protect_running = False
        if self.protect_task:
            self.protect_task.cancel()
        await ui.send(ctx, ui.ok("protect stopped"), 4)

    async def _outlast_loop(self, ctx, mention, lines):
        self.outlast_running = True
        self.outlast_count = 0
        try:
            while self.outlast_running:
                block = random.choice(lines)
                self.outlast_count += 1
                try:
                    await ctx.send(f"```{block}```\n{mention}\n`{self.outlast_count}`")
                except Exception:
                    pass
                await asyncio.sleep(random.uniform(0.8, 2.2))
        finally:
            self.outlast_running = False

    @commands.command(name="outlast", description="Spam a user from an attached wordlist until stopped")
    async def outlast(self, ctx, user: discord.User):
        if self.outlast_running:
            await ui.send(ctx, ui.warn("outlast already running"))
            return
        att = next((a for a in ctx.message.attachments if a.filename.endswith(".txt")), None)
        if not att:
            await ui.send(ctx, ui.err("attach a .txt wordlist file"))
            return
        raw = await att.read()
        lines = [l.strip() for l in raw.decode("utf-8", errors="ignore").splitlines() if l.strip()]
        if not lines:
            await ui.send(ctx, ui.err("wordlist empty"))
            return
        self.outlast_task = asyncio.create_task(
            self._outlast_loop(ctx, user.mention, lines)
        )
        await ui.send(ctx, ui.ok(f"outlast started on {user.name}"), 4)

    @commands.command(name="stopoutlast", aliases=["endlast"], description="Stop the outlast loop")
    async def stopoutlast(self, ctx):
        if not self.outlast_running:
            await ui.send(ctx, ui.warn("outlast not running"))
            return
        self.outlast_running = False
        if self.outlast_task:
            self.outlast_task.cancel()
        await ui.send(ctx, ui.ok(f"stopped · sent {self.outlast_count}"), 5)

    async def _in_group(self, ctx) -> bool:
        if isinstance(ctx.channel, discord.GroupChannel):
            return True
        ok, _ = await api.channel_is_group(self.bot.http.token, ctx.channel.id)
        return ok

    @commands.group(name="gctrap", aliases=["gct"], invoke_without_command=True, description="Re-add a user if they leave this group chat")
    async def gctrap(self, ctx, user: discord.User = None):
        if not await self._in_group(ctx):
            await ui.send(ctx, ui.err("use this inside a group chat"))
            return
        if user is None:
            n = sum(1 for gid in self.trapped.values() if gid == ctx.channel.id)
            lines = [
                f"{ui.M}◈ GCTRAP{ui.R}",
                f"{ui.G}{n} trapped in this gc{ui.R}",
                f"{ui.D}use gctrap @user to trap{ui.R}",
            ]
            await ui.send(ctx, ui.panel("gctrap", lines))
            return
        self.trapped[user.id] = ctx.channel.id
        await ui.send(ctx, ui.ok(f"{user.name} trapped"))

    @gctrap.command(name="remove", description="Untrap a user from this group chat")
    async def gctrap_remove(self, ctx, user: discord.User):
        if self.trapped.get(user.id) == ctx.channel.id:
            del self.trapped[user.id]
            await ui.send(ctx, ui.ok(f"{user.name} untrapped"))
        else:
            await ui.send(ctx, ui.warn("user not trapped here"))

    @commands.Cog.listener()
    async def on_group_remove(self, channel, user):
        if self.trapped.get(user.id) == channel.id:
            try:
                await api.request(
                    "PUT", f"/channels/{channel.id}/recipients/{user.id}", self.bot.http.token
                )
            except Exception:
                pass

    @commands.command(name="lgc", aliases=["leavegc", "leavegroup", "lgroupchat"], description="Silently leave this group chat")
    async def lgc(self, ctx):
        if not await self._in_group(ctx):
            await ui.send(ctx, ui.err("not a group chat"))
            return
        ok = await api.leave_group_silent(
            self.bot.http.token, ctx.channel.id, getattr(self.bot.user, "id", None)
        )
        if ok:
            await ui.send(ctx, ui.ok("left group"), 3)
        else:
            await ui.send(ctx, ui.err("could not leave"))

    def _afk_enabled(self):
        return store.section("antiafk").get("enabled", True)

    def _is_afk_check(self, message):
        low = message.content.lower()
        ch = message.channel.id
        if self.bot.user in message.mentions and any(
            x in low for x in ("afk check", "afkcheck", "client check")
        ):
            self.afk_countdowns[ch] = {
                "cur": 10,
                "target": random.randint(1, 10),
                "done": False,
            }
            return True
        if ch in self.afk_countdowns:
            try:
                n = int(message.content.strip())
                cd = self.afk_countdowns[ch]
                if n == cd["cur"] - 1 and not cd["done"]:
                    cd["cur"] = n
                    if n == cd["target"]:
                        cd["done"] = True
                        return True
            except ValueError:
                pass
        return False

    async def _on_message_antiafk(self, message):
        if message.author.id == self.bot.user.id or not self._afk_enabled():
            return
        if not self._is_afk_check(message):
            return
        replies = [
            f"im here {message.author.mention}",
            f"not afk {message.author.mention}",
            f"always on {message.author.mention}",
        ]
        await asyncio.sleep(random.uniform(0.5, 1.5))
        try:
            async with message.channel.typing():
                await asyncio.sleep(random.uniform(0.3, 0.8))
                await message.channel.send(random.choice(replies))
        except Exception:
            pass
        if message.channel.id in self.afk_countdowns:
            del self.afk_countdowns[message.channel.id]

    @commands.group(name="antiafk", aliases=["aafk"], invoke_without_command=True, description="Auto-answer AFK checks so you never get flagged")
    async def antiafk(self, ctx):
        state = "on" if self._afk_enabled() else "off"
        lines = [
            f"{ui.Y}◈ ANTIAFK{ui.R}",
            f"{ui.M}├─ status{ui.R}    {state}",
            f"{ui.M}└─ toggle{ui.R}    antiafk on/off",
        ]
        await ui.send(ctx, ui.panel("antiafk", lines))

    @antiafk.command(name="on", aliases=["enable", "start"], description="Enable antiafk")
    async def antiafk_on(self, ctx):
        store.update_section("antiafk", {"enabled": True})
        await ui.send(ctx, ui.ok("antiafk enabled"))

    @antiafk.command(name="off", aliases=["disable", "stop"], description="Disable antiafk")
    async def antiafk_off(self, ctx):
        store.update_section("antiafk", {"enabled": False})
        self.afk_countdowns.clear()
        await ui.send(ctx, ui.ok("antiafk disabled"))

    @commands.command(name="traplist", aliases=["traps", "listtraps"], description="List all trapped users and their group chats")
    async def traplist(self, ctx):
        if not self.trapped:
            await ui.send(ctx, ui.note("no users trapped"))
            return
        lines = []
        for uid, channel_id in self.trapped.items():
            user = self.bot.get_user(uid)
            name = user.name if user else f"ID:{uid}"
            channel = self.bot.get_channel(channel_id)
            ch_name = channel.name if channel else f"ID:{channel_id}"
            lines.append(f"{name} → #{ch_name}")
        await ui.send(ctx, ui.panel("trapped users", lines), 10)

    @commands.command(name="beefinfo", aliases=["beefstatus"], description="Show beef/protect/outlast loop status")
    async def beefinfo(self, ctx):
        lines = [
            f"beef running: {self.beef_running}",
            f"protect running: {self.protect_running}",
            f"outlast running: {self.outlast_running}",
        ]
        if self.protect_target:
            lines.append(f"protect target: {self.protect_target}")
        if self.outlast_running:
            lines.append(f"outlast count: {self.outlast_count}")
        await ui.send(ctx, ui.panel("beef status", lines))

    def _get_filters(self):
        return store.load_config().get("word_filters", {})

    def _save_filters(self, data):
        cfg = store.load_config()
        cfg["word_filters"] = data
        store.save_config(cfg)

    @commands.group(name="wordfilter", aliases=["wf"], invoke_without_command=True, description="Auto-respond when messages contain set words")
    async def wordfilter(self, ctx):
        filters = self._get_filters()
        if not filters:
            lines = [
                f"{ui.M}◈ WORD FILTERS{ui.R}",
                f"{ui.D}no filters set yet{ui.R}",
                f"{ui.D}use !wf add <word> <response>{ui.R}",
            ]
            await ui.send(ctx, ui.panel("filters", lines))
            return
        lines = [f"{ui.Y}✦ {word}{ui.R}  →  {reply[:50]}" for word, reply in list(filters.items())[:10]]
        await ui.send(ctx, ui.panel(f"word filters ({len(filters)})", lines), 10)

    @wordfilter.command(name="add", aliases=["set"], description="Add a word filter response")
    async def wf_add(self, ctx, word: str, *, response: str):
        filters = self._get_filters()
        filters[word.lower()] = response[:200]
        self._save_filters(filters)
        await ui.send(ctx, ui.ok(f"filter added for '{word}'"))

    @wordfilter.command(name="remove", aliases=["delete", "del"], description="Remove a word filter")
    async def wf_remove(self, ctx, word: str):
        filters = self._get_filters()
        if word.lower() in filters:
            del filters[word.lower()]
            self._save_filters(filters)
            await ui.send(ctx, ui.ok(f"filter removed for '{word}'"))
        else:
            await ui.send(ctx, ui.warn("filter not found"))

    @wordfilter.command(name="clear", description="Clear all word filters")
    async def wf_clear(self, ctx):
        self._save_filters({})
        await ui.send(ctx, ui.ok("all word filters cleared"))


def setup(bot):
    bot.add_cog(Chatpack(bot))
