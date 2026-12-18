"""Webhook-forwarded command output (the !webhook "on" mode).

Flow per command reply while enabled:
  1. the configured webhook posts the reply (embed with the configured
     color/name/img) — wherever that webhook lives,
  2. your account then FORWARDS that exact message (message_reference
     type 1 = FORWARD) into the channel you ran the command in, so the
     output renders there as a forwarded snapshot under your name.

When disabled — or on any failure (e.g. a DM that won't accept the
forward) — nothing changes: your account sends the reply itself exactly
like before, and the webhook post is cleaned up so output never
double-posts.

Interception is one class-level patch of ``commands.Context.send``
(installed from the webhook cog's setup, idempotent).  Only plain text
sends are routed; anything carrying view/files/embed/tts/... keeps the
normal path.  The patch dispatches through ``sys.modules`` at call time
so hot-reload picks up new logic without a restart.
"""

import asyncio
import sys

import aiohttp
from discord import Message
from discord.ext import commands
from discord.http import Route

from core import store

SECTION = "webhook"
EMBED_LIMIT = 3900  # stay under Discord's 4000-char embed description cap


def webhook_cfg() -> dict:
    cfg = store.section(SECTION) or {}
    return {
        "enabled": bool(cfg.get("enabled", False)),
        "url": str(cfg.get("url", "") or ""),
        "name": str(cfg.get("name", "") or "nexus"),
        "color": str(cfg.get("color", "") or "0x9B59B6"),
        "img": str(cfg.get("img", "") or ""),
    }


def build_embed(cfg: dict, description: str) -> dict:
    try:
        color = int(str(cfg.get("color", "0x9B59B6")), 16)
    except ValueError:
        color = 0x9B59B6
    embed = {"description": description[:4000], "color": color}
    if cfg.get("img"):
        embed["image"] = {"url": cfg["img"]}
    return embed


async def _http_post(url: str, payload: dict):
    """POST to the webhook with wait=true so we get the message object back."""
    sep = "&" if "?" in url else "?"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                url + sep + "wait=true", json=payload,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status != 200:
                    return None
                return await resp.json()
    except Exception:
        return None


async def _http_delete(url: str) -> bool:
    try:
        async with aiohttp.ClientSession() as session:
            async with session.delete(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                return resp.status in (200, 204)
    except Exception:
        return False


async def post_output(cfg: dict, content: str):
    """Webhook-post the reply as an embed; returns the created message dict."""
    payload = {
        "username": (cfg.get("name") or "nexus")[:80],
        "embeds": [build_embed(cfg, content)],
        "allowed_mentions": {"parse": []},
    }
    return await _http_post(cfg["url"], payload)


async def forward_to_channel(ctx, src: dict) -> Message:
    """Account-forward the webhook message into the channel the command ran in."""
    ref = {
        "type": 1,  # FORWARD
        "message_id": str(src["id"]),
        "channel_id": str(src["channel_id"]),
        "fail_if_not_exists": False,
    }
    # NOTE: deliberately NO guild_id.  Webhook execute responses don't
    # return one, and the old fallback (target channel's guild) broke
    # cross-guild forwards — Discord validates guild_id against the SOURCE
    # message.  Per the API docs only type/message_id/channel_id are
    # required; verified live for same-channel AND cross-guild targets
    # (both come back flags=16384 HAS_SNAPSHOT with a message_snapshot).
    payload = {
        "message_reference": ref,
        "allowed_mentions": {"parse": []},
    }
    r = Route("POST", "/channels/{channel_id}/messages", channel_id=ctx.channel.id)
    data = await ctx.bot.http.request(r, json=payload)
    return Message(channel=ctx.channel, data=data, state=ctx.bot._connection)


async def try_forward_output(ctx, content, delete_after=None):
    """Webhook-post + account-forward a command reply.

    Returns the account's forward Message, or None when the caller should
    fall back to a normal account send (feature off, DM, too long, or any
    failure — output is never lost, never double-posted).
    """
    if not isinstance(content, str) or not content or len(content) > EMBED_LIMIT:
        return None
    cfg = webhook_cfg()
    if not (cfg["enabled"] and cfg["url"]):
        return None

    src = await post_output(cfg, content)
    if not src:
        return None

    try:
        fwd = await forward_to_channel(ctx, src)
    except Exception as exc:
        detail = ""
        status = getattr(exc, "status", None)
        if status:
            detail = f" status={status}"
            resp = getattr(exc, "response", None)
            if resp is not None:
                try:
                    detail += f" body={(await resp.read()).decode()[:200]}"
                except Exception:
                    pass
        print(f"[webhook-fwd] forward failed:{detail} {type(exc).__name__}: {exc}")
        # undo the webhook post so the fallback send isn't a double-post
        await _http_delete(f"{cfg['url']}/messages/{src['id']}")
        return None

    if delete_after:
        try:
            await fwd.delete(delay=float(delete_after))
        except Exception:
            pass

        async def _drop_src():
            await asyncio.sleep(float(delete_after))
            await _http_delete(f"{cfg['url']}/messages/{src['id']}")

        asyncio.ensure_future(_drop_src())
    return fwd


def install() -> bool:
    """Patch commands.Context.send once (survives cog hot-reload)."""
    cls = commands.Context
    orig = cls.send
    if getattr(orig, "_nexus_webhook_fwd", False):
        return False

    async def send(self, content=None, *args, **kwargs):
        # Route ONLY plain-text sends; anything fancier (view/files/embed/
        # tts/reference/...) keeps the normal path, as does a ctx that
        # opted out via _nexus_bypass_forward (e.g. the AFK line, which
        # must stay raw content so the -# subtext renders).
        if (
            not getattr(self, "_nexus_bypass_forward", False)
            and not args
            and set(kwargs) <= {"delete_after"}
            and isinstance(content, str)
            and content
        ):
            wo = sys.modules.get("core.webhook_out")
            if wo is not None:
                msg = await wo.try_forward_output(
                    self, content, kwargs.get("delete_after")
                )
                if msg is not None:
                    return msg
        return await orig(self, content, *args, **kwargs)

    send._nexus_webhook_fwd = True
    cls.send = send
    return True
