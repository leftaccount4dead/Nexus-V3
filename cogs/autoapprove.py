"""!autoapprove — interview flow for joining your guild.

Every interval, queued join requests (GET /guilds/<id>/requests) are
picked up and each new user gets an **interview chat** — the flow your
reference tooling used (verified against the Application GCs on this
account): a named single-recipient group DM

    "<applicant>'s <guild name> Application"

is opened via POST /users/@me/channels {"recipients": [uid], "name": ...}
and the interview text goes there — by default:

    Hey @user! To get approved, please send me a friend request.
    Once I accept it, you'll be let in automatically!

(Discord only honours the name when no DM exists with them yet — if one
does it hands back that DM and the interview lands there instead.)

The loop then waits for their friend request, auto-accepts it
(PUT /users/@me/relationships/<id> type 1), approves their join request
(PATCH /guilds/<id>/requests/<rid> {"action": "APPROVED"} — the thing
that actually lets them into the guild) and sends the welcome text into
the same chat:

    Welcome @user! You've been approved. Make sure to invite your friends! 🎉

Applicants with "no mutual guilds" privacy (HTTP 50278/50007) can't be
messaged until friendship exists — they're held as undelivered and the
send is retried each pass; as soon as their friend request arrives they
are accepted and approved like everyone else.

Both texts are customizable (!autoapprove text/welcome <text|reset>),
variables: {user} {mention} {count} — the literal @user in the defaults
becomes a real ping. Interview state persists in
data/autoapprove.json so a restart never re-interviews anyone.

Config lives in data/config.json → "autoapprove".
"""

import asyncio
import json
import time
from datetime import datetime, timezone

from discord.ext import commands

from core import api, store, ui

DEFAULTS = {
    "enabled": False,
    "guild_id": None,
    "interval": 60,
    "friend_mode": False,
    "listen_mode": True,
    "listen_count": 2,
    "amount": 10,
    "interview": None,   # None → DEFAULT_INTERVIEW
    "welcome": None,     # None → DEFAULT_WELCOME
    "approved": 0,
}

DEFAULT_INTERVIEW = ("Hey @user! To get approved, please send me a friend "
                     "request. Once I accept it, you'll be let in "
                     "automatically!")
DEFAULT_WELCOME = ("Welcome @user! You've been approved. Make sure to "
                   "invite your friends! \U0001F389")

REL_FRIEND = 1
REL_INCOMING = 3
REL_OUTGOING = 4

_ON_OFF = {"on": True, "off": False}


def _cfg() -> dict:
    block = store.section("autoapprove") or {}
    merged = dict(DEFAULTS)
    merged.update(block)
    return merged


def _as_int(value, fallback):
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _fmt_interval(seconds) -> str:
    seconds = _as_int(seconds, 60)
    if seconds >= 60 and seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def _fmt(text: str, user_id, username, count) -> str:
    return (str(text).replace("@user", f"<@{user_id}>")
                    .replace("{mention}", f"<@{user_id}>")
                    .replace("{user}", str(username))
                    .replace("{count}", str(count)))


def _state_path():
    return store.DATA_DIR / "autoapprove.json"


def _load_state() -> dict:
    try:
        state = store.load_json(_state_path(), {"interviewed": {}})
    except Exception:
        state = {}
    if not isinstance(state, dict):
        state = {}
    if not isinstance(state.get("interviewed"), dict):
        state["interviewed"] = {}
    return state


def _save_state(state: dict) -> None:
    try:
        store.save_json(_state_path(), state)
    except Exception:
        pass


