import asyncio
import io
import json
import re
import time
from datetime import datetime

import aiohttp
import discord
from discord.ext import commands

from core import api, captcha, export_html, quests, store, ui

# Nitro gift sniper moved to cogs/sniper.py (Nevermore's implementation).


def _avatar_of(user):
    return ui.avatar_url(user, size=256, fmt=None)


def _export_entry(msg, meta):
    """Transport-neutral message dict consumed by core.export_html."""
    ref = getattr(msg, "reference", None)
    reply = None
    if ref is not None:
        resolved = getattr(ref, "resolved", None)
        rauthor = getattr(resolved, "author", None)
        reply = {
            "id": ref.message_id,
            "author_id": getattr(rauthor, "id", None),
            "author": str(rauthor) if rauthor else "Unknown",
            "avatar": _avatar_of(rauthor) if rauthor else "",
            "preview": ((getattr(resolved, "content", "") or "")[:120] or "…"),
        }
    attachments = [{
        "url": a.url, "filename": a.filename,
        "content_type": getattr(a, "content_type", "") or "",
        "size": getattr(a, "size", 0),
    } for a in (getattr(msg, "attachments", None) or [])]
    embeds = [{
        "title": getattr(em, "title", None),
        "description": getattr(em, "description", None),
        "url": getattr(em, "url", None),
        "image": getattr(getattr(em, "image", None), "url", None),
        "color": getattr(em, "color", None),
    } for em in (getattr(msg, "embeds", None) or [])]
    reactions = []
    for r in (getattr(msg, "reactions", None) or []):
        emoji = r.emoji
        emoji_id = getattr(emoji, "id", None)
        reactions.append({
            "name": str(emoji),
            "url": f"https://cdn.discordapp.com/emojis/{emoji_id}.png" if emoji_id else "",
            "count": r.count,
            "me": bool(getattr(r, "me", False)),
        })
    stickers = []
    for s in (getattr(msg, "stickers", None) or []):
        sid = getattr(s, "id", None)
        if sid:
            stickers.append({"url": f"https://cdn.discordapp.com/stickers/{sid}.png",
                             "name": getattr(s, "name", "sticker")})
    author = msg.author
    return {
        "id": msg.id,
        "author_id": author.id,
        "author_name": getattr(author, "display_name", None) or str(author),
        "author_user": str(author),
        "avatar": _avatar_of(author),
        "channel_id": meta["channel_id"],
        "guild_id": meta["guild_id"],
        "dt": msg.created_at,
        "content": msg.content or "",
        "edited": getattr(msg, "edited_at", None) is not None,
        "reply": reply,
        "attachments": attachments,
        "embeds": embeds,
        "reactions": reactions,
        "stickers": stickers,
    }


def _quest_cfg() -> dict:
    cfg = store.section("quests") or {}
    return {
        "speed": quests.clamp_speed(cfg.get("speed", 1.0)),
        "claim": bool(cfg.get("claim", False)),
    }


def quest_menu(cfg: dict, runner=None, feed=None) -> str:
    """Status card for !quest (house boxed-menu style)."""
    if runner is not None and runner.running:
        cur = (runner._last_line or "")
        cur = cur[len("quest: "):] if cur.startswith("quest: ") else cur
        live = f"{ui.G}running{ui.R}" + (f" · {cur}" if cur else "")
    else:
        live = f"{ui.D}idle{ui.R}"
    rows = [("status", live)]
    if feed is None:
        rows.append(("quests", "could not fetch feed"))
    else:
        active, claimable, total = quests.feed_summary(feed)
        text = f"{active} active · {total} in feed"
        if claimable:
            text += f" · {claimable} claimable"
        rows.append(("quests", text))
    claim = (f"{ui.G}on{ui.R} · auto-claims"
             if cfg["claim"] else f"{ui.D}off{ui.R} · no claim")
    if cfg["claim"] and not captcha.solver_configured():
        claim += " (needs solver key)"
    rows += [
        ("speed", f"{cfg['speed']:g}x"),
        ("claim", claim),
    ]
    footer = [
        "quest start/stop",
        "quest speed <0.25-5>",
        "quest claim [on/off|<id>]",
        "quest list · quest do <id>",
        "quest status · refresh menu",
    ]
    return ui.boxed_menu("quest", rows, footer, color=ui.C)


