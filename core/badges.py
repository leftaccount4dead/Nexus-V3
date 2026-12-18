"""Game-detection telemetry for the Game Time / Game Variety badges.

Discord credits both badges off the *analytics* pipeline, not the Rich
Presence card.  The desktop client's game-detection module POSTs
``running_game_heartbeat`` / ``launch_game`` events to ``/api/v9/science``;
the backend aggregates ``duration_tracked_ms`` per ``game_id`` into Game Time
and counts distinct ``game_id``s into Game Variety.  Pushing a presence card
alone moves neither counter.

The mechanics that make events actually *credit* (rather than 204-and-drop)
were reverse-engineered from working implementations and match the in-repo
``examples/despise`` client's super-properties contract:

* ``executable_fingerprint`` must be a stable 146-byte client fingerprint
  derived from the user id — a per-game hash is rejected.
* ``X-Super-Properties`` must carry ``launch_signature`` and
  ``client_heartbeat_session_id`` that are IDENTICAL to the ones inside the
  events, plus a ``client_launch_id``.  Otherwise the events look unattached
  to a real client session and are silently dropped.
* Event order is initial heartbeat -> ``launch_game`` -> final heartbeat.
* ``event_sequence_number`` is monotonic across the whole run, not per game.
* The full duration is claimed instantly in one batch with backdated
  timestamps — waiting in real time gains nothing.

Everything here is fail-soft: a rejected batch is reported, never raised.
"""

import asyncio
import base64
import hashlib
import json
import random
import struct
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

from core import api, store

DETECTABLE_PATH = store.DATA_DIR / "detectable_games.json"
BADGES_PATH = store.DATA_DIR / "badge_sessions.json"

CATALOG_SOURCES = (
    "https://discord.com/api/v9/applications/detectable",
    "https://cdn.discordapp.com/detectables/games.json",
)

# The real client paces science batches; larger bodies 400 and faster
# cadences 429.
BATCH_SIZE = 25
BATCH_DELAY = 0.45


def _default_state() -> dict:
    return {"claimed_games": [], "total_hours": 0.0, "runs": 0}


def load_state() -> dict:
    merged = _default_state()
    merged.update(store.load_json(BADGES_PATH, _default_state()))
    return merged


def save_state(state: dict):
    store.save_json(BADGES_PATH, state)


# --------------------------------------------------------------------------
# detectable catalog
# --------------------------------------------------------------------------


def _pick_executable(app: dict):
    """Best (os, name, path) triple for a catalog entry.

    The detectable catalog ships only a *relative* executable name (e.g.
    ``rocketleague.exe`` or ``win64/valorant-win64-shipping.exe``), never a
    full install path, so "path" here is that same relative name — it is what
    the real client matches its own process listing against.

    Only win32 (then darwin) executables count as detectable for badge
    purposes: a mobile- or console-only title has no PC binary for Discord
    to have seen, so crediting it would be a tell.
    """
    execs = app.get("executables") or []
    if isinstance(execs, dict):
        execs = [execs]
    win = [e for e in execs if str(e.get("os", "")).lower() == "win32"]
    mac = [e for e in execs if str(e.get("os", "")).lower() in ("darwin", "mac")]
    chosen = (win or mac or [None])[0]
    if not chosen:
        return None
    name = str(chosen.get("name") or "").strip()
    if not name or name.startswith(">"):
        return None
    os_name = str(chosen.get("os", "win32")).lower()
    if os_name == "darwin":
        os_name = "mac"
    return os_name, name, name


@dataclass
class Game:
    """One playable entry from the detectable catalog."""

    app_id: str
    name: str
    exe_name: str
    exe_path: str
    platform: str = "desktop"
    exe_os: str = "win32"


def _normalize(catalog: list) -> list:
    games = []
    for app in catalog:
        if not isinstance(app, dict):
            continue
        app_id = str(app.get("id") or "").strip()
        name = str(app.get("name") or "").strip()
        if not app_id or not name:
            continue
        picked = _pick_executable(app)
        if not picked:
            continue
        os_name, exe_name, exe_path = picked
        games.append(Game(app_id, name, exe_name, exe_path, "desktop", os_name))
    seen, out = set(), []
    for game in games:
        if game.app_id in seen:
            continue
        seen.add(game.app_id)
        out.append(game)
    out.sort(key=lambda g: g.name.lower())
    return out


def _cache_payload(games: list, cached_at: int) -> dict:
    return {
        "cached_at": cached_at,
        "count": len(games),
        # Same shape _normalize parses, so a warm cache re-reads identically
        # (notably the real executable os, which the filter keys on).
        "games": [
            {"id": g.app_id, "name": g.name, "executables": [{"os": g.exe_os, "name": g.exe_name}]}
            for g in games
        ],
    }


