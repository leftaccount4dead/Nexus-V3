"""Friends list, pending requests, bulk actions & auto-reply.

Ports Nevermore's friends.commands onto discord.py.  Relationship types:
    1 friend · 2 blocked · 3 incoming request · 4 outgoing request
Everything reads /users/@me/relationships — the endpoint the official
client uses, so the full friends list IS available (replaces the old
stub that claimed otherwise).
"""

import asyncio
import random

import discord
from discord.ext import commands

from core import api, handler, store, ui

REL_FRIEND, REL_BLOCKED, REL_INCOMING, REL_OUTGOING = 1, 2, 3, 4


def split_relationships(relationships: list) -> dict:
    """Group raw relationship payloads by type."""
    out = {REL_FRIEND: [], REL_BLOCKED: [], REL_INCOMING: [], REL_OUTGOING: []}
    for item in relationships or []:
        rel_type = item.get("type")
        user = item.get("user") or {}
        if rel_type in out and user.get("id"):
            out[rel_type].append(user)
    return out


class Friends(commands.Cog):
    category = "user"

    def __init__(self, bot):
        self.bot = bot
        self._autoreply = {}  # user_id -> text
        self._handle = handler.get_handler(bot)
        self._handle.register("message", self._on_message)

    def cog_unload(self):
        self._handle.unregister("message", self._on_message)

    async def _on_message(self, message):
        """Nevermore-style autoreply: DM-only, never loops on yourself."""
        if message.author is None or message.author.bot:
            return
        if message.author.id == getattr(self.bot.user, "id", None):
            return
        text = self._autoreply.get(message.author.id)
        if not text or not isinstance(message.channel, discord.DMChannel):
            return
        try:
            await asyncio.sleep(random.uniform(0.4, 1.2))
            await message.channel.send(text[:1800])
        except Exception:
            pass

    async def _relationships(self) -> dict:
        return split_relationships(await api.get_relationships(self.bot.http.token))

    # --- commands -----------------------------------------------------
    @commands.group(name="friends", aliases=["fr"], invoke_without_command=True,
                    description="Friends menu")
    async def friends(self, ctx):
        rels = await self._relationships()
        await ui.send(ctx, ui.panel("friends", [
            f"count · totals by relationship",
            f"list · paged friends list",
            f"pending · incoming + outgoing",
            f"massunfriend · remove all friends",
            f"dmreply @u <text> · auto reply in DMs",
            f"currently {len(rels[REL_FRIEND])} friends",
        ]))

    @friends.command(name="count", aliases=["fc"], description="Friend/pending/blocked counts")
    async def friendcount(self, ctx):
        rels = await self._relationships()
        await ui.send(ctx, ui.panel("friend count", [
            f"friends {len(rels[REL_FRIEND])}",
            f"blocked {len(rels[REL_BLOCKED])}",
            f"incoming {len(rels[REL_INCOMING])}",
            f"outgoing {len(rels[REL_OUTGOING])}",
        ]))

    @commands.command(name="friendcount", aliases=["fc"], description="Friend/pending/blocked counts")
    async def friendcount_standalone(self, ctx):
        await self.friendcount(ctx)

    @commands.command(name="friendlist", aliases=["fl"], description="List your friends (paged)")
    async def friendlist(self, ctx, page: int = 1):
        rels = await self._relationships()
        friends = rels[REL_FRIEND]
        if not friends:
            await ui.send(ctx, ui.note("no friends recorded — are you friended on this account?"))
            return
        per = 12
        pages = max(1, (len(friends) + per - 1) // per)
        page = max(1, min(page, pages))
        chunk = friends[(page - 1) * per: page * per]
        lines = [f"{u.get('username')} · {u['id']}" for u in chunk]
        await ui.send(ctx, ui.panel(f"friends p{page}/{pages} · {len(friends)} total", lines), 20)

    @commands.command(name="pending", description="Incoming and outgoing friend requests")
    async def pending(self, ctx):
        rels = await self._relationships()
        lines = []
        for user in rels[REL_INCOMING][:15]:
            lines.append(f"in  {user.get('username')} · {user['id']}")
        for user in rels[REL_OUTGOING][:15]:
            lines.append(f"out {user.get('username')} · {user['id']}")
        await ui.send(ctx, ui.panel("pending requests", lines or ["none"]), 20)

    @commands.command(name="blockstats", description="Blocked-user stats")
    async def blockstats(self, ctx):
        rels = await self._relationships()
        await ui.send(ctx, ui.panel("blocked", [f"{len(rels[REL_BLOCKED])} users blocked"]))

    @commands.command(name="massunfriend", aliases=["unfriendall"],
                      description="Remove every friend (destructive)")
    async def massunfriend(self, ctx):
        rels = await self._relationships()
        friends = rels[REL_FRIEND]
        if not friends:
            await ui.send(ctx, ui.note("nobody to unfriend"))
            return
        status = await ctx.send(f"removing {len(friends)} friend(s)...")
        removed = 0
        for user in friends:
            code, _ = await api.request(
                "DELETE", f"/users/@me/relationships/{user['id']}", self.bot.http.token
            )
            if code in (200, 204):
                removed += 1
            try:
                await status.edit(content=f"removing... {removed}/{len(friends)}")
            except Exception:
                pass
            await asyncio.sleep(random.uniform(0.6, 1.2))
        try:
            await ctx.message.delete()
        except Exception:
            pass
        await status.edit(content=f"removed {removed}/{len(friends)} friends")

    @commands.command(name="dmreply", aliases=["autodm"],
                      description="Auto-reply to this user's DMs")
    async def dmreply(self, ctx, user: discord.User, *, text: str = ""):
        if not text:
            await ui.send(ctx, ui.err("dmreply @user <message>"))
            return
        self._autoreply[user.id] = text[:1800]
        await ui.send(ctx, ui.ok(f"auto-replying to {user.name}'s DMs"))

    @commands.command(name="dmreplystop", aliases=["dmoff"],
                      description="Stop DM auto-replying (one or all)")
    async def dmreplystop(self, ctx, user: discord.User = None):
        if user is None:
            self._autoreply.clear()
            await ui.send(ctx, ui.ok("all DM auto-replies stopped"))
            return
        self._autoreply.pop(user.id, None)
        await ui.send(ctx, ui.ok(f"DM auto-reply for {user.name} stopped"))

    @commands.command(name="dmreplylist", aliases=["dmlist"], description="List DM auto-reply targets")
    async def dmreplylist(self, ctx):
        lines = [f"{uid} → {text[:60]}" for uid, text in self._autoreply.items()]
        await ui.send(ctx, ui.panel("DM auto-replies", lines or ["none"]))


def setup(bot):
    bot.add_cog(Friends(bot))
