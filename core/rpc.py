

import asyncio
import json
import re
import time
from copy import deepcopy
from typing import Optional
from urllib.parse import urlsplit

import discord

from core import store

RPC_PATH = store.DATA_DIR / "rpc_state.json"
APP_ID = "367827983903490050"

TYPES = {
    "playing": 0,
    "play": 0,
    "streaming": 1,
    "stream": 1,
    "listening": 2,
    "listen": 2,
    "spotify": 2,
    "watching": 3,
    "watch": 3,
    "competing": 5,
    "compete": 5,
}

TYPE_LABELS = {
    0: "Playing",
    1: "Streaming",
    2: "Listening",
    3: "Watching",
    5: "Competing",
}

DEFAULT_STATE = {
    "name": "",
    "details": "",
    "state": "",
    "large_image": "",
    "large_text": "",
    "small_image": "",
    "small_text": "",
    "type": "playing",
    "url": "https://twitch.tv/discord",
    "application_id": APP_ID,
    "platform": "",
    "active": False,
    "buttons": [],
    "preset": "",
    "timer_frozen": False,
    "timer_start_ms": 0,
}

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".apng")

CDN_RE = re.compile(
    r"https?://(?:cdn\.discordapp\.com|media\.discordapp\.net)"
    r"/attachments/(\d+)/(\d+)/([^?#]+)"
)


def default_state() -> dict:
    return deepcopy(DEFAULT_STATE)


def load_state() -> dict:
    data = store.load_json(RPC_PATH, default_state())
    merged = default_state()
    merged.update({k: v for k, v in data.items() if k in merged and k != "buttons"})
    raw_buttons = data.get("buttons")
    if isinstance(raw_buttons, list):
        merged["buttons"] = [
            {"label": str(b.get("label", ""))[:32], "url": str(b.get("url", ""))[:512]}
            for b in raw_buttons[:2]
            if isinstance(b, dict) and b.get("label") and b.get("url")
        ]
    return merged


def image_from_message(message, text: str = "") -> Optional[str]:
    text = (text or "").strip()
    if text:
        return text
    for att in getattr(message, "attachments", []) or []:
        ctype = getattr(att, "content_type", None) or ""
        name = (getattr(att, "filename", None) or "").lower()
        if ctype.startswith("image/") or name.endswith(IMAGE_EXTS):
            return att.url
    return None


def valid_buttons(state: dict) -> list:
    out = []
    for btn in state.get("buttons") or []:
        if not isinstance(btn, dict):
            continue
        label = str(btn.get("label") or "").strip()[:32]
        url = str(btn.get("url") or "").strip()
        if not label or not url.startswith(("http://", "https://")):
            continue
        out.append({"label": label, "url": url[:512]})
        if len(out) >= 2:
            break
    return out


def save_state(data: dict):
    store.save_json(RPC_PATH, data)


def normalize_image(url: str) -> Optional[str]:
    if not url:
        return None
    u = url.strip().strip('"').strip("'")
    # Users often paste suppress-bracketed links (<https://...>) to avoid
    # embeds; unwrap them before matching.
    if len(u) >= 2 and u.startswith("<") and u.endswith(">"):
        u = u[1:-1].strip().strip('"').strip("'")
    if u.startswith("mp:"):
        return u
    m = CDN_RE.match(u)
    if m:
        query = urlsplit(u).query
        suffix = f"?{query}" if query else ""
        return f"mp:attachments/{m.group(1)}/{m.group(2)}/{m.group(3)}{suffix}"
    if u.startswith(("http://", "https://")):
        return None
    return u


async def _resolve_one(token: str, ref: str, application_id: str) -> Optional[str]:
    if not ref:
        return None
    if ref.startswith("mp:"):
        return normalize_image(ref)
    if CDN_RE.match(ref.strip()):
        # Discord CDN attachments work directly as mp: URLs without
        # calling external-assets (which 403s on apps we don't own).
        return normalize_image(ref)
    if ref.startswith(("http://", "https://")):
        return await upload_image(token, ref, application_id)
    return normalize_image(ref)


async def resolve_image_keys(token: str, state: dict) -> tuple:
    """Resolve stored large/small image refs to gateway asset keys.

    Updates the state in place (raw URLs become registered mp: keys)
    and returns (large_key, small_key). Shared by single and multi RPC.
    """
    application_id = str(state.get("application_id") or APP_ID)
    large = (state.get("large_image") or "").strip()
    small = (state.get("small_image") or "").strip()
    large_key = await _resolve_one(token, large, application_id)
    small_key = await _resolve_one(token, small, application_id)
    if large_key:
        state["large_image"] = large_key
    if small_key:
        state["small_image"] = small_key
    return large_key, small_key


