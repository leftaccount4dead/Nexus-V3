import asyncio
import json

import discord
from discord.ext import commands

from core import store, ui


def _default_widget_state():
    return {
        "title": "Server Widget",
        "description": "Custom widget display",
        "color": "#5865F2",
        "thumbnail": "",
        "image": "",
        "fields": [
            {"name": "Field 1", "value": "Value 1", "inline": False}
            for _ in range(4)
        ],
        "footer": "Powered by Selfbot",
    }


def _load_widget_state():
    state = _default_widget_state()
    saved = store.load_json(store.DATA_DIR / "widget_state.json", {})
    if not isinstance(saved, dict):
        return state
    state["title"] = str(saved.get("title") or state["title"])[:100]
    state["description"] = str(saved.get("description") or "")[:2048]
    state["color"] = str(saved.get("color") or state["color"])[:7]
    state["thumbnail"] = str(saved.get("thumbnail") or "")[:2048]
    state["image"] = str(saved.get("image") or "")[:2048]
    state["footer"] = str(saved.get("footer") or "")[:2048]
    
    raw_fields = saved.get("fields")
    if isinstance(raw_fields, list):
        for index, field in enumerate(raw_fields[:4]):
            if isinstance(field, dict):
                state["fields"][index] = {
                    "name": str(field.get("name") or "")[:256],
                    "value": str(field.get("value") or "")[:1024],
                    "inline": bool(field.get("inline", False))
                }
    return state


