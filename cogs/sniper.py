"""Nitro gift sniper (Nevermore's sniper.commands) + giveaway sniper.

Replaces the old !gift listener in cogs/utilities.py with the fuller
Nevermore extraction (discord.gift, discordapp/discord.com/gifts, and
discord.com/billing/promotions links), an in-memory used-code cache,
persisted claim stats, and the shared !webhook integration.

    !sniper            menu
    !sniper on|off     toggle
    !sniper stats      claimed count + last attempts
    !sniper clear      wipe the seen-code cache
    !gwsniper on|off   giveaway sniper (auto-🎉 on keyword)
"""

import asyncio
import json
import random
import re
import time

import discord
from discord.ext import commands

from core import api, handler, store, ui

# Nevermore's four gift-link shapes.
GIFT_RES = (
    re.compile(r"discord\.gift/([a-zA-Z0-9]{16,24})"),
    re.compile(r"discord(?:app)?\.com/gifts/([a-zA-Z0-9]{16,24})"),
    re.compile(r"discord\.com/billing/promotions/([a-zA-Z0-9]{16,24})"),
)

GIVEAWAY_KEYWORDS = ("giveaway", "react to enter", "react 🎉", "winner will be")
GIVEAWAY_EMOJI = "\U0001F389"  # 🎉

STATE_PATH = store.DATA_DIR / "sniper_state.json"
DEFAULT_STATE = {"claimed": 0, "tried": 0, "last": []}


def extract_codes(content: str) -> list:
    """All gift codes in a message (Nevermore's _extract_codes)."""
    if not content:
        return []
    codes = []
    for pattern in GIFT_RES:
        for match in pattern.finditer(content):
            code = match.group(1)
            if code not in codes:
                codes.append(code)
    return codes


def is_giveaway(content: str, keywords=None) -> bool:
    text = (content or "").lower()
    return any(k in text for k in (keywords or GIVEAWAY_KEYWORDS))


def load_state() -> dict:
    data = store.load_json(STATE_PATH, dict(DEFAULT_STATE))
    merged = dict(DEFAULT_STATE)
    merged.update({k: data.get(k) for k in merged if k in data})
    merged["last"] = list(merged.get("last") or [])[:50]
    return merged


def save_state(state: dict):
    store.save_json(STATE_PATH, state)


def _webhook_url() -> str:
    """Shared webhook (!webhook) unless the gifts section has its own."""
    own = store.section("gifts").get("webhook_url")
    if own:
        return own
    wh = store.section("webhook")
    if wh.get("enabled") and wh.get("url"):
        return wh["url"]
    return None