def autoapprove_menu(cfg: dict, guild_name: str = None,
                     interviewed: int = 0) -> str:
    """Status card for !autoapprove (house boxed-menu style)."""
    gid = cfg.get("guild_id")
    rows = [
        ("active", "on" if cfg["enabled"] else "off"),
        ("guild", f"{guild_name or '(unknown)'} · {gid}" if gid else "(none)"),
        ("interval", _fmt_interval(cfg["interval"])),
        ("friend mode", "on" if cfg["friend_mode"] else "off"),
        ("listen mode", "on" if cfg["listen_mode"] else "off"),
        ("listen count", f"{_as_int(cfg['listen_count'], 2)}s"),
        ("amount", str(cfg["amount"])),
        ("interview", (cfg["interview"][:28] + "…")
         if cfg.get("interview") else "(default)"),
        ("welcome text", (cfg["welcome"][:28] + "…")
         if cfg.get("welcome") else "(default)"),
        ("variables", "{user} {mention} {count}"),
        ("interviewed", str(interviewed)),
    ]
    footer = [
        "autoapprove <guild_id> [interval_seconds]",
        "autoapprove start <guild_id> [interval_seconds]",
        "autoapprove stop",
        "autoapprove remove [guild_id]",
        "autoapprove friend [on/off]",
        "autoapprove listen [on/off] [count]",
        "autoapprove amount <count>",
        "autoapprove text <text|reset>",
        "autoapprove welcome <text|reset>",
    ]
    return ui.boxed_menu("autoapprove", rows, footer, color=ui.M)