class Utilities(commands.Cog):
    category = "utilities"

    def __init__(self, bot):
        self.bot = bot
        self._snipe_buffer = []
        self._edit_buffer = []
        self._quest_runner = None
        self.bot.add_listener(self._on_delete, "on_message_delete")
        self.bot.add_listener(self._on_edit, "on_message_edit")

    async def _on_delete(self, message):
        if not message.content:
            return
        entry = {
            "content": message.content[:500],
            "author": str(message.author),
            "author_id": message.author.id,
            "channel_id": message.channel.id,
            "time": datetime.utcnow().isoformat(),
        }
        self._snipe_buffer.append(entry)
        if len(self._snipe_buffer) > 100:
            self._snipe_buffer.pop(0)
        data = store.load_json(store.SNIPES_PATH, {"deleted": [], "edited": []})
        data["deleted"].append(entry)
        data["deleted"] = data["deleted"][-200:]
        store.save_json(store.SNIPES_PATH, data)

    async def _on_edit(self, before, after):
        if before.content == after.content:
            return
        entry = {
            "before": before.content[:500],
            "after": after.content[:500],
            "author": str(before.author),
            "author_id": before.author.id,
            "channel_id": before.channel.id,
            "time": datetime.utcnow().isoformat(),
        }
        self._edit_buffer.append(entry)
        data = store.load_json(store.SNIPES_PATH, {"deleted": [], "edited": []})
        data["edited"].append(entry)
        data["edited"] = data["edited"][-200:]
        store.save_json(store.SNIPES_PATH, data)

    @commands.command(name="snipe", aliases=["s"], description="Show recently deleted messages")
    async def snipe(self, ctx, user: discord.User = None, page: int = 1):
        data = store.load_json(store.SNIPES_PATH, {"deleted": [], "edited": []})
        items = data.get("deleted", [])
        if user:
            items = [x for x in items if x.get("author_id") == user.id]
        if ctx.channel:
            items = [x for x in items if x.get("channel_id") == ctx.channel.id] or items
        if not items:
            await ui.send(ctx, ui.note("nothing sniped"))
            return
        page = max(1, page)
        chunk = list(reversed(items))[ (page - 1) * 3 : page * 3]
        lines = []
        for e in chunk:
            lines.append(f"{e.get('author')}: {e.get('content', '')[:120]}")
        await ui.send(ctx, ui.panel(f"snipe p{page}", lines), 12)

    @commands.command(name="editsnipe", aliases=["es"], description="Show recently edited messages")
    async def editsnipe(self, ctx, page: int = 1):
        data = store.load_json(store.SNIPES_PATH, {"deleted": [], "edited": []})
        items = data.get("edited", [])
        if not items:
            await ui.send(ctx, ui.note("no edit snipes"))
            return
        chunk = list(reversed(items))[(page - 1) * 3 : page * 3]
        lines = [f"{e.get('author')}: {e.get('before', '')[:80]}" for e in chunk]
        await ui.send(ctx, ui.panel(f"edit snipe p{page}", lines), 12)

    @commands.command(name="clearsnipes", aliases=["cs"], description="Clear snipe buffers")
    async def clearsnipes(self, ctx):
        store.save_json(store.SNIPES_PATH, {"deleted": [], "edited": []})
        self._snipe_buffer.clear()
        await ui.send(ctx, ui.ok("snipes cleared"))

    @commands.command(name="massdm", description="Send a message to all your DMs")
    async def massdm(self, ctx, *, message: str):
        sent = 0
        for ch in self.bot.private_channels:
            if isinstance(ch, (discord.DMChannel, discord.GroupChannel)):
                try:
                    await ch.send(message)
                    sent += 1
                    await asyncio.sleep(1.2)
                except Exception:
                    pass
        await ui.send(ctx, ui.ok(f"sent to {sent} channels"))

    @commands.command(name="closedms", aliases=["dmclose"], description="Close all open DMs")
    async def closedms(self, ctx):
        n = 0
        for ch in self.bot.private_channels:
            if isinstance(ch, discord.DMChannel):
                try:
                    await self.bot.http.delete_channel(ch.id)
                    n += 1
                except Exception:
                    pass
        await ui.send(ctx, ui.ok(f"closed {n} dms"))

    @commands.command(name="readall", description="Mark everything as read")
    async def readall(self, ctx):
        status, _ = await api.request("POST", "/ack", self.bot.http.token, data="{}")
        await ui.send(ctx, ui.ok("marked read") if status == 200 else ui.err("failed"))

    @commands.command(name="purge")
    async def purge(self, ctx, *args):
        """purge [limit] [@user|bots] [before <link|id>] [embeds] [word <text>].

        Defaults to your own messages. Deletes one by one with pacing
        (user tokens can't bulk delete) — capped at 200 per run.
        """
        if not hasattr(ctx.channel, "history"):
            await ui.send(ctx, ui.err("not a text channel"))
            return
        limit, target, before_id, embeds_only, word = 50, "mine", None, False, None
        raw = list(args)
        i = 0
        me = self.bot.user
        target_user = None
        while i < len(raw):
            token = raw[i]
            low = token.lower()
            if low == "before" and i + 1 < len(raw):
                match = re.search(r"(\d{15,22})", raw[i + 1])
                before_id = int(match.group(1)) if match else None
                i += 2
                continue
            if low == "embeds":
                embeds_only = True
                i += 1
                continue
            if low == "word" and i + 1 < len(raw):
                word = raw[i + 1].lower()
                i += 2
                continue
            if low == "bots":
                target = "bots"
                i += 1
                continue
            mention = re.search(r"(\d{15,22})", token)
            if mention and (token.startswith("<@") or token.isdigit()):
                try:
                    target_user = await commands.UserConverter().convert(ctx, token)
                    target = "user"
                except Exception:
                    pass
                i += 1
                continue
            if token.isdigit() and int(token) < 10000:
                limit = max(1, min(int(token), 1000))
                i += 1
                continue
            i += 1

        def wanted(msg):
            if target == "mine" and msg.author.id != me.id:
                return False
            if target == "user" and (target_user is None or msg.author.id != target_user.id):
                return False
            if target == "bots" and not msg.author.bot:
                return False
            if embeds_only and not (msg.embeds or msg.attachments):
                return False
            if word and word not in (msg.content or "").lower():
                return False
            return True

        before = None
        if before_id:
            try:
                before = await ctx.channel.fetch_message(before_id)
            except Exception:
                before = discord.Object(id=before_id)
        n = scanned = 0
        try:
            async for msg in ctx.channel.history(limit=limit * 5 if word or embeds_only else limit,
                                                 before=before):
                scanned += 1
                if scanned > 1000:
                    break
                if not wanted(msg):
                    continue
                try:
                    await msg.delete()
                    n += 1
                    if n >= 200:
                        break
                    await asyncio.sleep(0.8)
                except Exception:
                    pass
        except Exception as e:
            await ui.send(ctx, ui.err(f"history walk failed: {str(e)[:80]}"))
            return
        await ui.send(ctx, ui.ok(f"deleted {n} messages"))

    @commands.command(name="export", aliases=["html", "xport"],
                      description="Export this channel to a searchable HTML file")
    async def export_channel(self, ctx, limit: int = 500):
        """Replaces !log: same history walk, but writes the rm- themed HTML
        (search bar, lightbox, copy buttons, date dividers) instead of JSON."""
        if not hasattr(ctx.channel, "history"):
            await ui.send(ctx, ui.err("not a text channel"))
            return
        limit = max(1, min(limit, 5000))
        status = await ctx.send(f"exporting up to {limit} messages...")
        guild_name = getattr(ctx.guild, "name", None)
        recipient = getattr(ctx.channel, "recipient", None)
        if guild_name:
            chan_name = str(getattr(ctx.channel, "name", "channel"))
            topic = guild_name
            location = f"{guild_name}  ›  #{chan_name}"
        else:
            # named after the other person's plain username — never the
            # channel/user __str__ ("Direct Message with x#0", "unknown-user")
            chan_name = (getattr(recipient, "display_name", None)
                         or getattr(recipient, "name", None) or "")
            topic = "Direct Messages"
            location = f"Direct Message  ›  {chan_name or 'DM'}"
        meta = {
            "channel_id": ctx.channel.id,
            "guild_id": getattr(ctx.guild, "id", None),
            "title": chan_name,
            "topic": topic,
            "location": location,
            "mentions": {}, "roles": {}, "channels": {},
        }
        entries = []
        try:
            async for msg in ctx.channel.history(limit=limit, oldest_first=True):
                entries.append(_export_entry(msg, meta))
                author = msg.author
                meta["mentions"].setdefault(
                    str(author.id),
                    getattr(author, "display_name", None) or str(author))
        except Exception as e:
            await ui.send(ctx, ui.err(f"history walk failed: {str(e)[:80]}"))
            return
        if ctx.guild is not None:
            for channel in ctx.guild.channels:
                meta["channels"][str(channel.id)] = channel.name
            for role in ctx.guild.roles:
                meta["roles"][str(role.id)] = role.name
        elif not chan_name:
            # channel object had no recipient — name the export after the
            # person who actually talks most (excluding our own account)
            me_id = getattr(getattr(self.bot, "user", None), "id", None)
            counts = {}
            for entry in entries:
                if entry["author_id"] == me_id or not entry.get("author_name"):
                    continue
                name = entry["author_name"]
                counts[name] = counts.get(name, 0) + 1
            if counts:
                chan_name = max(counts, key=counts.get)
                location = f"Direct Message  ›  {chan_name}"
        if not chan_name:
            chan_name = "dm"
        meta["title"] = chan_name
        meta["location"] = location
        try:
            document = export_html.render_document(entries, meta)
        except Exception as e:
            await ui.send(ctx, ui.err(f"render failed: {str(e)[:80]}"))
            return
        export_dir = store.DATA_DIR / "exports"
        export_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        safe = re.sub(r"[^A-Za-z0-9_-]+", "-", chan_name).strip("-") or "channel"
        path = export_dir / f"{safe}-{stamp}.html"
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(document)
        except Exception as e:
            await ui.send(ctx, ui.err(f"could not write file: {str(e)[:80]}"))
            return
        try:
            await status.delete()
        except Exception:
            pass
        if path.stat().st_size > 8 * 1024 * 1024:
            await ui.send(ctx, ui.warn(
                f"exported {len(entries)} · saved to data/exports/{path.name} "
                "(8MB+ — kept on disk only)"))
            return
        try:
            with open(path, "rb") as handle:
                await ctx.send(file=discord.File(handle, filename=path.name))
            try:
                await ctx.message.delete()
            except Exception:
                pass
        except Exception:
            pass
        await ui.send(ctx, ui.ok(f"exported {len(entries)} messages · data/exports/{path.name}"))

    # Nitro gift sniper (`!gift` / `!nitro` / `!ns`) moved to cogs/sniper.py.

    @commands.command(name="tts", description="Text to speech audio")
    async def tts(self, ctx, *, text: str):
        url = f"https://api.streamelements.com/kappa/v2/speech?voice=Brian&text={aiohttp.helpers.quote(text[:200])}"
        async with aiohttp.ClientSession() as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    await ui.send(ctx, ui.err("tts failed"))
                    return
                data = await resp.read()
        await ctx.send(file=discord.File(fp=io.BytesIO(data), filename="tts.mp3"))

    # --- quests --------------------------------------------------------
    # Claiming is opt-in (`quest claim on`) because Discord gates the reward
    # claim behind hCaptcha. By default the runner just completes quests and
    # keeps ONE live line updated: `quest: <name> <done>/<target>`.
    def cog_unload(self):
        # Hot-reload creates a fresh cog — stop the old runner so two never
        # spoof the same quest at once.
        runner = self._quest_runner
        if runner is not None and runner.running:
            try:
                self.bot.loop.create_task(runner.stop())
            except Exception:
                pass

    async def _quest_menu(self, ctx):
        feed, _ = await quests.fetch_quest_feed(self.bot.http.token)
        await ui.send(ctx, quest_menu(_quest_cfg(), self._quest_runner, feed))

    async def _quest_start(self, ctx):
        if self._quest_runner and self._quest_runner.running:
            await ui.send(ctx, ui.warn("already questing · quest stop"))
            return
        cfg = _quest_cfg()
        runner = quests.QuestRunner(
            self.bot.http.token, ws=self.bot.ws,
            speed=cfg["speed"], claim=cfg["claim"])
        runner.status_channel = ctx.channel
        self._quest_runner = runner
        await runner.start()
        # the live `quest: …` line is the confirmation — no extra panel

    async def _quest_stop(self, ctx):
        if not self._quest_runner or not self._quest_runner.running:
            await ui.send(ctx, ui.warn("not questing"))
            return
        await self._quest_runner.stop()

    async def _quest_speed(self, ctx, value: str = None):
        if value is None:
            await ui.send(ctx, ui.note(
                f"speed {_quest_cfg()['speed']:g}x · video pacing multiplier"))
            return
        try:
            raw = float(str(value).rstrip("xX"))
        except ValueError:
            await ui.send(ctx, ui.err("quest speed <0.25-5>"))
            return
        speed = quests.clamp_speed(raw)
        store.update_section("quests", {"speed": speed})
        note = ""
        if self._quest_runner and self._quest_runner.running:
            self._quest_runner.speed = speed
            note = " · applied live"
        await ui.send(ctx, ui.ok(f"quest speed {speed:g}x{note}"))

    async def _quest_claim(self, ctx, *, arg: str = ""):
        words = (arg or "").split()
        on_off = {"on": True, "off": False}
        if not words or words[0].lower() in on_off:
            if len(words) > 1:
                await ui.send(ctx, ui.err("quest claim [on/off|<quest_id>]"))
                return
            if words:
                value = on_off[words[0].lower()]
            else:
                value = not _quest_cfg()["claim"]
            store.update_section("quests", {"claim": value})
            if value:
                tail = (" · claims rewards (captcha solver key needed)"
                        if not captcha.solver_configured()
                        else " · claims rewards")
            else:
                tail = " · quests complete, rewards stay unclaimed"
            await ui.send(ctx, ui.ok(f"auto-claim {'on' if value else 'off'}{tail}"))
            return

        quest_id = words[0]
        if not quest_id.isdigit() or len(words) > 1:
            await ui.send(ctx, ui.err("quest claim [on/off|<quest_id>]"))
            return
        feed, _ = await quests.fetch_quest_feed(self.bot.http.token)
        if feed is None:
            await ui.send(ctx, ui.err("could not fetch quests"))
            return
        quest = next((q for q in feed if str(q.get("id")) == quest_id), None)
        if not quest:
            await ui.send(ctx, ui.err(f"quest {quest_id} not in feed"))
            return
        if quests.is_claimed(quest):
            await ui.send(ctx, ui.warn("already claimed"))
            return
        if not quests.is_completed(quest):
            await ui.send(ctx, ui.err("quest not completed yet"))
            return
        runner = quests.QuestRunner(self.bot.http.token)
        ok, msg = await runner._claim(quest)
        await ui.send(ctx, ui.ok(msg) if ok else ui.err(msg))

    async def _quest_list(self, ctx):
        feed, meta = await quests.fetch_quest_feed(self.bot.http.token)
        if feed is None:
            err = (meta or {}).get("message") or "could not fetch quests"
            await ui.send(ctx, ui.err(err))
            return
        if not feed:
            await ui.send(ctx, ui.note("no active quests"))
            return
        lines = [quests.format_quest_line(q) for q in feed[:12]]
        active, claimable, total = quests.feed_summary(feed)
        lines.append(f"{active} active · {claimable} claimable · {total} total")
        blocked = (meta or {}).get("quest_enrollment_blocked_until")
        if blocked:
            lines.append(f"enrollment blocked until {blocked}")
        await ui.send(ctx, ui.panel(
            "quests", lines, "quest · quest start · quest do <id>"))

    async def _quest_do(self, ctx, quest_id: str):
        cfg = _quest_cfg()
        runner = quests.QuestRunner(
            self.bot.http.token, ws=self.bot.ws,
            speed=cfg["speed"], claim=cfg["claim"])
        runner.status_channel = ctx.channel
        ok, msg = await runner.run_one(quest_id)
        if runner._status_msg is None:
            # nothing streamed to the live line (failed before it started)
            await ui.send(ctx, ui.ok(msg) if ok else ui.err(msg))

    @commands.group(name="quest", invoke_without_command=True,
                    description="Quest menu: start/stop/speed/claim")
    async def quest(self, ctx):
        await self._quest_menu(ctx)

    @quest.command(name="start", aliases=["run"],
                   description="Start auto-questing in this channel")
    async def quest_start(self, ctx):
        await self._quest_start(ctx)

    @quest.command(name="stop", description="Stop auto-questing")
    async def quest_stop(self, ctx):
        await self._quest_stop(ctx)

    @quest.command(name="speed", aliases=["sp"],
                   description="Video pacing 0.25-5x")
    async def quest_speed(self, ctx, value: str = None):
        await self._quest_speed(ctx, value)

    @quest.command(name="claim",
                   description="Auto-claim [on/off] or claim <quest_id>")
    async def quest_claim(self, ctx, *, arg: str = ""):
        await self._quest_claim(ctx, arg=arg)

    @quest.command(name="list", aliases=["ls"], description="List active quests")
    async def quest_list(self, ctx):
        await self._quest_list(ctx)

    @quest.command(name="do", description="Run one quest by id")
    async def quest_do(self, ctx, quest_id: str):
        await self._quest_do(ctx, quest_id)

    @quest.command(name="status", aliases=["refresh"],
                   description="Refresh the quest menu")
    async def quest_status(self, ctx):
        await self._quest_menu(ctx)

    @commands.command(name="quests", aliases=["questlist", "ql"],
                      description="List Discord quests")
    async def quests_list(self, ctx):
        await self._quest_list(ctx)

    @commands.command(name="autoquest", aliases=["aq"],
                      description="Auto-complete quests (alias of quest start)")
    async def autoquest(self, ctx):
        await self._quest_start(ctx)

    @commands.command(name="stopquest", aliases=["sq"],
                      description="Stop questing (alias of quest stop)")
    async def stopquest(self, ctx):
        await self._quest_stop(ctx)

    @commands.command(name="questdo", aliases=["qd"],
                      description="Run one quest by id (alias of quest do)")
    async def questdo(self, ctx, quest_id: str):
        await self._quest_do(ctx, quest_id)

    @commands.command(name="questclaim", aliases=["qc"],
                      description="Claim a completed quest (alias of quest claim)")
    async def questclaim(self, ctx, quest_id: str):
        await self._quest_claim(ctx, arg=quest_id)

    @commands.command(name="questupdate", aliases=["qu"],
                      description="Quest menu (alias of quest status)")
    async def questupdate(self, ctx):
        await self._quest_menu(ctx)

    @commands.command(name="questspeed",
                      description="Set quest speed (alias of quest speed)")
    async def questspeed(self, ctx, value: str = None):
        await self._quest_speed(ctx, value)

    @commands.group(name="copy", invoke_without_command=True, description="Server cloner menu")
    async def copy(self, ctx):
        lines = [
            f"{ui.C}◆ SERVER CLONER{ui.R}",
            f"{ui.M}├─ server{ui.R}     clone entire server",
            f"{ui.M}├─ roles{ui.R}      copy roles",
            f"{ui.M}├─ channels{ui.R}   copy channels",
            f"{ui.M}└─ emojis{ui.R}     copy emojis",
        ]
        await ui.send(ctx, ui.panel("copy", lines))

    @copy.command(name="server", description="Clone an entire server here")
    async def copy_server(self, ctx, guild_id: int):
        src = self.bot.get_guild(guild_id)
        dst = ctx.guild
        if not src or not dst:
            await ui.send(ctx, ui.err("guild not found"))
            return
        await ui.send(ctx, ui.warn("clone started — this can take a while"), 5)
        role_map = {}
        for role in reversed(src.roles):
            if role.is_default():
                continue
            try:
                new = await dst.create_role(name=role.name, permissions=role.permissions, colour=role.colour)
                role_map[role.id] = new
            except Exception:
                pass
        for cat in src.categories:
            try:
                new_cat = await dst.create_category(name=cat.name)
                for ch in cat.channels:
                    try:
                        await ch.clone(name=ch.name, category=new_cat)
                    except Exception:
                        pass
            except Exception:
                pass
        await ui.send(ctx, ui.ok("server copy finished (partial)"))

    @copy.command(name="roles", description="Copy roles from a server")
    async def copy_roles(self, ctx, guild_id: int):
        src = self.bot.get_guild(guild_id)
        dst = ctx.guild
        if not src or not dst:
            await ui.send(ctx, ui.err("guild not found"))
            return
        n = 0
        for role in reversed(src.roles):
            if role.is_default():
                continue
            try:
                await dst.create_role(name=role.name, permissions=role.permissions, colour=role.colour)
                n += 1
            except Exception:
                pass
        await ui.send(ctx, ui.ok(f"copied {n} roles"))

    @copy.command(name="channels", description="Copy channels from a server")
    async def copy_channels(self, ctx, guild_id: int):
        src = self.bot.get_guild(guild_id)
        dst = ctx.guild
        if not src or not dst:
            await ui.send(ctx, ui.err("guild not found"))
            return
        n = 0
        for ch in src.channels:
            try:
                await ch.clone(guild=dst)
                n += 1
            except Exception:
                pass
        await ui.send(ctx, ui.ok(f"cloned {n} channels"))

    @copy.command(name="emojis", description="Copy emojis from a server")
    async def copy_emojis(self, ctx, guild_id: int):
        src = self.bot.get_guild(guild_id)
        dst = ctx.guild
        if not src or not dst:
            await ui.send(ctx, ui.err("guild not found"))
            return
        n = 0
        for em in src.emojis:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(str(em.url)) as resp:
                        data = await resp.read()
                await dst.create_custom_emoji(name=em.name, image=data)
                n += 1
            except Exception:
                pass
        await ui.send(ctx, ui.ok(f"copied {n} emojis"))

    @commands.command(name="dmbomb", description="Send many DMs to a user")
    async def dmbomb(self, ctx, user: discord.User = None, count: int = 10):
        if not user:
            await ui.send(ctx, ui.err("!dmbomb <user> [count]"))
            return
        if count > 100:
            count = 100
        try:
            dm = await user.create_dm()
            sent = 0
            for i in range(count):
                try:
                    await dm.send(f"test {i + 1}")
                    sent += 1
                    await asyncio.sleep(0.5)
                except discord.HTTPException as e:
                    if e.status == 429:
                        await asyncio.sleep(getattr(e, "retry_after", 3))
            await ui.send(ctx, ui.ok(f"sent {sent}/{count} DMs to {user.name}"))
        except Exception as e:
            await ui.send(ctx, ui.err(f"failed: {str(e)}"))

    @commands.command(name="textminer", aliases=["searchmsgs", "search"], description="Search channel history for text")
    async def textminer(self, ctx, *, query: str):
        if not hasattr(ctx.channel, "history"):
            await ui.send(ctx, ui.err("not a text channel"))
            return
        results = []
        async for msg in ctx.channel.history(limit=1000):
            if query.lower() in msg.content.lower():
                results.append((msg.author.name, msg.content[:80]))
        if not results:
            await ui.send(ctx, ui.note(f"no messages found with '{query}'"))
            return
        lines = [f"{author}: {content}" for author, content in results[:15]]
        await ui.send(ctx, ui.panel(f"found {len(results)}", lines), 12)

    @commands.command(name="inviteinfo", aliases=["inv", "invite"], description="Show invite details")
    async def inviteinfo(self, ctx, code: str):
        try:
            invite = await self.bot.fetch_invite(code)
            lines = [
                f"url discord.gg/{invite.code}",
                f"guild {invite.guild.name if invite.guild else 'unknown'} ({invite.guild.id if invite.guild else '?'})",
                f"channel {invite.channel.name if invite.channel else 'unknown'}",
                f"inviter {invite.inviter.name if invite.inviter else 'unknown'}",
                f"uses {invite.uses or 'unknown'}",
                f"max_uses {invite.max_uses or 'unlimited'}",
                f"created {invite.created_at.strftime('%Y-%m-%d') if invite.created_at else 'unknown'}",
                f"expires {invite.expires_at.strftime('%Y-%m-%d') if invite.expires_at else 'never'}",
            ]
            await ui.send(ctx, ui.panel("invite", lines), 12)
        except Exception as e:
            await ui.send(ctx, ui.err(f"failed: {str(e)}"))

    # --- spam / stam (ported from zipp plugins/utilities/spam.py + stam.py) ---
    @commands.command(name="spam", description="Send a message N times (spamstop to stop)")
    async def spam(self, ctx, amount: int = 5, *, message: str = ""):
        if not message:
            await ui.send(ctx, ui.err("spam <amount> <message>"))
            return
        amount = max(1, min(int(amount), 50))
        self._spam_running = True
        token = self.bot.http.token
        sent = 0
        try:
            await ctx.message.delete()
        except Exception:
            pass
        for _ in range(amount):
            if not getattr(self, "_spam_running", False):
                break
            ok, status, _body = await api.send_message(token, ctx.channel.id, message[:1900])
            if not ok and status == 429:
                await asyncio.sleep(3)
                ok, _, _body = await api.send_message(token, ctx.channel.id, message[:1900])
            if not ok:
                break
            sent += 1
            await asyncio.sleep(1.0)
        self._spam_running = False
        await ui.send(ctx, ui.ok(f"sent {sent}/{amount}"), 4)

    @commands.command(name="spamstop", aliases=["stopspam"], description="Stop a running spam loop")
    async def spamstop(self, ctx):
        if getattr(self, "_spam_running", False):
            self._spam_running = False
            await ui.send(ctx, ui.ok("spam stopped"), 3)
        else:
            await ui.send(ctx, ui.note("spam is not running"), 3)

    @commands.command(name="stam", description="Send a counted message N times: text (1/N)")
    async def stam(self, ctx, amount: int = 5, *, message: str = ""):
        if not message:
            await ui.send(ctx, ui.err("stam <amount> <message>"))
            return
        amount = max(1, min(int(amount), 50))
        self._stam_running = True
        token = self.bot.http.token
        try:
            await ctx.message.delete()
        except Exception:
            pass
        sent = 0
        for i in range(1, amount + 1):
            if not getattr(self, "_stam_running", False):
                break
            ok, status, _body = await api.send_message(
                token, ctx.channel.id, f"{message[:1800]} ({i}/{amount})"
            )
            if not ok and status == 429:
                await asyncio.sleep(3)
            if not ok:
                break
            sent += 1
            await asyncio.sleep(1.0)
        self._stam_running = False
        await ui.send(ctx, ui.ok(f"sent {sent}/{amount}"), 4)

    @commands.command(name="stamstop", aliases=["stopstam"], description="Stop a running stam loop")
    async def stamstop(self, ctx):
        if getattr(self, "_stam_running", False):
            self._stam_running = False
            await ui.send(ctx, ui.ok("stam stopped"), 3)
        else:
            await ui.send(ctx, ui.note("stam is not running"), 3)

    # --- autocommand (ported from zipp plugins/utilities/autocommand.py) ---
    @staticmethod
    def _parse_interval(raw: str) -> int:
        import re as _re

        raw = (raw or "").lower().strip()
        m = _re.match(r"(\d+)\s*([smhd]|[a-z]+)?$", raw)
        if not m:
            return 0
        n = int(m.group(1))
        unit = (m.group(2) or "s").lower()
        mult = 1
        if unit.startswith("m"):
            mult = 60
        elif unit.startswith("h"):
            mult = 3600
        elif unit.startswith("d"):
            mult = 86400
        return max(0, min(n * mult, 86400))

    @commands.group(name="autocommand", aliases=["ac"], invoke_without_command=True,
                    description="Auto-fire slash or text commands on a timer")
    async def autocommand(self, ctx):
        tasks = getattr(self, "_ac_tasks", {}) or {}
        lines = [f"{len(tasks)} running"] + [f"{k} · every {v['interval']}s" for k, v in list(tasks.items())[:10]]
        await ui.send(ctx, ui.panel("autocommand", lines or ["none"],
                                    "ac slash <bot_id> <name> [args] [--delay 30s] · ac prefix <text> [--delay 1m] · ac stop <name|all>"))

    @autocommand.command(name="slash", description="Auto-fire a slash command: ac slash <bot_id> <name> [arg1,arg2] [--delay 30s]")
    async def ac_slash(self, ctx, bot_id: str = None, name: str = None, *, rest: str = ""):
        if not bot_id or not name:
            await ui.send(ctx, ui.err("ac slash <bot_id> <command> [args] [--delay 30s]"))
            return
        delay = 0
        args = []
        text = rest or ""
        if "--delay" in text:
            text, _, delay_raw = text.partition("--delay")
            delay = self._parse_interval(delay_raw.strip().split()[0] if delay_raw.strip() else "")
        text = text.strip()
        if text:
            args = [a.strip() for a in text.split(",") if a.strip()]
        task_name = f"slash{name}"
        tasks = getattr(self, "_ac_tasks", None)
        if tasks is None:
            self._ac_tasks = tasks = {}
        if task_name in tasks:
            await ui.send(ctx, ui.warn("already running · ac stop first"))
            return

        async def _loop():
            try:
                if delay <= 0:
                    await self._fire_slash(ctx, bot_id, name, args)
                    return
                while task_name in tasks:
                    await self._fire_slash(ctx, bot_id, name, args)
                    await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            finally:
                tasks.pop(task_name, None)

        tasks[task_name] = {"task": asyncio.create_task(_loop()), "interval": delay, "type": "slash"}
        await ui.send(ctx, ui.ok(f"autocommand '{task_name}' · {'every ' + str(delay) + 's' if delay else 'once'}"))

    async def _fire_slash(self, ctx, bot_id: str, name: str, args: list):
        options = [{"type": 3, "name": f"arg{i}", "value": a} for i, a in enumerate(args[:10])]
        payload = {
            "type": 2,
            "application_id": str(bot_id).strip("<@!>"),
            "channel_id": str(ctx.channel.id),
            "data": {"name": name, "type": 1, "options": options},
        }
        if ctx.guild:
            payload["guild_id"] = str(ctx.guild.id)
        ok, status, _body = await api.fire_interaction(self.bot.http.token, payload)
        if not ok:
            print(f"[AC] slash /{name} failed HTTP {status}")

    @autocommand.command(name="prefix", description="Auto-send a text command: ac prefix <text> [--delay 1m]")
    async def ac_prefix(self, ctx, *, text: str = ""):
        if not text:
            await ui.send(ctx, ui.err("ac prefix <text> [--delay 1m]"))
            return
        delay = 0
        if "--delay" in text:
            text, _, delay_raw = text.partition("--delay")
            delay = self._parse_interval(delay_raw.strip().split()[0] if delay_raw.strip() else "")
        text = text.strip()
        task_name = f"prefix{text[:20]}"
        tasks = getattr(self, "_ac_tasks", None)
        if tasks is None:
            self._ac_tasks = tasks = {}
        if task_name in tasks:
            await ui.send(ctx, ui.warn("already running · ac stop first"))
            return

        async def _loop():
            try:
                if delay <= 0:
                    await ctx.send(text[:1900])
                    return
                while task_name in tasks:
                    try:
                        await ctx.send(text[:1900])
                    except Exception:
                        pass
                    await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            finally:
                tasks.pop(task_name, None)

        tasks[task_name] = {"task": asyncio.create_task(_loop()), "interval": delay, "type": "prefix"}
        await ui.send(ctx, ui.ok(f"autocommand '{task_name}' · {'every ' + str(delay) + 's' if delay else 'once'}"))

    @autocommand.command(name="stop", description="Stop an autocommand: ac stop <name|all>")
    async def ac_stop(self, ctx, task_name: str = ""):
        tasks = getattr(self, "_ac_tasks", {}) or {}
        if not task_name:
            await ui.send(ctx, ui.err("ac stop <name|all>"))
            return
        if task_name.lower() == "all":
            for info in tasks.values():
                try:
                    info["task"].cancel()
                except Exception:
                    pass
            self._ac_tasks = {}
            await ui.send(ctx, ui.ok("stopped all autocommands"))
            return
        info = tasks.get(task_name)
        if not info:
            await ui.send(ctx, ui.warn("task not found"))
            return
        try:
            info["task"].cancel()
        except Exception:
            pass
        tasks.pop(task_name, None)
        await ui.send(ctx, ui.ok(f"stopped '{task_name}'"))

    # --- groupchat (ported from zipp plugins/utilities/DM.py groupchat group) ---
    async def _in_group(self, ctx) -> bool:
        if isinstance(ctx.channel, discord.GroupChannel):
            return True
        ok, _ = await api.channel_is_group(self.bot.http.token, ctx.channel.id)
        return ok

    @commands.group(name="groupchat", aliases=["gc"], invoke_without_command=True,
                    description="Group DM management")
    async def groupchat(self, ctx):
        await ui.send(ctx, ui.panel("groupchat", [
            "create <@u1> <@u2> · new group DM",
            "add <@u...> · add to this GC",
            "kick <@u> · remove from this GC",
            "leave · leave this GC",
            "rename <name> · rename this GC",
        ]))

    @groupchat.command(name="create", aliases=["c", "new"], description="Create a group DM with 2+ users")
    async def gc_create(self, ctx, *users: discord.User):
        if len(users) < 2:
            await ui.send(ctx, ui.err("need at least 2 users: gc create <@u1> <@u2>"))
            return
        status, body = await api.request(
            "POST", "/users/@me/channels", self.bot.http.token,
            data=json.dumps({"recipients": [str(u.id) for u in users]}),
        )
        if status == 200:
            await ui.send(ctx, ui.ok(f"created GC {body.get('id')} with {len(users)} users"))
        else:
            await ui.send(ctx, ui.err(f"create failed HTTP {status}"))

    @groupchat.command(name="add", aliases=["a", "invite"], description="Add users to this group DM")
    async def gc_add(self, ctx, *users: discord.User):
        if not users:
            await ui.send(ctx, ui.err("gc add <@u...>"))
            return
        if not await self._in_group(ctx):
            await ui.send(ctx, ui.err("use inside a group DM"))
            return
        added, failed = [], []
        for user in users:
            status, _ = await api.request(
                "PUT", f"/channels/{ctx.channel.id}/recipients/{user.id}",
                self.bot.http.token, data=json.dumps({}),
            )
            (added if status in (200, 204) else failed).append(user.name)
            await asyncio.sleep(0.4)
        lines = []
        if added:
            lines.append(f"added {', '.join(added)}")
        if failed:
            lines.append(f"failed {', '.join(failed)}")
        await ui.send(ctx, ui.panel("gc add", lines or ["no changes"]))

    @groupchat.command(name="kick", aliases=["k", "remove"], description="Remove a user from this group DM")
    async def gc_kick(self, ctx, user: discord.User = None):
        if user is None:
            await ui.send(ctx, ui.err("gc kick <@user>"))
            return
        if not await self._in_group(ctx):
            await ui.send(ctx, ui.err("use inside a group DM"))
            return
        status, _ = await api.request(
            "DELETE", f"/channels/{ctx.channel.id}/recipients/{user.id}",
            self.bot.http.token,
        )
        await ui.send(ctx, ui.ok(f"removed {user.name}") if status in (200, 204) else ui.err(f"kick failed HTTP {status}"))

    @groupchat.command(name="leave", aliases=["l", "exit"], description="Leave this group DM")
    async def gc_leave(self, ctx):
        if not await self._in_group(ctx):
            await ui.send(ctx, ui.err("use inside a group DM"))
            return
        ok = await api.leave_group_silent(
            self.bot.http.token, ctx.channel.id, getattr(self.bot.user, "id", None)
        )
        await ui.send(ctx, ui.ok("left GC") if ok else ui.err("leave failed"))

    @groupchat.command(name="rename", aliases=["rn", "name"], description="Rename this group DM")
    async def gc_rename(self, ctx, *, name: str = ""):
        if not await self._in_group(ctx):
            await ui.send(ctx, ui.err("use inside a group DM"))
            return
        if not name:
            await ui.send(ctx, ui.err("gc rename <name>"))
            return
        status, _ = await api.request(
            "PATCH", f"/channels/{ctx.channel.id}", self.bot.http.token,
            data=json.dumps({"name": name[:100]}),
        )
        await ui.send(ctx, ui.ok("renamed") if status == 200 else ui.err(f"rename failed HTTP {status}"))


def setup(bot):
    bot.add_cog(Utilities(bot))
