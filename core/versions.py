"""Live client version numbers: Discord build number + Chrome major.

Why this exists
---------------
Discord keeps a list of an account's sessions and compares what a connection
claims to be against it. A hardcoded 2023-era identity (build 456245 next to a
Chrome/124 UA, or a payload missing fields a real client always sends) is a
mismatch it can act on by revoking the session: REST starts answering 401 and
the gateway closes IDENTIFY with 4004.

So nothing version-like is hardcoded any more except the offline fallbacks
below. Values are resolved at boot, cached on disk for a day, and every fetch
fails soft so an offline boot still produces a coherent identity.

Sources:
  build number  -> discord.com/login HTML -> hashed /assets/*.js chunks
                   (the shell carries no buildNumber; it lives in one of
                   ~380 chunks, usually late in the list)
  Chrome major  -> Google's public versionhistory API (no key needed)
"""

import json
import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

from core import store

TTL = 86400          # a resolved value is trusted for a day
RETRY = 3600         # an unresolved value is retried hourly, not every boot
CACHE_NAME = "client_versions.json"
FETCH_TIMEOUT = 8
SCAN_BUDGET = 20     # hard cap for the asset-chunk scan
SCAN_WORKERS = 24

FALLBACK_BUILD = 693686
FALLBACK_CHROME = "160"

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

_resolved = None


def _cache_path():
    return store.DATA_DIR / CACHE_NAME


def _get_text(url, timeout=FETCH_TIMEOUT):
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def _scan_chunk(path):
    try:
        js = _get_text("https://discord.com" + path)
    except Exception:
        return None
    match = re.search(r'"?buildNumber"?\s*:\s*"?(\d{5,7})"?', js)
    return int(match.group(1)) if match else None


def _fetch_build_number():
    html = _get_text("https://discord.com/login")
    chunks = re.findall(r'<script[^>]+src="(/assets/[^"]+\.js)"', html)
    if not chunks:
        return None

    pool = ThreadPoolExecutor(max_workers=SCAN_WORKERS)
    try:
        futures = [pool.submit(_scan_chunk, path) for path in chunks]
        try:
            for future in as_completed(futures, timeout=SCAN_BUDGET):
                try:
                    value = future.result()
                except Exception:
                    continue
                if value:
                    return value
        except TimeoutError:
            pass
        return None
    finally:
        pool.shutdown(wait=False)


def _fetch_chrome_major():
    data = json.loads(
        _get_text(
            "https://versionhistory.googleapis.com/v1/chrome/platforms/"
            "win64/channels/stable/versions"
        )
    )
    return data["versions"][0]["version"].split(".")[0]


def _fetch_all():
    out = {"build_number": None, "chrome_major": None}
    with ThreadPoolExecutor(max_workers=2) as pool:
        build = pool.submit(_fetch_build_number)
        chrome = pool.submit(_fetch_chrome_major)
        try:
            out["build_number"] = build.result(timeout=SCAN_BUDGET + 2)
        except Exception:
            pass
        try:
            out["chrome_major"] = chrome.result(timeout=FETCH_TIMEOUT + 2)
        except Exception:
            pass
    return out


def _load():
    try:
        data = store.load_json(_cache_path(), {})
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _save(build, chrome):
    try:
        store.save_json(
            _cache_path(),
            {"build_number": build, "chrome_major": chrome, "fetched": time.time()},
        )
    except Exception:
        pass


def resolve(force=False):
    """Return {'build_number': int, 'chrome_major': str, 'live': bool}."""
    global _resolved
    if _resolved is not None and not force:
        return _resolved

    cached = {} if force else _load()
    build = cached.get("build_number")
    chrome = cached.get("chrome_major")
    try:
        age = time.time() - float(cached.get("fetched") or 0)
    except (TypeError, ValueError):
        age = float("inf")

    complete = bool(build and chrome)
    stale = force or age > TTL or (not complete and age > RETRY)
    if stale:
        try:
            fresh = _fetch_all()
        except Exception:
            fresh = {}
        build = fresh.get("build_number") or build
        chrome = fresh.get("chrome_major") or chrome
        _save(build, chrome)

    _resolved = {
        "build_number": int(build) if build else FALLBACK_BUILD,
        "chrome_major": str(chrome) if chrome else FALLBACK_CHROME,
        "live": bool(build),
    }
    return _resolved


def build_number():
    return resolve()["build_number"]


def chrome_major():
    return resolve()["chrome_major"]


def modernize_ua(ua):
    """Rewrite the Chrome version inside a Chromium UA to the live major.

    The UA, the Sec-CH-UA hints and client_build_number all describe one
    browser; leaving Chrome/124 in place while claiming today's build number
    is a contradiction the server can see.
    """
    if not ua or "Chrome/" not in ua:
        return ua
    major = chrome_major()
    return re.sub(r"Chrome/\d+[0-9.]*", f"Chrome/{major}.0.0.0", ua)


def tls_impersonate(profile="desktop"):
    """Pick the curl_cffi impersonation closest to the live Chrome major.

    curl_cffi ships a fixed set of handshake profiles; using the newest one at
    or below the version claimed in the UA keeps the TLS fingerprint and the
    headers describing the same browser instead of e.g. Chrome/160 headers on
    a Chrome/120 handshake.
    """
    try:
        from curl_cffi.requests import BrowserType

        values = {b.value for b in BrowserType}
    except Exception:
        return "chrome120"

    profile = (profile or "desktop").lower()
    if profile == "ios":
        ios = sorted(v for v in values if v.startswith("safari") and v.endswith("_ios"))
        if ios:
            return ios[-1]
    if profile == "android":
        android = sorted(
            (int(v[6:].split("_")[0]), v)
            for v in values
            if v.startswith("chrome") and v.endswith("_android") and v[6:].split("_")[0].isdigit()
        )
        if android:
            try:
                major = int(chrome_major())
            except Exception:
                major = 0
            below = [v for n, v in android if n <= major]
            return below[-1] if below else android[-1][1]

    chrome = sorted(
        (int(v[6:]), v)
        for v in values
        if v.startswith("chrome") and v[6:].isdigit()
    )
    if not chrome:
        return "chrome120"
    try:
        major = int(chrome_major())
    except Exception:
        major = 120
    below = [v for n, v in chrome if n <= major]
    return below[-1] if below else chrome[0][1]
