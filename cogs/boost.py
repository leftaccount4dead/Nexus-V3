"""Server boost management (Nevermore's boost.commands).

Lives under the user category — it does NOT get its own root help entry;
``!boost`` with no arguments shows its own menu instead.

    boost <server_id>            use every available slot on that server
    boosttransfer <from> <to>    move active boosts between servers
    boostslots                   list slots and their status
    boostremove <server_id>      drop all boosts on that server
"""

import json

from discord.ext import commands

from core import api, ui

SLOT_AVAILABLE, SLOT_CANCELED, SLOT_COOLDOWN = "available", "canceled", "cooldown"


def classify_slot(slot: dict, my_id) -> str:
    """One of available / boosting / canceled / cooldown (Nevermore's logic)."""
    user = slot.get("user") or {}
    if user.get("id") and str(user.get("id")) != str(my_id):
        return SLOT_CANCELED
    if slot.get("canceled"):
        return SLOT_CANCELED
    subscription = slot.get("subscription")
    if isinstance(subscription, dict) and not subscription.get("ends_at"):
        return "boosting"
    cooldown = slot.get("cooldown_ends_at")
    if cooldown:
        try:
            import time

            if float(cooldown) / 1000.0 > time.time():
                return SLOT_COOLDOWN
        except (TypeError, ValueError):
            pass
    return SLOT_AVAILABLE


def available_slot_ids(slots: list, my_id) -> list:
    return [s["id"] for s in slots
            if s.get("id") and classify_slot(s, my_id) == SLOT_AVAILABLE]


def boost_headers(token: str, guild_id) -> dict:
    """Client headers for the boost flow — x-context-properties says
    'Guild Boost', exactly what the real client sends when boosting
    from the boost modal."""
    return api.headers(token, referer=f"https://discord.com/channels/{guild_id}",
                       context_location="Guild Boost")


class Boost(commands.Cog):
    category = "user"

    def __init__(self, bot):
        self.bot = bot

    async def _slots(self):
        code, body = await api.request(
            "GET", "/users/@me/guilds/premium/subscription-slots", self.bot.http.token
        )
        if code != 200 or not isinstance(body, list):
            return None, code
        return body, code

    @commands.group(name="boost", aliases=["bo"], invoke_without_command=True,
                    description="Server boost menu")
    async def boost(self, ctx, server_id: str = None):
        if server_id and server_id.isdigit():
            await self._boost_server(ctx, server_id)
            return
        await ui.send(ctx, ui.boost_menu())

    async def _boost_server(self, ctx, guild_id: str):
        slots, code = await self._slots()
        if slots is None:
            await ui.send(ctx, ui.err(f"could not fetch boost slots (HTTP {code})"))
            return
        ids = available_slot_ids(slots, self.bot.user.id)
        if not ids:
            await ui.send(ctx, ui.note("no available boost slots"))
            return
        payload = {
            "user_premium_guild_subscription_slot_ids": ids,
            "disable_powerup_auto_apply": False,
        }
        status, body = await api.request(
            "PUT", f"/guilds/{guild_id}/premium/subscriptions", self.bot.http.token,
            data=json.dumps(payload), headers=boost_headers(self.bot.http.token, guild_id),
        )
        if status in (200, 201):
            await ui.send(ctx, ui.ok(f"boosted {guild_id} with {len(ids)} slot(s)"))
        else:
            detail = (body or {}).get("message", "") if isinstance(body, dict) else ""
            await ui.send(ctx, ui.err(f"boost failed HTTP {status} {detail}"[:150]))

    @commands.command(name="boostslots", description="List your boost slots")
    async def boostslots(self, ctx):
        slots, code = await self._slots()
        if slots is None:
            await ui.send(ctx, ui.err(f"could not fetch boost slots (HTTP {code})"))
            return
        lines = []
        for index, slot in enumerate(slots, start=1):
            state = classify_slot(slot, self.bot.user.id)
            target = ((slot.get("subscription") or {}).get("guild_id")
                      or (slot.get("premium_guild_subscription") or {}).get("guild_id")
                      or "-")
            lines.append(f"{index}. {state} · guild {target} · slot {slot.get('id')}")
        await ui.send(ctx, ui.panel("boost slots", lines or ["no slots on this account"]), 15)

    @commands.command(name="boosttransfer", aliases=["bt"],
                      description="Move active boosts to another server")
    async def boosttransfer(self, ctx, current_guild: str = "", new_guild: str = ""):
        if not (current_guild.isdigit() and new_guild.isdigit()):
            await ui.send(ctx, ui.err("boosttransfer <current_server_id> <new_server_id>"))
            return
        slots, code = await self._slots()
        if slots is None:
            await ui.send(ctx, ui.err(f"could not fetch boost slots (HTTP {code})"))
            return
        moving = [s["id"] for s in slots
                  if s.get("id")
                  and str(((s.get("subscription") or {})
                           .get("guild_id"))) == current_guild
                  and not (s.get("subscription") or {}).get("ends_at")]
        if not moving:
            await ui.send(ctx, ui.note(f"no active boosts on {current_guild}"))
            return
        payload = {
            "user_premium_guild_subscription_slot_ids": moving,
            "disable_powerup_auto_apply": False,
        }
        status, _ = await api.request(
            "PUT", f"/guilds/{new_guild}/premium/subscriptions", self.bot.http.token,
            data=json.dumps(payload), headers=boost_headers(self.bot.http.token, new_guild),
        )
        if status in (200, 201):
            await ui.send(ctx, ui.ok(f"moved {len(moving)} boost(s) → {new_guild}"))
        else:
            await ui.send(ctx, ui.err(f"transfer failed HTTP {status}"))

    @commands.command(name="boostremove", description="Remove all boosts from a server")
    async def boostremove(self, ctx, guild_id: str = ""):
        if not guild_id.isdigit():
            await ui.send(ctx, ui.err("boostremove <server_id>"))
            return
        slots, code = await self._slots()
        if slots is None:
            await ui.send(ctx, ui.err(f"could not fetch boost slots (HTTP {code})"))
            return
        subs = [((s.get("subscription") or {}).get("id"))
                for s in slots
                if str(((s.get("subscription") or {}).get("guild_id"))) == guild_id
                and (s.get("subscription") or {}).get("id")]
        if not subs:
            await ui.send(ctx, ui.note(f"no boosts on {guild_id}"))
            return
        removed = 0
        for sub_id in subs:
            status, _ = await api.request(
                "DELETE", f"/guilds/{guild_id}/premium/subscriptions/{sub_id}",
                self.bot.http.token,
            )
            if status in (200, 204):
                removed += 1
        await ui.send(ctx, ui.ok(f"removed {removed}/{len(subs)} boost(s) from {guild_id}"))


def setup(bot):
    bot.add_cog(Boost(bot))