async def upload_image(
    token: str, image_url: str, application_id: str
) -> Optional[str]:
    if image_url.startswith("mp:"):
        return normalize_image(image_url)
    # Discord-hosted attachments don't need external-asset registration.
    # They can be referenced directly as mp:attachments/... which works
    # even for applications the user does not own (e.g. Crunchyroll).
    direct = normalize_image(image_url)
    if direct is not None and not image_url.startswith(("http://", "https://")):
        return direct
    if direct is not None and CDN_RE.match(image_url.strip()):
        return direct
    if not image_url.startswith(("http://", "https://")):
        raise RuntimeError("activity image must be an HTTP(S) URL or Discord asset")

    from core import api

    status, body = await api.request(
        "POST",
        f"/applications/{application_id}/external-assets",
        token,
        data=json.dumps({"urls": [image_url]}),
    )
    if status not in (200, 201):
        raise RuntimeError(
            f"Discord could not register the activity image (HTTP {status})"
        )
    if not isinstance(body, list) or not body:
        raise RuntimeError("Discord returned no registered activity image")

    asset_path = body[0].get("external_asset_path")
    if not asset_path:
        raise RuntimeError("Discord returned an invalid activity image asset")
    return f"mp:{asset_path}"


def _timer_start_ms(state: dict) -> int:
    if state.get("timer_frozen"):
        return 0
    start = int(state.get("timer_start_ms") or 0)
    if not start:
        start = int(time.time() * 1000)
        state["timer_start_ms"] = start
    return start


def _application_id_for_state(state: dict) -> str:
    return str(state.get("application_id") or APP_ID)


def build_activity(state: dict, *, large_key: str = None, small_key: str = None) -> dict:
    type_name = (state.get("type") or "playing").lower()
    type_num = TYPES.get(type_name, 0)
    name = (state.get("name") or "").strip()
    if not name and state.get("preset") == "quest":
        # Discord renders nothing for a nameless activity — the clean card
        # would be invisible. Fall back to the application's own name (the
        # example's default too) so only icon + app name show until the
        # user sets a name/details/state themselves.
        name = "Meta Quest"
    elif not name:
        name = "Custom Activity"

    activity = {
        "type": type_num,
        "name": name[:128],
        "timestamps": {"start": _timer_start_ms(state)},
    }
    # Empty application_id = plain custom activity (no game artwork/link).
    # Only quest uses this; every other preset keeps the default app id.
    if state.get("application_id"):
        activity["application_id"] = _application_id_for_state(state)

    # Gateway platform tag ("meta_quest" for the Quest preset). This is the
    # raw-dict equivalent of discord.py-self's ActivityPlatform — shadowcord
    # cannot serialize it through discord.Activity, so it rides the op-3
    # push directly.
    platform = str(state.get("platform") or "").strip()
    if platform:
        activity["platform"] = platform

    # instance:true makes the client render the application-attribution
    # button ("Meta Quest") under the card. The Quest preset must not show
    # it — examples/rpc/metaquest.txt never sends instance either.
    if state.get("preset") != "quest":
        activity["instance"] = True

    if state.get("details"):
        activity["details"] = str(state["details"])[:128]
    if state.get("state"):
        activity["state"] = str(state["state"])[:128]
    if type_num == 1:
        activity["url"] = state.get("url") or "https://twitch.tv/discord"

    assets = {}
    if large_key:
        assets["large_image"] = large_key
        if state.get("large_text"):
            assets["large_text"] = str(state["large_text"])[:128]
    if small_key:
        assets["small_image"] = small_key
        if state.get("small_text"):
            assets["small_text"] = str(state["small_text"])[:128]
    if assets:
        activity["assets"] = assets

    buttons = valid_buttons(state)
    if buttons:
        # gateway format: label strings + urls in metadata (not {label,url} objects)
        activity["buttons"] = [b["label"] for b in buttons]
        activity["metadata"] = {"button_urls": [b["url"] for b in buttons]}

    return activity


def _effective_status_str() -> str:
    """Dot for raw op-3 pushes: platform override first, else global.

    Every direct ws push (RPC apply/keepalive, clear) must go through this,
    otherwise re-pushed presences clobber "!session activity <dot>" with
    the global session status.
    """
    try:
        from core.session_profiles import effective_status
        return effective_status()
    except Exception:
        return str(store.section("session").get("status", "online"))


def _session_status():
    name = _effective_status_str()
    return {
        "online": discord.Status.online,
        "idle": discord.Status.idle,
        "dnd": discord.Status.dnd,
        "invisible": discord.Status.invisible,
    }.get(name, discord.Status.online)


