import asyncio
import json
import re

import aiohttp

from core import fingerprint as _fp
from core.nonce import calculate_nonce

API = "https://discord.com/api/v9"
GROUP_DM_TYPE = 3

try:
    from curl_cffi.requests import Session as _TlsSession
except ImportError:  # pragma: no cover - optional hardening
    _TlsSession = None


def _active_profile_name() -> str:
    """Profile REST headers should match the gateway IDENTIFY properties.

    Mixing e.g. an iOS gateway presence with desktop-Chrome REST headers is
    exactly the kind of inconsistency that flags traffic as non-client, so
    default to whatever the gateway spoofer is currently set to.
    """
    try:
        from core.gateway_spoofer import get_gateway_spoofer

        return get_gateway_spoofer().get_platform() or "desktop"
    except Exception:
        return "desktop"


def _chrome_major(ua: str) -> str:
    match = re.search(r"Chrome/(\d+)", ua or "")
    return match.group(1) if match else "120"


def _client_hints(ua: str, os_name: str, mobile: bool) -> dict:
    """sec-ch-ua family. Only real Chromium UAs send these; consoles and
    the Discord mobile UAs do not, so omit them there."""
    if "Chrome/" not in (ua or ""):
        return {}
    major = _chrome_major(ua)
    platform_hint = {
        "Windows": '"Windows"',
        "Mac OS X": '"macOS"',
        "iOS": '"iOS"',
        "Android": '"Android"',
    }.get(os_name, '"Windows"')
    return {
        "Sec-Ch-Ua": (
            f'"Chromium";v="{major}", "Google Chrome";v="{major}", '
            '"Not=A?Brand";v="99"'
        ),
        "Sec-Ch-Ua-Mobile": "?1" if mobile else "?0",
        "Sec-Ch-Ua-Platform": platform_hint,
    }


_spoofers: dict = {}


def b64_context(location: dict) -> str:
    """base64 x-context-properties payload, e.g. {"location": "Guild Boost"}."""
    import base64

    return base64.b64encode(json.dumps(location, separators=(",", ":")).encode()).decode()


def headers(
    token: str,
    extra: dict = None,
    *,
    profile: str = None,
    referer: str = None,
    context_location=None,
) -> dict:
    """Full client-shaped header set (ported from zipp's hdr()/get_headers()).

    Built from the same device profile the gateway spoofer identifies with,
    plus the cached /experiments fingerprint + cookies when available.

    referer           override the default /channels/@me referer
    context_location  str or dict -> base64 x-context-properties header
                      (e.g. "Guild Boost" or {"location": "forwarding"}).
                      Pass False to strip the header entirely, like the
                      real client does for bare endpoint calls.
    """
    from core import device_spoofer as _ds

    name = (profile or _active_profile_name() or "desktop").lower().strip()
    if name not in _ds._PROFILES:
        name = "desktop"
    prof = _ds._PROFILES[name]

    spoofer = _spoofers.get(name)
    if spoofer is None:
        # Cached per profile so X-Installation-ID stays stable for the
        # process lifetime, like a real client install.
        spoofer = _ds.HeaderSpoofer(token="", profile=name)
        _spoofers[name] = spoofer

    # Keep the REST UA / client hints on the same Chrome major as the
    # X-Super-Properties block (which already modernizes it).
    ua = _ds._ua_for(prof)
    mobile = name in ("ios", "android")
    h = {
        "Authorization": token,
        "Content-Type": "application/json",
        "User-Agent": ua,
        "Accept": "*/*",
        "Accept-Language": f"{prof['locale']},en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "Origin": "https://discord.com",
        "Referer": "https://discord.com/channels/@me",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
        "X-Debug-Options": "bugReporterEnabled",
        "X-Discord-Locale": prof["locale"],
        "X-Discord-Timezone": prof["timezone"],
        "X-Installation-ID": spoofer._installation_id,
        "X-Super-Properties": spoofer._build_xsp(),
    }
    h.update(_client_hints(ua, prof["os"], mobile))
    if referer:
        h["Referer"] = referer
    if context_location is False:
        h.pop("X-Context-Properties", None)
    elif context_location:
        payload = (
            context_location
            if isinstance(context_location, dict)
            else {"location": str(context_location)}
        )
        h["X-Context-Properties"] = b64_context(payload)
    fp_value, cookies = _fp.get_cached()
    if fp_value:
        h["X-Fingerprint"] = fp_value
    if cookies:
        h["Cookie"] = cookies
    if extra:
        h.update(extra)
    return h


