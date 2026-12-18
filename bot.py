import argparse
import os
import sys
import traceback

from dotenv import load_dotenv
import discord
from discord.ext import commands
from core import store

load_dotenv()

COGS = ("chatpack", "developer", "general", "misc", "user", "rpc", "multirpc", "utilities", "media", "quotes", "widgets", "session_profiles", "productivity", "calc", "history", "friends", "gc", "boost", "pfp", "sniper", "webhook", "persona", "copy_commands", "autoapprove", "badges")

def _parse_cli():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--host-id", default=None)
    return parser.parse_known_args()

_cli_args, _ = _parse_cli()
if _cli_args.host_id:
    store.use_host_data(_cli_args.host_id)

def _token_health(token):
    """REST pre-flight so a dead token fails once, loudly, at startup.

    Discord answers a revoked/reset user token with 401 on every endpoint
    while an already-open gateway session can stay up — which used to show
    up as a 401 traceback on every single command reply.
    """
    import json
    import urllib.error
    import urllib.request

    req = urllib.request.Request(
        "https://discord.com/api/v9/users/@me",
        headers={"Authorization": token, "User-Agent": "Mozilla/5.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read(4000) or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(200).decode(errors="replace")
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def prefix_callable(bot, message):
    return store.get_prefixes()


_GW_4004_HINT = (
    "[!] Gateway closed with 4004 (authentication failed).\n"
    "    Discord did not accept this token for IDENTIFY. Two things cause it:\n"
    "      1. the token was revoked/reset (it can answer REST once before dying), or\n"
    "      2. the client identity it connected with does not match the account's\n"
    "         real sessions, so Discord invalidates the session.\n"
    "    Log in again, copy the fresh token into .env, and start the bot with the\n"
    "    same platform profile the token was created from (`!session` -> desktop)."
)

# Activities arrive as gateway presence events.  Without this intent the RPC
# copy command has no local presence cache to inspect.
intents = discord.Intents.default()
intents.presences = True
intents.members = True
member_cache_flags = discord.MemberCacheFlags.all()
bot = commands.Bot(
    command_prefix=prefix_callable,
    help_command=None,
    intents=intents,
    member_cache_flags=member_cache_flags,
    self_bot=True,
)
bot.is_host_child = bool(_cli_args.host_id)

# One shared message-hook bus for passive features (history tracking,
# sniper, autoreply) — see core/handler.py.
from core.handler import get_handler as _get_handler

_get_handler(bot).install(bot)


@bot.event
async def on_ready():
    cfg = store.load_config()
    if bot.user and not bot.is_host_child and bot.user.id not in cfg.get("developer_ids", []):
        ids = list(cfg.get("developer_ids", []))
        ids.append(bot.user.id)
        cfg["developer_ids"] = ids
        store.save_config(cfg)

    label = f"hosted {bot.user}" if bot.is_host_child else str(bot.user)
    print(f"online · {label} ({bot.user.id})")

    # Hosted children pick up the broadcast status from setstatusall.
    # Settings API alone can be overwritten by the child's own RPC
    # keepalive, so re-apply here on every (re)connect.
    if bot.is_host_child:
        try:
            from core import api as _api
            gs = store.load_json(store.GLOBAL_STATUS_PATH, {})
            if isinstance(gs, dict) and gs.get("text"):
                ok, _status, _body = await _api.set_custom_status(
                    bot.http.token, str(gs["text"])[:128], gs.get("emoji") or None
                )
                if bot.ws:
                    acts = []
                    try:
                        from core import rpc as _rpc
                        _st = _rpc.load_state()
                        if _st.get("active") and (_st.get("name") or _st.get("details") or _st.get("state")):
                            acts.append(_rpc.build_activity(_st))
                    except Exception:
                        pass
                    acts.append({
                        "type": 4,
                        "name": "Custom Status",
                        "state": str(gs["text"])[:128],
                        "emoji": gs.get("emoji") or None,
                    })
                    # Platform-aware dot: per-platform override first,
                    # else the global session status.
                    try:
                        from core import rpc as _rpc
                        _dot = _rpc._effective_status_str()
                    except Exception:
                        _dot = store.section("session").get("status", "online")
                    await _api.push_presence(bot.ws, acts, _dot)
                print(f"[global-status] applied={ok} text={str(gs['text'])[:60]}")
        except Exception as exc:
            print(f"[global-status] apply failed: {exc}")

    if not bot.is_host_child and not os.environ.get("HOSTED_CHILD"):
        from core.hosting import ensure_all_running, start_supervisor

        ensure_all_running(bot)
        start_supervisor(bot)

    from core.lifecycle import autoreload_enabled, start_autoreload

    # Hosted children do not need a polling file watcher.  With several
    # accounts, the default two-second watcher in every child wastes CPU and
    # can make constrained hosts terminate the process group.
    if not bot.is_host_child and autoreload_enabled():
        start_autoreload(bot)


@bot.event
async def on_message(message):
    try:
        from core.dedupe import get_deduplicator

        if get_deduplicator().is_duplicate(message.id):
            return
    except Exception:
        pass
    await bot.process_commands(message)


@bot.event
async def on_message_edit(before, after):
    try:
        from core.dedupe import get_deduplicator

        if get_deduplicator().is_duplicate(getattr(after, "id", 0)):
            return
    except Exception:
        pass
    try:
        await bot.process_commands(after)
    except Exception:
        pass


@bot.event
async def on_command_completion(ctx):
    try:
        cmd = ctx.command
        while cmd is not None:
            cmd._invoke_count = getattr(cmd, "_invoke_count", 0) + 1
            cmd = getattr(cmd, "parent", None)
    except Exception:
        pass


@bot.event
async def on_command_error(ctx, error):
    from discord.ext.commands import (
        CheckFailure,
        CommandNotFound,
        ConversionError,
        MissingRequiredArgument,
        UserNotFound,
    )
    from discord.ext.commands.errors import BadArgument

    if isinstance(error, CommandNotFound):
        return
    # A revoked/reset token can't post a reply — report once, no traceback.
    _root = getattr(error, "original", error)
    if (
        isinstance(_root, discord.HTTPException)
        and getattr(_root, "status", None) == 401
    ):
        print(
            "[!] 401 Unauthorized from Discord: this token has been reset. "
            "Put a fresh `token=` in .env and restart."
        )
        return
    if isinstance(error, MissingRequiredArgument):
        await ctx.send(f"missing: {error.param.name}", delete_after=4)
        return
    # Typos in member/user/int arguments — show a one-liner, not a traceback.
    if isinstance(error, (BadArgument, UserNotFound, ConversionError)):
        try:
            await ctx.send(f"bad argument: {error}", delete_after=5)
        except Exception:
            pass
        print(f"cmd error: {error}")
        return
    if isinstance(error, CheckFailure):
        await ctx.send("you can't use that here", delete_after=4)
        return
    print(f"cmd error: {error}")
    traceback.print_exception(type(error), error, error.__traceback__)


def load_extensions():
    for name in COGS:
        ext = f"cogs.{name}"
        try:
            bot.load_extension(ext)
        except Exception as e:
            print(f"failed {ext}: {e}")


def _report_host_auth_failure(host_id):
    """Tell the parent supervisor this child died on auth, not on a crash."""
    if not host_id:
        return
    try:
        from core import hosting

        hosting.report_auth_failure(host_id)
    except Exception:
        pass


def main():
    store._ensure_data()
    root = str(store.ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    os.chdir(root)
    load_extensions()
    token = (os.getenv("token") or os.getenv("DISCORD_TOKEN") or "").strip()
    if not token:
        raise SystemExit("set token in .env")

    status, info = _token_health(token)
    if status == 401:
        _report_host_auth_failure(_cli_args.host_id)
        raise SystemExit(
            "[!] Discord rejected this token (401 Unauthorized).\n"
            "    The token was reset or logged out — it will not work again.\n"
            "    Log in, copy a fresh token, replace `token=` in .env and rerun."
        )
    if status is None:
        print(f"[!] token check skipped (network): {info}")
    elif status == 200:
        print(f"[*] token ok: {info.get('username')} ({info.get('id')})")
    else:
        print(f"[!] token check returned {status}: {info}")

    try:
        from core import versions as _versions

        _v = _versions.resolve()
        print(
            f"[*] client versions: build={_v['build_number']} "
            f"chrome={_v['chrome_major']}" + ("" if _v["live"] else " (offline fallback)")
        )
    except Exception as _exc:
        print(f"[!] client version lookup skipped: {_exc}")

    # Spoofers are only initialized when session commands are used
    # No auto-start spoofing

    try:
        bot.run(token, bot=False)
    except discord.LoginFailure:
        _report_host_auth_failure(_cli_args.host_id)
        raise SystemExit(_GW_4004_HINT)
    except discord.ConnectionClosed as exc:
        if getattr(exc, "code", None) == 4004:
            _report_host_auth_failure(_cli_args.host_id)
            raise SystemExit(_GW_4004_HINT)
        raise


if __name__ == "__main__":
    main()
