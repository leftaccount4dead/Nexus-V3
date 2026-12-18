"""Commands to copy stickers and emojis between servers.

Recovered from the old bot's compiled cogs/copy_commands.py. The original
copysticker/copyemoji were stubs ("require discord.py 2.0+") because 1.7.3
has no Guild.stickers — here they are implemented for real over the raw REST
API (GET /stickers/{id}, POST /guilds/{id}/emojis, POST /guilds/{id}/stickers).
"""

import base64
import json

import aiohttp
from discord.ext import commands

from core import api, store, ui

# sticker format_type -> (cdn extension, upload content type)
STICKER_FORMATS = {
    1: ("png", "image/png"),    # PNG
    2: ("png", "image/png"),    # APNG (served as png)
    3: ("json", "application/json"),  # Lottie
    4: ("gif", "image/gif"),    # GIF
}


class CopyCommands(commands.Cog):
    """Commands to copy stickers and emojis between servers."""

    category = "utilities"

    def __init__(self, bot):
        self.bot = bot

    def _has_permission(self, guild, user) -> bool:
        """Check if user has permission to create stickers/emojis in the guild."""
        if not guild or user is None:
            return False
        perms = user.guild_permissions
        if perms.manage_emojis:
            return True
        if perms.manage_guild:
            return True
        return False

    def _is_bot_admin(self, user) -> bool:
        """Check if user is a bot admin."""
        cfg = store.load_config()
        allowed = {str(value) for value in cfg.get("developer_ids", [])}
        if self.bot.user:
            allowed.add(str(self.bot.user.id))
        return str(user.id) in allowed

    async def _download(self, url: str):
        """Download bytes from the CDN. Returns (data, content_type) or (None, error)."""
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as resp:
                    if resp.status != 200:
                        return None, f"download failed ({resp.status})"
                    ctype = resp.headers.get(
                        "Content-Type", "application/octet-stream"
                    ).split(";")[0]
                    return await resp.read(), ctype
        except Exception as exc:
            return None, f"download failed: {exc}"

    async def _check_target(self, ctx, target_id: int) -> bool:
        """Pre-check manage-emoji perms when the target server is mutual."""
        target = self.bot.get_guild(target_id)
        if target:
            member = target.get_member(ctx.author.id)
            if member and not self._has_permission(target, member):
                await ui.send(
                    ctx,
                    ui.err(f"you need the manage emojis permission in {target.name}"),
                )
                return False
        return True

    @commands.command(
        name="copyemoji",
        description="Copy an emoji to another server. Usage: !copyemoji <emoji_id> <target_server_id>",
    )
    async def copy_emoji(self, ctx, emoji_id: str, target_guild_id: str):
        if not self._is_bot_admin(ctx.author):
            await ui.send(ctx, ui.err("you don't have permission to use this command"))
            return
        try:
            emoji_id = int(emoji_id)
            target_id = int(target_guild_id)
        except ValueError:
            await ui.send(ctx, ui.err("ids must be numbers"))
            return
        if not await self._check_target(ctx, target_id):
            return
        cached = self.bot.get_emoji(emoji_id)
        name = (cached.name if cached else f"emoji_{str(emoji_id)[-6:]}")[:32]
        # webp is served for both static and animated and is accepted on upload
        data, info = await self._download(
            f"https://cdn.discordapp.com/emojis/{emoji_id}.webp")
        if data is None:
            await ui.send(ctx, ui.err(f"could not download emoji — {info}"))
            return
        payload = {
            "name": name,
            "image": "data:image/webp;base64,"
                     + base64.b64encode(data).decode(),
        }
        status, body = await api.request(
            "POST", f"/guilds/{target_id}/emojis", self.bot.http.token,
            data=json.dumps(payload),
        )
        target = self.bot.get_guild(target_id)
        where = target.name if target else target_id
        if status in (200, 201):
            await ui.send(
                ctx, ui.ok(f"copied {name} to {where} — id {body.get('id', '?')}"))
        else:
            message = body.get("message", status) if isinstance(body, dict) else status
            await ui.send(ctx, ui.err(f"discord: {message}"))

    @commands.command(
        name="copysticker",
        description="Copy a sticker to another server. Usage: !copysticker <sticker_id> <target_server_id>",
    )
    async def copy_sticker(self, ctx, sticker_id: str, target_guild_id: str):
        if not self._is_bot_admin(ctx.author):
            await ui.send(ctx, ui.err("you don't have permission to use this command"))
            return
        try:
            sticker_id = int(sticker_id)
            target_id = int(target_guild_id)
        except ValueError:
            await ui.send(ctx, ui.err("ids must be numbers"))
            return
        if not await self._check_target(ctx, target_id):
            return
        status, sticker = await api.request(
            "GET", f"/stickers/{sticker_id}", self.bot.http.token)
        if status != 200 or not isinstance(sticker, dict) or "name" not in sticker:
            message = (sticker.get("message", "unknown error")
                       if isinstance(sticker, dict) else "unknown error")
            await ui.send(ctx, ui.err(f"could not find sticker — {message}"))
            return
        fmt = int(sticker.get("format_type") or 1)
        ext, ctype = STICKER_FORMATS.get(fmt, ("png", "image/png"))
        if fmt == 4:
            url = f"https://media.discordapp.net/stickers/{sticker_id}.gif"
        else:
            url = f"https://cdn.discordapp.com/stickers/{sticker_id}.{ext}"
        data, info = await self._download(url)
        if data is None:
            await ui.send(ctx, ui.err(f"could not download sticker — {info}"))
            return
        if len(data) > 512 * 1024:
            await ui.send(ctx, ui.err("sticker file is over the 512 KiB upload limit"))
            return
        name = (sticker.get("name") or "sticker")[:30]
        if len(name) < 2:
            name = (name + "sticker")[:30]
        tags = (sticker.get("tags") or "sticker")[:200]
        description = (sticker.get("description") or "")[:100]
        form = aiohttp.FormData()
        form.add_field("name", name)
        form.add_field("tags", tags)
        form.add_field("description", description)
        form.add_field("file", data, filename=f"sticker.{ext}", content_type=ctype)
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{api.API}/guilds/{target_id}/stickers",
                    headers=api.headers(self.bot.http.token),
                    data=form,
                ) as resp:
                    body = await resp.json(content_type=None)
                    status = resp.status
        except Exception as exc:
            await ui.send(ctx, ui.err(f"upload failed: {exc}"))
            return
        target = self.bot.get_guild(target_id)
        where = target.name if target else target_id
        if status in (200, 201):
            created = body.get("id", "?") if isinstance(body, dict) else "?"
            await ui.send(ctx, ui.ok(f"copied {name} to {where} — id {created}"))
        else:
            message = body.get("message", status) if isinstance(body, dict) else status
            await ui.send(ctx, ui.err(f"discord: {message}"))

    @commands.command(
        name="getstickerid",
        description="Get sticker IDs from current server. Usage: !getstickerid [name]",
    )
    async def get_sticker_id(self, ctx, sticker_name: str = None):
        if not ctx.guild:
            await ui.send(ctx, ui.err("this command can only be used in a server"))
            return
        status, stickers = await api.request(
            "GET", f"/guilds/{ctx.guild.id}/stickers", self.bot.http.token)
        if status != 200 or not isinstance(stickers, list) or not stickers:
            await ui.send(ctx, ui.err("no stickers found in this server"))
            return
        if sticker_name:
            sticker_name = sticker_name.lower()
            found = [s for s in stickers
                     if sticker_name in (s.get("name") or "").lower()]
            if not found:
                await ui.send(
                    ctx, ui.err(f"no sticker found matching '{sticker_name}'"))
                return
            sticker = found[0]
            ext = STICKER_FORMATS.get(
                int(sticker.get("format_type") or 1), ("png", "image/png"))[0]
            url = f"https://cdn.discordapp.com/stickers/{sticker['id']}.{ext}"
            await ui.send(
                ctx, f"**{sticker.get('name')}**\nID: `{sticker['id']}`\n{url}")
            return
        message = "**Stickers in this server:**\n"
        for sticker in stickers[:10]:
            message += f"• {sticker.get('name')}: `{sticker['id']}`\n"
        if len(stickers) > 10:
            message += f"\n... and {len(stickers) - 10} more"
        await ui.send(ctx, message)

    @commands.command(
        name="getemojiid",
        description="Get emoji IDs from current server. Usage: !getemojiid [name]",
    )
    async def get_emoji_id(self, ctx, emoji_name: str = None):
        if not ctx.guild:
            await ui.send(ctx, ui.err("this command can only be used in a server"))
            return
        emojis = list(ctx.guild.emojis)
        if not emojis:
            await ui.send(ctx, ui.err("no emojis found in this server"))
            return
        if emoji_name:
            emoji_name = emoji_name.lower()
            found = [e for e in emojis if emoji_name in e.name.lower()]
            if not found:
                await ui.send(
                    ctx, ui.err(f"no emoji found matching '{emoji_name}'"))
                return
            emoji = found[0]
            await ui.send(ctx, f"**{emoji.name}** {emoji}\nID: `{emoji.id}`")
            return
        message = "**Emojis in this server:**\n"
        for emoji in emojis[:20]:
            message += f"• {emoji} {emoji.name}: `{emoji.id}`\n"
        if len(emojis) > 20:
            message += f"\n... and {len(emojis) - 20} more"
        await ui.send(ctx, message)


def setup(bot):
    bot.add_cog(CopyCommands(bot))