async def request(method: str, path: str, token: str, **kwargs):
    url = path if path.startswith("http") else f"{API}{path}"
    # Allow custom headers to be passed in
    custom_headers = kwargs.pop('headers', None)
    # Optional outbound proxy (data/config.json "proxy" section).  Callers
    # can still force one per-call with request(..., proxy="http://...").
    if "proxy" not in kwargs:
        try:
            from core import proxy as _proxy

            active = _proxy.get_proxy()
            if active:
                kwargs["proxy"] = active
        except Exception:
            pass
    # Fast when the 1h fingerprint cache is warm; fail-soft otherwise.
    try:
        await _fp.refresh()
    except Exception:
        pass
    request_headers = headers(token)
    if custom_headers:
        request_headers.update(custom_headers)
    if _TlsSession is not None:
        status, body = await _request_tls(method, url, request_headers, kwargs)
    else:
        status, body = await _request_aiohttp(method, url, request_headers, kwargs)
    if status == 429:
        # Real clients honor retry_after and retry once instead of
        # hammering through the limit (zipp's CTX does the same).
        try:
            retry_after = float((body or {}).get("retry_after", 1.5))
        except (TypeError, ValueError):
            retry_after = 1.5
        await asyncio.sleep(min(retry_after + 0.5, 10.0))
        if _TlsSession is not None:
            status, body = await _request_tls(method, url, request_headers, kwargs)
        else:
            status, body = await _request_aiohttp(method, url, request_headers, kwargs)
    return status, body


def _parse_body(text: str):
    try:
        return json.loads(text) if text else {}
    except json.JSONDecodeError:
        return {"raw": text}


def _tls_impersonate() -> str:
    try:
        from core import versions as _versions

        return _versions.tls_impersonate(_active_profile_name())
    except Exception:
        return "chrome120"


def _do_tls(method: str, url: str, request_headers: dict, kwargs: dict):
    """Synchronous curl_cffi send (runs in a worker thread).

    A curl_cffi impersonation gives the TLS handshake a real-browser JA3
    instead of python-ssl's fingerprint, matched to the Chrome major the
    headers claim.
    """
    with _TlsSession(impersonate=_tls_impersonate(), timeout=30) as session:
        resp = session.request(method, url, headers=request_headers, **kwargs)
        return resp.status_code, _parse_body(resp.text)


async def _request_tls(method: str, url: str, request_headers: dict, kwargs: dict):
    try:
        return await asyncio.to_thread(_do_tls, method, url, request_headers, kwargs)
    except Exception as exc:
        return 0, {"message": f"tls transport failed: {exc}"[:150]}


async def _request_aiohttp(method: str, url: str, request_headers: dict, kwargs: dict):
    try:
        async with aiohttp.ClientSession() as session:
            async with session.request(method, url, headers=request_headers, **kwargs) as resp:
                text = await resp.text()
                return resp.status, _parse_body(text)
    except Exception as exc:
        return 0, {"message": f"http transport failed: {exc}"[:150]}


async def get_user(token: str, user_id: int):
    status, body = await request("GET", f"/users/{user_id}", token)
    return body if status == 200 else None


async def get_me(token: str):
    status, body = await request("GET", "/users/@me", token)
    return body if status == 200 else None


async def validate_token(token: str) -> bool:
    status, _ = await request("GET", "/users/@me", token)
    return status == 200


