"""Everyday productivity: reminders, clipboard snippets, quick notes.

All persisted under data/ and re-armed on boot, so nothing is lost
across restarts (including Wispbyte container reboots).
"""

import asyncio
import re
import time

import discord
from discord.ext import commands

from core import store, ui

REMIND_PATH = store.DATA_DIR / "reminders.json"
CLIP_PATH = store.DATA_DIR / "clips.json"
NOTE_PATH = store.DATA_DIR / "notes.json"

DUR_RE = re.compile(r"^\s*(\d+)\s*([smhd])\s*$", re.IGNORECASE)
DUR_MULT = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(text: str):
    match = DUR_RE.match(text or "")
    if not match:
        return None
    return int(match.group(1)) * DUR_MULT[match.group(2).lower()]


class Productivity(commands.Cog):
    category = "general"

    def __init__(self, bot):
        self.bot = bot
        self._remind_task = None

    # -- reminders ------------------------------------------------------

    @commands.Cog.listener()
    async def on_ready(self):
        if self._remind_task and not self._remind_task.done():
            return
        self._remind_task = asyncio.create_task(self._remind_loop())

    def cog_unload(self):
        if self._remind_task and not self._remind_task.done():
            self._remind_task.cancel()

    async def _remind_loop(self):
        await asyncio.sleep(10)
        while True:
            try:
                await asyncio.sleep(15)
                due = []
                now = time.time()
                data = store.load_json(REMIND_PATH, [])
                keep = []
                for entry in data:
                    if entry.get("fires_at", 0) <= now:
                        due.append(entry)
                    else:
                        keep.append(entry)
                if due:
                    store.save_json(REMIND_PATH, keep)
                    for entry in due:
                        await self._fire_reminder(entry)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    async def _fire_reminder(self, entry):
        text = f"reminder: {entry.get('text', '')}"
        target = None
        try:
            if entry.get("channel_id"):
                target = self.bot.get_channel(int(entry["channel_id"]))
        except Exception:
            pass
        try:
            if target is not None:
                await target.send(text)
            else:
                await self.bot.user.send(text)
        except Exception:
            try:
                owner = self.bot.get_user(self.bot.user.id)
                if owner is not None:
                    await owner.send(text)
            except Exception:
                pass

    @commands.command(name="remind", aliases=["reminder", "remindme"], description="DM yourself something later (10s/5m/2h/1d)")
    async def remind(self, ctx, when: str = None, *, text: str = ""):
        seconds = parse_duration(when or "")
        if not seconds or not text:
            await ui.send(ctx, ui.err("usage: remind 10s|5m|2h|1d <text>"))
            return
        data = store.load_json(REMIND_PATH, [])
        data.append({
            "text": text[:500],
            "fires_at": time.time() + seconds,
            "channel_id": getattr(ctx.channel, "id", None),
            "author_id": ctx.author.id,
        })
        store.save_json(REMIND_PATH, data)
        await ui.send(ctx, ui.ok(f"reminder in {when}"))

    @commands.command(name="reminders", aliases=["remlist"], description="List pending reminders")
    async def reminders(self, ctx):
        data = store.load_json(REMIND_PATH, [])
        now = time.time()
        lines = [f"{e.get('text', '')[:60]} · in {int(e.get('fires_at', 0) - now)}s" for e in data]
        await ui.send(ctx, ui.panel("reminders", lines or ["none pending"]))

    @commands.command(name="reminddel", aliases=["remdel"], description="Delete a pending reminder")
    async def reminddel(self, ctx, index: int = 0):
        data = store.load_json(REMIND_PATH, [])
        if not data or index < 1 or index > len(data):
            await ui.send(ctx, ui.err("usage: reminddel <number from reminders>"))
            return
        data.pop(index - 1)
        store.save_json(REMIND_PATH, data)
        await ui.send(ctx, ui.ok("reminder deleted"))

    # -- clipboard ------------------------------------------------------

    @commands.command(name="clip", aliases=["snippet"], description="Save a clipboard snippet")
    async def clip(self, ctx, name: str = None, *, text: str = ""):
        if not name or not text:
            await ui.send(ctx, ui.err("usage: clip <name> <text>"))
            return
        data = store.load_json(CLIP_PATH, {})
        data[name] = text[:1000]
        store.save_json(CLIP_PATH, data)
        await ui.send(ctx, ui.ok(f"clip '{name}' saved"))

    @commands.command(name="clips", aliases=["cliplist"], description="List clips, or paste one back")
    async def clips(self, ctx, name: str = None):
        data = store.load_json(CLIP_PATH, {})
        if name:
            if name not in data:
                await ui.send(ctx, ui.err(f"no clip '{name}'"))
                return
            await ctx.send(data[name])
            return
        lines = [f"{n}: {v[:50]}" for n, v in data.items()]
        await ui.send(ctx, ui.panel("clips", lines or ["none saved"]))

    @commands.command(name="clipdel", aliases=["clipdelete"], description="Delete a clipboard snippet")
    async def clipdel(self, ctx, name: str = None):
        data = store.load_json(CLIP_PATH, {})
        if not name or data.pop(name, None) is None:
            await ui.send(ctx, ui.err("usage: clipdel <name>"))
            return
        store.save_json(CLIP_PATH, data)
        await ui.send(ctx, ui.ok(f"clip '{name}' deleted"))

    # -- notes ----------------------------------------------------------

    @commands.command(name="note", aliases=["addnote"], description="Save a quick note")
    async def note(self, ctx, *, text: str = ""):
        if not text:
            await ui.send(ctx, ui.err("usage: note <text>"))
            return
        data = store.load_json(NOTE_PATH, [])
        data.append({"text": text[:1000], "time": time.strftime("%Y-%m-%d %H:%M")})
        store.save_json(NOTE_PATH, data[-500:])
        await ui.send(ctx, ui.ok(f"note #{len(data)} saved"))

    @commands.command(name="notes", aliases=["notelist"], description="List notes, or search them")
    async def notes(self, ctx, *, query: str = ""):
        data = store.load_json(NOTE_PATH, [])
        if query:
            query = query.lower()
            data = [e for e in data if query in e.get("text", "").lower()]
        if not data:
            await ui.send(ctx, ui.note("no notes found"))
            return
        lines = [f"{i + 1}. {e.get('text', '')[:100]}" for i, e in enumerate(data[-15:])]
        await ui.send(ctx, ui.panel(f"notes ({len(data)})", lines), 20)

    @commands.command(name="notedel", aliases=["notedelete"], description="Delete a note")
    async def notedel(self, ctx, index: int = 0):
        data = store.load_json(NOTE_PATH, [])
        if not data or index < 1 or index > len(data):
            await ui.send(ctx, ui.err("usage: notedel <number>"))
            return
        data.pop(index - 1)
        store.save_json(NOTE_PATH, data)
        await ui.send(ctx, ui.ok("note deleted"))


def setup(bot):
    bot.add_cog(Productivity(bot))
