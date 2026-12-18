"""Rich presence and Crunchyroll preset commands."""

import asyncio
import copy
import io
import re
import time

import aiohttp
import discord
from discord.ext import commands

from core import rpc, rpc_presets, store, ui


def _activity_image_url(activity, size):

    asset = getattr(activity, f"{size}_image_url", None)
    if asset:
        url = str(asset)
        if url.startswith(("https://", "http://", "mp:")):
            return url
    if size == "large":
        album_cover = getattr(activity, "album_cover_url", None)
        if album_cover:
            url = str(album_cover)
            if url.startswith(("https://", "http://", "mp:")):
                return url

    assets = getattr(activity, "assets", None) or getattr(activity, "_assets", None) or {}
    if not isinstance(assets, dict):
        return ""
    key = assets.get(f"{size}_image")
    if not isinstance(key, str) or not key:
        return ""
    if key.startswith(("https://", "http://", "mp:")):
        return key

    # Discord application asset IDs can be retrieved from its public CDN.
    # Do not guess when the activity does not include an application ID.
    app_id = getattr(activity, "application_id", None)
    if app_id:
        return f"https://cdn.discordapp.com/app-assets/{app_id}/{key}.png"
    return ""


def _activity_type(activity):
    kind = getattr(activity, "type", None)
    try:
        return int(kind.value if hasattr(kind, "value") else kind)
    except (TypeError, ValueError):
        return -1


def _visible_activities(member):
    """Use only the activities already received in a mutual-guild presence."""
    return [
        activity
        for activity in (getattr(member, "activities", None) or [])
        if _activity_type(activity) in rpc.TYPE_LABELS
    ]


def _rpc_menu(state):
    return ui.rpc_menu(state)


_TIMER_RE = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$", re.IGNORECASE)
_TIMER_MULT = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def _parse_timer_duration(text: str):
    match = _TIMER_RE.match(text or "")
    if not match:
        return None
    return int(match.group(1)) * _TIMER_MULT[match.group(2).lower()]


def _cr_menu(state):
    return ui.cr_menu(state)


def _mq_menu(state):
    return ui.mq_menu(state)