async def set_custom_status(token: str, text: str, emoji: dict = None):
    payload = {"custom_status": {"text": text[:128]}}
    if emoji:
        payload["custom_status"]["emoji_name"] = emoji.get("name", "")
        if emoji.get("id"):
            payload["custom_status"]["emoji_id"] = emoji["id"]
    status, body = await request(
        "PATCH", "/users/@me/settings", token, data=json.dumps(payload)
    )
    return status == 200, status, body


async def clear_custom_status(token: str):
    status, body = await request(
        "PATCH",
        "/users/@me/settings",
        token,
        data=json.dumps({"custom_status": None}),
    )
    return status == 200, status, body


async def set_status(token: str, status: str):
    """Persist the account-level dot (Settings API), returns (ok, code, body).

    A gateway op3 push alone can lose to a second session on the same
    account (the official client re-applying a stored idle): Discord
    resolves across sessions with the more-away one winning, so idle
    beats online/dnd while offline still wins. Patching settings.status
    is what every session - official client included - applies, which
    makes the choice authoritative instead of fighting it.
    """
    code, body = await request(
        "PATCH",
        "/users/@me/settings",
        token,
        data=json.dumps({"status": status}),
    )
    return code == 200, code, body


def parse_guild_ids(raw: str):
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        out = []
        for item in raw:
            out.extend(parse_guild_ids(str(item)))
        return out
    text = str(raw).strip()
    if not text:
        return []
    tokens = re.split(r"[\s,;]+", text)
    return [token.strip() for token in tokens if token and token.strip()]


async def set_guild_identity(token: str, guild_id: str, enabled: bool = True):
    payload = {"identity_guild_id": str(guild_id), "identity_enabled": bool(enabled)}
    last_status = None
    last_body = None
    for base in (
        "https://canary.discord.com/api/v9",
        "https://discord.com/api/v9",
    ):
        status, body = await request(
            "PUT",
            f"{base}/users/@me/clan",
            token,
            data=json.dumps(payload),
        )
        last_status = status
        last_body = body
        if status in (200, 201, 202, 204):
            return status, body
    return last_status, last_body


async def channel_info(token: str, channel_id: int):
    """GET /channels/{id} — returns the raw channel payload or None."""
    status, body = await request("GET", f"/channels/{channel_id}", token)
    if status == 200 and isinstance(body, dict):
        return body
    return None


async def channel_is_group(token: str, channel_id: int):
    """Return (is_group_dm, info).

    Some discord.py builds don't cache or construct GroupChannel objects for
    group DMs that arrive as messages (they show up as DMChannel/partial
    objects), so group membership has to be confirmed from the REST payload
    where type 3 == group DM.
    """
    info = await channel_info(token, channel_id)
    return bool(info and info.get("type") == GROUP_DM_TYPE), info or {}


async def leave_group_silent(token: str, channel_id: int, user_id=None):
    """Leave a group DM.

    Deleting the channel is what official clients do; if Discord rejects that
    (some accounts/builds), fall back to removing yourself as a recipient.
    """
    status, _ = await request(
        "DELETE", f"/channels/{channel_id}", token, params={"silent": "true"}
    )
    if status in (200, 204):
        return True
    target = str(user_id) if user_id else "@me"
    status, _ = await request(
        "DELETE", f"/channels/{channel_id}/recipients/{target}", token,
        params={"silent": "true"},
    )
    return status in (200, 204)


async def send_message(token: str, channel_id: int, content: str):
    """Raw channel send with a client-shaped snowflake nonce.

    Used by spam/stam/autocommand loops. Returns (ok, status, body);
    callers handle 429 backoff.
    """
    payload = {"content": content, "nonce": calculate_nonce(), "tts": False}
    status, body = await request(
        "POST", f"/channels/{channel_id}/messages", token,
        data=json.dumps(payload),
    )
    return status in (200, 201), status, body


async def delete_message(token: str, channel_id: int, message_id: int):
    status, body = await request(
        "DELETE", f"/channels/{channel_id}/messages/{message_id}", token
    )
    return status in (200, 204), status, body


