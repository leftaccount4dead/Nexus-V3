"""
device_spoofer.py
Device header spoofer for discord.py-self 2.4.0
Patches HTTPClient.request to inject spoofed headers on every REST call.

Usage:
    spoofer = HeaderSpoofer(token=client.http.token, profile='desktop')
    spoofer.patch()

    spoofer.set_profile('android')   # switch profile live
    spoofer.rotate_session()    # new installation ID
"""

import base64
import json
import time
import uuid
import requests as _req
from typing import Optional, Dict, Any


_BUILD_CACHE:      Optional[int] = None
_BUILD_CACHE_TIME: float         = 0.0
_BUILD_TTL     = 3600
_BUILD_FALLBACK = 693686
_DEFAULT_PROFILE = 'desktop'


def _fetch_build_number() -> int:
    global _BUILD_CACHE, _BUILD_CACHE_TIME
    now = time.time()
    if _BUILD_CACHE and now - _BUILD_CACHE_TIME < _BUILD_TTL:
        return _BUILD_CACHE
    # Live value from Discord's own login bundle, cached on disk for a day.
    # The old constant (456245) described a 2023 build while the UA claimed
    # Chrome/124 -- a mismatch Discord can compare against real sessions.
    try:
        from core import versions as _versions

        _BUILD_CACHE = _versions.build_number()
    except Exception:
        _BUILD_CACHE = _BUILD_FALLBACK
    _BUILD_CACHE_TIME = now
    return _BUILD_CACHE


def _ua_for(profile: dict) -> str:
    """Profile UA with the Chrome version brought up to the live major."""
    try:
        from core import versions as _versions

        return _versions.modernize_ua(profile.get('ua', ''))
    except Exception:
        return profile.get('ua', '')


_PROFILES = {
    'desktop': {
        'os':              'Windows',
        'browser':         'Discord Client',
        'device':          '',
        'os_version':      '10',
        'ua':              'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        'locale':          'en-US',
        'timezone':        'America/New_York',
        'release_channel': 'stable',
    },
    'pc': {
        'os':              'Windows',
        'browser':         'Discord Client',
        'device':          '',
        'os_version':      '10',
        'ua':              'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        'locale':          'en-US',
        'timezone':        'America/New_York',
        'release_channel': 'stable',
    },
    'mac': {
        'os':              'Mac OS X',
        'browser':         'Discord Client',
        'device':          '',
        'os_version':      '10.15.7',
        'ua':              'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        'locale':          'en-US',
        'timezone':        'America/New_York',
        'release_channel': 'stable',
    },
    'ios': {
        'os':              'iOS',
        'browser':         'Discord iOS',
        'device':          'iPhone14,3',
        'os_version':      '17.5',
        'ua':              'Discord/346.0 CFNetwork/1496.0.7 Darwin/23.5.0',
        'locale':          'en-US',
        'timezone':        'America/New_York',
        'release_channel': 'stable',
    },
    'android': {
        'os':              'Android',
        'browser':         'Discord Android',
        'device':          'Android',
        'os_version':      '13',
        'ua':              'Discord-Android/253 (Android 13; Pixel 7)',
        'locale':          'en-US',
        'timezone':        'America/New_York',
        'release_channel': 'stable',
    },
    'web': {
        'os':              'Windows',
        'browser':         'Chrome',
        'device':          '',
        'os_version':      '10',
        'ua':              'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        'locale':          'en-US',
        'timezone':        'America/New_York',
        'release_channel': 'stable',
    },
    'xbox': {
        'os':              'Console',
        'browser':         'Discord Embedded',
        'device':          'Xbox Series X',
        'os_version':      '',
        'ua':              'Mozilla/5.0 (Windows NT 10.0; Win64; x64; Xbox; Xbox Series X) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/46.0.2486.0 Safari/537.36 Edge/13.10586',
        'locale':          'en-US',
        'timezone':        'America/New_York',
        'release_channel': 'stable',
    },
    'playstation': {
        'os':              'Console',
        'browser':         'Discord Embedded',
        'device':          'PlayStation 5',
        'os_version':      '',
        'ua':              'Mozilla/5.0 (PlayStation 5 3.11) AppleWebKit/605.1.15 (KHTML, like Gecko)',
        'locale':          'en-US',
        'timezone':        'America/New_York',
        'release_channel': 'stable',
    },
    'vr': {
        # despise PCVR/Windows variant: os=Windows, browser=Discord VR,
        # UA=DiscordVR/1.0.0 (Windows 10.0.22631), impersonate chrome approx.
        'os':              'Windows',
        'browser':         'Discord VR',
        'device':          '',
        'os_version':      '10.0.22631',
        'ua':              'DiscordVR/1.0.0 (Windows 10.0.22631)',
        'browser_version': '1.0.0',
        'locale':          'en-US',
        'timezone':        'America/New_York',
        'release_channel': 'stable',
    },
}