async def fetch_catalog(token: str, *, refresh: bool = False) -> list:
    """Detectable-games catalog, cached on disk for a week."""
    if not refresh and DETECTABLE_PATH.exists():
        try:
            with open(DETECTABLE_PATH, "r", encoding="utf-8") as fh:
                blob = json.load(fh)
            if time.time() - float(blob.get("cached_at") or 0) < 7 * 86400:
                games = _normalize(blob.get("games") or [])
                if games:
                    return games
        except Exception:
            pass

    for url in CATALOG_SOURCES:
        status, body = await api.request("GET", url, token)
        if status != 200 or not isinstance(body, list):
            continue
        games = _normalize(body)
        if games:
            store.save_json(DETECTABLE_PATH, _cache_payload(games, int(time.time())))
            return games

    if DETECTABLE_PATH.exists():
        try:
            with open(DETECTABLE_PATH, "r", encoding="utf-8") as fh:
                return _normalize(json.load(fh).get("games") or [])
        except Exception:
            pass
    return []


async def find_games(token: str, query: str, *, limit: int = 12) -> list:
    """Fuzzy-ish lookup over the catalog by name."""
    games = await fetch_catalog(token)
    q = (query or "").strip().lower()
    if not q:
        return games[:limit]
    exact, starts, contains = [], [], []
    for game in games:
        name = game.name.lower()
        if name == q:
            exact.append(game)
        elif name.startswith(q):
            starts.append(game)
        elif q in name:
            contains.append(game)
    return (exact + starts + contains)[:limit]


# --------------------------------------------------------------------------
# client context: the ids + fingerprint that make events credit
# --------------------------------------------------------------------------


def _sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def build_fingerprint(user_id: str) -> str:
    """Stable 146-byte client executable fingerprint, base64.

    Mirrors the desktop client's PE-fingerprint layout: a fixed header, a
    machine/user section, then a per-user XOR mask.  It must be STABLE per
    user (the same across every game) — Discord correlates repeat sessions by
    it, and a per-game value reads as fabricated.
    """
    user_id = str(user_id)
    out = bytearray(146)
    out[0] = 1
    out[1] = 3
    struct.pack_into("<I", out, 2, 45829120)
    struct.pack_into("<I", out, 6, 0)
    struct.pack_into("<I", out, 10, 1700000000)
    struct.pack_into("<I", out, 14, 50000000)
    out[18:50] = _sha256(b"header")
    # Machine section: a stable per-install marker, not a random uuid per run.
    out[50:82] = _sha256(f"nexus-{user_id}".encode())
    out[82:114] = _sha256(b"sections")
    out[114:146] = _sha256(b"cert")
    key = _sha256(f"{user_id}https://discord.com/careers".encode())
    for i in range(1, len(out)):
        out[i] ^= key[(i - 1) & 31]
    return base64.b64encode(bytes(out)).decode()


@dataclass
class ClientContext:
    """Everything a science batch needs to look like one real client session."""

    token: str
    user_id: str
    analytics_token: str
    client_launch_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    launch_signature: str = field(default_factory=lambda: str(uuid.uuid4()))
    heartbeat_session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    sequence: int = 0
    fingerprint: str = ""

    def __post_init__(self):
        if not self.fingerprint:
            self.fingerprint = build_fingerprint(self.user_id)

    def next_seq(self) -> int:
        self.sequence += 1
        return self.sequence

    def super_properties(self) -> str:
        """X-Super-Properties carrying the ids the events reference.

        This is the link Discord validates: the header's launch_signature /
        client_heartbeat_session_id must match the ones inside the events, or
        the batch is dropped despite a 204.
        """
        props = {
            "os": "Windows",
            "browser": "Discord Client",
            "release_channel": "stable",
            "client_version": "1.0.9253",
            "os_version": "10.0.26200",
            "os_arch": "x64",
            "app_arch": "x64",
            "system_locale": "en-US",
            "has_client_mods": False,
            "browser_user_agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) discord/1.0.9253 Chrome/148.0.7778.280 "
                "Electron/42.7.1 Safari/537.36"
            ),
            "browser_version": "42.7.1",
            "os_sdk_version": "26200",
            "client_build_number": 594031,
            "native_build_number": 88414,
            "client_event_source": None,
            "client_app_state": "focused",
            "client_launch_id": self.client_launch_id,
            "launch_signature": self.launch_signature,
            "client_heartbeat_session_id": self.heartbeat_session_id,
        }
        return base64.b64encode(
            json.dumps(props, separators=(",", ":")).encode()
        ).decode()

    def headers(self) -> dict:
        return {"X-Super-Properties": self.super_properties()}


