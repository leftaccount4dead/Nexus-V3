

"""Multiple simultaneous rich presences.

Each slot is a full activity state (same shape as single-RPC state).
apply() resolves every slot's images and pushes them as one gateway
activities array, so the profile shows several Playing / Streaming /
Watching entries at once.
"""

import asyncio
from copy import deepcopy

from core import rpc, store

MAX_SLOTS = 5


def _path():
    return store.DATA_DIR / "multi_rpc.json"


def default_data() -> dict:
    return {"slots": [], "active": False}


def blank_slot(**overrides) -> dict:
    slot = rpc.default_state()
    slot.update(
        {
            "preset": "multi",
            "active": False,
            # Empty on purpose: slots sharing one application_id get merged
            # by the client (top-priority type wins), so each slot stays a
            # plain custom activity until the user assigns it a real app id.
            "application_id": "",
        }
    )
    slot.update(overrides)
    return slot


def load_data() -> dict:
    data = store.load_json(_path(), default_data())
    slots = data.get("slots") if isinstance(data, dict) else None
    if not isinstance(slots, list):
        return default_data()
    known = set(rpc.default_state()) | {"preset"}
    cleaned = []
    for entry in slots[:MAX_SLOTS]:
        if not isinstance(entry, dict):
            continue
        slot = blank_slot()
        for key, value in entry.items():
            if key in known:
                slot[key] = value
        cleaned.append(slot)
    # Self-heal early slots: they inherited the single-RPC default app id,
    # which makes the client merge same-app cards (top type wins). Plain
    # slots must carry no application_id. Anyone who truly wants that app
    # on a slot can re-set it explicitly afterwards.
    migrated = False
    for slot in cleaned:
        if slot.get("application_id") == rpc.APP_ID:
            slot["application_id"] = ""
            migrated = True
    result = {"slots": cleaned, "active": bool(data.get("active"))}
    if migrated:
        try:
            save_data(result)
        except Exception:
            pass
    return result


def save_data(data: dict):
    store.save_json(_path(), {"slots": data.get("slots", []), "active": bool(data.get("active"))})


def is_active() -> bool:
    try:
        return bool(load_data().get("active"))
    except Exception:
        return False


def add_slot(kind: str, name: str, details: str = "", state: str = ""):
    """Append a slot. Returns (1-based index, None) or (None, error)."""
    kind = (kind or "").strip().lower()
    if kind not in rpc.TYPES:
        return None, "type: playing, listening, watching, streaming, competing"
    name = (name or "").strip()
    if not name:
        return None, "name is required"
    data = load_data()
    if len(data["slots"]) >= MAX_SLOTS:
        return None, f"slot limit reached ({MAX_SLOTS}) - del one first"
    slot = blank_slot(
        type=kind,
        name=name[:128],
        details=(details or "")[:128],
        state=(state or "")[:128],
    )
    data["slots"].append(slot)
    save_data(data)
    return len(data["slots"]), None


def remove_slot(index: int) -> bool:
    data = load_data()
    if not 1 <= index <= len(data["slots"]):
        return False
    data["slots"].pop(index - 1)
    save_data(data)
    return True


def set_active(value: bool):
    data = load_data()
    data["active"] = bool(value)
    save_data(data)


def stop_keepalive(bot):
    task = getattr(bot, "_multi_rpc_keepalive", None)
    if task is not None and not task.done():
        task.cancel()
    try:
        bot._multi_rpc_keepalive = None
    except Exception:
        pass


def deactivate(bot=None):
    """Mark multi-RPC inactive and stop its keepalive (no presence push)."""
    if bot is not None:
        stop_keepalive(bot)
    try:
        set_active(False)
    except Exception:
        pass


def start_keepalive(bot):
    stop_keepalive(bot)

    async def _loop():
        while True:
            try:
                await asyncio.sleep(20)
                data = load_data()
                if not data.get("active") or not data.get("slots"):
                    break
                await apply(bot, data, keepalive=False)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    bot._multi_rpc_keepalive = asyncio.create_task(_loop())


async def apply(bot, data: dict = None, *, keepalive: bool = True):
    """Resolve every slot and push the combined activities array."""
    from core import api

    data = data if isinstance(data, dict) else load_data()
    slots = data.get("slots") or []
    if not slots:
        raise RuntimeError("no multi-RPC slots - add one first")
    # Multi takes over presence driving; single-RPC keepalive would fight it.
    rpc.stop_keepalive(bot)
    token = bot.http.token

    activities = []
    for slot in slots:
        working = deepcopy(slot)
        large_key, small_key = await rpc.resolve_image_keys(token, working)
        # Persist registered mp: keys so retries don't re-upload.
        if large_key:
            slot["large_image"] = large_key
        if small_key:
            slot["small_image"] = small_key
        activities.append(
            rpc.build_activity(working, large_key=large_key, small_key=small_key)
        )

    status = rpc._effective_status_str()
    for delay in (0, 0.45):
        if delay:
            await asyncio.sleep(delay)
        if bot.ws:
            await api.push_presence(bot.ws, activities, status)
    # NOTE: no bot.change_presence call here - discord.py only sends a
    # single activity and would clobber the multi payload.

    data["active"] = True
    save_data(data)
    if keepalive:
        start_keepalive(bot)
    return activities


async def stop(bot):
    """Stop multi-RPC and wipe the live presence (slots are kept)."""
    from core import api

    stop_keepalive(bot)
    try:
        data = load_data()
        data["active"] = False
        save_data(data)
    except Exception:
        pass
    status = rpc._session_status()
    status_str = rpc._effective_status_str()
    for delay in (0, 0.45, 1.0):
        if delay:
            await asyncio.sleep(delay)
        if bot.ws:
            await api.clear_presence_ws(bot.ws, status_str)
        try:
            await bot.change_presence(activity=None, status=status)
        except Exception:
            pass


def clear_all():
    save_data(default_data())
