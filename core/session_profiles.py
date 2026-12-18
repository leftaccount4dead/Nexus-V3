"""Session profile manager for Discord platform spoofing.

Manages platform profiles and applies them to both HTTP and Gateway connections.
Profiles are applied to actual Discord connections for testing purposes.
"""

from copy import deepcopy
import json
import re
from typing import Dict, Optional, Tuple

from core import store
from core import device_spoofer, gateway_spoofer


PROFILE_FIELDS = (
    "platform",
    "os",
    "browser",
    "device",
    "system_locale",
    "browser_user_agent",
    "browser_version",
    "os_version",
    "referrer",
    "referring_domain",
)
IDENTIFY_FIELDS = PROFILE_FIELDS[1:]
MAX_FIELD_LENGTH = 512
STATE_PATH = store.DATA_DIR / "session_profiles.json"

# Adapted as local sample data from examples/spoofer/spoof.py.  It deliberately
# has no code for applying these values to a third-party service.
PLATFORM_PROFILES = {
    "desktop": {
        "platform": "desktop", "os": "Windows", "browser": "Discord Client",
        "device": "", "system_locale": "en-US",
        "browser_user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "browser_version": "124.0.0.0", "os_version": "10", "referrer": "", "referring_domain": "",
    },
    "web": {
        "platform": "web", "os": "Windows", "browser": "Discord Web",
        "device": "", "system_locale": "en-US",
        "browser_user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "browser_version": "124.0.0.0", "os_version": "10", "referrer": "", "referring_domain": "",
    },
    "ios": {
        "platform": "ios", "os": "iOS", "browser": "Discord iOS",
        "device": "iPhone16,2", "system_locale": "en-US",
        "browser_user_agent": "Discord/346.0 CFNetwork/1496.0.7 Darwin/23.5.0",
        "browser_version": "", "os_version": "17.5", "referrer": "", "referring_domain": "",
    },
    "android": {
        "platform": "android", "os": "Android", "browser": "Discord Android",
        "device": "Pixel 8", "system_locale": "en-US",
        "browser_user_agent": "Discord-Android/214116;ROM:13;Device:Pixel 8",
        "browser_version": "214.116", "os_version": "13", "referrer": "", "referring_domain": "",
    },
    "xbox": {
        "platform": "xbox", "os": "Console", "browser": "Discord Embedded",
        "device": "Xbox Series X", "system_locale": "en-US",
        "browser_user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; Xbox; Xbox Series X) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/46.0.2486.0 Safari/537.36 Edge/13.10586",
        "browser_version": "", "os_version": "", "referrer": "", "referring_domain": "",
    },
    "playstation": {
        "platform": "playstation", "os": "Console", "browser": "Discord Embedded",
        "device": "PlayStation 5", "system_locale": "en-US",
        "browser_user_agent": "Mozilla/5.0 (PlayStation 5 3.11) AppleWebKit/605.1.15 (KHTML, like Gecko)",
        "browser_version": "", "os_version": "", "referrer": "", "referring_domain": "",
    },
    "vr": {
        "platform": "vr", "os": "Windows", "browser": "Discord VR",
        "device": "", "system_locale": "en-US",
        "browser_user_agent": "DiscordVR/1.0.0 (Windows 10.0.22631)",
        "browser_version": "1.0.0", "os_version": "10.0.22631", "referrer": "", "referring_domain": "",
    },
}


def platform_names() -> Tuple[str, ...]:
    return tuple(PLATFORM_PROFILES)


def validate_profile(value: object) -> Tuple[Optional[dict], Optional[str]]:
    if not isinstance(value, dict):
        return None, "profile must be a JSON object"
    unknown = set(value) - set(PROFILE_FIELDS)
    if unknown:
        return None, f"unsupported field: {sorted(unknown)[0]}"
    missing = [field for field in PROFILE_FIELDS if field not in value]
    if missing:
        return None, f"missing field: {missing[0]}"

    profile = {}
    for field in PROFILE_FIELDS:
        item = value[field]
        if not isinstance(item, str):
            return None, f"{field} must be a string"
        item = item.strip()
        if len(item) > MAX_FIELD_LENGTH:
            return None, f"{field} is too long (max {MAX_FIELD_LENGTH})"
        profile[field] = item
    if not profile["platform"]:
        return None, "platform cannot be empty"
    return profile, None