class Widgets(commands.Cog):
    category = "misc"

    def __init__(self, bot):
        self.bot = bot
        self._state = _load_widget_state()

    def _save_widget(self):
        store.save_json(store.DATA_DIR / "widget_state.json", self._state)

    def _get_color(self):
        """Convert hex color to discord.Color"""
        try:
            hex_color = self._state["color"].lstrip("#")
            return discord.Color(int(hex_color, 16))
        except (ValueError, AttributeError):
            return discord.Color.blue()

    def _create_widget_embed(self, author_name=None):
        """Create a Discord embed that looks like a widget"""
        embed = discord.Embed(
            title=self._state["title"],
            description=self._state["description"],
            color=self._get_color()
        )
        
        if self._state["thumbnail"]:
            embed.set_thumbnail(url=self._state["thumbnail"])
        
        if self._state["image"]:
            embed.set_image(url=self._state["image"])
        
        for field in self._state["fields"]:
            if field["name"] and field["value"]:
                embed.add_field(
                    name=field["name"],
                    value=field["value"],
                    inline=field["inline"]
                )
        
        embed.set_footer(text=self._state["footer"])
        if author_name:
            embed.set_author(name=author_name)
        
        return embed

    async def _send_widget_menu(self, ctx):
        p = ui.prefix()
        lines = [
            f"title: {self._state['title']}",
            f"description: {self._state['description'][:50]}...",
            f"color: {self._state['color']}",
            f"thumbnail: {'set' if self._state['thumbnail'] else 'not set'}",
            f"image: {'set' if self._state['image'] else 'not set'}",
            f"fields: {len([f for f in self._state['fields'] if f['name']])}/4",
        ]
        lines.extend([
            "",
            f"{p}widget title <text>",
            f"{p}widget description <text>",
            f"{p}widget color <hex>",
            f"{p}widget thumbnail <url>",
            f"{p}widget image <url>",
            f"{p}widget field <index> <name> | <value> [inline]",
            f"{p}widget footer <text>",
            f"{p}widget show - display the widget",
            f"{p}widget clear - reset the widget",
        ])
        await ctx.send(ui.panel("Widget editor", lines))

    async def _widget_handler(self, ctx, args):
        args = (args or "").strip()
        if not args or args.lower() in ("menu", "help", "status"):
            await self._send_widget_menu(ctx)
            return

        sub, _, value = args.partition(" ")
        sub = sub.lower()
        value = value.strip()
        
        if sub in ("show", "display", "render", "post"):
            author_name = getattr(ctx.author, "display_name", None) or getattr(ctx.author, "name", "Widget")
            embed = self._create_widget_embed(author_name)
            await ctx.send(embed=embed)
            try:
                await ctx.message.delete()
            except Exception:
                pass
            return
            
        if sub in ("title", "name"):
            if not value:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}widget title <text>"))
                return
            self._state["title"] = value[:100]
            self._save_widget()
            await ui.send(ctx, ui.ok("widget title saved"), 5)
            return
            
        if sub in ("description", "desc"):
            if not value:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}widget description <text>"))
                return
            self._state["description"] = value[:2048]
            self._save_widget()
            await ui.send(ctx, ui.ok("widget description saved"), 5)
            return
            
        if sub in ("color", "colour"):
            if not value:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}widget color <hex-color>"))
                return
            if not value.startswith("#"):
                value = "#" + value
            self._state["color"] = value[:7]
            self._save_widget()
            await ui.send(ctx, ui.ok("widget color saved"), 5)
            return
            
        if sub in ("thumbnail", "thumb"):
            if not value:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}widget thumbnail <url>"))
                return
            self._state["thumbnail"] = value[:2048]
            self._save_widget()
            await ui.send(ctx, ui.ok("widget thumbnail saved"), 5)
            return
            
        if sub in ("image", "img"):
            if not value:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}widget image <url>"))
                return
            self._state["image"] = value[:2048]
            self._save_widget()
            await ui.send(ctx, ui.ok("widget image saved"), 5)
            return
            
        if sub in ("footer"):
            if not value:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}widget footer <text>"))
                return
            self._state["footer"] = value[:2048]
            self._save_widget()
            await ui.send(ctx, ui.ok("widget footer saved"), 5)
            return
            
        if sub in ("field", "addfield"):
            parts = [part.strip() for part in value.split("|")]
            if len(parts) < 2:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}widget field <index> <name> | <value> [inline]"))
                return
            
            try:
                index = int(parts[0]) - 1
                if not 0 <= index < 4:
                    raise ValueError
            except ValueError:
                await ui.send(ctx, ui.err(f"index must be 1-4"))
                return
            
            self._state["fields"][index] = {
                "name": parts[1][:256],
                "value": parts[2][:1024] if len(parts) > 2 else "",
                "inline": parts[3].lower() in ("true", "yes", "inline", "1") if len(parts) > 3 else False
            }
            self._save_widget()
            await ui.send(ctx, ui.ok(f"field {index + 1} saved"), 5)
            return
            
        if sub in ("clearfield", "removefield"):
            try:
                index = int(value) - 1
                if not 0 <= index < 4:
                    raise ValueError
            except ValueError:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}widget clearfield <1-4>"))
                return
            
            self._state["fields"][index] = {"name": "", "value": "", "inline": False}
            self._save_widget()
            await ui.send(ctx, ui.ok(f"field {index + 1} cleared"), 5)
            return
            
        if sub in ("clear", "reset"):
            self._state = _default_widget_state()
            self._save_widget()
            await ui.send(ctx, ui.ok("widget reset"), 5)
            return

        await ui.send(ctx, ui.err(f"unknown widget option - try {ui.prefix()}widget"))

    @commands.command(name="widget", aliases=["widgets"], description="Create a Discord widget embed")
    async def widget(self, ctx, *, args: str = ""):
        await self._widget_handler(ctx, args)

    @commands.command(name="serverwidget", aliases=["sw"], description="Create a server status widget")
    async def serverwidget(self, ctx):
        """Create a widget showing server statistics"""
        if not ctx.guild:
            await ui.send(ctx, ui.err("this command can only be used in a server"))
            return
        
        guild = ctx.guild
        
        embed = discord.Embed(
            title=f"📊 {guild.name}",
            description="Server Statistics",
            color=discord.Color.blue()
        )
        
        embed.add_field(name="Members", value=str(guild.member_count), inline=True)
        embed.add_field(name="Channels", value=str(len(guild.channels)), inline=True)
        embed.add_field(name="Roles", value=str(len(guild.roles)), inline=True)
        
        embed.add_field(name="Owner", value=str(guild.owner), inline=True)
        embed.add_field(name="Created", value=guild.created_at.strftime("%Y-%m-%d"), inline=True)
        embed.add_field(name="Region", value=str(guild.region) if hasattr(guild, 'region') else "N/A", inline=True)
        
        embed.set_thumbnail(url=guild.icon.url if guild.icon else None)
        embed.set_footer(text=f"Server ID: {guild.id}")
        
        await ctx.send(embed=embed)
        try:
            await ctx.message.delete()
        except Exception:
            pass

    @commands.command(name="statuswidget", aliases=["statusw"], description="Create a bot status widget")
    async def statuswidget(self, ctx):
        """Create a widget showing bot status"""
        status_colors = {
            "online": discord.Color.green(),
            "idle": discord.Color.yellow(),
            "dnd": discord.Color.red(),
            "offline": discord.Color.dark_gray()
        }
        
        status = str(self.bot.status).lower()
        color = status_colors.get(status, discord.Color.green())
        
        embed = discord.Embed(
            title="🤖 Bot Status",
            description=f"Status: **{status.upper()}**",
            color=color
        )
        
        embed.add_field(name="Ping", value=f"{round(self.bot.latency * 1000)}ms", inline=True)
        embed.add_field(name="Servers", value=str(len(self.bot.guilds)), inline=True)
        embed.add_field(name="Users", value=str(len(self.bot.users)), inline=True)
        
        embed.add_field(name="Commands", value=str(len(self.bot.commands)), inline=True)
        embed.add_field(name="Uptime", value="Active", inline=True)
        embed.add_field(name="Version", value="1.7.3", inline=True)
        
        embed.set_thumbnail(url=self.bot.user.avatar_url if self.bot.user.avatar_url else None)
        embed.set_footer(text=f"Requested by {ctx.author.display_name}")
        
        await ctx.send(embed=embed)
        try:
            await ctx.message.delete()
        except Exception:
            pass


def setup(bot):
    bot.add_cog(Widgets(bot))