class HeaderSpoofer:

    def __init__(self, token: str, profile: str = 'desktop'):
        self.token            = token
        self._profile_name    = profile
        self._profile         = _PROFILES.get(profile, _PROFILES['desktop'])
        self._installation_id = self._load_or_make_installation_id(profile)
        self._build_number    = _fetch_build_number()
        self._patched         = False

    @staticmethod
    def _installation_path():
        try:
            from core import store

            return store.DATA_DIR / 'installation_ids.json'
        except Exception:
            return None

    def _load_or_make_installation_id(self, profile: str) -> str:
        """Stable per profile across restarts, like a real client install.

        A fresh uuid on every boot would make the same account look like a
        brand-new installation each launch.
        """
        path = self._installation_path()
        ids = {}
        if path is not None:
            try:
                from core import store

                data = store.load_json(path, {})
                if isinstance(data, dict):
                    ids = data
            except Exception:
                ids = {}
        value = ids.get(profile)
        if not isinstance(value, str) or not value:
            value = str(uuid.uuid4())
            ids[profile] = value
            self._save_installation_ids(ids)
        return value

    def _save_installation_ids(self, ids: dict):
        path = self._installation_path()
        if path is None:
            return
        try:
            from core import store

            store.save_json(path, ids)
        except Exception:
            pass

    def _store_installation_id(self):
        path = self._installation_path()
        if path is None:
            return
        try:
            from core import store

            ids = store.load_json(path, {})
            if not isinstance(ids, dict):
                ids = {}
            ids[self._profile_name] = self._installation_id
            store.save_json(path, ids)
        except Exception:
            pass

    def set_profile(self, profile: str):
        self._profile_name = profile
        self._profile      = _PROFILES.get(profile, _PROFILES['desktop'])

    def rotate_session(self):
        self._installation_id = str(uuid.uuid4())
        self._store_installation_id()

    def refresh_build_number(self) -> int:
        global _BUILD_CACHE, _BUILD_CACHE_TIME
        _BUILD_CACHE      = None
        _BUILD_CACHE_TIME = 0.0
        self._build_number = _fetch_build_number()
        return self._build_number

    def _browser_version(self, p: dict) -> str:
        """A Chromium client reports the Chrome version it actually runs.

        Mobile/VR/console UAs carry no ``Chrome/`` token, so those keep the
        version pinned on the profile.
        """
        import re as _re

        match = _re.search(r'Chrome/([0-9.]+)', p.get('ua', '') or '')
        if match:
            return match.group(1)
        return p.get('browser_version') or ''

    def _build_xsp(self) -> str:
        p     = self._profile
        props = {
            'os':                           p['os'],
            'browser':                      p['browser'],
            'device':                       p['device'],
            'system_locale':                p['locale'],
            'browser_user_agent':           _ua_for(p),
            'browser_version':              self._browser_version(dict(p, ua=_ua_for(p))),
            'os_version':                   p['os_version'],
            'referrer':                     '',
            'referring_domain':             '',
            'referrer_current':             '',
            'referring_domain_current':     '',
            'release_channel':              p['release_channel'],
            'client_build_number':          self._build_number,
            'client_event_source':          None,
        }
        return base64.b64encode(json.dumps(props, separators=(',', ':')).encode()).decode()

    def get_headers(self, content_type: Optional[str] = 'application/json') -> Dict[str, str]:
        p = self._profile
        p = dict(p, ua=_ua_for(p))
        h = {
            'User-Agent':          p['ua'],
            'Accept':              '*/*',
            'Accept-Language':     f"{p['locale']},en;q=0.9",
            'Accept-Encoding':     'gzip, deflate, br, zstd',
            'X-Super-Properties':  self._build_xsp(),
            'X-Discord-Locale':    p['locale'],
            'X-Discord-Timezone':  p['timezone'],
            'X-Debug-Options':     'bugReporterEnabled',
            'X-Installation-ID':   self._installation_id,
            'Origin':              'https://discord.com',
            'Referer':             'https://discord.com/channels/@me',
            'Sec-Fetch-Dest':      'empty',
            'Sec-Fetch-Mode':      'cors',
            'Sec-Fetch-Site':      'same-origin',
        }
        import re as _re
        _m = _re.search(r"Chrome/(\d+)", p.get('ua', '') or '')
        if _m:
            _major = _m.group(1)
            _os = p.get('os', 'Windows')
            _hint = {
                'Windows': '"Windows"',
                'Mac OS X': '"macOS"',
                'iOS': '"iOS"',
                'Android': '"Android"',
            }.get(_os, '"Windows"')
            h['Sec-Ch-Ua'] = (
                f'"Chromium";v="{_major}", "Google Chrome";v="{_major}", '
                '"Not=A?Brand";v="99"'
            )
            h['Sec-Ch-Ua-Mobile'] = '?1' if self._profile_name in ('ios', 'android') else '?0'
            h['Sec-Ch-Ua-Platform'] = _hint
        try:
            from core.fingerprint import get_cached as _get_cached
            _fp_value, _cookies = _get_cached()
            if _fp_value:
                h['X-Fingerprint'] = _fp_value
            if _cookies:
                h['Cookie'] = _cookies
        except Exception:
            pass
        if content_type:
            h['Content-Type'] = content_type
        return h

    def patch(self):
        if self._patched:
            return

        # discord.py 1.7.3's HTTPClient.request OVERWRITES kwargs['headers']
        # (kwargs['headers'] = headers), so pre-injecting is discarded.
        # Wrap the inner aiohttp session call per-request to merge ours last.
        try:
            from discord.http import HTTPClient
            # idempotent: a second cog load / hot-reload must not double-wrap
            if getattr(HTTPClient.request, "_despise_patched", False):
                print(f"[*] Device spoofer already patched (profile {self._profile_name})")
                self._patched = True
                return
            _spoofer  = self
            _original = HTTPClient.request

            async def _patched_request(http_self, route, *, files=None, form=None, **kwargs):
                # session is created on login; may be None at cog init
                sess = getattr(http_self, "_HTTPClient__session", None)
                if sess is None:
                    return await _original(http_self, route, files=files, form=form, **kwargs)
                orig_sess_req = sess.request

                def _merging_request(method, url, **skw):
                    # aiohttp ClientSession.request is sync-returning a
                    # _RequestContextManager, NOT a coroutine — must stay sync
                    # or `async with` breaks (TypeError: coroutine ...).
                    try:
                        ct = None
                        if 'data' in skw and isinstance(skw.get('headers', {}), dict):
                            h = {k.lower(): v for k, v in skw['headers'].items()}
                            if h.get('content-type', '').startswith('application/json'):
                                ct = 'application/json'
                        injected = _spoofer.get_headers(content_type=ct)
                        base = dict(skw.pop('headers', {}) or {})
                        base.update(injected)  # ours wins (UA + XSP)
                        skw['headers'] = base
                    except Exception:
                        pass
                    return orig_sess_req(method, url, **skw)

                sess.request = _merging_request
                try:
                    return await _original(http_self, route, files=files, form=form, **kwargs)
                finally:
                    # restore to avoid stacking wrappers on every call
                    try:
                        if getattr(http_self, "_HTTPClient__session", None) is sess:
                            sess.request = orig_sess_req
                    except Exception:
                        pass

            HTTPClient.request = _patched_request
            HTTPClient.request._despise_patched = True
            print(f"[*] Device spoofer patched HTTP for {self._profile_name}")
        except Exception as e:
            print(f"[!] Device spoofer HTTP patch error: {e}")

        self._patched = True

    def unpatch(self):
        if not self._patched:
            return
        from discord.http import HTTPClient
        if hasattr(HTTPClient, '_original_request'):
            HTTPClient.request = HTTPClient._original_request
        self._patched = False