"""Profile commands — server avatars/banners/nicknames, status rotation,
username tools (Nevermore's pfp.commands, minus what user.py already has).

user.py keeps the global ones (avatar/banner/bio/pronouns/displayname +
their steal variants); this cog adds everything server-scoped plus:
    statusrotate / statusrstop   rotating custom status
    checkname / setusername      username availability + change
    pfpmenu                      this menu
"""

import asyncio
import base64
import json
import random

import aiohttp
import discord
from discord.ext import commands

from core import api, store, ui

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


def image_data_uri(data: bytes) -> str:
    return f"data:{sniff_mime(data)};base64,{base64.b64encode(data[:512_000]).decode()}"


def member_headers(token: str, guild_id) -> dict:
    """Headers for guild-member self-edits (Nevermore's user_profile context)."""
    return api.headers(token, referer=f"https://discord.com/channels/{guild_id}",
                       context_location="user_profile")


class Pfp(commands.Cog):
    category = "pfp"

    def __init__(self, bot):
        self.bot = bot
        self._status_task = None

    def cog_unload(self):
        if self._status_task:
            self._status_task.cancel()

    async def _download(self, url: str):
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                    if resp.status != 200:
                        return None, f"download failed HTTP {resp.status}"
                    return await resp.read(), None
        except Exception as exc:
            return None, f"download failed: {str(exc)[:80]}"

    # --- server avatar -------------------------------------------------
    @commands.command(name="serverpfp", aliases=["spfp"], description="Server avatar URL")
    async def serverpfp(self, ctx, user: discord.User = None):
        user = user or ctx.author
        member = ctx.guild.get_member(user.id) if ctx.guild else None
        avatar = getattr(member, "guild_avatar_url", None) if member else None
        url = str(avatar) if avatar else str(user.avatar_url)
        await ui.send(ctx, ui.note(url))

    @commands.command(name="setserverpfp", description="Set your server avatar from an image URL")
    async def setserverpfp(self, ctx, url: str = ""):
        if ctx.guild is None:
            await ui.send(ctx, ui.err("use inside a server"))
            return
        if not url:
            await ui.send(ctx, ui.err("setserverpfp <image url>"))
            return
        data, err = await self._download(url)
        if err:
            await ui.send(ctx, ui.err(err))
            return
        payload = {"avatar": image_data_uri(data)}
        code, _ = await api.request(
            "PATCH", f"/guilds/{ctx.guild.id}/members/@me", self.bot.http.token,
            data=json.dumps(payload), headers=member_headers(self.bot.http.token, ctx.guild.id),
        )
        await ui.send(ctx, ui.ok("server avatar set") if code == 200
                      else ui.err(f"failed HTTP {code}"))

    @commands.command(name="stealserverpfp", description="Copy someone's server avatar")
    async def stealserverpfp(self, ctx, user: discord.User = None):
        if user is None:
            await ui.send(ctx, ui.err("stealserverpfp @user"))
            return
        member = ctx.guild.get_member(user.id) if ctx.guild else None
        avatar = getattr(member, "guild_avatar_url", None) if member else None
        url = str(avatar) if avatar else str(user.avatar_url)
        data, err = await self._download(url)
        if err:
            await ui.send(ctx, ui.err(err))
            return
        payload = {"avatar": image_data_uri(data)}
        code, _ = await api.request(
            "PATCH", f"/guilds/{ctx.guild.id}/members/@me", self.bot.http.token,
            data=json.dumps(payload), headers=member_headers(self.bot.http.token, ctx.guild.id),
        )
        await ui.send(ctx, ui.ok("copied their server avatar") if code == 200
                      else ui.err(f"failed HTTP {code}"))

    # --- server banner -------------------------------------------------
    @commands.command(name="serverbanner", description="Server banner URL")
    async def serverbanner(self, ctx, user: discord.User = None):
        user = user or ctx.author
        member = ctx.guild.get_member(user.id) if ctx.guild else None
        banner = getattr(member, "guild_banner_url", None) if member else None
        if not banner:
            await ui.send(ctx, ui.note("no server banner on this account"))
            return
        await ui.send(ctx, ui.note(str(banner)))

    @commands.command(name="setserverbanner", description="Set your server banner from an image URL")
    async def setserverbanner(self, ctx, url: str = ""):
        if ctx.guild is None:
            await ui.send(ctx, ui.err("use inside a server"))
            return
        if not url:
            await ui.send(ctx, ui.err("setserverbanner <image url>"))
            return
        data, err = await self._download(url)
        if err:
            await ui.send(ctx, ui.err(err))
            return
        payload = {"banner": image_data_uri(data)}
        code, _ = await api.request(
            "PATCH", f"/guilds/{ctx.guild.id}/members/@me", self.bot.http.token,
            data=json.dumps(payload), headers=member_headers(self.bot.http.token, ctx.guild.id),
        )
        await ui.send(ctx, ui.ok("server banner set") if code == 200
                      else ui.err(f"failed HTTP {code}"))

    @commands.command(name="stealserverbanner", description="Copy someone's server banner")
    async def stealserverbanner(self, ctx, user: discord.User = None):
        if user is None:
            await ui.send(ctx, ui.err("stealserverbanner @user"))
            return
        member = ctx.guild.get_member(user.id) if ctx.guild else None
        banner = getattr(member, "guild_banner_url", None) if member else None
        if not banner:
            await ui.send(ctx, ui.note("they have no server banner"))
            return
        data, err = await self._download(str(banner))
        if err:
            await ui.send(ctx, ui.err(err))
            return
        payload = {"banner": image_data_uri(data)}
        code, _ = await api.request(
            "PATCH", f"/guilds/{ctx.guild.id}/members/@me", self.bot.http.token,
            data=json.dumps(payload), headers=member_headers(self.bot.http.token, ctx.guild.id),
        )
        await ui.send(ctx, ui.ok("copied their server banner") if code == 200
                      else ui.err(f"failed HTTP {code}"))

    # --- server nickname / bio / pronouns ------------------------------
    @commands.command(name="setservername", aliases=["snick", "setnick"],
                      description="Set your server nickname")
    async def setservername(self, ctx, *, name: str = ""):
        if ctx.guild is None:
            await ui.send(ctx, ui.err("use inside a server"))
            return
        if not name:
            await ui.send(ctx, ui.err("setservername <name>"))
            return
        code, _ = await api.request(
            "PATCH", f"/guilds/{ctx.guild.id}/members/@me", self.bot.http.token,
            data=json.dumps({"nick": name[:32]}),
            headers=member_headers(self.bot.http.token, ctx.guild.id),
        )
        await ui.send(ctx, ui.ok("nickname set") if code == 200 else ui.err(f"failed HTTP {code}"))

    @commands.command(name="stealservername", description="Copy someone's server nickname")
    async def stealservername(self, ctx, user: discord.User = None):
        if user is None or ctx.guild is None:
            await ui.send(ctx, ui.err("stealservername @user"))
            return
        member = ctx.guild.get_member(user.id)
        nick = getattr(member, "nick", None) or user.name
        code, _ = await api.request(
            "PATCH", f"/guilds/{ctx.guild.id}/members/@me", self.bot.http.token,
            data=json.dumps({"nick": nick[:32]}),
            headers=member_headers(self.bot.http.token, ctx.guild.id),
        )
        await ui.send(ctx, ui.ok(f"nick copied from {user.name}") if code == 200
                      else ui.err(f"failed HTTP {code}"))

    @commands.command(name="setserverbio", description="Set your server profile bio")
    async def setserverbio(self, ctx, *, text: str = ""):
        if ctx.guild is None or not text:
            await ui.send(ctx, ui.err("setserverbio <text> (inside a server)"))
            return
        code, _ = await api.request(
            "PATCH", f"/guilds/{ctx.guild.id}/members/@me", self.bot.http.token,
            data=json.dumps({"bio": text[:400]}),
            headers=member_headers(self.bot.http.token, ctx.guild.id),
        )
        await ui.send(ctx, ui.ok("server bio set") if code == 200 else ui.err(f"failed HTTP {code}"))

    @commands.command(name="setserverpronouns", description="Set your server profile pronouns")
    async def setserverpronouns(self, ctx, *, text: str = ""):
        if ctx.guild is None or not text:
            await ui.send(ctx, ui.err("setserverpronouns <text> (inside a server)"))
            return
        code, _ = await api.request(
            "PATCH", f"/guilds/{ctx.guild.id}/members/@me", self.bot.http.token,
            data=json.dumps({"pronouns": text[:40]}),
            headers=member_headers(self.bot.http.token, ctx.guild.id),
        )
        await ui.send(ctx, ui.ok("server pronouns set") if code == 200
                      else ui.err(f"failed HTTP {code}"))

    # --- status rotation -----------------------------------------------
    @commands.command(name="statusrotate", aliases=["statusr"],
                      description="Rotate a custom status: a | b | c")
    async def statusrotate(self, ctx, *, texts: str = ""):
        parts = [p.strip() for p in texts.split("|") if p.strip()]
        if len(parts) < 2:
            await ui.send(ctx, ui.err("statusrotate <text a> | <text b> | ..."))
            return
        if self._status_task:
            self._status_task.cancel()
        self._status_task = asyncio.ensure_future(self._rotate(parts))
        await ui.send(ctx, ui.ok(f"rotating {len(parts)} status(es) every 20s"))

    async def _rotate(self, parts):
        index = 0
        while True:
            text = parts[index % len(parts)]
            await api.set_custom_status(self.bot.http.token, text)
            index += 1
            await asyncio.sleep(20)

    @commands.command(name="statusrstop", description="Stop the rotating custom status")
    async def statusrstop(self, ctx):
        if self._status_task:
            self._status_task.cancel()
            self._status_task = None
        await api.clear_custom_status(self.bot.http.token)
        await ui.send(ctx, ui.ok("status rotation stopped"))

    # --- username tools -------------------------------------------------
    @commands.command(name="checkname", aliases=["cn"], description="Check username availability")
    async def checkname(self, ctx, *, username: str = ""):
        if not username:
            await ui.send(ctx, ui.err("checkname <username>"))
            return
        code, body = await api.request(
            "POST", "/users/@me/pomelo-attempt", self.bot.http.token,
            data=json.dumps({"username": username[:32]}),
        )
        if code != 200:
            await ui.send(ctx, ui.err(f"check failed HTTP {code}"))
            return
        taken = body.get("taken") if isinstance(body, dict) else None
        if taken is None:
            await ui.send(ctx, ui.note(str(body)[:120]))
        else:
            await ui.send(ctx, ui.err(f"@{username} is taken") if taken
                          else ui.ok(f"@{username} is available"))

    @commands.command(name="setusername", aliases=["changeuser", "chuser"],
                      description="Change your username (password required by Discord)")
    async def setusername(self, ctx, username: str = "", *, password: str = ""):
        if not username or not password:
            await ui.send(ctx, ui.err("setusername <new_username> <password>"))
            return
        code, body = await api.request(
            "PATCH", "/users/@me", self.bot.http.token,
            data=json.dumps({"username": username[:32], "password": password}),
        )
        if code == 200:
            await ui.send(ctx, ui.ok(f"username changed to {username}"))
        else:
            detail = (body or {}).get("message", "") if isinstance(body, dict) else ""
            await ui.send(ctx, ui.err(f"failed HTTP {code} {detail}"[:150]))

    # --- menu -----------------------------------------------------------
    @commands.command(name="pfpmenu", aliases=["profilemenu"],
                      description="Profile command menu")
    async def pfpmenu(self, ctx):
        await ui.send(ctx, ui.pfp_menu())


def setup(bot):
    bot.add_cog(Pfp(bot))