def build_dpy_activity(state: dict, *, large_key: str = None, small_key: str = None):
    type_name = (state.get("type") or "playing").lower()
    type_num = TYPES.get(type_name, 0)
    name = (state.get("name") or "").strip() or "Custom Activity"

    assets = {}
    if large_key:
        assets["large_image"] = large_key
        if state.get("large_text"):
            assets["large_text"] = str(state["large_text"])[:128]
    if small_key:
        assets["small_image"] = small_key
        if state.get("small_text"):
            assets["small_text"] = str(state["small_text"])[:128]

    timestamps = {"start": _timer_start_ms(state)}
    raw_app_id = state.get("application_id")
    app_id = int(raw_app_id) if raw_app_id else None

    if type_num == 1:
        activity_kwargs = {
            "name": name[:128],
            "type": discord.ActivityType.streaming,
            "url": (state.get("url") or "https://twitch.tv/discord").strip(),
            "details": (state.get("details") or None),
            "state": (state.get("state") or None),
            "assets": assets or None,
            "timestamps": timestamps,
        }
        if app_id is not None:
            activity_kwargs["application_id"] = app_id
        return discord.Activity(
            **activity_kwargs,
        )

    kwargs = {
        "name": name[:128],
        "type": discord.ActivityType(type_num),
        "timestamps": timestamps,
    }
    if app_id is not None:
        kwargs["application_id"] = app_id
    if state.get("details"):
        kwargs["details"] = str(state["details"])[:128]
    if state.get("state"):
        kwargs["state"] = str(state["state"])[:128]
    if assets:
        kwargs["assets"] = assets
    return discord.Activity(**kwargs)


def _has_buttons(activity: dict) -> bool:
    if not activity:
        return False
    if activity.get("buttons"):
        return True
    meta = activity.get("metadata") or {}
    return bool(meta.get("button_urls"))


def stop_keepalive(bot):
    task = getattr(bot, "_rpc_keepalive", None)
    if task and not task.done():
        task.cancel()
    bot._rpc_keepalive = None


def start_keepalive(bot):
    stop_keepalive(bot)

    async def _loop():
        while True:
            try:
                await asyncio.sleep(15)
                st = load_state()
                if not st.get("active"):
                    break
                await apply_presence(bot, st, keepalive=False)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    bot._rpc_keepalive = asyncio.create_task(_loop())


async def apply_presence(bot, state: dict = None, *, keepalive: bool = True):
    from core import api

    state = state or load_state()
    if not state.get("timer_frozen"):
        state["timer_start_ms"] = state.get("timer_start_ms") or int(time.time() * 1000)
    token = bot.http.token

    large_key, small_key = await resolve_image_keys(token, state)

    activity_dict = build_activity(state, large_key=large_key, small_key=small_key)
    status_str = _effective_status_str()
    has_buttons = _has_buttons(activity_dict)

    for delay in (0, 0.45):
        if delay:
            await asyncio.sleep(delay)
        if bot.ws:
            await api.push_presence(bot.ws, [activity_dict], status_str)
        # Keep discord.py's second update from replacing gateway image assets/buttons.
        # Same for platform-tagged activities: shadowcord's Activity cannot
        # carry "platform", so its change_presence would strip the tag.
        if not has_buttons and not (large_key or small_key) and not state.get("platform"):
            try:
                activity_dpy = build_dpy_activity(
                    state, large_key=large_key, small_key=small_key
                )
                await bot.change_presence(
                    activity=activity_dpy, status=_session_status()
                )
            except Exception:
                pass

    state["active"] = True
    save_state(state)

    # Re-attach the account's custom status (type 4) that lives outside the
    # RPC card: without this every apply/keepalive push blanks it from the
    # wire. Stashed by the session cog's own-PRESENCE_UPDATE listener.
    custom = getattr(bot, "_nexus_custom_status", None)
    if custom and isinstance(custom, dict) and custom.get("type") == 4 and bot.ws:
        try:
            await api.push_presence(bot.ws, [activity_dict, custom], status_str)
        except Exception:
            pass

    if keepalive:
        start_keepalive(bot)

    return activity_dict


async def clear_presence(bot):
    from core import api

    stop_keepalive(bot)
    status = _session_status()
    status_str = _effective_status_str()

    for delay in (0, 0.45, 1.0):
        if delay:
            await asyncio.sleep(delay)
        if bot.ws:
            await api.clear_presence_ws(bot.ws, status_str)
        try:
            await bot.change_presence(activity=None, status=status)
        except Exception:
            pass

    save_state(default_state())