class AutoApprove(commands.Cog):
    category = "user"

    def __init__(self, bot):
        self.bot = bot
        self._task = None
        self._listen_throttle = 0.0
        self._listen_job = None

    # --- background loop --------------------------------------------
    def cog_unload(self):
        for task in (self._task, self._listen_job):
            if task is not None and not task.done():
                task.cancel()

    def _ensure_task(self):
        try:
            loop = self.bot.loop
        except Exception:
            return  # before login (tests / early load) — on_ready starts it
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._loop())

    @commands.Cog.listener()
    async def on_ready(self):
        # cogs load before bot.run() starts the event loop
        if _cfg()["enabled"]:
            self._ensure_task()

    async def _loop(self):
        while True:
            try:
                cfg = _cfg()
                if cfg["enabled"] and cfg["guild_id"]:
                    await self._run_pass()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[autoapprove] pass failed: {exc}")
            await asyncio.sleep(max(10, _as_int(_cfg()["interval"], 60)))

    # --- Discord calls ----------------------------------------------
    def _gc_name(self, username) -> str:
        """Reference naming: "<applicant>'s <guild> Application"."""
        cfg = _cfg()
        gid = _as_int(cfg.get("guild_id"), 0)
        guild = self.bot.get_guild(gid) if gid else None
        base = guild.name if guild else "server"
        return f"{username}'s {base} Application"

    async def _open_channel(self, user_id, username, token):
        """Interview chat → (id|None, is_gc, last_http_status).

        A named single-recipient create makes a real group DM (type 3)
        when no DM exists with them yet; if a DM already exists Discord
        dedupes and returns it (type 1) — the interview goes there.
        """
        code, body = await api.request(
            "POST", "/users/@me/channels", token,
            data=json.dumps({"recipients": [str(user_id)],
                             "name": self._gc_name(username)}))
        if code in (200, 201) and isinstance(body, dict) and body.get("id"):
            return str(body["id"]), body.get("type") == 3, code
        last = code
        # second chance: plain DM create (privacy-blocked users usually
        # still have a creatable DM channel — only sending gets refused)
        code, body = await api.request(
            "POST", "/users/@me/channels", token,
            data=json.dumps({"recipient_id": str(user_id)}))
        if code in (200, 201) and isinstance(body, dict) and body.get("id"):
            return str(body["id"]), False, code
        return None, False, code or last

    async def _send(self, channel_id, text: str, token) -> int:
        """Send → HTTP status (200/201 = delivered)."""
        code, _ = await api.request(
            "POST", f"/channels/{channel_id}/messages", token,
            data=json.dumps({"content": text[:1800]}))
        return code

    async def _accept_fr(self, user_id, token) -> bool:
        code, body = await api.request(
            "PUT", f"/users/@me/relationships/{user_id}", token,
            data=json.dumps({"type": 1}))
        if code in (200, 201, 204):
            return True
        if isinstance(body, dict) and "captcha_key" in body:
            print("[autoapprove] Discord demands hcaptcha to accept "
                  "friend requests — accept one in the Discord client "
                  "to unlock")
        return False

    async def _friend_request(self, user_id, token):
        """Outgoing FR (PUT type 4) → (ok, note). Discord captcha-gates
        these from API traffic; a captcha answer is terminal, not retry.
        """
        code, body = await api.request(
            "PUT", f"/users/@me/relationships/{user_id}", token,
            data=json.dumps({"type": REL_OUTGOING}))
        if code in (200, 201, 204):
            return True, ""
        if isinstance(body, dict) and "captcha_key" in body:
            return False, ("hcaptcha required — send one friend request "
                           "in the Discord client to unlock API FRs")
        return False, f"HTTP {code}"

    async def _approve(self, guild_id, request_id, token) -> bool:
        # PATCH /guilds/<id>/requests/<rid> {"action": "APPROVED"} — the
        # route the client itself uses (POST/PUT on it are 405s).
        code, _ = await api.request(
            "PATCH",
            f"/guilds/{guild_id}/requests/{request_id}",
            token, data=json.dumps({"action": "APPROVED"}))
        return code in (200, 201, 204)

    # --- one interview sweep -----------------------------------------
    async def _run_pass(self, limit: int = None):
        """Interview newcomers, accept their FRs, approve, welcome.

        Returns how many users were approved this pass.
        """
        cfg = _cfg()
        guild_id = _as_int(cfg["guild_id"], 0)
        if not (cfg["enabled"] and guild_id):
            return 0
        amount = max(1, min(_as_int(cfg["amount"], 10), 100))
        if limit:
            amount = min(amount, max(1, limit))
        token = self.bot.http.token

        # 1 — queued join requests, normalized to user_id → info.
        # Real shape: {"total": n, "guild_join_requests": [flat objects
        # with id / user_id / application_status / user]}.
        status, body = await api.request(
            "GET",
            f"/guilds/{guild_id}/requests?limit={amount}&offset=0",
            token)
        if status != 200 or not isinstance(body, dict):
            print(f"[autoapprove] join requests HTTP {status}: "
                  f"{str(body)[:120]}")
            return 0
        pending = {}
        for item in (body.get("guild_join_requests") or [])[:amount]:
            if not isinstance(item, dict):
                continue
            if item.get("application_status") not in (None, "SUBMITTED"):
                continue  # already reviewed elsewhere
            uid = _as_int(item.get("user_id"), 0)
            request_id = item.get("id")
            if not (uid and request_id):
                continue
            user = item.get("user") if isinstance(item.get("user"), dict) else {}
            pending[str(uid)] = {
                "request_id": request_id,
                "username": user.get("username") or str(uid),
                "display": user.get("global_name") or user.get("username")
                           or str(uid),
                "discriminator": user.get("discriminator") or "0",
            }

        state = _load_state()
        interviewed = state["interviewed"]
        if not pending and not interviewed:
            return 0

        # 2 — who already friended us / we friended
        friends, incoming = set(), set()
        r_status, r_body = await api.request(
            "GET", "/users/@me/relationships", token)
        if r_status == 200 and isinstance(r_body, list):
            for rel in r_body:
                if not isinstance(rel, dict):
                    continue
                rel_uid = _as_int((rel.get("user") or {}).get("id"), 0)
                if not rel_uid:
                    continue
                if rel.get("type") == REL_FRIEND:
                    friends.add(str(rel_uid))
                elif rel.get("type") == REL_INCOMING:
                    incoming.add(str(rel_uid))

        total = _as_int(cfg.get("approved"), 0)
        changed = False
        done = 0
        interview_text = cfg.get("interview") or DEFAULT_INTERVIEW
        # 400 = "cannot send messages to this user" (their GC/DM privacy),
        # 403 = 50278 "no mutual guilds" — both mean: unreachable until
        # they friend us; the send is retried each pass until then.
        BLOCKED = (400, 403)

        async def _try_fr(uid, meta):
            """friend_mode: one FR attempt per user (captcha = terminal)."""
            ok, note = await self._friend_request(_as_int(uid, 0), token)
            meta["fr_tried"] = True
            meta["fr_sent"] = ok
            nonlocal changed
            changed = True
            if not ok:
                print(f"[autoapprove] friend request to {uid} failed: "
                      f"{note}")

        async def _finish(uid, info, meta):
            """Friendship in hand → accept, approve, welcome, un-interview."""
            nonlocal changed, done, total
            if uid in incoming and not await self._accept_fr(uid, token):
                return  # retried next pass
            if not await self._approve(guild_id, info["request_id"], token):
                print(f"[autoapprove] approve failed for {uid} — "
                      f"retrying next pass")
                return
            done += 1
            total += 1
            if uid in interviewed:
                interviewed.pop(uid, None)
                changed = True
            channel = (meta or {}).get("channel")
            if not channel:
                channel, _, _ = await self._open_channel(
                    uid, info.get("display") or info["username"], token)
            welcome = cfg.get("welcome") or DEFAULT_WELCOME
            if channel:
                w_status = await self._send(
                    channel, _fmt(welcome, uid, info["username"], total),
                    token)
                if w_status not in (200, 201):
                    print(f"[autoapprove] welcome send failed for {uid} "
                          f"HTTP {w_status} (channel {channel})")

        # 3 — interview newcomers (or finish them on the spot if their
        #     friend request already arrived)
        for uid, info in list(pending.items())[:amount]:
            if uid in interviewed:
                continue
            if uid in friends or uid in incoming:
                await _finish(uid, info, {})
                continue
            channel, _, open_status = await self._open_channel(
                uid, info.get("display") or info["username"], token)
            if not channel:
                print(f"[autoapprove] cannot open interview chat for {uid} "
                      f"HTTP {open_status} — retrying next pass")
                continue
            send_status = await self._send(
                channel, _fmt(interview_text, uid, info["username"], total),
                token)
            if send_status in (200, 201):
                interviewed[uid] = {
                    "channel": channel,
                    "delivered": True,
                    "fr_tried": False,
                    "since": datetime.now(timezone.utc).isoformat(
                        timespec="seconds"),
                }
                changed = True
                if cfg.get("friend_mode"):
                    await _try_fr(uid, interviewed[uid])
            elif send_status in BLOCKED:
                # no mutual guilds / privacy — hold them; their own
                # friend request (or any shared server) unblocks the send
                interviewed[uid] = {
                    "channel": channel,
                    "delivered": False,
                    "fr_tried": False,
                    "since": datetime.now(timezone.utc).isoformat(
                        timespec="seconds"),
                }
                changed = True
                print(f"[autoapprove] {info['username']} unreachable "
                      f"(HTTP {send_status}) — waiting for their friend "
                      f"request")
            else:
                # transient (transport/429/5xx) → don't mark, retry
                print(f"[autoapprove] interview send failed for {uid} "
                      f"HTTP {send_status} — retrying next pass")
                continue

        # 4 — interviewed users: retry undelivered sends, watch for FRs
        for uid, meta in list(interviewed.items()):
            info = pending.get(uid)
            ready = uid in friends or uid in incoming
            if not ready:
                if not info:
                    # request vanished and no FR → withdrawn/removed
                    interviewed.pop(uid, None)
                    changed = True
                    continue
                if not meta.get("delivered"):
                    # still unreachable — keep trying the send (cheap),
                    # in case their privacy settings or mutuals change
                    channel = meta.get("channel")
                    if not channel:
                        channel, _, _ = await self._open_channel(
                            uid, info.get("display") or info["username"],
                            token)
                        if channel:
                            meta["channel"] = channel
                            changed = True
                    if channel:
                        st = await self._send(
                            channel,
                            _fmt(interview_text, uid, info["username"],
                                 total), token)
                        if st in (200, 201):
                            meta["delivered"] = True
                            changed = True
                            if cfg.get("friend_mode") \
                                    and not meta.get("fr_tried"):
                                await _try_fr(uid, meta)
                elif cfg.get("friend_mode") and not meta.get("fr_tried"):
                    await _try_fr(uid, meta)
                continue
            if info:
                await _finish(uid, info, meta)
            else:
                # already approved elsewhere — just clear the FR handshake
                if uid in incoming:
                    await self._accept_fr(uid, token)
                interviewed.pop(uid, None)
                changed = True

        if changed:
            _save_state(state)
        if done:
            store.update_section("autoapprove", {"approved": total})
        return done

    # --- listen mode -------------------------------------------------
    @commands.Cog.listener()
    async def on_member_join(self, member):
        cfg = _cfg()
        if not (cfg["enabled"] and cfg["listen_mode"] and cfg["guild_id"]):
            return
        guild = getattr(member, "guild", None)
        if guild is None or guild.id != _as_int(cfg["guild_id"], 0):
            return
        now = time.monotonic()
        if now - self._listen_throttle < 5:
            return  # ignore bursts; the interval loop is the safety net
        self._listen_throttle = now
        delay = max(0, _as_int(cfg.get("listen_count"), 2))

        async def _fire():
            try:
                await asyncio.sleep(delay)
                await self._run_pass()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

        try:
            self._listen_job = asyncio.get_running_loop().create_task(_fire())
        except Exception:
            pass

    # --- remove a guild -----------------------------------------------
    async def _remove_guild(self, ctx, rest, cfg):
        """!autoapprove remove [guild_id] — unset the target guild.

        Stops the sweep and clears pending interviews (they belong to
        that guild's application chats). Interval/text/friend settings
        are kept for the next guild.
        """
        gid = _as_int(cfg.get("guild_id"), 0)
        if not gid:
            await ui.send(ctx, ui.warn("no guild configured"))
            return
        if rest:
            wanted = _as_int(rest[0].strip("<#@&>"), 0)
            if wanted != gid:
                await ui.send(ctx, ui.err(
                    f"configured guild is {gid} · autoapprove remove {gid}"))
                return
        guild = self.bot.get_guild(gid)
        where = guild.name if guild else str(gid)
        store.update_section("autoapprove",
                             {"enabled": False, "guild_id": None})
        state = _load_state()
        dropped = len(state.get("interviewed") or {})
        if dropped:
            state["interviewed"] = {}
            _save_state(state)
        msg = f"removed {where} · sweep stopped"
        if dropped:
            noun = "interview" if dropped == 1 else "interviews"
            msg += f" · {dropped} pending {noun} cleared"
        await ui.send(ctx, ui.ok(msg))

    # --- command -----------------------------------------------------
    @commands.command(name="autoapprove", aliases=["aa"],
                      description="Auto-approve membership requests: "
                                  "autoapprove <guild_id> [interval]")
    async def autoapprove(self, ctx, *, args: str = ""):
        words = (args or "").split()
        cmd = words[0].lower() if words else ""
        cfg = _cfg()

        if not cmd:
            name = None
            if cfg.get("guild_id"):
                guild = self.bot.get_guild(_as_int(cfg["guild_id"], 0))
                name = guild.name if guild else None
            pending_in = len(_load_state().get("interviewed") or {})
            await ui.send(ctx, autoapprove_menu(cfg, name, pending_in))
            return

        if cmd == "stop":
            store.update_section("autoapprove", {"enabled": False})
            await ui.send(ctx, ui.ok("autoapprove stopped"))
            return

        if cmd == "remove":
            await self._remove_guild(ctx, words[1:], cfg)
            return

        if cmd in ("start", "friend", "listen", "amount", "text",
                   "welcome"):
            sub, rest = cmd, words[1:]
        elif cmd.strip("<@&>").isdigit():
            sub, rest = "start", words
        else:
            await ui.send(ctx, ui.err("autoapprove <guild_id> [interval] · "
                                      "start/stop/remove/friend/listen/"
                                      "amount/text/welcome"))
            return

        if sub == "start":
            if not rest or not rest[0].strip("<@&>").isdigit():
                await ui.send(ctx, ui.err("autoapprove start <guild_id> "
                                          "[interval_seconds]"))
                return
            guild_id = _as_int(rest[0].strip("<@&>"), 0)
            interval = cfg["interval"]
            if len(rest) > 1:
                interval = _as_int(rest[1], interval)
            interval = max(10, min(interval, 86400))
            store.update_section("autoapprove", {
                "enabled": True, "guild_id": guild_id, "interval": interval})
            self._ensure_task()
            guild = self.bot.get_guild(guild_id)
            where = guild.name if guild else guild_id
            await ui.send(ctx, ui.ok(
                f"autoapprove on · {where} · every {_fmt_interval(interval)}"))
            return

        if sub == "friend":
            value = _ON_OFF.get(rest[0].lower()) if rest else not cfg["friend_mode"]
            if value is None:
                await ui.send(ctx, ui.err("autoapprove friend [on/off]"))
                return
            store.update_section("autoapprove", {"friend_mode": value})
            await ui.send(ctx, ui.ok(f"friend mode {'on' if value else 'off'}"
                                     " (also sends our FR after the interview)"))
            return

        if sub == "listen":
            value = cfg["listen_mode"]
            count = cfg["listen_count"]
            for word in rest:
                flag = _ON_OFF.get(word.lower())
                if flag is None and word.isdigit():
                    count = max(0, min(int(word), 120))
                elif flag is not None:
                    value = flag
                else:
                    await ui.send(ctx, ui.err("autoapprove listen [on/off] "
                                              "[count]"))
                    return
            store.update_section("autoapprove",
                                 {"listen_mode": value, "listen_count": count})
            await ui.send(ctx, ui.ok(
                f"listen {'on' if value else 'off'} · {count}s after a join"))
            return

        if sub == "amount":
            if len(rest) != 1 or not rest[0].isdigit() or not 1 <= int(rest[0]) <= 100:
                await ui.send(ctx, ui.err("autoapprove amount <1-100>"))
                return
            store.update_section("autoapprove", {"amount": int(rest[0])})
            await ui.send(ctx, ui.ok(f"interviewing up to {int(rest[0])} per pass"))
            return

        # text/welcome — set or reset the interview/welcome templates
        # ('text' configures the interview chat text, 'welcome' the
        # post-approval message; reset restores the built-in defaults)
        if not rest:
            await ui.send(ctx, ui.err(f"autoapprove {sub} <text|reset>"))
            return
        key = "interview" if sub == "text" else "welcome"
        value = " ".join(rest) if rest[0].lower() != "reset" else None
        store.update_section("autoapprove", {key: value})
        if value:
            preview = value[:60] + ("…" if len(value) > 60 else "")
            await ui.send(ctx, ui.ok(f"{key} text set · {preview}"))
        else:
            await ui.send(ctx, ui.ok(
                f"{key} reset to default · "
                f"{(DEFAULT_INTERVIEW if key == 'interview' else DEFAULT_WELCOME)[:50]}…"))


def setup(bot):
    cog = AutoApprove(bot)
    bot.add_cog(cog)
    # Hot-reload re-runs setup but never re-fires on_ready — re-arm the
    # sweep loop here or the cog sits dead until the next restart.
    try:
        if bot.is_ready() and _cfg()["enabled"]:
            cog._ensure_task()
    except Exception:
        pass
