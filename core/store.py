import copy
import json
import os
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
CONFIG_PATH = DATA_DIR / "config.json"
PROTECT_PATH = DATA_DIR / "protect.json"
SNIPES_PATH = DATA_DIR / "snipes.json"
HOSTED_PATH = DATA_DIR / "hosted_tokens.json"
LYRICSYNC_PATH = DATA_DIR / "lyricsync.json"
GIFT_CACHE_PATH = DATA_DIR / "gift_cache.json"

# hosted token registry always lives in the main data folder
HOSTED_REGISTRY_PATH = ROOT / "data" / "hosted_tokens.json"
GLOBAL_STATUS_PATH = ROOT / "data" / "global_status.json"


def use_host_data(host_id: str):
    global DATA_DIR, CONFIG_PATH, PROTECT_PATH, SNIPES_PATH, LYRICSYNC_PATH, GIFT_CACHE_PATH
    host_dir = ROOT / "data" / "hosts" / str(host_id)
    DATA_DIR = host_dir
    CONFIG_PATH = host_dir / "config.json"
    PROTECT_PATH = host_dir / "protect.json"
    SNIPES_PATH = host_dir / "snipes.json"
    LYRICSYNC_PATH = host_dir / "lyricsync.json"
    GIFT_CACHE_PATH = host_dir / "gift_cache.json"

DEFAULT_CONFIG = {
    "prefix": {"main": "!", "subs": []},
    "antiafk": {"enabled": True},
    "antigc": {
        "enabled": False,
        "whitelist": [],
        "blacklist": [],
        "silent": False,
        "send_leave_msg": True,
        "leave_message": "dont know you",
        "rename_on_leave": "",
        "remove_blacklisted": True,
        "webhook_url": None,
        "auto_block": False,
    },
    "reactions": {
        "normal": {"cycles": {}, "multiple": {}},
        "super": {"cycles": {}, "multiple": {}},
        # Anti-limit pacing (seconds between sends). Super reacts use the
        # faster super_delay; 429 backoff applies on top of both.
        "delay": 1.0,
        "super_delay": 0.3,
    },
    "session": {"hook": "web", "status": "online", "status_by_platform": {}},
    "session_command_admin_only": True,
    "session_command_authorized_ids": [],
    "gifts": {
        "enabled": False,
        "delay": 1.5,
        "webhook_url": None,
    },
    "rpc": {
        "auto": False,
        "rotate": False,
        "presets": {},
    },
    "guild_rotation": {
        "enabled": False,
        "delay": 120,
        "guild_ids": [],
    },
    "birthdays": {},
    "word_filters": {},
    # Quest automation (!quest) — speed is the video-progress multiplier,
    # claim auto-claims finished rewards (hCaptcha-gated, off by default).
    "quests": {"speed": 1.0, "claim": False},
    # Passive profile-history tracker (!history start) — writes to
    # tracker/history.db, the same DB the standalone tracker uses.
    "history": {"tracking": False, "refresh_minutes": 60},
    # Optional outbound proxy — see core/proxy.py.
    "proxy": {"enabled": False, "url": ""},
    # Shared webhook used by sniper/antigc/history notifications
    # when their own webhook_url is not set (!webhook to configure).
    "webhook": {"enabled": False, "url": "", "color": "0x9B59B6", "img": "", "name": "nexus"},
    "developer_ids": [],
    "dev": {
        "autoreload": True,
        "autoreload_seconds": 2,
    },
}

_lock = threading.Lock()


def _write_json(path: Path, data, *, ensure_ascii=True, retries=5):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=ensure_ascii)
    tmp = path.with_suffix(".tmp")

    for attempt in range(retries):
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(payload)
            try:
                os.replace(tmp, path)
            except PermissionError:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(payload)
                try:
                    tmp.unlink()
                except OSError:
                    pass
            return
        except PermissionError:
            if attempt + 1 >= retries:
                raise
            time.sleep(0.05 * (attempt + 1))


def _ensure_data():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_PATH.exists():
        _write_json(CONFIG_PATH, copy.deepcopy(DEFAULT_CONFIG))
    if not PROTECT_PATH.exists():
        _write_json(PROTECT_PATH, ["hold on ", "still here ", "not afk "])
    if not SNIPES_PATH.exists():
        _write_json(SNIPES_PATH, {"deleted": [], "edited": []})
    if not HOSTED_REGISTRY_PATH.exists():
        _write_json(HOSTED_REGISTRY_PATH, [])
    if not GIFT_CACHE_PATH.exists():
        _write_json(GIFT_CACHE_PATH, {"links": [], "stats": {}})


def load_config() -> dict:
    _ensure_data()
    with _lock:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    merged = copy.deepcopy(DEFAULT_CONFIG)
    for key, value in data.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key].update(value)
        else:
            merged[key] = value
    return merged


def save_config(data: dict):
    with _lock:
        _write_json(CONFIG_PATH, data)


def get_prefixes() -> list:
    cfg = load_config()
    main = cfg["prefix"]["main"]
    subs = [p for p in cfg["prefix"]["subs"] if p and p != main]
    return [main] + subs


def set_main_prefix(prefix: str):
    cfg = load_config()
    cfg["prefix"]["main"] = prefix
    save_config(cfg)


def add_sub_prefix(prefix: str) -> bool:
    cfg = load_config()
    subs = cfg["prefix"]["subs"]
    if prefix in subs or prefix == cfg["prefix"]["main"]:
        return False
    if len(subs) >= 5:
        return False
    subs.append(prefix)
    cfg["prefix"]["subs"] = subs
    save_config(cfg)
    return True


def remove_sub_prefix(prefix: str) -> bool:
    cfg = load_config()
    subs = cfg["prefix"]["subs"]
    if prefix not in subs:
        return False
    cfg["prefix"]["subs"] = [p for p in subs if p != prefix]
    save_config(cfg)
    return True


def section(name: str) -> dict:
    return load_config().get(name, {})


def update_section(name: str, values: dict):
    cfg = load_config()
    block = cfg.get(name, {})
    block.update(values)
    cfg[name] = block
    save_config(cfg)


def load_json(path: Path, default):
    _ensure_data()
    if not path.exists():
        _write_json(path, default, ensure_ascii=False)
        return copy.deepcopy(default)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data):
    _write_json(path, data, ensure_ascii=False)
