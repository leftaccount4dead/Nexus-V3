import asyncio
import json
import re

import aiohttp
import discord
from discord.ext import commands

from core import api, store, ui

EMOJI_RE = re.compile(
    r"<a?:(\w+):(\d+)>|["
    r"\U00010000-\U0010ffff"
    r"\U0001F600-\U0001F64F"
    r"\U0001F300-\U0001F5FF"
    r"\U0001F680-\U0001F6FF"
    r"\U00002700-\U000027BF"
    r"]+",
    re.UNICODE,
)


def _presence_status() -> str:
    """Dot for raw op-3 pushes: per-platform override first, else global."""
    try:
        from core.session_profiles import effective_status
        return effective_status()
    except Exception:
        return str(store.section("session").get("status", "online"))


class Misc(commands.Cog):
    category = "misc"

    def __init__(self, bot):
        self.bot = bot
        self.voice_channel = None
        self.voice_guild = None
        self.voice_muted = False
        self.voice_deafened = False
        self._voice_set_at = 0.0
        self._react_queue = None
        self._react_worker = None
        self._react_paused_until = 0.0
        self.lyrics_task = None
        self.lyrics_running = False
        self._lyrics_task = None
        self._lyrics_running = False
        self.bot.add_listener(self._on_message_react, "on_message")

    def _remember_voice(self, guild_id, channel_id):
        import time as _time
        self.voice_guild = guild_id
        self.voice_channel = channel_id
        self._voice_set_at = _time.monotonic()

    def _rx(self):
        return store.load_config()["reactions"]

    def _react_delay(self) -> float:
        try:
            delay = float(store.load_config().get("reactions", {}).get("delay", 1.0))
        except Exception:
            delay = 1.0
        return max(0.5, min(delay, 5.0))

    def _super_react_delay(self) -> float:
        """Super reacts run on their own, faster cadence.

        Burst-fire feel without the 429 storm: still paced, but ~0.3s
        apart instead of the normal 1s+ anti-limit gap. Discord still
        gets the final word via the 429 backoff in the worker loop.
        """
        try:
            delay = float(store.load_config().get("reactions", {}).get("super_delay", 0.3))
        except Exception:
            delay = 0.3
        return max(0.15, min(delay, 5.0))

    def _ensure_react_worker(self):
        task = getattr(self, "_react_worker", None)
        if task is None or task.done():
            self._react_worker = asyncio.create_task(self._react_worker_loop())

    def cog_unload(self):
        task = getattr(self, "_react_worker", None)
        if task is not None and not task.done():
            task.cancel()

    async def _react_worker_loop(self):
        """Serialize ALL reaction sends with pacing + 429 backoff.

        Hammering the reactions endpoint back-to-back is what earns limits.
        One job at a time, minimum gap + jitter, global-429 pauses everyone.
        """
        import random as _random
        import time as _time
        last_send = 0.0
        while True:
            try:
                job = await self._react_queue.get()
            except asyncio.CancelledError:
                raise
            try:
                paused = getattr(self, "_react_paused_until", 0.0) - _time.monotonic()
                if paused > 0:
                    await asyncio.sleep(paused)
                kind = job[0]
                if kind == "super":
                    # Super reacts get the fast cadence; normal reacts keep
                    # the conservative anti-limit pacing.
                    gap = self._super_react_delay() + _random.uniform(0, 0.15)
                else:
                    gap = self._react_delay() + _random.uniform(0, 0.5)
                wait = gap - (_time.monotonic() - last_send)
                if wait > 0:
                    await asyncio.sleep(wait)
                if kind == "super":
                    _, token, channel_id, message_id, emoji = job
                    for _ in range(2):
                        ok, status, body = await api.super_react(
                            token, channel_id, message_id, emoji)
                        last_send = _time.monotonic()
                        if ok:
                            break
                        if status == 429:
                            try:
                                retry = float((body or {}).get("retry_after", 2))
                            except Exception:
                                retry = 2.0
                            if (body or {}) .get("global"):
                                self._react_paused_until = _time.monotonic() + retry + 0.5
                            print(f"[SUPER] rate limited, retry in {retry:.1f}s")
                            await asyncio.sleep(retry + 0.3)
                            continue
                        print(f"[SUPER] failed {status} ch={channel_id} msg={message_id}"
                              f" emoji={emoji} body={str(body)[:150]}")
                        break
                else:
                    _, message, emoji = job
                    try:
                        await message.add_reaction(emoji)
                    except discord.HTTPException as exc:
                        if getattr(exc, "status", None) == 429:
                            await asyncio.sleep(2.5)
                    except Exception:
                        pass
                    last_send = _time.monotonic()
            except Exception:
                pass
            finally:
                try:
                    self._react_queue.task_done()
                except Exception:
                    pass

    def _enqueue_react(self, job) -> bool:
        """Queue a reaction job; drop it if the backlog is already huge."""
        self._ensure_react_worker()
        queue = getattr(self, "_react_queue", None)
        if queue is None:
            self._react_queue = queue = asyncio.Queue()
        if queue.qsize() > 30:
            print("[REACT] backlog full, dropping job (spam protection)")
            return False
        try:
            queue.put_nowait(job)
            return True
        except Exception:
            return False

    async def _burst_react(self, token, channel_id, message_id, emoji):
        """Kept for compatibility; routes through the paced queue."""
        self._enqueue_react(("super", token, channel_id, message_id, emoji))
        return True


    def _save_rx(self, data):
        cfg = store.load_config()
        cfg["reactions"] = data
        store.save_config(cfg)

    async def _on_message_react(self, message):
        if message.author.bot:
            return
        # NOTE: own messages are NOT skipped here on purpose — reacting
        # never emits a new message, so there's no loop risk, and it lets
        # self-targeted rules (and testing) actually fire. (Autoreply keeps
        # its own self-skip over in chatpack.)

        try:
            rx = self._rx()
            normal = rx["normal"]
            super_rx = rx["super"]
            if not (
                normal["cycles"]
                or normal["multiple"]
                or super_rx["cycles"]
                or super_rx["multiple"]
            ):
                return

            uid = str(message.author.id)
            if uid not in normal["cycles"] and uid not in normal["multiple"]:
                if uid not in super_rx["cycles"] and uid not in super_rx["multiple"]:
                    return

            changed = False
            if uid in normal["cycles"]:
                emojis, idx = normal["cycles"][uid]
                emoji = emojis[idx % len(emojis)]
                normal["cycles"][uid][1] = (idx + 1) % len(emojis)
                changed = True
                self._enqueue_react(("normal", message, emoji))
            if uid in normal["multiple"]:
                changed = True
                for emoji in normal["multiple"][uid][:20]:
                    self._enqueue_react(("normal", message, emoji))
            token = self.bot.http.token
            if uid in super_rx["cycles"]:
                emojis, idx = super_rx["cycles"][uid]
                emoji = emojis[idx % len(emojis)]
                super_rx["cycles"][uid][1] = (idx + 1) % len(emojis)
                changed = True
                self._enqueue_react(("super", token, message.channel.id, message.id, emoji))
            if uid in super_rx["multiple"]:
                changed = True
                for emoji in super_rx["multiple"][uid][:10]:
                    self._enqueue_react(("super", token, message.channel.id, message.id, emoji))
            if changed:
                self._save_rx(rx)
        except Exception:
            pass

    @commands.command(name="react", aliases=["r"], description="Cycle reactions on a user's messages")
    async def react(self, ctx, user: discord.User, *emojis):
        if not emojis:
            await ui.send(ctx, ui.err("need emojis"))
            return
        rx = self._rx()
        uid = str(user.id)
        rx["normal"]["cycles"][uid] = [list(emojis), 0]
        self._save_rx(rx)
        await ui.send(ctx, ui.ok(f"cycling reacts for {user.name}"))

    @commands.command(name="unreact", aliases=["ur"], description="Remove someone's reaction cycle")
    async def unreact(self, ctx, user: discord.User):
        rx = self._rx()
        uid = str(user.id)
        rx["normal"]["cycles"].pop(uid, None)
        self._save_rx(rx)
        await ui.send(ctx, ui.ok("react removed"))

    @commands.command(name="multireact", aliases=["mr"], description="React with many emojis on a user's messages")
    async def multireact(self, ctx, user: discord.User, *emojis):
        if not emojis:
            await ui.send(ctx, ui.err("need emojis"))
            return
        rx = self._rx()
        rx["normal"]["multiple"][str(user.id)] = list(emojis)[:20]
        self._save_rx(rx)
        await ui.send(ctx, ui.ok(f"multi react for {user.name}"))

    @commands.command(name="unmultireact", aliases=["umr"], description="Remove someone's multi-react")
    async def unmultireact(self, ctx, user: discord.User):
        rx = self._rx()
        rx["normal"]["multiple"].pop(str(user.id), None)
        self._save_rx(rx)
        await ui.send(ctx, ui.ok("multi react removed"))

    @commands.command(name="listreacts", aliases=["lr"], description="List reaction rules")
    async def listreacts(self, ctx):
        rx = self._rx()["normal"]
        lines = []
        for uid in set(list(rx["cycles"]) + list(rx["multiple"])):
            lines.append(f"{uid} cycle/mult")
        await ui.send(ctx, ui.panel("reacts", lines or ["none"]))

    @commands.command(name="sreact", aliases=["sr"], description="Cycle super reactions on a user's messages")
    async def sreact(self, ctx, user: discord.User, *emojis):
        if not emojis:
            await ui.send(ctx, ui.err("need emojis"))
            return
        rx = self._rx()
        rx["super"]["cycles"][str(user.id)] = [list(emojis), 0]
        self._save_rx(rx)
        await ui.send(ctx, ui.ok(f"super react cycle for {user.name}"))

    @commands.command(name="unsreact", aliases=["unsr"], description="Remove someone's super reaction cycle")
    async def unsreact(self, ctx, user: discord.User):
        rx = self._rx()
        rx["super"]["cycles"].pop(str(user.id), None)
        self._save_rx(rx)
        await ui.send(ctx, ui.ok("super react removed"))

    @commands.command(name="smreact", aliases=["smr"], description="Super-react with many emojis on a user")
    async def smreact(self, ctx, user: discord.User, *emojis):
        rx = self._rx()
        rx["super"]["multiple"][str(user.id)] = list(emojis)[:10]
        self._save_rx(rx)
        await ui.send(ctx, ui.ok("super multi react set"))

    @commands.command(name="unsmreact", aliases=["unsmr"], description="Remove someone's super multi-react")
    async def unsmreact(self, ctx, user: discord.User):
        rx = self._rx()
        rx["super"]["multiple"].pop(str(user.id), None)
        self._save_rx(rx)
        await ui.send(ctx, ui.ok("super multi removed"))

    @commands.command(name="listsuperreact", aliases=["lsr"], description="List super reaction rules")
    async def listsuperreact(self, ctx):
        rx = self._rx()["super"]
        lines = list(rx["cycles"].keys()) + list(rx["multiple"].keys())
        await ui.send(ctx, ui.panel("super reacts", lines or ["none"]))

    @commands.command(name="reactstop", aliases=["arstop"],
                      description="Stop ALL normal react rules for one user (or everyone)")
    async def reactstop(self, ctx, user: discord.User = None):
        rx = self._rx()
        if user is None:
            count = len(rx["normal"]["cycles"]) + len(rx["normal"]["multiple"])
            rx["normal"] = {"cycles": {}, "multiple": {}}
            self._save_rx(rx)
            await ui.send(ctx, ui.ok(f"cleared {count} normal react rule(s)"))
            return
        uid = str(user.id)
        had_cycle = rx["normal"]["cycles"].pop(uid, None) is not None
        had_multi = rx["normal"]["multiple"].pop(uid, None) is not None
        self._save_rx(rx)
        await ui.send(ctx, ui.ok(f"normal reacts for {user.name} stopped") if (had_cycle or had_multi)
                      else ui.note(f"no react rules for {user.name}"))

    @commands.command(name="sreactstop", aliases=["srstop"],
                      description="Stop ALL super react rules for one user (or everyone)")
    async def sreactstop(self, ctx, user: discord.User = None):
        rx = self._rx()
        if user is None:
            count = len(rx["super"]["cycles"]) + len(rx["super"]["multiple"])
            rx["super"] = {"cycles": {}, "multiple": {}}
            self._save_rx(rx)
            await ui.send(ctx, ui.ok(f"cleared {count} super react rule(s)"))
            return
        uid = str(user.id)
        had_cycle = rx["super"]["cycles"].pop(uid, None) is not None
        had_multi = rx["super"]["multiple"].pop(uid, None) is not None
        self._save_rx(rx)
        await ui.send(ctx, ui.ok(f"super reacts for {user.name} stopped") if (had_cycle or had_multi)
                      else ui.note(f"no super react rules for {user.name}"))

    @commands.command(name="reactmenu", aliases=["rxmenu"], description="Reaction command menu")
    async def reactmenu(self, ctx):
        await ui.send(ctx, ui.react_menu())

    @commands.command(name="reactdelay", aliases=["rxdelay"], description="Seconds between auto reacts (anti-limit pacing)")
    async def reactdelay(self, ctx, seconds: str = None, extra: str = None):
        # `!reactdelay super <0.15-5>` tunes the faster super-react cadence;
        # a plain number keeps tuning the normal-react pacing.
        if seconds is None:
            await ui.send(ctx, ui.note(
                f"react pacing: {self._react_delay():.1f}s normal · {self._super_react_delay():.2f}s super"
            ))
            return
        target = "delay"
        raw = seconds
        if seconds.strip().lower() in ("super", "sreact", "sr"):
            if extra is None:
                await ui.send(ctx, ui.note(f"super react pacing: {self._super_react_delay():.2f}s between sends"))
                return
            target, raw = "super_delay", extra
        try:
            value = float(raw)
        except ValueError:
            await ui.send(ctx, ui.err("usage: reactdelay <0.5-5> | reactdelay super <0.15-5>"))
            return
        if target == "super_delay":
            value = max(0.15, min(value, 5.0))
        else:
            value = max(0.5, min(value, 5.0))
        cfg = store.load_config()
        rx = cfg.get("reactions", {})
        rx[target] = value
        cfg["reactions"] = rx
        store.save_config(cfg)
        label = "super react" if target == "super_delay" else "react"
        await ui.send(ctx, ui.ok(f"{label} pacing set to {value:.2f}s"))

    def _parse_emoji(self, raw: str):
        m = re.match(r"<a?:(\w+):(\d+)>", raw)
        if m:
            return {"name": m.group(1), "id": m.group(2)}
        found = EMOJI_RE.findall(raw)
        if found:
            if isinstance(found[0], tuple):
                return {"name": found[0][0], "id": found[0][1]}
            return {"name": found[0]}
        return {}

    @commands.command(name="setstatus", aliases=["ss", "cstatus", "customstatus"], description="Set your custom status text and emoji")
    async def setstatus(self, ctx, *, args: str = ""):
        if not args:
            await ui.send(ctx, ui.note("setstatus <text> [emoji]"))
            return
        parts = args.split()
        emoji = {}
        if parts:
            e = self._parse_emoji(parts[-1])
            if e:
                emoji = e
                parts = parts[:-1]
        text = " ".join(parts).strip()
        ok, status, body = await api.set_custom_status(self.bot.http.token, text, emoji or None)
        if not ok:
            detail = ""
            try:
                detail = str(body.get("message", body))[:150]
            except Exception:
                detail = str(body)[:150]
            await ui.send(ctx, ui.err(f"HTTP {status} · {detail or 'failed'}"))
            return
        if self.bot.ws:
            act = {
                "type": 4,
                "name": "Custom Status",
                "state": text,
                "emoji": emoji or None,
            }
            acts = []
            try:
                from core import rpc as _rpc
                _st = _rpc.load_state()
                if _st.get("active") and (_st.get("name") or _st.get("details") or _st.get("state")):
                    acts.append(_rpc.build_activity(_st))
            except Exception:
                pass
            acts.append(act)
            await api.push_presence(
                self.bot.ws,
                acts,
                _presence_status(),
            )
        await ui.send(ctx, ui.ok(f"status set · {text[:80]}"))

    @commands.command(name="statusclear", aliases=["clearstatus", "csc", "ssc"], description="Clear your custom status")
    async def statusclear(self, ctx):
        ok, status, body = await api.clear_custom_status(self.bot.http.token)
        if not ok:
            await ui.send(ctx, ui.err(f"could not clear (HTTP {status})"))
            return
        if self.bot.ws:
            await api.push_presence(
                self.bot.ws,
                [],
                _presence_status(),
                game=None,
            )
        await ui.send(ctx, ui.ok("status cleared"))

    async def _voice_state(self, guild_id, channel_id, mute=False, deaf=False, video=False):
        if not self.bot.ws:
            print(f"[VC] No websocket connection available")
            return False

        # Ensure guild_id is a string
        guild_id_str = str(guild_id) if guild_id else None
        channel_id_str = str(channel_id) if channel_id else None

        payload = {
            "op": 4,
            "d": {
                "guild_id": guild_id_str,
                "channel_id": channel_id_str,
                "self_mute": bool(mute),
                "self_deaf": bool(deaf),
                "self_video": bool(video),
            },
        }

        try:
            # Send via websocket
            import json as json_module
            raw = json_module.dumps(payload)
            print(f"[VC] op4 send: {raw}")
            await self.bot.ws.send(raw)
            await asyncio.sleep(0.2)  # Give Discord time to process
            return True
        except Exception as e:
            print(f"[VC] Websocket error: {e}")
            return False

    def _own_voice(self, guild_id):
        """Current cached (channel_id, self_mute, self_deaf) for us, or Nones."""
        try:
            guild = self.bot.get_guild(int(guild_id))
            me = guild.get_member(self.bot.user.id) if guild else None
            vs = me.voice if me is not None else None
            if vs is None:
                return None, None, None
            ch = vs.channel
            return (ch.id if ch else None,
                    bool(getattr(vs, "self_mute", False)),
                    bool(getattr(vs, "self_deaf", False)))
        except Exception:
            return None, None, None

    async def _await_voice_confirm(self, guild_id, channel_id, mute=None, deaf=None, timeout=3.0):
        """Wait for Discord's VOICE_STATE_UPDATE echo of our request."""
        me_id = self.bot.user.id
        gid = int(guild_id)
        want_ch = None if channel_id is None else int(channel_id)

        def check(member, before, after):
            try:
                if member.id != me_id:
                    return False
                same_guild = member.guild.id == gid
                got_ch = None
                got_mute = got_deaf = None
                try:
                    got_ch = after.channel.id if after is not None and after.channel else None
                    got_mute = bool(after.self_mute)
                    got_deaf = bool(after.self_deaf)
                except Exception:
                    pass
                print(f"[VC] echo: guild_ok={same_guild} ch={got_ch} self_mute={got_mute} self_deaf={got_deaf}"
                      f" (want ch={want_ch} mute={mute} deaf={deaf})")
                if not same_guild:
                    return False
                if got_ch != want_ch:
                    return False
                if mute is not None and got_mute != bool(mute):
                    return False
                if deaf is not None and got_deaf != bool(deaf):
                    return False
                return True
            except Exception:
                return False

        try:
            await self.bot.wait_for("voice_state_update", check=check, timeout=timeout)
            print("[VC] confirm: MATCHED")
            return True
        except Exception as e:
            print(f"[VC] confirm: TIMEOUT ({type(e).__name__})")
            return False

    async def _voice_request(self, guild_id, channel_id, mute, deaf):
        """Send op4 and confirm Discord applied it; retry once on silence.

        Returns (sent, confirmed). Reply text must reflect `confirmed`,
        never just `sent` — an unacked op4 is exactly the fake "muted".
        """
        cur_ch, cur_mute, cur_deaf = self._own_voice(guild_id)
        want_ch = None if channel_id is None else int(channel_id)
        if cur_ch == want_ch and (mute is None or cur_mute == bool(mute)) \
                and (deaf is None or cur_deaf == bool(deaf)):
            return True, True

        # Arm the confirm waiter BEFORE the op4 goes out: Discord's
        # VOICE_STATE_UPDATE echo can land in well under 200ms, and a
        # waiter registered after the send misses it every time — which
        # used to guarantee a timeout on every join/mute.
        waiter = asyncio.ensure_future(
            self._await_voice_confirm(guild_id, channel_id, mute=mute, deaf=deaf))
        await asyncio.sleep(0)  # let wait_for register its listener
        sent = await self._voice_state(guild_id, channel_id, mute=bool(mute), deaf=bool(deaf))
        if not sent:
            waiter.cancel()
            return False, False
        if await waiter:
            return True, True

        # One retry: a mute racing a fresh join is dropped by Discord.
        waiter = asyncio.ensure_future(
            self._await_voice_confirm(guild_id, channel_id, mute=mute, deaf=deaf))
        await asyncio.sleep(0)
        sent = await self._voice_state(guild_id, channel_id, mute=bool(mute), deaf=bool(deaf))
        if not sent:
            waiter.cancel()
            return False, False
        if await waiter:
            return True, True

        # The echo may have raced us while Discord still applied the state;
        # the member cache is updated by the same gateway event, so trust it
        # before reporting an unconfirmed op4.
        cur_ch, cur_mute, cur_deaf = self._own_voice(guild_id)
        applied = (cur_ch == want_ch
                   and (mute is None or cur_mute == bool(mute))
                   and (deaf is None or cur_deaf == bool(deaf)))
        return True, applied

    def _resolve_voice(self, ctx):
        """Return (guild_id, channel_id) for the account's live voice session.

        Priority: the echo-confirmed channel from our own join/commands
        (fresh <5min) beats the member voice cache — the cache was proven
        stale (mute op4 went to a ghost channel while joined elsewhere).
        Falls back to live cache (phone-joined case), then old stored value.
        """
        import time as _time
        gid = ctx.guild.id if ctx.guild else None
        now = _time.monotonic()

        def _stored_ok():
            if not self.voice_channel:
                return False
            if gid is not None and str(self.voice_guild) != str(gid):
                return False
            if self.bot.get_channel(int(self.voice_channel)) is None:
                return False
            return True

        if _stored_ok() and now - self._voice_set_at < 300:
            return self.voice_guild, self.voice_channel
        if gid is not None:
            try:
                me = ctx.guild.get_member(self.bot.user.id)
                vs = me.voice if me is not None else None
                ch = vs.channel if vs is not None else None
                if ch is not None:
                    return gid, ch.id
            except Exception:
                pass
        if _stored_ok():
            return self.voice_guild, self.voice_channel
        return None, None

    @commands.group(name="vc", aliases=["voicechat"], invoke_without_command=True, description="Voice channel controls")
    async def vc(self, ctx):
        lines = [
            f"{ui.M}◉ VOICE CHAT{ui.R}",
            f"{ui.G}├─ join{ui.R}      join voice channel",
            f"{ui.G}├─ leave{ui.R}     leave voice",
            f"{ui.G}├─ mute{ui.R}      mute audio",
            f"{ui.G}├─ unmute{ui.R}    unmute audio",
            f"{ui.G}├─ deafen{ui.R}    deafen audio",
            f"{ui.G}├─ undeafen{ui.R}  undeafen",
            f"{ui.G}└─ status{ui.R}    show voice status",
        ]
        await ui.send(ctx, ui.panel("voice", lines))

    @vc.command(name="join", description="Join a voice channel by id")
    async def vc_join(self, ctx, channel_id: int):
        try:
            ch = self.bot.get_channel(channel_id)
            if not ch:
                ch = await self.bot.fetch_channel(channel_id)
            if not ch:
                await ui.send(ctx, ui.err("channel not found"))
                return
            
            guild_id = ch.guild.id if hasattr(ch, "guild") and ch.guild else None
            if not guild_id:
                await ui.send(ctx, ui.err("not a guild channel"))
                return
            
            print(f"[VC] Joining channel {channel_id} in guild {guild_id}")
            _, confirmed = await self._voice_request(guild_id, channel_id, False, False)

            if confirmed:
                self._remember_voice(guild_id, channel_id)
                self.voice_muted = False
                self.voice_deafened = False
                await ui.send(ctx, ui.ok(f"joined voice channel {channel_id}"))
            else:
                await ui.send(ctx, ui.err("join not confirmed by Discord - try again"))
        except Exception as e:
            print(f"[VC] Join error: {e}")
            await ui.send(ctx, ui.err(f"error: {str(e)[:100]}"))

    @vc.command(name="leave", description="Leave the voice channel")
    async def vc_leave(self, ctx):
        try:
            guild_id, _ = self._resolve_voice(ctx)
            if not guild_id:
                await ui.send(ctx, ui.err("not in a voice channel"))
                return

            print(f"[VC] Leaving voice in guild {guild_id}")
            _, confirmed = await self._voice_request(guild_id, None, False, False)

            self.voice_channel = None
            self.voice_guild = None
            self.voice_muted = False
            self.voice_deafened = False

            await ui.send(ctx, ui.ok("left voice") if confirmed else ui.warn("left voice (unconfirmed)"))
        except Exception as e:
            print(f"[VC] Leave error: {e}")
            await ui.send(ctx, ui.err(f"error: {str(e)[:100]}"))

    @vc.command(name="mute", description="Mute yourself in voice")
    async def vc_mute(self, ctx):
        try:
            guild_id, channel_id = self._resolve_voice(ctx)
            if not guild_id:
                await ui.send(ctx, ui.err("not in a voice channel"))
                return

            print(f"[VC] Muting in {guild_id}")
            _, confirmed = await self._voice_request(guild_id, channel_id, True, self.voice_deafened)
            if confirmed:
                self._remember_voice(guild_id, channel_id)
                self.voice_muted = True
            await ui.send(ctx, ui.ok("muted") if confirmed else ui.err("mute not confirmed by Discord - try again"))
        except Exception as e:
            print(f"[VC] Mute error: {e}")
            await ui.send(ctx, ui.err(f"error: {str(e)[:100]}"))

    @vc.command(name="unmute", description="Unmute yourself in voice")
    async def vc_unmute(self, ctx):
        try:
            guild_id, channel_id = self._resolve_voice(ctx)
            if not guild_id:
                await ui.send(ctx, ui.err("not in a voice channel"))
                return

            print(f"[VC] Unmuting in {guild_id}")
            _, confirmed = await self._voice_request(guild_id, channel_id, False, self.voice_deafened)
            if confirmed:
                self._remember_voice(guild_id, channel_id)
                self.voice_muted = False
            await ui.send(ctx, ui.ok("unmuted") if confirmed else ui.err("unmute not confirmed by Discord - try again"))
        except Exception as e:
            print(f"[VC] Unmute error: {e}")
            await ui.send(ctx, ui.err(f"error: {str(e)[:100]}"))

    @vc.command(name="deafen", description="Deafen yourself in voice")
    async def vc_deafen(self, ctx):
        try:
            guild_id, channel_id = self._resolve_voice(ctx)
            if not guild_id:
                await ui.send(ctx, ui.err("not in a voice channel"))
                return

            print(f"[VC] Deafening in {guild_id}")
            _, confirmed = await self._voice_request(guild_id, channel_id, self.voice_muted, True)
            if confirmed:
                self._remember_voice(guild_id, channel_id)
                self.voice_deafened = True
            await ui.send(ctx, ui.ok("deafened") if confirmed else ui.err("deafen not confirmed by Discord - try again"))
        except Exception as e:
            print(f"[VC] Deafen error: {e}")
            await ui.send(ctx, ui.err(f"error: {str(e)[:100]}"))

    @vc.command(name="undeafen", description="Undeafen yourself in voice")
    async def vc_undeafen(self, ctx):
        try:
            guild_id, channel_id = self._resolve_voice(ctx)
            if not guild_id:
                await ui.send(ctx, ui.err("not in a voice channel"))
                return

            print(f"[VC] Undeafening in {guild_id}")
            _, confirmed = await self._voice_request(guild_id, channel_id, self.voice_muted, False)
            if confirmed:
                self._remember_voice(guild_id, channel_id)
                self.voice_deafened = False
            await ui.send(ctx, ui.ok("undeafened") if confirmed else ui.err("undeafen not confirmed by Discord - try again"))
        except Exception as e:
            print(f"[VC] Undeafen error: {e}")
            await ui.send(ctx, ui.err(f"error: {str(e)[:100]}"))

    @vc.command(name="status", description="Show voice connection state")
    async def vc_status(self, ctx):
        lines = [
            f"{ui.G}◉ VOICE STATUS{ui.R}",
            f"{ui.M}├─ guild{ui.R}      {self.voice_guild or 'unknown'}",
            f"{ui.M}├─ channel{ui.R}    {self.voice_channel or 'not connected'}",
            f"{ui.M}├─ muted{ui.R}      {self.voice_muted}",
            f"{ui.M}└─ deafened{ui.R}   {self.voice_deafened}",
        ]
        await ui.send(ctx, ui.panel("vc status", lines))

    @vc.command(name="kick", aliases=["k"], description="Disconnect a member from voice (needs Move Members)")
    async def vc_kick(self, ctx, member: discord.Member = None):
        """Ported from zipp plugins/misc/voice.py vc kick."""
        if member is None:
            await ui.send(ctx, ui.err("vc kick <@user>"))
            return
        if not ctx.guild:
            await ui.send(ctx, ui.err("server only"))
            return
        if not ctx.author.guild_permissions.move_members:
            await ui.send(ctx, ui.err("need Move Members"))
            return
        if not getattr(member, "voice", None):
            await ui.send(ctx, ui.warn(f"{member.name} is not in voice"))
            return
        try:
            await member.move_to(None)
            await ui.send(ctx, ui.ok(f"kicked {member.name} from voice"))
        except Exception as exc:
            await ui.send(ctx, ui.err(str(exc)[:100]))

    @vc.command(name="cam", aliases=["c", "video"], description="Toggle camera in your voice session")
    async def vc_cam(self, ctx):
        guild_id, channel_id = self._resolve_voice(ctx)
        if not guild_id:
            await ui.send(ctx, ui.err("not in a voice channel"))
            return
        video = not getattr(self, "_voice_video", False)
        ok = await self._voice_state(
            guild_id, channel_id, mute=self.voice_muted,
            deaf=self.voice_deafened, video=video,
        )
        if ok:
            self._voice_video = video
            self._remember_voice(guild_id, channel_id)
            await ui.send(ctx, ui.ok(f"camera {'on' if video else 'off'}"))
        else:
            await ui.send(ctx, ui.err("camera toggle not confirmed — try again"))

    @vc.command(name="uncam", aliases=["uc", "camoff"], description="Turn camera off")
    async def vc_uncam(self, ctx):
        guild_id, channel_id = self._resolve_voice(ctx)
        if not guild_id:
            await ui.send(ctx, ui.err("not in a voice channel"))
            return
        ok = await self._voice_state(
            guild_id, channel_id, mute=self.voice_muted,
            deaf=self.voice_deafened, video=False,
        )
        if ok:
            self._voice_video = False
            await ui.send(ctx, ui.ok("camera off"))
        else:
            await ui.send(ctx, ui.err("not confirmed — try again"))

    @vc.command(name="screenshare", aliases=["ss", "stream"], description="Toggle screenshare flag on your voice session")
    async def vc_screenshare(self, ctx):
        """Client-level stream flag via op4. Real video bytes need a voice
        client; this toggles the self-stream state like zipp's set_stream."""
        guild_id, channel_id = self._resolve_voice(ctx)
        if not guild_id:
            await ui.send(ctx, ui.err("not in a voice channel"))
            return
        streaming = not getattr(self, "_voice_stream", False)
        payload = {
            "op": 4,
            "d": {
                "guild_id": str(guild_id),
                "channel_id": str(channel_id),
                "self_mute": bool(self.voice_muted),
                "self_deaf": bool(self.voice_deafened),
                "self_video": bool(getattr(self, "_voice_video", False)),
                "self_stream": bool(streaming),
            },
        }
        try:
            import json as _json

            await self.bot.ws.send(_json.dumps(payload))
            self._voice_stream = streaming
            self._remember_voice(guild_id, channel_id)
            await ui.send(ctx, ui.ok(f"screenshare {'started' if streaming else 'stopped'}"))
        except Exception as exc:
            await ui.send(ctx, ui.err(str(exc)[:100]))

    @vc.command(name="unscreenshare", aliases=["uss", "stopstream"], description="Clear screenshare flag")
    async def vc_unscreenshare(self, ctx):
        guild_id, channel_id = self._resolve_voice(ctx)
        if not guild_id:
            await ui.send(ctx, ui.err("not in a voice channel"))
            return
        payload = {
            "op": 4,
            "d": {
                "guild_id": str(guild_id),
                "channel_id": str(channel_id),
                "self_mute": bool(self.voice_muted),
                "self_deaf": bool(self.voice_deafened),
                "self_video": bool(getattr(self, "_voice_video", False)),
                "self_stream": False,
            },
        }
        try:
            import json as _json

            await self.bot.ws.send(_json.dumps(payload))
            self._voice_stream = False
            await ui.send(ctx, ui.ok("screenshare stopped"))
        except Exception as exc:
            await ui.send(ctx, ui.err(str(exc)[:100]))

    # -- typing ghost ---------------------------------------------------

    async def _typing_loop(self, channel):
        try:
            while True:
                try:
                    await channel.trigger_typing()
                except Exception:
                    pass
                await asyncio.sleep(8)
        except asyncio.CancelledError:
            raise

    @commands.command(name="typing", aliases=["ghosttype"])
    async def typing(self, ctx, target: str = None, mode: str = None):
        """Infinite typing indicator. typing on | typing off | typing #channel on"""
        if not hasattr(self, "_typing_tasks"):
            self._typing_tasks = {}
        if target is None or target.lower() in ("status", "list"):
            chans = [f"<#{cid}>" for cid in self._typing_tasks]
            await ui.send(ctx, ui.panel("typing ghost", chans or ["none active"]))
            return
        channel = ctx.channel
        state = (mode or "").lower()
        if target.lower() in ("on", "off") and mode is None:
            state, target = target.lower(), None
        if target is not None and target not in ("on", "off"):
            channel = None
            try:
                cid = int(re.sub(r"\D", "", target))
                channel = self.bot.get_channel(cid)
            except Exception:
                pass
            if channel is None:
                await ui.send(ctx, ui.err("usage: typing [#channel] on|off"))
                return
        if state == "on":
            if len(self._typing_tasks) >= 5 and channel.id not in self._typing_tasks:
                await ui.send(ctx, ui.err("max 5 typing ghosts"))
                return
            old = self._typing_tasks.pop(channel.id, None)
            if old and not old.done():
                old.cancel()
            self._typing_tasks[channel.id] = asyncio.create_task(self._typing_loop(channel))
            await ui.send(ctx, ui.ok(f"typing ghost on in <#{channel.id}>"))
        elif state == "off":
            if target is None:
                for task in self._typing_tasks.values():
                    task.cancel()
                self._typing_tasks.clear()
                await ui.send(ctx, ui.ok("all typing ghosts off"))
            else:
                task = self._typing_tasks.pop(channel.id, None)
                if task and not task.done():
                    task.cancel()
                await ui.send(ctx, ui.ok(f"typing ghost off in <#{channel.id}>"))
        else:
            await ui.send(ctx, ui.err("usage: typing [#channel] on|off"))

    # -- polls ----------------------------------------------------------

    _POLL_EMOJI = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]

    @commands.command(name="poll", aliases=["vote"])
    async def poll(self, ctx, *, args: str = ""):
        """poll question | opt1 | opt2 | opt3 (2-10 options)."""
        parts = [p.strip() for p in args.split("|") if p.strip()]
        if len(parts) < 3 or len(parts) > 11:
            await ui.send(ctx, ui.err('usage: poll question | opt1 | opt2 ... (2-10 options)'))
            return
        question, opts = parts[0], parts[1:]
        lines = [f"**{question}**"] + [f"{e} {o}" for e, o in zip(self._POLL_EMOJI, opts)]
        try:
            msg = await ctx.send("\n".join(lines))
        except Exception:
            await ui.send(ctx, ui.err("couldn't post poll"))
            return
        for emoji in self._POLL_EMOJI[:len(opts)]:
            try:
                await msg.add_reaction(emoji)
            except Exception:
                pass
        try:
            polls = store.load_json(store.DATA_DIR / "polls.json", {})
            polls[str(msg.id)] = {"question": question[:200], "opts": opts,
                                  "channel_id": ctx.channel.id, "emojis": self._POLL_EMOJI[:len(opts)]}
            store.save_json(store.DATA_DIR / "polls.json", polls)
        except Exception:
            pass
        try:
            await ctx.message.delete()
        except Exception:
            pass

    @commands.command(name="tally", aliases=["polltally"])
    async def tally(self, ctx):
        """Count votes on a poll (reply to it, or uses the latest one here)."""
        msg = None
        try:
            ref = ctx.message.reference
            if ref is not None:
                msg = ref.resolved if isinstance(ref.resolved, discord.Message) else None
                if msg is None:
                    msg = await ctx.channel.fetch_message(ref.message_id)
        except Exception:
            pass
        if msg is None:
            try:
                polls = store.load_json(store.DATA_DIR / "polls.json", {})
                ids = [int(mid) for mid, p in polls.items() if p.get("channel_id") == ctx.channel.id]
                if ids:
                    msg = await ctx.channel.fetch_message(max(ids))
            except Exception:
                pass
        if msg is None:
            await ui.send(ctx, ui.err("reply to a poll or run a poll here first"))
            return
        counts = []
        for reaction in getattr(msg, "reactions", []) or []:
            try:
                users = [u async for u in reaction.users(limit=None)]
                counts.append((str(reaction.emoji), max(0, len(users) - 1)))
            except Exception:
                pass
        total = sum(c for _, c in counts) or 1
        lines = [f"{e} {c} votes ({c * 100 // total}%)" for e, c in counts] or ["no votes yet"]
        await ui.send(ctx, ui.panel("poll tally", lines), 15)

    @commands.group(name="lyricsync", aliases=["ls", "lyrics"], invoke_without_command=True, description="Lyric-sync status menu")
    async def lyricsync(self, ctx):
        lines = [
            f"{ui.C}◉ LYRICSYNC{ui.R}",
            f"{ui.M}├─ start{ui.R}   start lyric sync",
            f"{ui.M}├─ stop{ui.R}    stop sync",
            f"{ui.M}└─ status{ui.R}  check status",
        ]
        await ui.send(ctx, ui.panel("lyricsync", lines))

    @lyricsync.command(name="start", description="Loop a lyric line as your custom status")
    async def lyrics_start(self, ctx, *, line: str):
        if self._lyrics_task and not self._lyrics_task.done():
            self._lyrics_running = False
            self._lyrics_task.cancel()
        self._lyrics_running = True

        async def loop():
            while self._lyrics_running:
                await api.set_custom_status(self.bot.http.token, line[:128])
                await asyncio.sleep(8)

        self._lyrics_task = asyncio.create_task(loop())
        await ui.send(ctx, ui.ok("lyricsync running"))

    @lyricsync.command(name="stop", description="Stop lyric sync")
    async def lyrics_stop(self, ctx):
        self._lyrics_running = False
        if self._lyrics_task:
            self._lyrics_task.cancel()
        await ui.send(ctx, ui.ok("lyricsync stopped"))

    @lyricsync.command(name="status", description="Show lyric sync state")
    async def lyrics_status(self, ctx):
        state = "on" if self._lyrics_running else "off"
        await ui.send(ctx, ui.note(f"lyricsync {state}"))

    def _get_birthdays(self):
        return store.section("birthdays") or {}

    def _save_birthdays(self, data):
        store.update_section("birthdays", data)

    @commands.command(name="birthdayannounce", aliases=["bday", "addbirthday"])
    async def birthdayannounce(self, ctx, user: discord.User, *, date: str):
        """Add a birthday to track (MM/DD or MM-DD format)"""
        try:
            from datetime import datetime as dt
            if "/" in date:
                month, day = date.split("/")
            elif "-" in date:
                month, day = date.split("-")
            else:
                await ui.send(ctx, ui.err("use MM/DD or MM-DD format"))
                return
            month, day = int(month), int(day)
            if not (1 <= month <= 12 and 1 <= day <= 31):
                await ui.send(ctx, ui.err("invalid month/day"))
                return
            birthdays = self._get_birthdays()
            birthdays[str(user.id)] = {
                "name": user.name,
                "month": month,
                "day": day,
                "added_at": dt.utcnow().isoformat(),
            }
            self._save_birthdays(birthdays)
            await ui.send(ctx, ui.ok(f"birthday set for {user.name} · {month}/{day}"))
        except Exception as e:
            await ui.send(ctx, ui.err(f"error: {str(e)}"))

    @commands.command(name="bdaylist", aliases=["birthdaylist"], description="List tracked birthdays")
    async def bdaylist(self, ctx):
        birthdays = self._get_birthdays()
        if not birthdays:
            await ui.send(ctx, ui.note("no birthdays tracked"))
            return
        lines = [f"{data['name']} · {data['month']}/{data['day']}" for data in birthdays.values()]
        await ui.send(ctx, ui.panel("birthdays", lines), 10)

    @commands.command(name="bdayremove", aliases=["removebday"], description="Stop tracking someone's birthday")
    async def bdayremove(self, ctx, user: discord.User):
        birthdays = self._get_birthdays()
        if str(user.id) in birthdays:
            del birthdays[str(user.id)]
            self._save_birthdays(birthdays)
            await ui.send(ctx, ui.ok("birthday removed"))
        else:
            await ui.send(ctx, ui.warn("not tracked"))


def setup(bot):
    bot.add_cog(Misc(bot))
