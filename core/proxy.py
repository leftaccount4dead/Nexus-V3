"""Optional outbound proxy support (inspired by Nevermore's --proxy flag).

Config lives in data/config.json under the "proxy" section:

    "proxy": {"enabled": false, "url": ""}

core/api.request() consults get_proxy() on every call, so flipping the
proxy here routes ALL REST traffic (and, if you point your hosting at it,
whatever else reads this section).  Nothing uses it unless you enable it.

Accepted URL formats:
    http://user:pass@host:port
    socks5://user:pass@host:port
    http://host:port
"""

import time

import aiohttp

from core import store

SECTION = "proxy"


def _section() -> dict:
    cfg = store.section(SECTION) or {}
    return {
        "enabled": bool(cfg.get("enabled", False)),
        "url": str(cfg.get("url", "") or "").strip(),
    }


def get_proxy() -> str:
    """Active proxy URL, or "" when disabled/unset."""
    cfg = _section()
    if not cfg["enabled"] or not cfg["url"]:
        return ""
    return cfg["url"]


def set_proxy(url: str) -> dict:
    url = (url or "").strip().strip("<>").strip()
    cfg = _section()
    cfg["url"] = url
    store.update_section(SECTION, cfg)
    return _section()


def enable() -> dict:
    cfg = _section()
    if not cfg["url"]:
        raise ValueError("no proxy configured — set one first")
    cfg["enabled"] = True
    store.update_section(SECTION, cfg)
    return _section()


def disable() -> dict:
    store.update_section(SECTION, {"enabled": False})
    return _section()


def remove() -> dict:
    """Forget the proxy entirely (url + enabled)."""
    store.update_section(SECTION, {"enabled": False, "url": ""})
    return _section()


def status() -> dict:
    cfg = _section()
    url = cfg["url"]
    if url:
        # Never echo credentials back into chat.
        masked = url.split("@")[-1] if "@" in url else url
        scheme = url.split("://", 1)[0] if "://" in url else "http"
        cfg["display"] = f"{scheme}://{masked}"
    else:
        cfg["display"] = "not configured"
    return cfg


async def test_proxy(url: str = None) -> tuple:
    """Check a proxy (or the configured one). Returns (ok, detail)."""
    target = (url or get_proxy() or "").strip()
    if not target:
        return False, "no proxy configured"
    started = time.time()
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                "http://httpbin.org/ip", proxy=target, timeout=aiohttp.ClientTimeout(total=15)
            ) as resp:
                body = await resp.text()
                if resp.status == 200:
                    ms = int((time.time() - started) * 1000)
                    origin = ""
                    try:
                        import json

                        origin = json.loads(body).get("origin", "")
                    except Exception:
                        pass
                    return True, f"alive · {ms}ms" + (f" · exit ip {origin}" if origin else "")
                return False, f"HTTP {resp.status}"
    except Exception as exc:
        return False, f"dead · {str(exc)[:100]}"