async def build_context(bot) -> Optional[ClientContext]:
    """Fetch the analytics token and assemble a ClientContext."""
    status, body = await api.request(
        "GET", "/users/@me?with_analytics_token=true", bot.http.token
    )
    if status != 200 or not isinstance(body, dict):
        return None
    analytics = body.get("analytics_token") or body.get("analyticsToken")
    user_id = str(body.get("id") or "")
    if not analytics or not user_id:
        return None
    return ClientContext(
        token=bot.http.token,
        user_id=user_id,
        analytics_token=str(analytics),
    )


# --------------------------------------------------------------------------
# event construction
# --------------------------------------------------------------------------


def _base_launch(ctx: ClientContext, game: Game, now: int, fingerprint: str) -> dict:
    """launch_game properties, shaped like the desktop client's."""
    return {
        "client_track_timestamp": now,
        "client_heartbeat_session_id": ctx.heartbeat_session_id,
        "game": game.name,
        "game_id": game.app_id,
        "verified": True,
        "elevated": False,
        "is_launcher": False,
        "game_platform": game.platform,
        "detection_method": "verified_game",
        "is_overlay_enabled": False,
        "is_overlay_game_enabled": True,
        "is_overlay_game_source": "OOP_DEFAULT_DATABASE",
        "fullscreen_type": "UNKNOWN",
        "hardware_display_count": 1,
        "overlay_method": "Disabled",
        "activity_status_enabled": True,
        "activity_status_shared_guilds": [],
        "current_user_status": "online",
        "game_detection_enabled": True,
        "executable_path": game.exe_path,
        "voice_channel_id": None,
        "voice_channel_type": None,
        "voice_channel_bitrate": None,
        "voice_channel_guild_id": None,
        "hidden_by_distributor": False,
        "game_metadata": None,
        "executable_fingerprint": fingerprint,
        "client_performance_cpu": None,
        "client_performance_memory": None,
        "cpu_core_count": None,
        "accessibility_features": 0,
        "rendered_locale": "en-US",
        "launch_signature": ctx.launch_signature,
        "client_rtc_state": None,
        "client_app_state": "focused",
        "client_send_timestamp": now,
    }


def session_events(ctx: ClientContext, game: Game, duration_ms: int,
                   *, backdate_ms: int = 0) -> list:
    """One full play session: initial heartbeat -> launch_game -> final heartbeat.

    `backdate_ms` shifts the whole session into the past so a batch of games
    doesn't look like a hundred simultaneous launches.
    """
    duration_ms = max(360_000, int(duration_ms))   # >= 6 min, like the client
    now = int(time.time() * 1000) - int(backdate_ms)
    start = max(0, now - duration_ms)
    session_id = str(uuid.uuid4())
    jitter = random.randint(120, 570)

    def hb(ts: int, *, initial: bool, final: bool, tracked: int) -> dict:
        return {
            "type": "running_game_heartbeat",
            "properties": {
                "client_track_timestamp": ts,
                "client_heartbeat_session_id": ctx.heartbeat_session_id,
                "event_sequence_number": ctx.next_seq(),
                "game_id": game.app_id,
                "game_name": game.name,
                "game_metadata": None,
                "game_executable": game.exe_name,
                "game_detection_enabled": True,
                "initial_heartbeat": initial,
                "final_heartbeat": final,
                "game_session_id": session_id,
                "duration_tracked_ms": tracked,
                "rtc_connection_id": None,
                "media_session_id": None,
                "launch_signature": ctx.launch_signature,
                "client_app_state": "focused",
                "client_send_timestamp": ts,
            },
        }

    launch = {
        "type": "launch_game",
        "properties": _base_launch(ctx, game, start + jitter, ctx.fingerprint),
    }

    events = [
        hb(start, initial=True, final=False, tracked=0),
        launch,
        hb(now, initial=False, final=True, tracked=duration_ms),
    ]
    # Assign sequence numbers in the order the events are actually sent so
    # they read as strictly monotonic, like the client's stream.
    for event in events:
        event["properties"]["event_sequence_number"] = ctx.next_seq()
    return events


async def post_events(ctx: ClientContext, events: list) -> bool:
    """Batch POST to /science with the matching super-properties header.

    204 == accepted.  A 401/403 means the analytics token went stale.
    """
    if not events:
        return True
    ok = True
    for i in range(0, len(events), 75):   # ~25 sessions (3 events each)
        chunk = events[i : i + 75]
        status, _body = await api.request(
            "POST",
            "/science",
            ctx.token,
            data=json.dumps({"token": ctx.analytics_token, "events": chunk}),
            headers=ctx.headers(),
        )
        if status not in (200, 202, 204):
            ok = False
        if i + 75 < len(events):
            await asyncio.sleep(BATCH_DELAY)
    return ok


