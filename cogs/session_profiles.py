import json

from discord.ext import commands

from core import store, ui, device_spoofer, gateway_spoofer
from core.session_profiles import (
    SessionProfileManager,
    custom_template,
    platform_names,
    clear_status_override,
    effective_status,
    get_status_override,
    list_status_overrides,
    normalize_status,
    set_status_override,
)


class SessionProfiles(commands.Cog):
    """Owner-controlled session profile manager for platform spoofing.

    Applies platform profiles to both HTTP and Gateway connections for testing purposes.
    """

    category = "general"

    def __init__(self, bot):
        self.bot = bot
        self.manager = SessionProfileManager()
        self._http_spoofer = None
        self._init_http_spoofer()
        self._init_gateway_spoofer()
        self._presence_task = None
        # Own presence snapshot: raw activity list from our latest
        # PRESENCE_UPDATE, so status-only pushes can keep Spotify/game/
        # custom-status cards instead of blanking them.
        self._own_raw_activities = None
        self._own_seen_status = None
        self._ensure_presence_loop()

    def _ensure_presence_loop(self):
        """Start the periodic status re-assert once a loop is running.

        Started in __init__ this often silently dies: outside a running
        event loop asyncio.get_event_loop()/create_task fail on Python
        3.12+, leaving no periodic re-assert at all (a status that gets
        dropped mid-reconnect then never self-corrects). on_ready is the
        reliable fallback.
        """
        import asyncio as _asyncio
        task = getattr(self, "_presence_task", None)
        if task is not None and not task.done():
            return
        try:
            loop = _asyncio.get_running_loop()
        except RuntimeError:
            return  # no running loop yet; on_ready starts it
        self._presence_task = loop.create_task(self._status_loop())

    def cog_unload(self):
        try:
            if self._presence_task is not None and not self._presence_task.done():
                self._presence_task.cancel()
        except Exception:
            pass

    async def _status_loop(self):
        """Re-assert the effective status so idle elsewhere doesn't drag
        the spoofed session's dot away from what the user chose.

        20s cadence (was 45s): the user keeps their official client on the
        same account, so its idle pushes keep contesting the dot — the
        tighter loop plus the event-driven drift correction below keep the
        spoofed status winning the merge most of the time."""
        import asyncio as _asyncio
        await _asyncio.sleep(10.0)
        while True:
            try:
                await self._assert_status()
            except Exception:
                pass
            await _asyncio.sleep(20.0)

    async def _assert_status(self, verbose: bool = False):
        """Push the effective status, preserving any live activities.

        Status-only gateway updates would blank activities on this
        discord.py version, so live RPC state is re-pushed instead.
        verbose=True logs exactly what was pushed (used by the command
        so a bad push shows up in the console instead of vanishing into
        a silent `except: pass`).
        """
        from core import multi_rpc as _multi_rpc
        from core import rpc as _rpc

        platform = gateway_spoofer.get_gateway_spoofer().get_platform()
        status = effective_status(platform)
        override = get_status_override(platform)
        ws = getattr(self.bot, "ws", None)
        if ws is None or getattr(ws, "socket", None) is None:
            if verbose:
                print(f"[SESSION] status assert skipped: no live gateway socket "
                      f"(wanted {status} for {platform})")
            return
        pushed = False
        how = "nothing"
        error = None
        if not pushed:
            try:
                if _multi_rpc.is_active():
                    await _multi_rpc.apply(self.bot)
                    pushed, how = True, "multi-rpc op3"
            except Exception as exc:
                error = f"multi-rpc: {type(exc).__name__}: {exc}"
        if not pushed:
            try:
                state = _rpc.load_state()
                if state.get("active"):
                    await _rpc.apply_presence(self.bot)
                    pushed, how = True, "rpc op3"
            except Exception as exc:
                error = error or f"rpc: {type(exc).__name__}: {exc}"
        if not pushed:
            try:
                # Status-only change_presence ships `activities: []` and
                # blanks Spotify/game/custom-status cards. Re-send our own
                # last-seen activities so ONLY the dot changes.
                from core import api as _api
                snapshot = getattr(self, "_own_raw_activities", None)
                if snapshot is None:
                    snapshot = self._cached_own_activities()
                if snapshot:
                    await _api.push_presence(ws, snapshot, status)
                    pushed, how = True, "op3 (dot only, activities kept)"
                else:
                    # Truly no activities anywhere: plain status push.
                    await ws.change_presence(status=status, since=0.0)
                    pushed, how = True, "change_presence op3"
            except Exception as exc:
                error = f"presence push: {type(exc).__name__}: {exc}"
        if verbose or error:
            note = f" :: {error}" if error else ""
            print(f"[SESSION] assert status={status} platform={platform} "
                  f"override={override or 'auto'} via {how}{note}")

    async def _reassert_soon(self, delay: float = 2.0):
        """Follow-up status push after the command's immediate one.

        `!session vr` forces a fresh IDENTIFY that races this push: if the
        IDENTIFY lands after our op3 (carrying the previous status), or the
        push went out on a socket that was already closing, the dot reverts
        and - without a live re-assert loop - stays wrong. Re-pushing after
        the reconnect settles wins the race.
        """
        import asyncio as _asyncio
        try:
            await _asyncio.sleep(delay)
            await self._assert_status(verbose=True)
        except Exception:
            pass

    @commands.Cog.listener()
    async def on_socket_raw_receive(self, msg):
        """Snapshot our own raw activities so status pushes never blank them.

        discord.py's status-only change_presence ships `activities: []`,
        which wipes Spotify/game/custom-status cards on every push - the
        20s assert loop included. The raw PRESENCE_UPDATE payload is the
        exact activity list Discord holds for us, so status updates can
        re-send it verbatim and touch ONLY the dot. Also logs the status
        Discord reports back, which shows immediately whether a push stuck.
        """
        try:
            if isinstance(msg, (bytes, bytearray)):
                msg = bytes(msg).decode("utf-8", "ignore")
            data = json.loads(msg)
            if not isinstance(data, dict) or data.get("t") != "PRESENCE_UPDATE":
                return
            payload = data.get("d") or {}
            user = payload.get("user") or {}
            if not self.bot.user or str(user.get("id")) != str(self.bot.user.id):
                return
            activities = payload.get("activities")
            if isinstance(activities, list):
                self._own_raw_activities = activities
                # Stash the custom status (type 4) where the RPC engine can
                # re-attach it: rpc.apply_presence pushes the RPC card and a
                # status-only update would otherwise blank the custom status.
                custom = next(
                    (a for a in activities
                     if isinstance(a, dict) and a.get("type") == 4),
                    None,
                )
                self.bot._nexus_custom_status = custom
            status = payload.get("status")
            if status and status != getattr(self, "_own_seen_status", None):
                self._own_seen_status = status
                print(f"[PRESENCE] Discord reports own status -> {status} "
                      f"({len(self._own_raw_activities or [])} activities)")
                # Gateway-only mode: a second session on this account (the
                # official client) can re-apply its own status and drag the
                # spoofed dot away. When Discord reports anything other than
                # what !session activity chose, re-push right away instead
                # of waiting out the 20s loop.
                try:
                    import time as _time
                    platform = gateway_spoofer.get_gateway_spoofer().get_platform()
                    wanted = effective_status(platform)
                    now = _time.monotonic()
                    if (
                        status != wanted
                        and now - getattr(self, "_last_status_fix", 0.0) >= 5.0
                    ):
                        self._last_status_fix = now
                        print(f"[SESSION] status drift detected ({status} != {wanted}), re-asserting")
                        import asyncio as _asyncio
                        _asyncio.create_task(self._reassert_soon(0.2))
                except Exception:
                    pass
        except Exception:
            pass

    def _cached_own_activities(self) -> list:
        """Activities from the member cache (fallback before any snapshot)."""
        try:
            for guild in getattr(self.bot, "guilds", []) or []:
                me = guild.me
                if me is None:
                    continue
                acts = []
                for act in getattr(me, "activities", None) or []:
                    try:
                        d = act.to_dict()
                    except Exception:
                        continue
                    if d:
                        acts.append(d)
                if acts:
                    return acts
        except Exception:
            pass
        return []

    @commands.Cog.listener()
    async def on_ready(self):
        try:
            # The re-assert loop can't be started from __init__ on modern
            # Python (no running loop yet) - start it here instead.
            self._ensure_presence_loop()
            platform = gateway_spoofer.get_gateway_spoofer().get_platform()
            forced = gateway_spoofer.get_gateway_spoofer()._force_online_platforms
            if get_status_override(platform) is not None or platform in forced:
                await self._assert_status()
                print(f"[SessionProfiles] Asserted {platform} presence {effective_status(platform)}")
        except Exception:
            pass

    
    def _init_http_spoofer(self):
        """Initialize HTTP spoofer if token is available."""
        try:
            import os
            token = os.getenv("token") or os.getenv("DISCORD_TOKEN")
            if token:
                # despise is restart-frozen: boot with saved platform (VR focus)
                saved = getattr(self.manager, "last_platform", "desktop")
                self._http_spoofer = device_spoofer.HeaderSpoofer(token=token, profile=saved)
                self._http_spoofer.patch()
                self.manager.set_http_spoofer(self._http_spoofer)
        except Exception as e:
            print(f"[SessionProfiles] Failed to initialize HTTP spoofer: {e}")
    
    def _init_gateway_spoofer(self):
        """Initialize gateway spoofer for discord.py 1.7.3."""
        try:
            gw_spoofer = gateway_spoofer.get_gateway_spoofer()
            saved = getattr(self.manager, "last_platform", "desktop")
            try:
                gw_spoofer.set_platform(saved)
            except Exception:
                pass
            gw_spoofer.patch(self.bot)
            print(f"[SessionProfiles] Boot platform: {saved}")
        except Exception as e:
            print(f"[SessionProfiles] Failed to initialize gateway spoofer: {e}")

    def _authorized(self, ctx) -> bool:
        cfg = store.load_config()
        if not cfg.get("session_command_admin_only", True):
            return True
        allowed = {str(value) for value in cfg.get("session_command_authorized_ids", [])}
        allowed.update(str(value) for value in cfg.get("developer_ids", []))
        if self.bot.user:
            allowed.add(str(self.bot.user.id))
        return str(ctx.author.id) in allowed

    async def _require_access(self, ctx) -> bool:
        if self._authorized(ctx):
            return True
        await ui.send(ctx, ui.err("you don't have permission to change session profiles"))
        return False

    @staticmethod
    def _profile_lines(profile: dict, full=False) -> list:
        def show(value, limit=180):
            value = str(value or "n/a")
            return value if len(value) <= limit else f"{value[:limit - 3]}..."

        if not full:
            return [
                f"platform {profile['platform'].title()}", f"os {profile['os']}",
                f"client {profile['browser']}", f"device {profile['device'] or 'n/a'}",
                f"locale {profile['system_locale']}", f"client version {profile['browser_version'] or 'n/a'}",
                "profile applied to HTTP and Gateway connections",
            ]
        fields = (
            ("platform", "platform"), ("os", "os"), ("browser", "browser/client"),
            ("device", "device"), ("system_locale", "system locale"),
            ("browser_user_agent", "user-agent"), ("browser_version", "browser version"),
            ("os_version", "os version"), ("referrer", "referrer"),
            ("referring_domain", "referring domain"),
        )
        lines = [f"{label} {show(profile.get(key))}" for key, label in fields]
        return lines

    @commands.group(name="session", aliases=["profiles"], invoke_without_command=True, description="Session profile menu, or switch platform")
    async def session(self, ctx, platform: str = None):
        if not await self._require_access(ctx):
            return
        if platform:
            await self._select(ctx, platform)
            return
        profile = self.manager.get_profile(ctx.author.id)
        await ctx.send(ui.session_menu(profile["platform"], list(platform_names())))

    async def _select(self, ctx, platform: str):
        if not await self._require_access(ctx):
            return
        profile, error = self.manager.set_profile(ctx.author.id, platform)
        if error:
            await ui.send(ctx, ui.err(f"{error}\navailable: {', '.join(platform_names())}"))
            return
        print(f"[SESSION] User {ctx.author.id} selected {profile['platform'].upper()}")
        
        # Apply HTTP spoofer profile change
        if self._http_spoofer:
            try:
                self._http_spoofer.set_profile(platform.lower())
                print(f"[SESSION] Applied HTTP profile: {platform}")
            except Exception as e:
                print(f"[SESSION] Failed to apply HTTP profile: {e}")
        
        # Apply gateway spoofer profile change
        try:
            gateway_spoofer.set_gateway_platform(platform.lower())
            print(f"[SESSION] Applied Gateway profile: {platform}")
        except Exception as e:
            print(f"[SESSION] Failed to apply Gateway profile: {e}")
        
        # Note about reconnection for gateway
        reconnect_note = f"switching session to {profile['platform']}..."
        await ui.send(ctx, ui.panel("session profile changed", self._profile_lines(profile) + [reconnect_note]), 12)
        print(f"[SESSION] Switching to fresh IDENTIFY as {profile['platform']}")
        if not await self._fresh_identify():
            await ui.send(ctx, ui.err("not connected - profile applies on next connect"), 8)

    @session.command(name="desktop", aliases=["pc"], description="Switch session to desktop")
    async def desktop(self, ctx):
        await self._select(ctx, "desktop")

    @session.command(name="web", description="Switch session to web")
    async def web(self, ctx):
        await self._select(ctx, "web")

    @session.command(name="ios", description="Switch session to iOS")
    async def ios(self, ctx):
        await self._select(ctx, "ios")

    @session.command(name="android", description="Switch session to Android")
    async def android(self, ctx):
        await self._select(ctx, "android")

    @session.command(name="xbox", description="Switch session to Xbox")
    async def xbox(self, ctx):
        await self._select(ctx, "xbox")

    @session.command(name="playstation", description="Switch session to PlayStation")
    async def playstation(self, ctx):
        await self._select(ctx, "playstation")

    @session.command(name="vr", description="Switch session to VR")
    async def vr(self, ctx):
        await self._select(ctx, "vr")

    async def _sync_settings_status(self, status: str):
        """Persist the dot at account level so other sessions follow it.

        Without this, the official client (if logged into this account)
        keeps re-asserting its own stored status and beats gateway pushes
        for online/dnd while offline still wins - the exact "everything
        turns idle" symptom.
        """
        try:
            from core import api as _api
            token = getattr(getattr(self.bot, "http", None), "token", None)
            if not token:
                return
            ok, code, _body = await _api.set_status(token, status)
            if ok:
                print(f"[SESSION] settings status synced -> {status}")
            else:
                print(f"[SESSION] settings status sync failed (HTTP {code})")
        except Exception as exc:
            print(f"[SESSION] settings status sync error: {exc}")

    @session.command(name="activity", aliases=["status", "presence"], description="Set presence status for this session platform")
    async def activity(self, ctx, status: str = None):
        """Per-platform dot: !session activity idle|dnd|online|invisible|auto."""
        if not await self._require_access(ctx):
            return
        platform = gateway_spoofer.get_gateway_spoofer().get_platform()
        if not status:
            current = effective_status(platform)
            override = get_status_override(platform)
            lines = [
                f"platform {platform}",
                f"status {current}" + (" (custom)" if override else " (auto)"),
            ]
            for name, value in sorted(list_status_overrides().items()):
                if name != platform:
                    lines.append(f"{name} -> {value}")
            await ctx.send(ui.panel(
                "session activity",
                lines,
                footer=f"{ui.prefix()}session activity <online|idle|dnd|invisible|auto>",
            ))
            return
        low = status.strip().lower()
        if low in ("auto", "clear", "reset", "default"):
            clear_status_override(platform)
            resolved = effective_status(platform)
            await ui.send(ctx, ui.ok(f"{platform} status back to auto ({resolved})"), 8)
            # Gateway-only by design: the account settings are NOT patched,
            # so the official client on this account keeps its own status —
            # only the presence this session pushes carries the chosen dot.
            await self._assert_status(verbose=True)
            import asyncio as _asyncio
            _asyncio.create_task(self._reassert_soon(2.0))
            _asyncio.create_task(self._reassert_soon(6.0))
            return
        norm = normalize_status(status)
        if not norm:
            await ui.send(ctx, ui.err(f"usage: {ui.prefix()}session activity <online|idle|dnd|invisible|auto>"))
            return
        set_status_override(platform, norm)
        await ui.send(ctx, ui.ok(f"{platform} will show as {norm} · spoofed session only"), 8)
        # Gateway-only: push the dot from this session (op3) and leave the
        # account-level settings alone — patching settings.status is what
        # flipped the official client's own status dot, which the user does
        # NOT want touched. Tradeoff: because a second session (the official
        # client) can re-apply its own idle later, the re-assert loop below
        # keeps re-pushing the chosen dot instead of one settings write
        # making it authoritative everywhere.
        await self._assert_status(verbose=True)
        # Two follow-ups settle the fresh-IDENTIFY race from `!session vr`:
        # a reconnect can land after the first push and carry the old dot.
        import asyncio as _asyncio
        _asyncio.create_task(self._reassert_soon(2.0))
        _asyncio.create_task(self._reassert_soon(6.0))

    @session.command(name="list", description="List session profiles")
    async def list_profiles(self, ctx):
        if not await self._require_access(ctx):
            return
        current = self.manager.get_profile(ctx.author.id)["platform"]
        await ctx.send(ui.session_list_menu(current, list(platform_names())))

    @session.command(name="info", description="Show current session profile detail")
    async def info(self, ctx):
        if not await self._require_access(ctx):
            return
        await ctx.send(ui.session_info_menu(self.manager.get_profile(ctx.author.id)))

    @session.command(name="debug", description="Show raw identify payload")
    async def debug(self, ctx):
        if not await self._require_access(ctx):
            return
        raw = self.manager.debug_payload(ctx.author.id)

        def _shorten(value):
            text = value if isinstance(value, str) else json.dumps(value)
            return text if len(text) <= 180 else f"{text[:177]}..."

        payload = {key: _shorten(value) for key, value in raw.items()}
        text = json.dumps(payload, indent=2, ensure_ascii=False)
        await ui.send(ctx, f"```json\n{text[:1800]}\n```", 15)

    @session.command(name="custom", description="Save a custom session profile from JSON")
    async def custom(self, ctx, *, payload: str = None):
        if not await self._require_access(ctx):
            return
        if not payload:
            await ui.send(ctx, f"```json\n{custom_template()[:1700]}\n```\nSend it as `!session custom <json>`.", 20)
            return
        try:
            value = json.loads(payload)
        except json.JSONDecodeError as exc:
            await ui.send(ctx, ui.err(f"malformed custom profile JSON: {exc.msg}"))
            return
        profile, error = self.manager.set_custom_profile(ctx.author.id, value)
        if error:
            await ui.send(ctx, ui.err(f"invalid custom profile: {error}"))
            return
        print(f"[SESSION] User {ctx.author.id} selected custom {profile['platform']}")
        await ui.send(ctx, ui.ok("custom session profile saved (HTTP/Gateway applied as desktop)"), 10)

    @session.command(name="reset", description="Reset session profile to desktop")
    async def reset(self, ctx):
        if not await self._require_access(ctx):
            return
        self.manager.reset_profile(ctx.author.id)
        print(f"[SESSION] User {ctx.author.id} reset session")
        
        # Reset HTTP spoofer
        if self._http_spoofer:
            try:
                self._http_spoofer.set_profile('desktop')
                print(f"[SESSION] Reset HTTP profile to desktop")
            except Exception as e:
                print(f"[SESSION] Failed to reset HTTP profile: {e}")
        
        # Reset gateway spoofer
        try:
            gateway_spoofer.set_gateway_platform('desktop')
            print(f"[SESSION] Reset Gateway profile to desktop")
        except Exception as e:
            print(f"[SESSION] Failed to reset Gateway profile: {e}")
        
        await ui.send(ctx, ui.ok("session profile reset to Desktop"), 8)
    
    async def _fresh_identify(self) -> bool:
        """Force a fresh gateway IDENTIFY without restarting the process.

        discord.py 1.7.3's connect loop always RESUMEs after a plain close,
        which never re-sends properties. Nulling the resume state first makes
        the loop's RESUME attempt fail with INVALID_SESSION, and the library
        then automatically re-IDENTIFies — picking up the current spoofed
        platform. The container process never exits, so hosted panels stay up.
        """
        ws = getattr(self.bot, "ws", None)
        if ws is None:
            return False
        try:
            ws.session_id = None
            ws.sequence = None
            await ws.close(code=1000)
            print("[SESSION] Resume state nulled, fresh IDENTIFY incoming")
            return True
        except Exception as e:
            print(f"[SESSION] fresh identify note: {e}")
            return False

    @session.command(name="reconnect")
    async def reconnect(self, ctx):
        """Fresh re-IDENTIFY in-process: no restart, panel stays running."""
        if not await self._require_access(ctx):
            return
        await ui.send(ctx, ui.ok("switching session..."), 5)
        print(f"[SESSION] User {ctx.author.id} requested fresh reconnect")
        if not await self._fresh_identify():
            await ui.send(ctx, ui.err("not connected - nothing to reconnect"), 8)

    @session.command(name="clear", aliases=["clearall", "wipe"])
    async def clear(self, ctx):
        """Clear ALL spoofed sessions: wipe every stored profile, back to desktop, fresh session."""
        if not await self._require_access(ctx):
            return
        count = len(self.manager.active_profiles)
        self.manager.active_profiles.clear()
        self.manager.last_platform = "desktop"
        self.manager._save()
        print(f"[SESSION] User {ctx.author.id} cleared {count} stored profile(s)")
        if self._http_spoofer:
            try:
                self._http_spoofer.set_profile("desktop")
            except Exception as e:
                print(f"[SESSION] Clear HTTP note: {e}")
        try:
            gateway_spoofer.set_gateway_platform("desktop")
        except Exception as e:
            print(f"[SESSION] Clear gateway note: {e}")
        await ui.send(ctx, ui.ok(f"cleared {count} spoofed session(s), switching clean..."), 5)
        await self._fresh_identify()


def setup(bot):
    bot.add_cog(SessionProfiles(bot))