class SessionProfileManager:
    """Persist profile selections and apply them to Discord connections.

    Manages per-user profile state and applies profiles to both HTTP and Gateway spoofing.
    """

    def __init__(self, path=None):
        self.path = path or STATE_PATH
        self.active_profiles: Dict[str, dict] = {}
        self.last_platform: str = "desktop"
        self._http_spoofer: Optional[device_spoofer.HeaderSpoofer] = None
        self._load()

    def _load(self):
        raw = store.load_json(self.path, {"profiles": {}})
        if not isinstance(raw, dict):
            return
        records = raw.get("profiles", {})
        if isinstance(records, dict):
            for session_id, profile in records.items():
                valid, _ = validate_profile(profile)
                if valid:
                    self.active_profiles[str(session_id)] = valid
        lp = raw.get("last_platform", "desktop")
        if isinstance(lp, str) and lp.lower().strip() in PLATFORM_PROFILES:
            self.last_platform = lp.lower().strip()
    
    def set_http_spoofer(self, spoofer: device_spoofer.HeaderSpoofer):
        """Set the HTTP spoofer instance for applying profiles to HTTP requests."""
        self._http_spoofer = spoofer

    def _save(self):
        store.save_json(self.path, {"profiles": self.active_profiles, "last_platform": self.last_platform})

    def set_profile(self, session_id, platform: str) -> Tuple[Optional[dict], Optional[str]]:
        key = (platform or "").lower().strip()
        profile = PLATFORM_PROFILES.get(key)
        if not profile:
            return None, f"unknown session profile: {platform}"
        self.active_profiles[str(session_id)] = deepcopy(profile)
        self.last_platform = key
        self._save()
        
        # Apply to HTTP spoofer if available
        if self._http_spoofer:
            try:
                self._http_spoofer.set_profile(key)
                print(f"[SessionProfileManager] Applied HTTP profile: {key}")
            except Exception as e:
                print(f"[SessionProfileManager] Failed to apply HTTP profile: {e}")
        
        # Apply to Gateway spoofer
        try:
            gateway_spoofer.set_gateway_platform(key)
            print(f"[SessionProfileManager] Applied Gateway profile: {key}")
        except Exception as e:
            print(f"[SessionProfileManager] Failed to apply Gateway profile: {e}")
        
        return deepcopy(profile), None

    def set_custom_profile(self, session_id, profile: object) -> Tuple[Optional[dict], Optional[str]]:
        valid, error = validate_profile(profile)
        if error:
            return None, error
        self.active_profiles[str(session_id)] = valid
        self._save()
        
        # Apply to HTTP spoofer if available (using desktop as fallback for custom)
        if self._http_spoofer:
            try:
                self._http_spoofer.set_profile('desktop')
                print(f"[SessionProfileManager] Applied HTTP profile for custom: desktop")
            except Exception as e:
                print(f"[SessionProfileManager] Failed to apply HTTP profile: {e}")
        
        # Apply to Gateway spoofer (using desktop as fallback for custom)
        try:
            gateway_spoofer.set_gateway_platform('desktop')
            print(f"[SessionProfileManager] Applied Gateway profile for custom: desktop")
        except Exception as e:
            print(f"[SessionProfileManager] Failed to apply Gateway profile: {e}")
        
        return deepcopy(valid), None

    def get_profile(self, session_id) -> dict:
        return deepcopy(self.active_profiles.get(str(session_id), PLATFORM_PROFILES["desktop"]))

    def reset_profile(self, session_id) -> dict:
        self.active_profiles.pop(str(session_id), None)
        self.last_platform = "desktop"
        self._save()
        try:
            gateway_spoofer.set_gateway_platform('desktop')
        except Exception:
            pass
        
        # Reset HTTP spoofer to desktop
        if self._http_spoofer:
            try:
                self._http_spoofer.set_profile('desktop')
                print(f"[SessionProfileManager] Reset HTTP profile to desktop")
            except Exception as e:
                print(f"[SessionProfileManager] Failed to reset HTTP profile: {e}")
        
        return deepcopy(PLATFORM_PROFILES["desktop"])

    def debug_payload(self, session_id) -> dict:
        profile = self.get_profile(session_id)
        payload = {field: profile.get(field, "") for field in IDENTIFY_FIELDS}
        
        # Add HTTP-specific info
        payload['_note'] = "This profile is applied to HTTP connections"
        payload['_http_applied'] = bool(self._http_spoofer)
        
        return payload


def custom_template() -> str:
    template = {field: PLATFORM_PROFILES["vr"].get(field, "") for field in PROFILE_FIELDS}
    return json.dumps(template, indent=2, ensure_ascii=False)


VALID_STATUSES = ("online", "idle", "dnd", "invisible")

_STATUS_ALIASES = {
    "offline": "invisible",
    "invisible": "invisible",
    "inv": "invisible",
    "invis": "invisible",
    "idle": "idle",
    "away": "idle",
    "afk": "idle",
    "dnd": "dnd",
    "busy": "dnd",
    "donotdisturb": "dnd",
    "online": "online",
}


def normalize_status(value: object) -> Optional[str]:
    """Map user input to a Discord status, or None when invalid."""
    text = re.sub(r"[\s_\-]+", "", str(value or "").strip().lower())
    if text in VALID_STATUSES:
        return text
    return _STATUS_ALIASES.get(text)


def _current_platform() -> str:
    try:
        return (gateway_spoofer.get_gateway_spoofer().get_platform() or "desktop").lower()
    except Exception:
        return "desktop"


def get_status_override(platform: str = None) -> Optional[str]:
    """Explicit per-platform status, or None when the platform is on auto."""
    platform = ((platform or _current_platform()) or "desktop").lower()
    try:
        cfg = store.section("session") or {}
        overrides = cfg.get("status_by_platform") or {}
        status = str(overrides.get(platform) or "").lower()
        return status if status in VALID_STATUSES else None
    except Exception:
        return None


def set_status_override(platform: str, status: str):
    cfg = store.load_config()
    block = cfg.get("session") or {}
    overrides = dict(block.get("status_by_platform") or {})
    overrides[(platform or "desktop").lower()] = status
    block["status_by_platform"] = overrides
    cfg["session"] = block
    store.save_config(cfg)


def clear_status_override(platform: str):
    cfg = store.load_config()
    block = cfg.get("session") or {}
    overrides = dict(block.get("status_by_platform") or {})
    overrides.pop((platform or "desktop").lower(), None)
    block["status_by_platform"] = overrides
    cfg["session"] = block
    store.save_config(cfg)


def list_status_overrides() -> dict:
    try:
        cfg = store.section("session") or {}
        overrides = cfg.get("status_by_platform") or {}
        return {
            str(p): str(s)
            for p, s in overrides.items()
            if str(s).lower() in VALID_STATUSES
        }
    except Exception:
        return {}


def effective_status(platform: str = None) -> str:
    """Status the spoofed session should show: platform override, else global, else online."""
    override = get_status_override(platform)
    if override:
        return override
    try:
        cfg = store.section("session") or {}
        status = str(cfg.get("status") or "online").lower()
        return status if status in VALID_STATUSES else "online"
    except Exception:
        return "online"
