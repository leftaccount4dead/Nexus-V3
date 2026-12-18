"""Badge farming: Game Time and Game Variety via game-detection telemetry.

Both badges are credited off Discord's analytics pipeline, not the Rich
Presence card, so the work is posting well-formed ``/science`` events
(core.badges) that the backend actually counts.  Streaming (Go Live) is the
one badge that cannot be faked with telemetry and is intentionally not wired
up yet — core/golive.py holds the unfinished engine.

Claims are batched and instant (the full duration is claimed in one pass with
backdated timestamps, like the real client), so these commands resolve fast
instead of running a long background loop.
"""

import asyncio
import random

import discord
from discord.ext import commands

from core import badges as farm, golive, ui


class Badges(commands.Cog):
    category = "utilities"

    def __init__(self, bot):
        self.bot = bot

    # ------------------------------------------------------------------
    # menu
    # ------------------------------------------------------------------

    @commands.group(name="badge", aliases=["badges", "farm"], invoke_without_command=True,
                    description="Farm the Game Time / Game Variety badges")
    async def badge(self, ctx):
        await ui.send(ctx, ui.badge_menu())

    # ------------------------------------------------------------------
    # catalog
    # ------------------------------------------------------------------

    @badge.command(name="games", description="Search the detectable PC game catalog")
    async def badge_games(self, ctx, *, query: str = ""):
        await ui.send(ctx, ui.note("searching the detectable catalog..."), 3)
        games = await farm.find_games(self.bot.http.token, query, limit=10)
        if not games:
            await ui.send(ctx, ui.err("no detectable games found — try !badge catalog refresh"))
            return
        rows = [(g.name[:26], f"{g.exe_name[:24]} · {g.app_id}") for g in games]
        await ui.send(ctx, ui.boxed_menu(f"DETECTABLE · {query or 'all'}", rows))

    @badge.command(name="catalog", description="Refresh or inspect the detectable game catalog")
    async def badge_catalog(self, ctx, *, action: str = ""):
        action = action.strip().lower()
        if action in ("refresh", "update", "r"):
            await ui.send(ctx, ui.note("re-fetching the detectable catalog..."), 3)
            games = await farm.fetch_catalog(self.bot.http.token, refresh=True)
            if not games:
                await ui.send(ctx, ui.err("Discord returned no catalog — try again later"))
                return
            await ui.send(ctx, ui.ok(f"catalog refreshed · {len(games):,} detectable PC games"), 6)
            return

        games = await farm.fetch_catalog(self.bot.http.token)
        if not games:
            await ui.send(ctx, ui.err("catalog unavailable — run !badge catalog refresh"))
            return
        sample = ", ".join(g.name for g in random.sample(games, min(6, len(games))))
        await ui.send(
            ctx,
            ui.panel(
                "game catalog",
                [
                    f"entries   {len(games):,}",
                    f"platform  desktop (win32/mac executables)",
                    f"sample    {sample}",
                ],
                footer="!badge games <query> to search",
            ),
        )

    # ------------------------------------------------------------------
    # game time
    # ------------------------------------------------------------------

    @badge.command(name="time", description="Farm Game Time on detectable games")
    async def badge_time(self, ctx, *, args: str = ""):
        args = args.strip()
        if not args:
            await ui.send(ctx, ui.err("usage: !badge time <game|all> [hours]"))
            return

        # Trailing number = hours; the rest is the game name (or "all").
        parts = args.rsplit(None, 1)
        hours = 5000.0
        if len(parts) == 2 and parts[1].replace(".", "", 1).isdigit():
            query, hours = parts[0].strip(), float(parts[1])
        else:
            query = args

        hours = max(0.5, min(hours, 5000.0))
        await ui.send(ctx, ui.note("preparing a client session..."), 3)

        ctx_client = await farm.build_context(self.bot)
        if ctx_client is None:
            await ui.send(ctx, ui.err("could not fetch an analytics token — try again"))
            return

        catalog = await farm.fetch_catalog(self.bot.http.token)
        if not catalog:
            await ui.send(ctx, ui.err("catalog unavailable — run !badge catalog refresh"))
            return

        if query.lower() in ("all", "random", "*"):
            games = random.sample(catalog, min(250, len(catalog)))
            per_game = hours / len(games)
            await ui.send(
                ctx,
                ui.panel(
                    "farming game time",
                    [
                        f"target    {hours:g}h across {len(games)} games",
                        f"each      ~{per_game:.1f}h per game",
                    ],
                    footer="one batched pass · updates in 24-48h",
                ),
            )

            def progress(done, total, failed):
                pass

            result = await farm.claim_hours(
                ctx_client, games, hours, progress=progress
            )
            label, _cur, nxt = farm.tier_for_hours(result["hours"])
            await ctx.send(
                f"◈ game time · {result['accepted']}/{len(games)} games accepted · "
                f"+{result['hours']:.0f}h · tier {label}"
            )
            return

        matches = await farm.find_games(self.bot.http.token, query, limit=8)
        if not matches:
            await ui.send(ctx, ui.err(f"no detectable game named '{query}'"))
            return
        game = matches[0]
        if len(matches) > 1 and game.name.lower() != query.lower():
            rows = [(f"{i+1}. {g.name}", g.exe_name) for i, g in enumerate(matches[:6])]
            rows.append(("tip", "use the exact name to skip this step"))
            await ui.send(ctx, ui.boxed_menu("PICK ONE", rows))
            return

        await ui.send(
            ctx,
            ui.panel(
                "farming game time",
                [
                    f"game      {game.name}",
                    f"hours     {hours:g}",
                    f"session   {game.app_id}",
                ],
                footer="one batched pass · updates in 24-48h",
            ),
        )
        result = await farm.claim_hours(ctx_client, [game], hours)
        label, _cur, _nxt = farm.tier_for_hours(result["hours"])
        await ctx.send(
            f"◈ game time · {game.name} · +{result['hours']:.1f}h accepted · tier {label}"
        )

    # ------------------------------------------------------------------
    # game variety
    # ------------------------------------------------------------------

    @badge.command(name="variety", description="Claim many games so Game Variety counts each")
    async def badge_variety(self, ctx, count: int = 125, hours: float = 1.5):
        count = max(2, min(int(count), 500))
        hours = max(0.5, min(float(hours), 10.0))

        await ui.send(ctx, ui.note("preparing a client session..."), 3)
        ctx_client = await farm.build_context(self.bot)
        if ctx_client is None:
            await ui.send(ctx, ui.err("could not fetch an analytics token — try again"))
            return

        catalog = await farm.fetch_catalog(self.bot.http.token)
        if len(catalog) < 2:
            await ui.send(ctx, ui.err("catalog unavailable — run !badge catalog refresh"))
            return

        claimed = set(farm.load_state().get("claimed_games") or [])
        unused = [g for g in catalog if g.name not in claimed]
        pool = random.sample(unused, min(count, len(unused))) if unused else []
        if len(pool) < count:
            pool += random.sample(catalog, min(count - len(pool), len(catalog)))

        await ui.send(
            ctx,
            ui.panel(
                "farming game variety",
                [
                    f"games     {len(pool)}",
                    f"each      {hours:g}h",
                    f"fresh     {len(unused)} unclaimed available",
                ],
                footer="sessions backdated · updates in 24-48h",
            ),
        )

        def progress(done, total, failed):
            pass

        result = await farm.claim_games(
            ctx_client, pool, hours, progress=progress
        )
        variety_label, _next = farm.tier_for_variety(len(claimed) + result["accepted"])
        await ctx.send(
            f"◈ variety · {result['accepted']}/{len(pool)} games accepted · "
            f"tier {variety_label}\n"
            f"  badge updates in 24-48h — don't re-run the same games meanwhile"
        )

    # ------------------------------------------------------------------
    # streaming (deferred)
    # ------------------------------------------------------------------

    @badge.command(name="stream", description="Start a headless Go Live stream for streamed hours")
    async def badge_stream(self, ctx, channel_ref: str = ""):
        # core/golive.py holds the engine but it is deliberately unwired: it
        # drives a real voice + SFU handshake and is the highest-risk path.
        await ui.send(
            ctx,
            ui.note(
                "streaming is not enabled yet — it needs a real Go Live voice "
                "session and is still being tested.\n"
                f"ready now: {ui.prefix()}badge time and {ui.prefix()}badge variety"
            ),
            8,
        )

    @badge.command(name="streamstop", description="End the current Go Live stream")
    async def badge_streamstop(self, ctx):
        session = golive.get_session(self.bot)
        if session is None or not session.running:
            await ui.send(ctx, ui.err("not streaming"))
            return
        await session.stop()
        golive.set_session(self.bot, None)
        await ui.send(ctx, ui.ok("stream ended"))

    # ------------------------------------------------------------------
    # status
    # ------------------------------------------------------------------

    @badge.command(name="status", description="Show badge-farm state")
    async def badge_status(self, ctx):
        state = farm.load_state()
        hours = float(state.get("total_hours") or 0)
        label, _cur, upcoming = farm.tier_for_hours(hours)
        played = len(state.get("claimed_games") or [])
        vlabel, vnext = farm.tier_for_variety(played)
        rows = [
            ("claimed", f"{played} distinct games · tier {vlabel}"),
            ("hours", f"{hours:.1f}h · tier {label}"),
            ("runs", str(state.get("runs") or 0)),
        ]
        if upcoming:
            rows.append(("next time tier", f"{upcoming}h"))
        if vnext:
            rows.append(("next variety", f"{vnext} games"))
        await ui.send(ctx, ui.boxed_menu("BADGE STATUS", rows))


def setup(bot):
    bot.add_cog(Badges(bot))
