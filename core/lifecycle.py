

import asyncio
import importlib
import os
import platform
import subprocess
import sys
import time
from pathlib import Path

from core import store

COGS = ("chatpack", "developer", "general", "misc", "user", "rpc", "multirpc", "utilities", "media", "quotes", "widgets", "session_profiles", "productivity", "calc", "history", "friends", "gc", "boost", "pfp", "sniper", "webhook", "persona", "copy_commands", "autoapprove")
CORE_MODULES = (
    "core.store",
    "core.api",
    "core.ui",
    "core.rpc",
    "core.hosting",
    "core.rpc_presets",
    "core.lifecycle",
    "core.handler",
    "core.proxy",
    "core.webhook_out",
    "core.quests",
)
_WATCH_PATHS = None
_WATCH_HASHES = {}
_WATCH_TASK = None
_WATCH_DEBOUNCE = 0.0


def _file_hash(path):
    """Content hash so mtime-only touches (sync tools, AV) don't reload."""
    import hashlib

    try:
        digest = hashlib.sha1()
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _bot_args():
    args = [sys.executable, "bot.py"]
    if "--host-id" in sys.argv:
        i = sys.argv.index("--host-id")
        args.extend(["--host-id", sys.argv[i + 1]])
    return args


def _spawn_flags():
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if platform.system() == "Windows" else 0


def _watch_paths():
    global _WATCH_PATHS
    if _WATCH_PATHS is None:
        root = store.ROOT
        paths = []
        for folder in ("cogs", "core"):
            d = root / folder
            if d.is_dir():
                paths.extend(sorted(d.glob("*.py")))
        _WATCH_PATHS = paths
    return _WATCH_PATHS


async def _stop_rpc(bot):
    try:
        from core import rpc

        rpc.stop_keepalive(bot)
    except Exception:
        pass


async def shutdown(bot, *, kill_hosted: bool = False):
    """Hard-exit the current python process."""
    await _stop_rpc(bot)

    # The primary process owns the hosted-child watchdog.  Cancel it before
    # shutdown so it cannot respawn a child while a bulk stop is in progress.
    if not getattr(bot, "is_host_child", False):
        from core import hosting

        hosting.stop_supervisor(bot)

    if kill_hosted and not getattr(bot, "is_host_child", False):
        for entry in hosting._entries():
            hosting.stop(entry)

    try:
        await bot.close()
    except Exception:
        pass

    os._exit(0)


async def restart(bot):
    """Spawn a fresh process for this bot, then hard-exit the current one."""
    root = store.ROOT
    subprocess.Popen(
        _bot_args(),
        cwd=str(root),
        env=os.environ.copy(),
        creationflags=_spawn_flags(),
    )
    await _stop_rpc(bot)
    if not getattr(bot, "is_host_child", False):
        from core import hosting

        hosting.stop_supervisor(bot)
    try:
        await bot.close()
    except Exception:
        pass
    os._exit(0)


def reload_core():
    for name in CORE_MODULES:
        mod = sys.modules.get(name)
        if mod is not None:
            importlib.reload(mod)


def reload_cogs(bot, target: str = None):
    if target:
        ext = target if target.startswith("cogs.") else f"cogs.{target}"
        if ext in bot.extensions:
            bot.reload_extension(ext)
        else:
            # Never loaded (fresh cog, or the process predates it) — load it.
            bot.load_extension(ext)
        return [ext]

    reload_core()
    reloaded = []
    order = [c for c in COGS if c != "developer"] + ["developer"]
    for name in order:
        ext = f"cogs.{name}"
        # One bad cog must not abort the whole reload, and cogs added to
        # COGS after this process started get loaded instead of failing
        # with "Extension ... has not been loaded".
        try:
            if ext in bot.extensions:
                bot.reload_extension(ext)
            else:
                bot.load_extension(ext)
            reloaded.append(ext)
        except Exception as exc:
            print(f"hot-reload: {ext} failed: {exc}")
    return reloaded


async def reload_all(bot, target: str = None):
    if target:
        reload_core()
        ext = reload_cogs(bot, target)[0]
        return ext
    return reload_cogs(bot)


def autoreload_enabled() -> bool:
    cfg = store.load_config().get("dev", {})
    return cfg.get("autoreload", True)


def set_autoreload(enabled: bool):
    cfg = store.load_config()
    dev = cfg.get("dev", {})
    dev["autoreload"] = enabled
    cfg["dev"] = dev
    store.save_config(cfg)


async def _run_reload(bot):
    global _WATCH_DEBOUNCE
    try:
        names = await reload_all(bot)
        print(f"hot-reload · {', '.join(names) if isinstance(names, list) else names}")
    except Exception as exc:
        print(f"hot-reload failed · {exc}")
    finally:
        await asyncio.sleep(1.5)
        _WATCH_DEBOUNCE = 0.0


async def _watch_loop(bot):
    global _WATCH_DEBOUNCE
    paths = _watch_paths()
    for path in paths:
        _WATCH_HASHES[path] = _file_hash(path)

    while True:
        await asyncio.sleep(store.load_config().get("dev", {}).get("autoreload_seconds", 2))
        if not autoreload_enabled():
            continue

        changed = False
        for path in paths:
            current = _file_hash(path)
            prev = _WATCH_HASHES.get(path)
            _WATCH_HASHES[path] = current
            if prev is not None and current != prev:
                changed = True

        if not changed:
            continue

        now = time.monotonic()
        if now - _WATCH_DEBOUNCE < 1.0:
            continue
        _WATCH_DEBOUNCE = now
        asyncio.create_task(_run_reload(bot))


def start_autoreload(bot):
    global _WATCH_TASK
    if _WATCH_TASK and not _WATCH_TASK.done():
        return
    _WATCH_TASK = asyncio.create_task(_watch_loop(bot))
