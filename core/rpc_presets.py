

from core import rpc

CRUNCHYROLL_APP_ID = "981509069309354054"

# Console presence app ids — the same application ids the official
# PlayStation / Xbox Discord integrations push (from Nevermore's rpc).
PLAYSTATION_APP_ID = "1470539864909943067"
XBOX_APP_ID = "622174530214821906"

# Meta loop logo (Wikimedia Commons, File:Meta-Logo.png — verified live).
# Shipped as the quest preset's default large artwork so the activity shows
# the blue loop icon instead of the "?" placeholder with zero setup.
META_QUEST_LOGO = "https://upload.wikimedia.org/wikipedia/commons/a/ab/Meta-Logo.png"

# The application id Discord's own Quest client uses for Quest rich
# presence (from examples/rpc/metaquest.txt). Activities pushed with this
# app id + platform "meta_quest" render as a genuine Meta Quest session.
META_QUEST_APP_ID = "1148638477487706185"

# Gateway platform tag for the Meta Quest activity. shadowcord's Activity
# class has no platform slot, so core/rpc.build_activity emits this raw
# field into the op-3 activity dict directly (same payload discord.py-self
# produces via ActivityPlatform.meta_quest).
META_QUEST_PLATFORM = "meta_quest"


def crunchyroll_state(**overrides) -> dict:
    state = rpc.default_state()
    state.update(
        {
            "preset": "crunchyroll",
            "type": "watching",
            "name": "Crunchyroll",
            "details": "",
            "state": "",
            "large_image": "",
            "large_text": "",
            "small_image": "",
            "small_text": "",
            "application_id": CRUNCHYROLL_APP_ID,
            "buttons": [],
        }
    )
    state.update(overrides)
    return state


def merge_crunchyroll(current: dict, **fields) -> dict:
    if current.get("preset") == "crunchyroll":
        base = crunchyroll_state()
        for key in base:
            if (
                key != "application_id"
                and key in current
                and current[key] not in ("", None, [])
            ):
                base[key] = current[key]
        base.update(fields)
        return base
    return crunchyroll_state(**fields)


def parse_set_line(text: str) -> dict:
    text = (text or "").strip()
    if not text:
        return {}
    if "|" in text:
        anime, episode = text.split("|", 1)
        return {"details": anime.strip()[:128], "state": episode.strip()[:128]}
    return {"details": text[:128]}


def quest_state(**overrides) -> dict:
    """'Meta Quest' activity preset — clean on start (owner-only).

    Nothing is pre-filled: no name, details, state or artwork. The card
    shows only what Discord derives from the Meta Quest application id +
    platform tag — the Quest icon — until the user sets fields themselves.
    """
    state = rpc.default_state()
    state.update(
        {
            "preset": "quest",
            "type": "playing",
            "name": "",
            "details": "",
            "state": "",
            "large_image": "",
            "large_text": "",
            "small_image": "",
            "small_text": "",
            "buttons": [],
            "application_id": META_QUEST_APP_ID,
            "platform": META_QUEST_PLATFORM,
        }
    )
    state.update(overrides)
    return state


def merge_quest(current: dict, **fields) -> dict:
    if current.get("preset") == "quest":
        base = quest_state()
        for key in base:
            if (
                # application_id stays pinned to the Quest app; buttons are
                # never inherited — the Quest card must not show an
                # attribution/button row (see build_activity).
                key not in ("application_id", "buttons")
                and key in current
                and current[key] not in ("", None, [])
            ):
                base[key] = current[key]
        base.update(fields)
        return base
    return quest_state(**fields)


def _console_state(preset: str, label: str, app_id: str, **overrides) -> dict:
    state = rpc.default_state()
    state.update(
        {
            "preset": preset,
            "type": "playing",
            "name": label,
            "details": "",
            "state": "",
            "large_image": "",
            "large_text": "",
            "small_image": "",
            "small_text": "",
            "application_id": app_id,
            "buttons": [],
        }
    )
    state.update(overrides)
    return state


def playstation_state(**overrides) -> dict:
    return _console_state("playstation", "PlayStation", PLAYSTATION_APP_ID, **overrides)


def xbox_state(**overrides) -> dict:
    return _console_state("xbox", "Xbox", XBOX_APP_ID, **overrides)


def merge_console(current: dict, preset: str, **fields) -> dict:
    """Merge fields into a console preset, preserving current values."""
    makers = {"playstation": playstation_state, "xbox": xbox_state}
    maker = makers.get(preset, playstation_state)
    if current.get("preset") == preset:
        base = maker()
        for key in base:
            if (
                key != "application_id"
                and key in current
                and current[key] not in ("", None, [])
            ):
                base[key] = current[key]
        base.update(fields)
        return base
    return maker(**fields)


def parse_kv(text: str) -> dict:
    """Nevermore-style ``key=value key=value`` parser.

    Supports the console/ spotify style arguments:
        rpc playstation name=Fortnite state=Ranked
        rpc xbox details="in a party" large=https://...
    Quoted values may contain spaces. Single value wins on repeats.
    """
    import shlex

    try:
        tokens = shlex.split(text or "")
    except ValueError:  # unbalanced quotes — fall back to naive split
        tokens = (text or "").split()
    out = {}
    for token in tokens:
        if "=" not in token:
            continue
        key, _, value = token.partition("=")
        key = key.strip().lower()
        value = value.strip()
        if key and value:
            out[key] = value
    return out


CONSOLE_KEYS = {
    "name": "name",
    "details": "details",
    "state": "state",
    "large": "large_image",
    "largeimage": "large_image",
    "large_image": "large_image",
    "small": "small_image",
    "smallimage": "small_image",
    "small_image": "small_image",
    "largetext": "large_text",
    "large_text": "large_text",
    "smalltext": "small_text",
    "small_text": "small_text",
}

# key=value aliases for the Meta Quest preset, matching the field names
# used by examples/rpc/metaquest.txt (imglink=, badge=, ...).
QUEST_KEYS = {
    "name": "name",
    "details": "details",
    "title": "details",
    "state": "state",
    "status": "state",
    "imglink": "large_image",
    "image": "large_image",
    "large": "large_image",
    "largeimage": "large_image",
    "large_image": "large_image",
    "cover": "large_image",
    "badge": "small_image",
    "small": "small_image",
    "smallimage": "small_image",
    "small_image": "small_image",
    "largetext": "large_text",
    "large_text": "large_text",
    "smalltext": "small_text",
    "small_text": "small_text",
}
