"""Discord `x-fingerprint` + `cookie` cache (ported from zipp).

Real clients fetch these from `GET /experiments` and send them on every
API call (`x-fingerprint` header + `cookie`). zipp's `vesta.py init()` and
`headerbuilder.fetch_fingerprint()` both do this; without them raw REST
calls are missing two headers every legitimate client sends.

Cache lives for 1 hour. Every failure path returns ("", "") so callers
just omit the headers instead of breaking requests (e.g. offline, tests).
"""

import asyncio
import time

_EXPERIMENTS_URL = "https://discord.com/api/v9/experiments"
_TTL = 3600
_FETCH_TIMEOUT = 8

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

_lock = None
_fingerprint = ""
_cookies = ""
_fetched_at = 0.0


def _get_lock():
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


def get_cached():
    """Sync fast-path: last known (fingerprint, cookies), may be ("", "")."""
    return _fingerprint, _cookies


async def refresh(force: bool = False):
    """Return (fingerprint, cookies), refreshing from /experiments if stale."""
    global _fingerprint, _cookies, _fetched_at
    if not force and _fingerprint and time.monotonic() - _fetched_at < _TTL:
        return _fingerprint, _cookies
    try:
        await asyncio.wait_for(_get_lock().acquire(), timeout=1.0)
    except asyncio.TimeoutError:
        return _fingerprint, _cookies
    try:
        if not force and _fingerprint and time.monotonic() - _fetched_at < _TTL:
            return _fingerprint, _cookies
        fp, ck = await _fetch()
        if fp:
            _fingerprint, _cookies = fp, ck
            _fetched_at = time.monotonic()
        return _fingerprint, _cookies
    finally:
        try:
            _get_lock().release()
        except RuntimeError:
            pass


def _live_ua():
    try:
        from core import versions as _versions

        return _versions.modernize_ua(_UA)
    except Exception:
        return _UA


def _live_impersonate():
    try:
        from core import versions as _versions

        return _versions.tls_impersonate()
    except Exception:
        return "chrome120"


async def _fetch():
    try:
        from curl_cffi.requests import Session as _TlsSession
    except ImportError:
        _TlsSession = None

    if _TlsSession is not None:
        # Browser TLS impersonation — same reason zipp uses tls_client /
        # curl_cffi here instead of python ssl for these calls.
        def _get():
            try:
                with _TlsSession(impersonate=_live_impersonate(), timeout=_FETCH_TIMEOUT) as s:
                    r = s.get(
                        _EXPERIMENTS_URL,
                        headers={"User-Agent": _live_ua(), "Accept": "application/json"},
                    )
                    if r.status_code != 200:
                        return "", ""
                    try:
                        fp = (r.json() or {}).get("fingerprint", "") or ""
                    except Exception:
                        return "", ""
                    if not fp:
                        return "", ""
                    try:
                        jar = r.cookies or {}
                        items = jar.items() if hasattr(jar, "items") else []
                        ck = "; ".join(f"{k}={v}" for k, v in items)
                    except Exception:
                        ck = ""
                    if ck:
                        ck += "; locale=en-US"
                    return fp, ck
            except Exception:
                return "", ""

        try:
            return await asyncio.to_thread(_get)
        except Exception:
            return "", ""

    try:
        import aiohttp

        timeout = aiohttp.ClientTimeout(total=_FETCH_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                _EXPERIMENTS_URL,
                headers={"User-Agent": _live_ua(), "Accept": "application/json"},
            ) as resp:
                if resp.status != 200:
                    return "", ""
                try:
                    data = await resp.json()
                except Exception:
                    return "", ""
                fp = (data or {}).get("fingerprint", "") or ""
                if not fp:
                    return "", ""
                parts = [f"{k}={v.value}" for k, v in (resp.cookies or {}).items()]
                ck = "; ".join(parts)
                if ck:
                    ck += "; locale=en-US"
                return fp, ck
    except Exception:
        return "", ""
