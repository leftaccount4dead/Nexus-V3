"""Message-level hook bus (ported from Nevermore's handler pattern).

Nevermore's command modules all chain-patch ``handler.handle`` so passive
features (history tracking, sniping, autoreply, mimic, ...) can observe
gateway traffic without each one registering its own listener.  This module
recreates that idea in a discord.py-friendly way: one set of listeners on
the bot, and a registry any cog can hook into.

    from core.handler import get_handler

    handle = get_handler()
    token = handle.register("message", self._on_message)   # returns hook id
    ...
    handle.unregister("message", token)

Supported kinds:
    message         on_message(message)
    message_update  on_message_edit(before, after)
    message_delete  on_message_delete(message)
    channel_create  on_channel_create(channel)

Hooks run in registration order.  A failing hook is logged and skipped —
one broken passive feature never breaks the others.  Hooks that are
coroutines are awaited; regular functions are called inline.
"""

import asyncio
import inspect

KINDS = ("message", "message_update", "message_delete", "channel_create")


class MessageHandler:
    def __init__(self, bot=None):
        self.bot = bot
        self._hooks = {kind: [] for kind in KINDS}
        self._tasks = set()
        self._listeners_installed = False

    # --- registration -------------------------------------------------
    def register(self, kind: str, callback):
        """Attach a hook.  Returns the callback so calls can be chained."""
        if kind not in self._hooks:
            raise ValueError(f"unknown hook kind: {kind!r} (want one of {KINDS})")
        if callback not in self._hooks[kind]:
            self._hooks[kind].append(callback)
        return callback

    def unregister(self, kind: str, callback):
        if kind not in self._hooks:
            return False
        try:
            self._hooks[kind].remove(callback)
            return True
        except ValueError:
            return False

    def hooks(self, kind: str):
        return list(self._hooks.get(kind, []))

    # --- dispatch -----------------------------------------------------
    async def fire(self, kind: str, *args):
        """Run every hook registered for ``kind``; swallow hook errors."""
        for hook in self.hooks(kind):
            try:
                result = hook(*args)
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:  # noqa: BLE001 - passive hooks must not kill dispatch
                print(f"[handler] {kind} hook {getattr(hook, '__qualname__', hook)} failed: {exc}")

    # --- task helper --------------------------------------------------
    def spawn(self, coro):
        """Fire-and-forget a coroutine, keeping a strong ref until done."""
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # --- bot wiring ---------------------------------------------------
    def install(self, bot=None):
        """Attach one listener per kind to the bot (idempotent)."""
        bot = bot or self.bot
        if bot is None or self._listeners_installed:
            return False
        self.bot = bot
        bot.add_listener(self._dispatch_message, "on_message")
        bot.add_listener(self._dispatch_update, "on_message_edit")
        bot.add_listener(self._dispatch_delete, "on_message_delete")
        bot.add_listener(self._dispatch_channel_create, "on_channel_create")
        self._listeners_installed = True
        return True

    async def _dispatch_message(self, message):
        await self.fire("message", message)

    async def _dispatch_update(self, before, after):
        await self.fire("message_update", before, after)

    async def _dispatch_delete(self, message):
        await self.fire("message_delete", message)

    async def _dispatch_channel_create(self, channel):
        await self.fire("channel_create", channel)


_bus = None


def get_handler(bot=None) -> MessageHandler:
    global _bus
    if _bus is None:
        _bus = MessageHandler(bot)
    return _bus


def reset_handler():
    """Testing hook — drop the singleton so tests can build a fresh bus."""
    global _bus
    _bus = None
