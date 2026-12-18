"""Shared webhook output (menu + on/off toggle).

    !webhook            menu with status
    !webhook set <url>  attach a webhook (validated first)
    !webhook on / off   enable or disable output
    !webhook test       send a test embed
    !webhook post <t>   post an embed manually
    !webhook name/color/img   cosmetics
    !webhook clear      remove it entirely

When enabled, command replies are sent through the webhook instead of
your account: the webhook posts the reply (embed, configured name/color)
wherever it lives, then your account FORWARDS that message into the
channel the command ran in.  The sniper (and anything else that reads
webhook_url()) also posts notifications through this webhook.  Off =
everything behaves exactly as normal.  Config: data/config.json →
"webhook"; forwarding logic in core/webhook_out.py.
"""

import json

import aiohttp
import discord
from discord.ext import commands

from core import api, store, ui

SECTION = "webhook"


def webhook_state() -> dict:
    cfg = store.section(SECTION) or {}
    return {
        "enabled": bool(cfg.get("enabled", False)),
        "url": str(cfg.get("url", "") or ""),
        "name": str(cfg.get("name", "") or "nexus"),
        "color": str(cfg.get("color", "") or "0x9B59B6"),
        "img": str(cfg.get("img", "") or ""),
    }


def webhook_url() -> str:
    """Active webhook URL, or None when unset/disabled."""
    state = webhook_state()
    if state["enabled"] and state["url"]:
        return state["url"]
    return None


def parse_color(text: str) -> str:
    text = (text or "").strip().lstrip("#")
    if text.lower().startswith("0x"):
        text = text[2:]
    int(text, 16)  # raises ValueError on garbage — caller catches
    return f"0x{text.lower()}"


def build_embed(state: dict, title: str, description: str) -> dict:
    try:
        color = int(str(state.get("color", "0x9B59B6")), 16)
    except ValueError:
        color = 0x9B59B6
    embed = {
        "title": title[:256],
        "description": description[:4000],
        "color": color,
    }
    if state.get("img"):
        embed["image"] = {"url": state["img"]}
    return embed


async def post_embed(url: str, state: dict, title: str, description: str) -> bool:
    payload = {
        "username": (state.get("name") or "nexus")[:80],
        "embeds": [build_embed(state, title, description)],
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                return resp.status in (200, 204)
    except Exception:
        return False


class Webhook(commands.Cog):
    category = "utilities"

    @commands.group(name="webhook", aliases=["whk"], invoke_without_command=True,
                    description="Webhook output menu")
    async def webhook(self, ctx):
        await ui.send(ctx, ui.webhook_menu(webhook_state()))

    async def _validate(self, url: str):
        """Fetch the webhook to confirm it's real and pull its guild/channel."""
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    if resp.status != 200:
                        return None, f"HTTP {resp.status}"
                    return await resp.json(), None
        except Exception as exc:
            return None, str(exc)[:80]

    @webhook.command(name="set", description="Set the output webhook URL")
    async def webhook_set(self, ctx, url: str = ""):
        if not url:
            await ui.send(ctx, ui.err("webhook set <webhook url>"))
            return
        body, err = await self._validate(url)
        if err:
            await ui.send(ctx, ui.err(f"invalid webhook: {err}"))
            return
        cfg = webhook_state()
        cfg["url"] = url
        store.update_section(SECTION, cfg)
        name = (body or {}).get("name", "?")
        await ui.send(ctx, ui.ok(f"webhook '{name}' attached — !webhook on to start using it"))

    @webhook.command(name="on", aliases=["enable"], description="Enable webhook output")
    async def webhook_on(self, ctx):
        cfg = webhook_state()
        if not cfg["url"]:
            await ui.send(ctx, ui.err("set a webhook first: webhook set <url>"))
            return
        cfg["enabled"] = True
        store.update_section(SECTION, cfg)
        await ui.send(ctx, ui.ok("webhook output on — replies post via the "
                                 "webhook, then your account forwards them"))

    @webhook.command(name="off", aliases=["disable"], description="Disable webhook output")
    async def webhook_off(self, ctx):
        cfg = webhook_state()
        cfg["enabled"] = False
        store.update_section(SECTION, cfg)
        await ui.send(ctx, ui.ok("webhook output off"))

    @webhook.command(name="test", description="Send a test embed")
    async def webhook_test(self, ctx):
        cfg = webhook_state()
        if not cfg["url"]:
            await ui.send(ctx, ui.err("no webhook configured"))
            return
        ok = await post_embed(cfg["url"], cfg, cfg["name"], "test embed — webhook is live")
        await ui.send(ctx, ui.ok("test embed sent") if ok else ui.err("test failed — check the URL"))

    @webhook.command(name="post", description="Post an embed through the webhook")
    async def webhook_post(self, ctx, *, text: str = ""):
        cfg = webhook_state()
        if not cfg["url"]:
            await ui.send(ctx, ui.err("no webhook configured"))
            return
        if not text:
            await ui.send(ctx, ui.err("webhook post <text>"))
            return
        ok = await post_embed(cfg["url"], cfg, cfg["name"], text)
        await ui.send(ctx, ui.ok("posted") if ok else ui.err("post failed"))

    @webhook.command(name="name", description="Webhook display name")
    async def webhook_name(self, ctx, *, name: str = ""):
        if not name:
            await ui.send(ctx, ui.err("webhook name <name>"))
            return
        cfg = webhook_state()
        cfg["name"] = name[:80]
        store.update_section(SECTION, cfg)
        await ui.send(ctx, ui.ok("webhook name set"))

    @webhook.command(name="color", description="Embed color (hex)")
    async def webhook_color(self, ctx, *, color: str = ""):
        try:
            parsed = parse_color(color)
        except ValueError:
            await ui.send(ctx, ui.err("webhook color <hex> e.g. #9b59b6"))
            return
        cfg = webhook_state()
        cfg["color"] = parsed
        store.update_section(SECTION, cfg)
        await ui.send(ctx, ui.ok(f"embed color set to {parsed}"))

    @webhook.command(name="img", description="Embed image URL (or 'clear')")
    async def webhook_img(self, ctx, *, url: str = ""):
        cfg = webhook_state()
        if url.lower() in ("clear", "none", "off"):
            cfg["img"] = ""
            store.update_section(SECTION, cfg)
            await ui.send(ctx, ui.ok("embed image cleared"))
            return
        if not url:
            await ui.send(ctx, ui.err("webhook img <url> | clear"))
            return
        cfg["img"] = url[:512]
        store.update_section(SECTION, cfg)
        await ui.send(ctx, ui.ok("embed image set"))

    @webhook.command(name="info", description="Show webhook configuration")
    async def webhook_info(self, ctx):
        cfg = webhook_state()
        url = cfg["url"]
        tail = f"...{url[-20:]}" if len(url) > 20 else (url or "not set")
        await ui.send(ctx, ui.panel("webhook", [
            f"enabled {'yes' if cfg['enabled'] else 'no'}",
            f"url {tail}",
            f"name {cfg['name']} · color {cfg['color']}",
            f"image {'set' if cfg['img'] else 'not set'}",
        ]))

    @webhook.command(name="clear", aliases=["stop", "remove"], description="Remove the webhook")
    async def webhook_clear(self, ctx):
        store.update_section(SECTION, {"enabled": False, "url": ""})
        await ui.send(ctx, ui.ok("webhook removed"))


def setup(bot):
    from core import webhook_out
    webhook_out.install()  # routes command replies: webhook post + account forward
    bot.add_cog(Webhook(bot))