# --------------------------------------------------------------------------
# high-level claims
# --------------------------------------------------------------------------


async def claim_games(ctx: ClientContext, games: list, hours_each: float,
                      *, stagger_minutes: float = 25.0,
                      batch_size: int = 5, delay: float = 4.0,
                      progress=None) -> dict:
    """Claim `games` as played for `hours_each` each, instantly.

    Each game's session is backdated by a growing stagger so the batch reads
    as a history of play rather than a burst.
    """
    duration_ms = int(hours_each * 3600 * 1000)
    accepted, failed = [], 0
    stagger_ms = int(stagger_minutes * 60 * 1000)

    for offset in range(0, len(games), batch_size):
        chunk = games[offset : offset + batch_size]
        events = []
        for idx, game in enumerate(chunk):
            # game index within the whole run -> backdate so sessions spread out
            global_index = offset + idx
            events.extend(
                session_events(ctx, game, duration_ms, backdate_ms=global_index * stagger_ms)
            )
        if await post_events(ctx, events):
            accepted.extend(chunk)
        else:
            failed += 1
        if progress:
            try:
                progress(len(accepted), len(games), failed)
            except Exception:
                pass
        if offset + batch_size < len(games):
            await asyncio.sleep(delay)

    _record_hours(len(accepted) * hours_each, [g.name for g in accepted])
    return {"accepted": len(accepted), "failed_batches": failed, "hours": len(accepted) * hours_each}


async def claim_hours(ctx: ClientContext, games: list, total_hours: float,
                      *, batch_size: int = 25, delay: float = 0.45,
                      progress=None) -> dict:
    """Spread `total_hours` across `games` and claim it in one pass."""
    if not games:
        return {"accepted": 0, "failed_batches": 0, "hours": 0.0}
    per_game = total_hours / len(games)
    duration_ms = int(per_game * 3600 * 1000)
    accepted, failed = 0, 0

    for offset in range(0, len(games), batch_size):
        chunk = games[offset : offset + batch_size]
        events = []
        for game in chunk:
            events.extend(session_events(ctx, game, duration_ms))
        if await post_events(ctx, events):
            accepted += len(chunk)
        else:
            failed += 1
        if progress:
            try:
                progress(accepted, len(games), failed)
            except Exception:
                pass
        if offset + batch_size < len(games):
            await asyncio.sleep(delay)

    credited = accepted * per_game
    _record_hours(credited, [])
    return {"accepted": accepted, "failed_batches": failed, "hours": credited}


def _record_hours(hours: float, names: list):
    state = load_state()
    state["total_hours"] = float(state.get("total_hours") or 0) + float(hours)
    state["runs"] = int(state.get("runs") or 0) + 1
    claimed = list(state.get("claimed_games") or [])
    for name in names:
        if name not in claimed:
            claimed.append(name)
    state["claimed_games"] = claimed[-1000:]
    save_state(state)


# --------------------------------------------------------------------------
# tiers
# --------------------------------------------------------------------------

GAME_TIME_TIERS = [
    (1, "NOVICE"), (10, "ROOKIE"), (50, "GAMER"), (100, "DEDICATED"),
    (250, "HARDCORE"), (500, "SEASONED"), (1000, "VETERAN"),
    (2500, "ELITE"), (5000, "LEGEND"),
]

GAME_VARIETY_TIERS = [
    (2, "ENTHUSIAST"), (25, "AFICIONADO"), (50, "CONNOISSEUR"), (100, "UNBOUND"),
]


def tier_for_hours(hours: float) -> tuple:
    """(label, current_threshold, next_threshold) for Game Time (hours)."""
    label, current = GAME_TIME_TIERS[0][1], GAME_TIME_TIERS[0][0]
    for threshold, name in GAME_TIME_TIERS:
        if hours >= threshold:
            label, current = name, threshold
    upcoming = next((t for t, _ in GAME_TIME_TIERS if t > hours), None)
    return label, current, upcoming


def tier_for_variety(count: int) -> tuple:
    """(label, next_threshold) for Game Variety (distinct games played)."""
    label = "NEWCOMER"
    for threshold, name in GAME_VARIETY_TIERS:
        if count >= threshold:
            label = name
    upcoming = next((t for t, _ in GAME_VARIETY_TIERS if t > count), None)
    return label, upcoming


def format_hours(hours: float) -> str:
    return f"{float(hours):.2f}h"