class Rpc(commands.Cog):
    category = "user"

    def __init__(self, bot):
        self.bot = bot
        self._state = rpc.load_state()
        self._ready = False
        self._cycle_task = None

    def cog_unload(self):
        rpc.stop_keepalive(self.bot)
        if self._cycle_task and not self._cycle_task.done():
            self._cycle_task.cancel()

    def _save(self):
        rpc.save_state(self._state)

    @staticmethod
    def _image_from_context(ctx, value):
        return rpc.image_from_message(ctx.message, value)

    @staticmethod
    def _current_avatar_url(bot) -> str:
        user = getattr(bot, "user", None)
        if user is None:
            return ""
        for attr in ("display_avatar", "avatar", "avatar_url"):
            try:
                candidate = getattr(user, attr, None)
                if callable(candidate):
                    try:
                        candidate = candidate()
                    except Exception:
                        continue
                if candidate is None:
                    continue
                url = str(getattr(candidate, "url", candidate) or "")
                if url.startswith(("https://", "http://")):
                    return url
            except Exception:
                continue
        return ""

    async def _apply(self, ctx, label, delete_invoke=True):
        try:
            from core import multi_rpc as _multi

            _multi.deactivate(self.bot)
        except Exception:
            pass
        self._save()
        # The receipt must never break the apply (slowmode 429s the send
        # but the presence update still has to run).
        try:
            if delete_invoke or ctx is None:
                await ui.send(ctx, ui.ok(f"{label} - updating presence"), 5)
            else:
                # Keep the invoking message: it hosts the attachment this
                # cover points at (deleting it would break the image).
                text, seconds = ui.ok(f"{label} - updating presence")
                try:
                    await ctx.send(text, delete_after=seconds)
                except Exception:
                    try:
                        await ctx.send(text)
                    except Exception:
                        pass
        except Exception:
            pass

        async def run():
            try:
                await rpc.apply_presence(self.bot, self._state)
            except Exception as exc:
                try:
                    await ctx.send(f"rpc error: {exc}", delete_after=6)
                except Exception:
                    pass

        asyncio.create_task(run())

    async def _stash_image_from_url(self, ctx, url: str, note: str = "", filename: str = "") -> str:
        """Re-host an external image as a channel attachment.

        Discord only renders activity images that are application assets
        or mp: attachments. External URLs (including avatar CDN URLs)
        cannot be registered against apps we don't own, so download +
        re-attach, then return the new attachment URL.
        The stash message must never be deleted. Returns "" on failure.
        """
        try:
            send = getattr(ctx, "send", None)
            if not send or not url:
                return ""
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as resp:
                    if resp.status != 200:
                        return ""
                    data = await resp.read()
                    ctype = getattr(resp, "content_type", "") or ""
            if not data:
                return ""
            if not filename:
                # Preserve GIF-ness (tenor/giphy URLs rarely end in .gif);
                # a .png-named GIF would upload as a broken static image.
                fn = url.split("/")[-1].split("?")[0]
                is_gif = (
                    "gif" in ctype.lower()
                    or fn.lower().endswith(".gif")
                    or "tenor.com" in url
                    or "giphy.com" in url
                )
                if "." not in fn or len(fn) > 50:
                    fn = "asset.gif" if is_gif else "asset.png"
                elif is_gif and not fn.lower().endswith(".gif"):
                    fn = fn.split(".")[0] + ".gif"
                filename = fn
            msg = await send(
                note or "cr cover stash - do not delete (rpc image)",
                file=discord.File(io.BytesIO(data), filename=filename),
            )
            attachments = getattr(msg, "attachments", []) or []
            if not attachments:
                return ""
            return getattr(attachments[0], "url", "") or ""
        except Exception:
            return ""

    async def _clear(self, ctx):
        try:
            from core import multi_rpc as _multi

            _multi.deactivate(self.bot)
        except Exception:
            pass
        self._state = rpc.default_state()
        self._save()
        await ui.send(ctx, ui.ok("presence cleared"), 5)
        asyncio.create_task(rpc.clear_presence(self.bot))

    def _set_button(self, index, value):
        label, separator, url = value.partition("|")
        if not separator:
            bits = value.split(maxsplit=1)
            if len(bits) == 2:
                label, url = bits
        label, url = label.strip(), url.strip()
        if not label or not url.startswith(("https://", "http://")):
            return False
        buttons = list(self._state.get("buttons") or [])
        while len(buttons) <= index:
            buttons.append({"label": "", "url": ""})
        buttons[index] = {"label": label[:32], "url": url[:512]}
        self._state["buttons"] = buttons[:2]
        return True

    def _ensure_cr(self):
        self._state = rpc_presets.merge_crunchyroll(self._state)

    def _ensure_quest(self):
        self._state = rpc_presets.merge_quest(self._state)

    @staticmethod
    def _emoji_cdn_url(text):
        """Custom emoji mention -> CDN emoji URL (from metaquest.txt)."""
        match = re.search(r"<a?:[a-zA-Z0-9_]+:(\d+)>", text or "")
        if not match:
            return None
        ext = "gif" if (text or "").strip().startswith("<a:") else "png"
        return f"https://cdn.discordapp.com/emojis/{match.group(1)}.{ext}"

    async def _quest_asset(self, ctx, value: str) -> str:
        """Resolve an image ref for the Meta Quest preset to a gateway key.

        mp: keys, bare asset keys and Discord CDN attachments pass straight
        through (normalize_image). Any other http(s) URL gets re-hosted as a
        channel attachment and referenced as mp:attachments/... — the Meta
        Quest app id isn't ours, so /external-assets 403s on it, while mp:
        attachment keys render on ANY application (port of the example's
        upload_rpc_asset from examples/rpc/metaquest.txt). Returns "" on
        failure.
        """
        value = (value or "").strip().strip("<>").strip()
        if not value:
            return ""
        direct = rpc.normalize_image(value)
        if direct is not None:
            return direct
        if not value.startswith(("http://", "https://")):
            return ""
        stashed = await self._stash_image_from_url(
            ctx, value, note="metaquest asset stash - do not delete (rpc image)"
        )
        return rpc.normalize_image(stashed) if stashed else ""

    async def _prepare_quest_images(self, ctx):
        """Pre-resolve the preset's artwork to mp: keys before applying.

        Saves the state so the re-host happens once; every later apply /
        keepalive reuses the persisted mp: key.
        """
        for field in ("large_image", "small_image"):
            ref = (self._state.get(field) or "").strip()
            if not ref.startswith(("http://", "https://")):
                continue
            direct = rpc.normalize_image(ref)
            if direct is not None:
                self._state[field] = direct
                continue
            stashed = await self._stash_image_from_url(
                ctx, ref, note="metaquest asset stash - do not delete (rpc image)"
            )
            # Never leave an external URL in state: applying would 403 on
            # external-assets and fail the whole presence push. No artwork
            # beats an error.
            self._state[field] = rpc.normalize_image(stashed) if stashed else ""

    def _quest_allowed(self, ctx) -> bool:
        """Meta Quest preset is owner-only while still in testing."""
        # Hosted children can never use it, even their own owner.
        if getattr(self.bot, "is_host_child", False):
            return False
        try:
            cfg = store.load_config()
            allowed = {str(v) for v in cfg.get("developer_ids", [])}
        except Exception:
            allowed = set()
        try:
            if self.bot is not None and getattr(self.bot, "user", None) is not None:
                allowed.add(str(self.bot.user.id))
        except Exception:
            pass
        try:
            return str(ctx.author.id) in allowed
        except Exception:
            return False

    def _presence_source(self, ctx, user):
        """Find activity data already delivered to this logged-in account.

        Presence is not REST-fetchable by user ID. Depending on the gateway
        cache, it may live on a converted user/friend object or cached Member.
        Check local sources before requesting a fresh guild presence.
        """
        user_activities = getattr(user, "activities", None)
        if user_activities:
            return user
        empty_source = user if user_activities is not None else None

        guild = getattr(ctx, "guild", None)
        member = guild.get_member(user.id) if guild else None
        if member and getattr(member, "activities", None):
            return member

        for cached_member in self.bot.get_all_members():
            activities = getattr(cached_member, "activities", None)
            if cached_member.id == user.id and activities:
                return cached_member

        for shared_guild in self.bot.guilds:
            member = shared_guild.get_member(user.id)
            activities = getattr(member, "activities", None) if member else None
            if activities:
                return member
            if member and activities is not None and empty_source is None:
                empty_source = member

        return empty_source

    # Cap for probing guilds whose member cache missed: selfbot caches are
    # often incomplete, but each probe is a gateway request, so don't spray.
    _PRESENCE_PROBE_CAP = 8

    async def _request_presence(self, ctx, user):
        """Fetch a fresh presence copy, working in DMs too.

        Tries the current guild first, then guilds with a cached member,
        then a capped probe of the rest (a cache miss proves nothing on a
        selfbot, so uncached guilds still get asked).
        """
        guild = getattr(ctx, "guild", None)
        guilds = list(getattr(self.bot, "guilds", []) or [])
        tried = set()

        async def _query(target, label):
            where = getattr(target, "name", getattr(target, "id", "?"))
            try:
                members = await target.query_members(
                    user_ids=[user.id],
                    presences=True,
                    cache=True,
                )
            except (asyncio.TimeoutError, discord.ClientException) as exc:
                print(f"[steal] refresh u={user.id} via {label} {where}: query failed ({exc})")
                return None
            member = next((m for m in members if m.id == user.id), None)
            if member is None:
                print(f"[steal] refresh u={user.id} via {label} {where}: no such member")
            else:
                n = len(getattr(member, "activities", None) or [])
                print(f"[steal] refresh u={user.id} via {label} {where}: member found, {n} activit(ies)")
            return member

        if guild is not None:
            tried.add(getattr(guild, "id", None))
            member = await _query(guild, "this-server")
            if member is not None:
                return member

        for shared in guilds:
            if shared.id in tried:
                continue
            try:
                cached = shared.get_member(user.id) is not None
            except Exception:
                cached = False
            if not cached:
                continue
            tried.add(shared.id)
            member = await _query(shared, "cached-guild")
            if member is not None:
                return member

        probed = 0
        for shared in guilds:
            if shared.id in tried:
                continue
            if probed >= self._PRESENCE_PROBE_CAP:
                break
            probed += 1
            tried.add(shared.id)
            member = await _query(shared, "probe-guild")
            if member is not None:
                return member
        print(f"[steal] refresh u={user.id} done: {len(guilds)} guild(s) known, {len(tried)} queried")
        return None

    async def _resolve_user(self, ctx, value):
        """Resolve a mention or snowflake without relying on UserConverter cache hits."""
        mentions = getattr(ctx.message, "mentions", None) or []
        if mentions:
            return mentions[0]

        match = re.search(r"(?:<@!?)?(\d{15,22})>?", value or "")
        if match:
            user_id = int(match.group(1))
            cached = self.bot.get_user(user_id)
            if cached:
                return cached
            guild = getattr(ctx, "guild", None)
            member = guild.get_member(user_id) if guild else None
            if member:
                return member
            try:
                return await self.bot.fetch_user(user_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return None

        try:
            return await commands.UserConverter().convert(ctx, value)
        except commands.UserNotFound:
            return None

    async def _subscribe_for_presence(self, user):
        """Subscribe to mutual guilds' presences (op 14) and re-read cache.

        Member queries can return presence-less copies for guilds the
        session never subscribed to. Subscribing makes Discord push
        PRESENCE_UPDATEs, which land on the cached members. Returns a
        member with activities, or None.
        """
        from core import api as _api

        ws = getattr(self.bot, "ws", None)
        if ws is None:
            return None
        targets = []
        for guild in getattr(self.bot, "guilds", []) or []:
            try:
                if guild.get_member(user.id) is None:
                    continue
            except Exception:
                continue
            targets.append(guild)
        if not targets:
            return None
        for guild in targets[:3]:
            channels = {}
            try:
                for channel in (getattr(guild, "text_channels", None) or [])[:3]:
                    channels[str(channel.id)] = [[0, 99]]
            except Exception:
                channels = {}
            try:
                await _api.subscribe_guild_activities(ws, guild.id, channels or None)
                print(f"[steal] subscribed {getattr(guild, 'name', guild.id)} (activities + {len(channels)} channel(s)), waiting for presences...")
            except Exception as exc:
                print(f"[steal] subscribe failed ({exc})")
        await asyncio.sleep(3.0)
        for guild in targets:
            try:
                member = guild.get_member(user.id)
            except Exception:
                member = None
            if member is not None and getattr(member, "activities", None):
                print(f"[steal] subscribe worked: {len(member.activities)} activit(ies) now visible")
                return member
        print("[steal] subscribe didn't deliver presences")
        return None

    async def _steal_visible_activity(self, ctx, user):
        source = self._presence_source(ctx, user)
        if not source:
            await ui.send(
                ctx,
                ui.err("Discord has not delivered this account's presence to this client"),
            )
            return

        activities = _visible_activities(source) if source else []
        if not activities:
            try:
                refreshed = await self._request_presence(ctx, user)
            except (asyncio.TimeoutError, discord.ClientException) as exc:
                await ui.send(ctx, ui.err(f"could not refresh this user's presence: {exc}"))
                return
            if refreshed is not None:
                source = refreshed
            activities = _visible_activities(source) if source else []
            if not activities:
                # Last resort: subscribe so Discord streams the presences,
                # then re-read the cache instead of trusting the stale copy.
                try:
                    subscribed = await self._subscribe_for_presence(user)
                except Exception:
                    subscribed = None
                if subscribed is not None:
                    source = subscribed
                    activities = _visible_activities(source)
            if not activities:
                try:
                    in_a_guild = refreshed is not None or any(
                        shared.get_member(user.id) is not None
                        for shared in (getattr(self.bot, "guilds", []) or [])
                    )
                except Exception:
                    in_a_guild = True
                if list(getattr(source, "activities", None) or []):
                    await ui.send(ctx, ui.note("their only visible activity is a custom status (can't be stolen as RPC)"))
                elif not in_a_guild and getattr(ctx, "guild", None) is None:
                    await ui.send(ctx, ui.note("couldn't find a shared server with this user - Discord only shares presence inside servers"))
                else:
                    await ui.send(ctx, ui.note("Discord returned no shareable activities for this user"))
                return

        # Discord orders activity data by gateway priority. Prefer a rich
        # presence (one with application assets/details) over generic games.
        activity = next(
            (
                item for item in activities
                if getattr(item, "application_id", None)
                or getattr(item, "details", None)
                or _activity_image_url(item, "large")
            ),
            activities[0],
        )
        assets = getattr(activity, "assets", None) or getattr(activity, "_assets", None) or {}
        if not isinstance(assets, dict):
            assets = {}

        state = rpc.default_state()
        state.update(
            {
                "name": str(getattr(activity, "name", "") or "")[:128],
                "details": str(getattr(activity, "details", "") or "")[:128],
                "state": str(getattr(activity, "state", "") or "")[:128],
                "type": next(
                    (name for name, value in rpc.TYPES.items() if value == _activity_type(activity) and len(name) > 4),
                    "playing",
                ),
                "large_image": _activity_image_url(activity, "large"),
                "small_image": _activity_image_url(activity, "small"),
                "large_text": str(assets.get("large_text") or "")[:128],
                "small_text": str(assets.get("small_text") or "")[:128],
                "url": str(getattr(activity, "url", "") or "https://twitch.tv/discord")[:512],
            }
        )
        self._state = state

        lines = []
        for index, item in enumerate(activities, 1):
            lines.append(
                f"{index}. {rpc.TYPE_LABELS.get(_activity_type(item), 'Activity')} · "
                f"{getattr(item, 'name', None) or 'Unnamed'}"
            )
            lines.append(
                f"   details: {getattr(item, 'details', None) or '-'} · "
                f"state: {getattr(item, 'state', None) or '-'} · "
                f"image: {'yes' if _activity_image_url(item, 'large') else 'no'}"
            )
        lines.extend(
            [
                "",
                f"copied: {state['name'] or 'Unnamed'}",
                f"details: {state['details'] or '-'}",
                f"state: {state['state'] or '-'}",
                f"large image: {'found' if state['large_image'] else 'not exposed'}",
                f"small image: {'found' if state['small_image'] else 'not exposed'}",
            ]
        )
        try:
            await ctx.send(ui.panel(f"Visible activities · {user}", lines))
        except (discord.Forbidden, discord.HTTPException):
            # Slowmode/locked channel: the steal still counts, skip the report.
            pass
        await self._apply(ctx, "visible activity copied")

    @commands.Cog.listener()
    async def on_ready(self):
        if self._ready:
            return
        self._ready = True
        self._state = rpc.load_state()
        if self._state.get("preset") == "crunchyroll":
            previous_app_id = self._state.get("application_id")
            self._state = rpc_presets.merge_crunchyroll(self._state)
            if self._state.get("application_id") != previous_app_id:
                self._save()
        if self._state.get("preset") == "crunchyroll":
            previous_app_id = self._state.get("application_id")
            self._state = rpc_presets.merge_crunchyroll(self._state)
            if self._state.get("application_id") != previous_app_id:
                self._save()
        if self._state.get("active"):
            try:
                from core import multi_rpc as _multi

                multi_active = _multi.is_active()
            except Exception:
                multi_active = False
            if not multi_active:
                try:
                    await rpc.apply_presence(self.bot, self._state)
                except Exception:
                    pass

    async def _handle_cr(self, ctx, args):
        args = (args or "").strip()
        if not args or args.lower() in ("menu", "help", "show"):
            await ctx.send(_cr_menu(self._state))
            return
        sub, _, value = args.partition(" ")
        sub, value = sub.lower(), value.strip()
        if sub in ("start", "on", "enable"):
            self._state = rpc_presets.crunchyroll_state()
            await self._apply(ctx, "Crunchyroll started")
            return
        if sub in ("clear", "stop"):
            await self._clear(ctx)
            return
        if sub == "name":
            if not value:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}cr name <text>"))
                return
            self._ensure_cr()
            self._state["name"] = value[:128]
            await self._apply(ctx, "activity name saved")
            return
        if sub in ("details", "anime", "title"):
            if not value:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}cr details <text>"))
                return
            self._ensure_cr()
            self._state = rpc_presets.merge_crunchyroll(
                self._state, details=value[:128]
            )
            await self._apply(ctx, "details saved")
            return
        if sub in ("state", "episode", "ep"):
            if not value:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}cr state <text>"))
                return
            self._ensure_cr()
            self._state = rpc_presets.merge_crunchyroll(self._state, state=value[:128])
            await self._apply(ctx, "state saved")
            return
        if sub in ("set",):
            if not value:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}cr set Details | State"))
                return
            self._ensure_cr()
            self._state = rpc_presets.merge_crunchyroll(
                self._state, **rpc_presets.parse_set_line(value)
            )
            await self._apply(ctx, "Crunchyroll updated")
            return
        if sub == "cover":
            low = (value or "").strip().lower()
            if low in ("clear", "remove", "none", "off"):
                self._ensure_cr()
                self._state = rpc_presets.merge_crunchyroll(self._state, large_image="")
                await self._apply(ctx, "cover cleared")
                return
            keep_invoke = True
            if low == "pfp":
                avatar = self._current_avatar_url(self.bot)
                if not avatar:
                    await ui.send(ctx, ui.err("could not resolve your avatar"))
                    return
                # Avatar CDN URLs are external: Discord will not register
                # them against the Crunchyroll app, so re-host as an
                # attachment and point the cover at that instead.
                stashed = await self._stash_image_from_url(ctx, avatar)
                if not stashed:
                    if ctx is None:
                        # Headless (tests): keep legacy raw-URL behaviour.
                        image = avatar
                    else:
                        await ui.send(
                            ctx,
                            ui.err("could not stash your avatar - attach an image with "
                                   f"{ui.prefix()}cr cover instead"),
                        )
                        return
                    keep_invoke = True
                    label = "cover saved"
                else:
                    image = stashed
                    label = "cover saved (stashed above - do not delete it)"
            else:
                cleaned = (value or "").strip()
                if len(cleaned) >= 2 and cleaned.startswith("<") and cleaned.endswith(">"):
                    cleaned = cleaned[1:-1].strip()
                image = self._image_from_context(ctx, cleaned)
                if not image:
                    await ui.send(ctx, ui.err(f"usage: {ui.prefix()}cr cover <url|pfp> (or attach an image)"))
                    return
                if not image.startswith(("http://", "https://", "mp:")):
                    await ui.send(ctx, ui.err(f"usage: {ui.prefix()}cr cover <url|pfp> (or attach an image)"))
                    return
                if not cleaned:
                    # Image came from the invoking message's attachment:
                    # that message must survive or the cover breaks.
                    keep_invoke = False
                    label = "cover saved (do not delete your image message)"
                else:
                    label = "cover saved"
            # Discord-hosted attachments resolve to mp: directly so the
            # cover shows even though the Crunchyroll app isn't ours.
            direct = rpc.normalize_image(image)
            if direct is not None and not image.startswith(("http://", "https://")):
                image = direct
            elif direct is not None and rpc.CDN_RE.match(image.strip()):
                image = direct
            elif image.startswith(("http://", "https://")):
                # External URL: Discord must register it against the
                # Crunchyroll app (which we don't own, so this usually
                # 403s). Try now so the user gets an immediate answer
                # instead of a silently imageless presence.
                http = getattr(self.bot, "http", None)
                token = getattr(http, "token", None) if http else None
                if token:
                    try:
                        image = await rpc.upload_image(
                            token, image, rpc_presets.CRUNCHYROLL_APP_ID
                        )
                    except Exception as exc:
                        await ui.send(
                            ctx,
                            ui.err(f"Discord rejected that image ({exc}) - attach the "
                                   "image to your message instead"),
                        )
                        return
            self._ensure_cr()
            self._state = rpc_presets.merge_crunchyroll(self._state, large_image=image)
            await self._apply(ctx, label, delete_invoke=keep_invoke)
            return
        if sub in ("watch", "link", "url"):
            if not value.startswith(("https://", "http://")):
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}cr watch <https-url>"))
                return
            self._ensure_cr()
            self._state["buttons"] = [{"label": "Watch on Crunchyroll", "url": value[:512]}]
            await self._apply(ctx, "watch link saved")
            return
        await ui.send(ctx, ui.err(f"unknown Crunchyroll option - try {ui.prefix()}cr"))

    @commands.command(name="cr", aliases=["crunchyroll"], description="Crunchyroll RPC controls")
    async def cr_command(self, ctx, *, args: str = ""):
        await self._handle_cr(ctx, args)

    async def _handle_quest(self, ctx, args):
        """Meta Quest activity preset (owner-only).

        Positional style (!metaquest details <text>) plus the key=value
        style ported from examples/rpc/metaquest.txt:
            !metaquest name="Meta Quest" details="Aventador SVJ"
                      state="Rank #1" imglink=<url> small_image=<url>
        """
        if not self._quest_allowed(ctx):
            await ui.send(ctx, ui.err("metaquest is owner-only while in testing"))
            return
        args = (args or "").strip()
        if not args or args.lower() in ("menu", "help", "show"):
            await ctx.send(_mq_menu(rpc_presets.merge_quest(self._state)))
            return
        head = args.split(maxsplit=1)[0]
        if "=" in head:
            await self._handle_quest_kv(ctx, args)
            return
        sub, _, value = args.partition(" ")
        sub, value = sub.lower(), value.strip()
        if sub in ("start", "on", "enable"):
            self._state = rpc_presets.quest_state()
            await self._prepare_quest_images(ctx)
            await self._apply(ctx, "Meta Quest started")
            return
        if sub in ("off", "stop", "disable", "clear", "remove"):
            await self._clear(ctx)
            return
        if sub == "name":
            if not value:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}metaquest name <text>"))
                return
            self._ensure_quest()
            self._state["name"] = value[:128]
            await self._apply(ctx, "activity name saved")
            return
        if sub in ("details", "title"):
            if not value:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}metaquest details <text>"))
                return
            self._ensure_quest()
            self._state = rpc_presets.merge_quest(self._state, details=value[:128])
            await self._apply(ctx, "details saved")
            return
        if sub in ("state", "status"):
            if not value:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}metaquest state <text>"))
                return
            self._ensure_quest()
            self._state = rpc_presets.merge_quest(self._state, state=value[:128])
            await self._apply(ctx, "state saved")
            return
        if sub == "set":
            if not value:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}metaquest set Details | State"))
                return
            self._ensure_quest()
            self._state = rpc_presets.merge_quest(
                self._state, **rpc_presets.parse_set_line(value)
            )
            await self._apply(ctx, "Meta Quest updated")
            return
        if sub in ("cover", "image", "poster", "large", "img", "imglink"):
            low = (value or "").strip().lower()
            if low in ("clear", "remove", "none", "off"):
                self._ensure_quest()
                self._state = rpc_presets.merge_quest(self._state, large_image="")
                await self._apply(ctx, "image cleared")
                return
            if low == "pfp":
                ref = self._current_avatar_url(self.bot)
            else:
                ref = value or rpc.image_from_message(getattr(ctx, "message", None)) or ""
            if not ref:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}metaquest image <url|pfp> (or attach an image)"))
                return
            image = await self._quest_asset(ctx, ref)
            if not image:
                await ui.send(ctx, ui.err("could not resolve that image - attach it or pass a URL"))
                return
            self._ensure_quest()
            self._state = rpc_presets.merge_quest(self._state, large_image=image)
            await self._apply(ctx, "image saved (do not delete the stash message if one was posted)")
            return
        if sub in ("badge", "small", "corner", "emoji"):
            # The example's .rpcanimemoji: the small corner image (verified
            # badge, custom emoji, or any image), off to remove it.
            low = (value or "").strip().lower()
            if low in ("clear", "remove", "none", "off"):
                self._ensure_quest()
                self._state = rpc_presets.merge_quest(
                    self._state, small_image="", small_text=""
                )
                await self._apply(ctx, "corner badge cleared")
                return
            ref = value or rpc.image_from_message(getattr(ctx, "message", None)) or ""
            if not ref:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}metaquest badge <url|emoji> (or attach an image)"))
                return
            emoji_url = self._emoji_cdn_url(ref)
            if emoji_url:
                ref = emoji_url
            image = await self._quest_asset(ctx, ref)
            if not image:
                await ui.send(ctx, ui.err("could not resolve that badge image"))
                return
            self._ensure_quest()
            self._state = rpc_presets.merge_quest(
                self._state, small_image=image, small_text="Verified"
            )
            await self._apply(ctx, "corner badge saved (do not delete the stash message if one was posted)")
            return
        if sub == "type":
            kind = value.lower().split(maxsplit=1)[0] if value else ""
            if kind not in rpc.TYPES:
                await ui.send(ctx, ui.err("type: playing, listening, watching, streaming, competing"))
                return
            self._ensure_quest()
            self._state["type"] = kind
            await self._apply(ctx, f"type set to {kind}")
            return
        await ui.send(ctx, ui.err(f"unknown Meta Quest option - try {ui.prefix()}metaquest"))

    async def _handle_quest_kv(self, ctx, args):
        """key=value interface from examples/rpc/metaquest.txt."""
        fields = rpc_presets.parse_kv(args)
        if not fields:
            await ui.send(
                ctx,
                ui.err(
                    f'usage: {ui.prefix()}metaquest name="Meta Quest" details="..." '
                    'state="..." imglink=<url> small_image=<url>'
                ),
            )
            return
        updates = {}
        images = {}
        for key, value in fields.items():
            target = rpc_presets.QUEST_KEYS.get(key)
            if not target:
                continue
            if target in ("large_image", "small_image"):
                images[target] = value
            else:
                updates[target] = value[:128]
        if "small_image" in images:
            low = images["small_image"].strip().lower()
            if low in ("off", "none", "clear", "remove"):
                updates["small_image"] = ""
                updates["small_text"] = ""
                del images["small_image"]
        if "large_image" not in images:
            # Like the example: an image attachment becomes the artwork.
            attached = rpc.image_from_message(getattr(ctx, "message", None))
            if attached:
                images["large_image"] = attached
        for field, ref in images.items():
            emoji_url = self._emoji_cdn_url(ref) if field == "small_image" else None
            image = await self._quest_asset(ctx, emoji_url or ref)
            if not image:
                await ui.send(ctx, ui.err(f"{field}: attach an image or pass an image URL"))
                return
            updates[field] = image
        if not updates:
            await ui.send(
                ctx,
                ui.err(f"unknown fields — use name=, details=, state=, imglink=, small_image="),
            )
            return
        self._ensure_quest()
        self._state = rpc_presets.merge_quest(self._state, **updates)
        await self._apply(ctx, "Meta Quest updated")

    async def _handle_console(self, ctx, preset: str, args: str):
        """Console presence (PlayStation / Xbox), Nevermore-style.

        !rpc playstation                      apply the default preset
        !rpc playstation name=Fortnite        set the activity name
        !rpc psn details=Ranked state=Solo    free-form key=value fields
        !rpc xbox large=<image url>           any image field works too
        """
        args = (args or "").strip()
        if args.lower() in ("menu", "help", ""):
            label = "PlayStation" if preset == "playstation" else "Xbox"
            await ui.send(ctx, ui.panel(f"{preset} rpc", [
                f"!rpc {preset} · apply the {label} presence",
                "key=value fields: name, details, state,",
                "large, small, large_text, small_text",
                f"e.g. !rpc {preset} name=Fortnite state=Ranked",
            ]))
            return
        fields = rpc_presets.parse_kv(args)
        updates = {}
        for key, value in fields.items():
            target = rpc_presets.CONSOLE_KEYS.get(key)
            if target:
                updates[target] = value[:128]
        if not fields:
            # free text → details, like typing the game/mode you're on
            updates["details"] = args[:128]
        elif not updates:
            await ui.send(ctx, ui.err(f"unknown fields — use name=/details=/state=/large=/small="))
            return
        for image_field in ("large_image", "small_image"):
            if image_field in updates:
                image = self._image_from_context(ctx, updates[image_field])
                if not image:
                    await ui.send(ctx, ui.err(f"{image_field}: attach an image or pass a URL"))
                    return
                updates[image_field] = image
        self._state = rpc_presets.merge_console(self._state, preset, **updates)
        await self._apply(ctx, f"{preset} presence updated")

    # NOTE: deliberately NOT aliased to "quest" — that name belongs to the
    # !quest auto-questing group in cogs/utilities.py (metaquest used to
    # shadow it because the rpc cog registers first).
    @commands.command(name="metaquest", aliases=["mq"], description="Meta Quest RPC controls (owner-only)")
    async def quest_command(self, ctx, *, args: str = ""):
        await self._handle_quest(ctx, args)

    @commands.command(name="rpc", aliases=["presence", "activity"], description="Rich presence controls")
    async def rpc_command(self, ctx, *, args: str = ""):
        args = (args or "").strip()
        if not args or args.lower() in ("menu", "show", "status", "help"):
            await ctx.send(_rpc_menu(self._state))
            return
        sub, _, value = args.partition(" ")
        sub, value = sub.lower(), value.strip()
        if sub in ("apply", "start", "on"):
            await self._apply(ctx, "presence applied")
            return
        if sub == "clear":
            await self._clear(ctx)
            return
        if sub in ("cr", "crunchyroll"):
            await self._handle_cr(ctx, value)
            return
        if sub in ("quest", "metaquest", "mq"):
            await self._handle_quest(ctx, value)
            return
        if sub in ("playstation", "psn", "ps"):
            await self._handle_console(ctx, "playstation", value)
            return
        if sub in ("xbox", "xb"):
            await self._handle_console(ctx, "xbox", value)
            return
        if sub in ("steal", "copy"):
            if not value:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}rpc steal @user"))
                return
            user = await self._resolve_user(ctx, value)
            if user is None:
                await ui.send(ctx, ui.err("user not found — mention them or provide their ID"))
                return
            await self._steal_visible_activity(ctx, user)
            return
        if sub in ("name", "details", "state"):
            if not value:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}rpc {sub} <text>"))
                return
            self._state[sub] = value[:128]
            await self._apply(ctx, f"{sub} saved")
            return
        if sub in ("large", "limg", "largeimage", "small", "simg", "smallimage"):
            image = self._image_from_context(ctx, value)
            if not image:
                await ui.send(ctx, ui.err("attach an image/gif or pass an image URL"))
                return
            field = "large_image" if sub.startswith("l") or sub == "large" else "small_image"
            self._state[field] = image
            await self._apply(ctx, f"{field.replace('_', ' ')} saved")
            return
        if sub == "type":
            kind = value.lower().split(maxsplit=1)[0] if value else ""
            if kind not in rpc.TYPES:
                await ui.send(ctx, ui.err("type: playing, listening, spotify, watching, streaming, competing"))
                return
            self._state["type"] = kind
            if kind == "spotify":
                self._state["name"] = "∞"
            await self._apply(ctx, f"type set to {kind}")
            return
        if sub in ("url", "stream"):
            if not value.startswith(("https://", "http://")):
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}rpc url <https-url>"))
                return
            self._state["url"] = value[:512]
            self._state["type"] = "streaming"
            await self._apply(ctx, "stream URL saved")
            return
        if sub in ("btn1", "button1", "button", "btn2", "button2"):
            index = 1 if sub in ("btn2", "button2") else 0
            if not self._set_button(index, value):
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}rpc btn{index + 1} Label | https://url"))
                return
            await self._apply(ctx, f"button {index + 1} saved")
            return
        if sub in ("btnclear", "clearbuttons"):
            self._state["buttons"] = []
            await self._apply(ctx, "buttons cleared")
            return
        if sub == "timer":
            mode = value.lower()
            if mode in ("on", "freeze", "frozen"):
                self._state["timer_frozen"] = True
            elif mode in ("off", "live"):
                self._state["timer_frozen"] = False
                self._state["timer_start_ms"] = int(time.time() * 1000)
            elif mode.startswith("set "):
                seconds = _parse_timer_duration(mode[4:])
                if not seconds:
                    await ui.send(ctx, ui.err(f"usage: {ui.prefix()}rpc timer set 1000h (s/m/h/d/w)"))
                    return
                self._state["timer_frozen"] = False
                self._state["timer_start_ms"] = int(time.time() * 1000) - seconds * 1000
            elif mode in ("", "show", "status"):
                start = int(self._state.get("timer_start_ms") or 0)
                if self._state.get("timer_frozen") or not start:
                    await ui.send(ctx, ui.note("timer frozen / not running"))
                    return
                elapsed = int(time.time() - start / 1000)
                h, rem = divmod(elapsed, 3600)
                m, s = divmod(rem, 60)
                await ui.send(ctx, ui.ok(f"elapsed {h}h {m}m {s}s"))
                return
            else:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}rpc timer on/off/set/show"))
                return
            await self._apply(ctx, "timer updated")
            return
        await ui.send(ctx, ui.err(f"unknown RPC option - try {ui.prefix()}rpc"))

    def _templates(self):
        return store.load_json(store.DATA_DIR / "rpc_templates.json", {})

    @commands.command(name="rpcsave", description="Save current RPC setup as a template")
    async def rpcsave(self, ctx, *, name: str = ""):
        name = name.strip()[:64]
        if not name:
            await ui.send(ctx, ui.err(f"usage: {ui.prefix()}rpcsave <name>"))
            return
        templates = self._templates()
        templates[name] = copy.deepcopy(self._state)
        store.save_json(store.DATA_DIR / "rpc_templates.json", templates)
        preset = self._state.get("preset") or self._state.get("type")
        await ui.send(ctx, ui.ok(f"RPC template '{name}' saved ({preset})"), 5)

    @commands.command(name="rpcbank", description="List saved RPC templates")
    async def rpcbank(self, ctx):
        templates = self._templates()
        lines = [
            f"{name}: {state.get('name') or 'Custom Activity'}"
            f" [{state.get('preset') or state.get('type')}]"
            for name, state in templates.items()
        ]
        await ctx.send(ui.panel("RPC Bank", lines or ["no templates saved"]))

    @commands.command(name="rpcload", aliases=["loadrpctmpl", "applyrpctmpl"], description="Load and apply an RPC template")
    async def rpcload(self, ctx, *, name: str = ""):
        templates = self._templates()
        match = next((key for key in templates if key.lower() == name.lower()), None)
        if not match:
            await ui.send(ctx, ui.err("template not found"))
            return
        self._state = copy.deepcopy(templates[match])
        await self._apply(ctx, f"template '{match}' loaded")

    @commands.command(name="rpcbankdel", aliases=["delrpctmpl", "removerpctmpl"], description="Delete an RPC template")
    async def rpcbankdel(self, ctx, *, name: str = ""):
        templates = self._templates()
        match = next((key for key in templates if key.lower() == name.lower()), None)
        if not match:
            await ui.send(ctx, ui.err("template not found"))
            return
        del templates[match]
        store.save_json(store.DATA_DIR / "rpc_templates.json", templates)
        await ui.send(ctx, ui.ok(f"template '{match}' deleted"), 5)


def setup(bot):
    bot.add_cog(Rpc(bot))