async def fire_interaction(token: str, payload: dict):
    """POST a slash-command interaction with client-shaped ids."""
    import random
    import string

    body = dict(payload)
    body.setdefault("nonce", calculate_nonce())
    body.setdefault(
        "session_id",
        "".join(random.choice(string.ascii_letters + string.digits) for _ in range(32)),
    )
    status, resp = await request(
        "POST", "/interactions", token, data=json.dumps(body)
    )
    return status in (200, 204), status, resp


async def super_react(token: str, channel_id: int, message_id: int, emoji: str):
    """Burst (super) reaction. Nitro-exclusive — non-Nitro accounts 403.

    Mirrors the real client query (`location=Message&type=1`). Returns
    (ok, status, body) so callers can report WHY it failed instead of
    swallowing it.
    """
    clean = _clean_emoji(emoji)
    encoded = clean if clean.startswith("%") else aiohttp.helpers.quote(clean)
    path = (
        f"/channels/{channel_id}/messages/{message_id}"
        f"/reactions/{encoded}/@me?location=Message&type=1"
    )
    status, body = await request("PUT", path, token)
    return status in (200, 204), status, body


async def react(token: str, channel_id: int, message_id: int, emoji: str):
    """Normal (type=0) reaction — same shape as super_react without burst."""
    clean = _clean_emoji(emoji)
    encoded = clean if clean.startswith("%") else aiohttp.helpers.quote(clean)
    path = (
        f"/channels/{channel_id}/messages/{message_id}"
        f"/reactions/{encoded}/@me?location=Message%20Reaction%20Picker&type=0"
    )
    status, body = await request("PUT", path, token)
    return status in (200, 204), status, body


async def get_relationships(token: str):
    """Raw /users/@me/relationships body (friends/pending/blocked)."""
    status, body = await request("GET", "/users/@me/relationships", token)
    return body if status == 200 and isinstance(body, list) else []


async def redeem_gift(token: str, code: str, channel_id=None):
    """Attempt to redeem a Nitro gift code. Returns (ok, status, body)."""
    payload = {"channel_id": str(channel_id)} if channel_id else {}
    status, body = await request(
        "POST", f"/entitlements/gift-codes/{code}/redeem", token,
        data=json.dumps(payload),
    )
    return status == 200, status, body


def _clean_emoji(emoji: str) -> str:
    """`<:name:id>` / `<a:name:id>` -> `name:id` (what the API wants).

    Stored rules keep the brackets users type; the endpoint rejects them
    with 400 emoji_id NUMBER_TYPE_COERCE, so normalize on every send.
    """
    text = (emoji or "").strip()
    match = re.match(r"^<a?:([A-Za-z0-9_~]+):(\d+)>$", text)
    if match:
        return f"{match.group(1)}:{match.group(2)}"
    return text


async def push_presence(ws, activities: list = None, status: str = "online", game: dict = None):
    # Match the working examples/despise shape exactly: the deprecated
    # legacy `game` field collapses multi-activity presences down to a
    # single card, so only the modern `activities` array is sent.
    if activities is None:
        activities = [game] if game else []
    payload = {
        "since": 0,
        "status": status,
        "afk": False,
        "activities": list(activities),
    }
    await ws.send(json.dumps({"op": 3, "d": payload}))


async def clear_presence_ws(ws, status: str = "online"):
    await push_presence(ws, [], status)


async def subscribe_guild_activities(ws, guild_id, channels=None):
    """op14 guild subscription with activities enabled.

    Mirrors what the official client sends when opening a profile: only
    subscribed guilds stream presences, so an explicit subscribe is what
    makes Discord deliver them (plain member queries can come back
    presence-less for unsubscribed guilds). channels maps channel ids to
    member ranges, e.g. {"123": [[0, 99]]}; empty means activities only.
    """
    await ws.send(json.dumps({
        "op": 14,
        "d": {
            "guild_id": str(guild_id),
            "typing": False,
            "threads": False,
            "activities": True,
            "channels": channels or {},
        },
    }))