class Sniper(commands.Cog):
    category = "utilities"

    def __init__(self, bot):
        self.bot = bot
        self._seen = set()       # codes already attempted this session
        self._seen_order = []
        self._gw_on = False
        self._gw_hits = 0

    def _remember(self, code: str):
        self._seen.add(code)
        self._seen_order.append(code)
        if len(self._seen_order) > 5000:
            for old in self._seen_order[:1000]:
                self._seen.discard(old)
            del self._seen_order[:1000]

    def _enabled(self) -> bool:
        return bool(store.section("gifts").get("enabled"))

    # --- commands -----------------------------------------------------
    @commands.group(name="sniper", aliases=["nitro"], invoke_without_command=True,
                    description="Nitro gift sniper menu")
    async def sniper(self, ctx):
        cfg = store.section("gifts")
        state = load_state()
        await ui.send(ctx, ui.panel("nitro sniper", [
            f"{'on' if self._enabled() else 'off'} · delay {cfg.get('delay', 1.5)}s",
            f"claimed {state['claimed']} · tried {state['tried']} · cached {len(self._seen)}",
            "on/off · toggle",
            "stats · claim history",
            "clear · wipe seen-code cache",
        ]))

    @sniper.command(name="on", aliases=["enable"], description="Enable the gift sniper")
    async def sniper_on(self, ctx):
        store.update_section("gifts", {"enabled": True})
        await ui.send(ctx, ui.ok("nitro sniper on"))

    @sniper.command(name="off", aliases=["disable"], description="Disable the gift sniper")
    async def sniper_off(self, ctx):
        store.update_section("gifts", {"enabled": False})
        await ui.send(ctx, ui.ok("nitro sniper off"))

    @sniper.command(name="stats", description="Sniper stats and last attempts")
    async def sniper_stats(self, ctx):
        state = load_state()
        lines = [
            f"enabled {'yes' if self._enabled() else 'no'}",
            f"claimed {state['claimed']} · tried {state['tried']} · cached {len(self._seen)}",
        ]
        lines += [f"last: {entry}" for entry in state["last"][:5]]
        await ui.send(ctx, ui.panel("sniper stats", lines), 12)

    @sniper.command(name="clear", description="Wipe the seen-code cache")
    async def sniper_clear(self, ctx):
        self._seen.clear()
        self._seen_order.clear()
        await ui.send(ctx, ui.ok("code cache cleared"))

    # old menu kept so `!gift` still shows something useful
    @commands.command(name="gift", aliases=["ns"], description="Gift sniper menu (alias of sniper)")
    async def gift_alias(self, ctx):
        await self.sniper(ctx)

    @commands.group(name="gwsniper", aliases=["gws"], invoke_without_command=True,
                    description="Giveaway sniper (auto-🎉 on giveaway keywords)")
    async def gwsniper(self, ctx):
        await ui.send(ctx, ui.panel("giveaway sniper", [
            f"{'on' if self._gw_on else 'off'} · hits {self._gw_hits}",
            "keywords: " + ", ".join(GIVEAWAY_KEYWORDS[:3]),
            "on/off to toggle",
        ]))

    @gwsniper.command(name="on", aliases=["enable"])
    async def gwsniper_on(self, ctx):
        self._gw_on = True
        await ui.send(ctx, ui.ok("giveaway sniper on"))

    @gwsniper.command(name="off", aliases=["disable"])
    async def gwsniper_off(self, ctx):
        self._gw_on = False
        await ui.send(ctx, ui.ok("giveaway sniper off"))

    # --- listeners ----------------------------------------------------
    @commands.Cog.listener()
    async def on_message(self, message):
        if message.author and getattr(message.author, "bot", False):
            return
        content = message.content or ""

        if self._gw_on and is_giveaway(content):
            try:
                await message.add_reaction(GIVEAWAY_EMOJI)
                self._gw_hits += 1
            except Exception:
                pass

        if not self._enabled():
            return
        codes = extract_codes(content)
        if not codes:
            return
        for code in codes:
            if code in self._seen:
                continue
            self._remember(code)
            handler.get_handler().spawn(self._claim(code, message))

    async def _claim(self, code: str, message):
        state = load_state()
        state["tried"] += 1
        delay = float(store.section("gifts").get("delay", 1.5) or 0)
        if delay > 0:
            await asyncio.sleep(min(delay, 10.0))
        ok, status, body = await api.redeem_gift(
            self.bot.http.token, code, message.channel.id
        )
        if status == 429:
            try:
                await asyncio.sleep(float((body or {}).get("retry_after", 2)) + 0.5)
            except Exception:
                pass
            ok, status, body = await api.redeem_gift(
                self.bot.http.token, code, message.channel.id
            )
        stamp = time.strftime("%H:%M:%S")
        if ok and status == 200:
            state["claimed"] += 1
            state["last"].insert(0, f"{stamp} claimed {code}")
            note = f"-- redeemed {code} --"
        else:
            state["last"].insert(0, f"{stamp} missed {code} (HTTP {status})")
            note = "-- invalid/taken --"
        state["last"] = state["last"][:50]
        save_state(state)
        try:
            await message.channel.send(note)
        except Exception:
            pass
        wh = _webhook_url()
        if wh and ok:
            try:
                import aiohttp

                async with aiohttp.ClientSession() as session:
                    await session.post(wh, json={"content": f"sniped gift `{code}`"})
            except Exception:
                pass


def setup(bot):
    bot.add_cog(Sniper(bot))
