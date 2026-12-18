"""Group-DM protection and management.

Ports Nevermore's gc.commands + gcextra.commands:
    gclockdown  <on/off>  re-add anyone kicked from this GC
    gcantiadd   <on/off>  kick anyone newly added to this GC
    gcicon / setgcicon    read / set the GC icon
    gcaddname / gcremove  add or remove members by username
    gcremoveall           strip everyone but you
    leavegcs              leave every group chat (massgcleave / gcleaveall)
    friendlink            create a friend invite link

Whitelist users with the existing !gcwhitelist command (config-driven,
shared with antigc) — whitelisted users are never kicked and may not be
re-added by lockdown.
"""

import asyncio
import base64
import json
import random

import aiohttp
import discord
from discord.ext import commands, tasks

from core import api, store, ui

POLL_SECONDS = 4.0

MIME_BY_MAGIC = (
    (b"\x89PNG", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"RIFF", "image/webp"),
)


def sniff_mime(data: bytes) -> str:
    for magic, mime in MIME_BY_MAGIC:
        if data.startswith(magic):
            return mime
    return "image/png"


def data_uri(data: bytes, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


class GroupChat(commands.Cog):
    category = "user"

    def __init__(self, bot):
        self.bot = bot
        self._lockdown = {}   # channel_id -> {user_id: user_dict}
        self._antiadd = {}    # channel_id -> {user_id: user_dict}

    @commands.Cog.listener()
    async def on_ready(self):
        # Started here (not in __init__) because cogs load before bot.run()
        # starts the event loop — tasks.Loop.start() needs a running loop.
        if not self._poller.is_running():
            self._poller.start()

    def cog_unload(self):
        if self._poller.is_running():
            self._poller.cancel()

    def _whitelist(self) -> set:
        try:
            return {int(x) for x in store.section("antigc").get("whitelist", [])}
        except (TypeError, ValueError):
            return set()

    async def _gc_payload(self, ctx):
        """Return the group-DM payload for ctx.channel, or None if not a group DM.

        Some discord.py builds don't construct GroupChannel objects for group
        DMs that arrive as messages, so confirm through REST (type 3 == group
        DM) instead of trusting isinstance() alone.
        """
        token = self.bot.http.token
        if isinstance(ctx.channel, discord.GroupChannel):
            info = await api.channel_info(token, ctx.channel.id)
            if info is None:
                info = {
                    "id": ctx.channel.id,
                    "recipients": [
                        {"id": str(r.id), "username": getattr(r, "name", "")}
                        for r in (getattr(ctx.channel, "recipients", None) or [])
                    ],
                }
            return info
        is_group, info = await api.channel_is_group(token, ctx.channel.id)
        return info if is_group else None

    # --- poll loop ----------------------------------------------------
    async def _poll_gc(self, channel_id: int):
        token = self.bot.http.token
        code, body = await api.request("GET", f"/channels/{channel_id}", token)
        if code != 200 or not isinstance(body, dict):
            self._lockdown.pop(channel_id, None)
            self._antiadd.pop(channel_id, None)
            return
        recipients = {int(u["id"]): u for u in body.get("recipients") or [] if u.get("id")}
        wl = self._whitelist()
        me = getattr(self.bot.user, "id", None)

        tracked_lock = self._lockdown.get(channel_id)
        if tracked_lock is not None:
            missing = [u for u in tracked_lock if u not in recipients and u not in wl and u != me]
            for uid in missing:
                status, _ = await api.request(
                    "PUT", f"/channels/{channel_id}/recipients/{uid}", token,
                    data=json.dumps({}),
                )
                if status in (200, 204):
                    tracked_lock[uid] = recipients.get(uid, tracked_lock.get(uid))
                await asyncio.sleep(random.uniform(0.3, 0.7))

        tracked_anti = self._antiadd.get(channel_id)
        if tracked_anti is not None:
            added = [u for u in recipients if u not in tracked_anti and u not in wl and u != me]
            for uid in added:
                status, _ = await api.request(
                    "DELETE", f"/channels/{channel_id}/recipients/{uid}", token
                )
                if status in (200, 204):
                    tracked_anti[uid] = recipients[uid]
                await asyncio.sleep(random.uniform(0.3, 0.7))
            for uid in list(tracked_anti):
                if uid not in recipients:
                    del tracked_anti[uid]

    @tasks.loop(seconds=POLL_SECONDS)
    async def _poller(self):
        for channel_id in set(list(self._lockdown) + list(self._antiadd)):
            try:
                await self._poll_gc(channel_id)
            except Exception:
                pass

    @_poller.before_loop
    async def _before_poller(self):
        await self.bot.wait_until_ready()

    # --- protection commands ------------------------------------------
    @commands.command(name="gclockdown", aliases=["gcld"],
                      description="Re-add anyone kicked from this GC")
    async def gclockdown(self, ctx, state: str = ""):
        info = await self._gc_payload(ctx)
        if not info:
            await ui.send(ctx, ui.err("use inside a group DM"))
            return
        if state.lower() in ("on", "enable", "start"):
            members = {int(u["id"]): u for u in info.get("recipients") or [] if u.get("id")}
            self._lockdown[ctx.channel.id] = members
            await ui.send(ctx, ui.ok(f"lockdown on — watching {len(members)} member(s)"))
        elif state.lower() in ("off", "disable", "stop"):
            self._lockdown.pop(ctx.channel.id, None)
            await ui.send(ctx, ui.ok("lockdown off"))
        else:
            active = ctx.channel.id in self._lockdown
            await ui.send(ctx, ui.note(f"lockdown {'on' if active else 'off'} — gclockdown on/off"))

    @commands.command(name="gcantiadd", aliases=["gcaa"],
                      description="Auto-kick anyone added to this GC")
    async def gcantiadd(self, ctx, state: str = ""):
        info = await self._gc_payload(ctx)
        if not info:
            await ui.send(ctx, ui.err("use inside a group DM"))
            return
        if state.lower() in ("on", "enable", "start"):
            members = {int(u["id"]): u for u in info.get("recipients") or [] if u.get("id")}
            self._antiadd[ctx.channel.id] = members
            await ui.send(ctx, ui.ok(f"anti-add on — guarding {len(members)} member(s)"))
        elif state.lower() in ("off", "disable", "stop"):
            self._antiadd.pop(ctx.channel.id, None)
            await ui.send(ctx, ui.ok("anti-add off"))
        else:
            active = ctx.channel.id in self._antiadd
            await ui.send(ctx, ui.note(f"anti-add {'on' if active else 'off'} — gcantiadd on/off"))

    # --- icon ---------------------------------------------------------
    @commands.command(name="gcicon", description="Show this GC's icon URL")
    async def gcicon(self, ctx):
        info = await self._gc_payload(ctx)
        if not info:
            await ui.send(ctx, ui.err("use inside a group DM"))
            return
        icon = info.get("icon")
        if not icon:
            await ui.send(ctx, ui.note("this GC has no icon"))
            return
        await ui.send(ctx, ui.note(f"https://cdn.discordapp.com/channel-icons/"
                                   f"{ctx.channel.id}/{icon}.png?size=4096"))

    @commands.command(name="setgcicon", description="Set this GC's icon from an image URL")
    async def setgcicon(self, ctx, url: str = ""):
        if not await self._gc_payload(ctx):
            await ui.send(ctx, ui.err("use inside a group DM"))
            return
        if not url:
            await ui.send(ctx, ui.err("setgcicon <image url>"))
            return
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                    if resp.status != 200:
                        await ui.send(ctx, ui.err(f"download failed HTTP {resp.status}"))
                        return
                    data = await resp.read()
        except Exception as exc:
            await ui.send(ctx, ui.err(f"download failed: {str(exc)[:80]}"))
            return
        mime = sniff_mime(data)
        payload = {"icon": data_uri(data[:512_000], mime)}
        code, _ = await api.request(
            "PATCH", f"/channels/{ctx.channel.id}", self.bot.http.token,
            data=json.dumps(payload),
        )
        await ui.send(ctx, ui.ok("gc icon set") if code == 200 else ui.err(f"set failed HTTP {code}"))

    # --- membership ---------------------------------------------------
    @commands.command(name="gcaddname", description="Add a friend to this GC by username")
    async def gcaddname(self, ctx, *, username: str = ""):
        if not username:
            await ui.send(ctx, ui.err("gcaddname <username>"))
            return
        if not await self._gc_payload(ctx):
            await ui.send(ctx, ui.err("use inside a group DM"))
            return
        rels = await api.get_relationships(self.bot.http.token)
        match = next(
            (r["user"] for r in rels
             if r.get("type") == 1 and (r.get("user") or {}).get("username", "").lower()
             == username.lower()),
            None,
        )
        if not match:
            await ui.send(ctx, ui.err("no friend with that username"))
            return
        code, _ = await api.request(
            "PUT", f"/channels/{ctx.channel.id}/recipients/{match['id']}",
            self.bot.http.token, data=json.dumps({}),
        )
        if code in (200, 204):
            await ui.send(ctx, ui.ok(f"added {match['username']}"))
        else:
            await ui.send(ctx, ui.err(f"add failed HTTP {code} — GC may be full (10 max)"))

    @commands.command(name="gcremove", description="Remove a user from this GC by username")
    async def gcremove(self, ctx, *, username: str = ""):
        if not username:
            await ui.send(ctx, ui.err("gcremove <username>"))
            return
        info = await self._gc_payload(ctx)
        if not info:
            await ui.send(ctx, ui.err("use inside a group DM"))
            return
        wanted = username.strip().lstrip("@").lower()
        match = None
        for r in info.get("recipients") or []:
            if not isinstance(r, dict):
                continue
            names = {
                str(r.get("username", "")).lower(),
                str(r.get("global_name") or "").lower(),
                str(r.get("display_name") or "").lower(),
            }
            if wanted in names:
                match = r
                break
        if match is None:
            for r in (getattr(ctx.channel, "recipients", None) or []):
                names = {
                    str(getattr(r, "name", "")).lower(),
                    str(getattr(r, "display_name", "")).lower(),
                }
                if wanted in names:
                    match = {"id": str(r.id), "username": getattr(r, "name", username)}
                    break
        if not match:
            await ui.send(ctx, ui.err("nobody in this GC with that name"))
            return
        name = match.get("username") or match.get("global_name") or username
        code, _ = await api.request(
            "DELETE", f"/channels/{ctx.channel.id}/recipients/{match['id']}",
            self.bot.http.token,
        )
        await ui.send(ctx, ui.ok(f"removed {name}") if code in (200, 204)
                      else ui.err(f"remove failed HTTP {code}"))

    @commands.command(name="gcremoveall", description="Remove everyone from this GC except you")
    async def gcremoveall(self, ctx):
        info = await self._gc_payload(ctx)
        if not info:
            await ui.send(ctx, ui.err("use inside a group DM"))
            return
        targets = [r for r in (info.get("recipients") or []) if isinstance(r, dict) and r.get("id")]
        if not targets:
            await ui.send(ctx, ui.note("nobody to remove"))
            return
        status = await ctx.send(f"removing {len(targets)} member(s)...")
        removed = 0
        for user in targets:
            code, _ = await api.request(
                "DELETE", f"/channels/{ctx.channel.id}/recipients/{user['id']}",
                self.bot.http.token,
            )
            if code in (200, 204):
                removed += 1
            try:
                await status.edit(content=f"removing... {removed}/{len(targets)}")
            except Exception:
                pass
            await asyncio.sleep(random.uniform(0.4, 0.8))
        try:
            await ctx.message.delete()
        except Exception:
            pass
        try:
            await status.edit(content=f"removed {removed}/{len(targets)} member(s)")
        except Exception:
            pass

    @commands.command(name="leavegcs", aliases=["lgcs", "leaveallgc", "massgcleave", "gcleaveall"],
                      description="Leave every group chat you're in")
    async def leavegcs(self, ctx):
        token = self.bot.http.token
        code, body = await api.request("GET", "/users/@me/channels", token)
        if code != 200 or not isinstance(body, list):
            await ui.send(ctx, ui.err(f"could not list group chats (HTTP {code})"))
            return
        groups = [c for c in body
                  if isinstance(c, dict) and c.get("type") == api.GROUP_DM_TYPE]
        if not groups:
            await ui.send(ctx, ui.note("no group chats to leave"))
            return
        status = await ctx.send(f"leaving {len(groups)} group chat(s)...")
        me = getattr(self.bot.user, "id", None)
        left = failed = 0
        for channel in groups:
            ok = await api.leave_group_silent(token, int(channel["id"]), me)
            if ok:
                left += 1
            else:
                failed += 1
            try:
                await status.edit(content=f"leaving... {left + failed}/{len(groups)}")
            except Exception:
                pass
            await asyncio.sleep(random.uniform(0.8, 1.5))
        try:
            await ctx.message.delete()
        except Exception:
            pass
        summary = f"left {left}/{len(groups)} group chat(s)"
        if failed:
            summary += f" · {failed} failed"
        try:
            await status.edit(content=summary)
        except Exception:
            pass

    @commands.command(name="friendlink", aliases=["finvite"],
                      description="Create a friend invite link (discord.gg/...)")
    async def friendlink(self, ctx, days: int = 7, max_uses: int = 10):
        payload = {
            "max_age": max(1, days) * 86400,
            "max_uses": max(1, min(max_uses, 100)),
            "temporary": False,
            "target_type": 2,
        }
        code, body = await api.request(
            "POST", "/users/@me/invites", self.bot.http.token, data=json.dumps(payload)
        )
        if code in (200, 201) and isinstance(body, dict) and body.get("code"):
            await ui.send(ctx, ui.ok(f"discord.gg/{body['code']} · {days}d · {payload['max_uses']} uses"))
        else:
            await ui.send(ctx, ui.err(f"invite failed HTTP {code}"))


def setup(bot):
    bot.add_cog(GroupChat(bot))
