"""
Gateway spoofer for discord.py-self
Patches DiscordWebSocket.identify to inject spoofed platform properties during gateway connection.

Based on examples/spoofer/spoof.py but refactored to avoid global state issues.
"""

import json
from typing import Optional, Dict, Any

# What the current real client sends in IDENTIFY. Omitting it is one of the
# signals that separates a spoofed connection from a genuine one.
CAPABILITIES = 1734653

# Platform configurations adapted from spoof.py
PLATFORM_CONFIGS = {
    "desktop": {
        "os": "Windows",
        "browser": "Discord Client",
        "device": "",
        "system_locale": "en-US",
        "browser_user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "browser_version": "124.0.0.0",
        "os_version": "10",
        "referrer": "",
        "referring_domain": "",
    },
    "web": {
        "os": "Windows",
        "browser": "Discord Web",
        "device": "",
        "system_locale": "en-US",
        "browser_user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "browser_version": "124.0.0.0",
        "os_version": "10",
        "referrer": "",
        "referring_domain": "",
    },
    "ios": {
        "os": "iOS",
        "browser": "Discord iOS",
        "device": "iPhone16,2",
        "system_locale": "en-US",
        "browser_user_agent": "Discord/346.0 CFNetwork/1496.0.7 Darwin/23.5.0",
        "browser_version": "",
        "os_version": "17.5",
        "referrer": "",
        "referring_domain": "",
    },
    "android": {
        "os": "Android",
        "browser": "Discord Android",
        "device": "Pixel 8",
        "system_locale": "en-US",
        "browser_user_agent": "Discord-Android/214116;ROM:13;Device:Pixel 8",
        "browser_version": "214.116",
        "os_version": "13",
        "referrer": "",
        "referring_domain": "",
    },
    "xbox": {
        "os": "Console",
        "browser": "Discord Embedded",
        "device": "Xbox Series X",
        "system_locale": "en-US",
        "browser_user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; Xbox; Xbox Series X) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/46.0.2486.0 Safari/537.36 Edge/13.10586",
        "browser_version": "",
        "os_version": "",
        "referrer": "",
        "referring_domain": "",
    },
    "playstation": {
        "os": "Console",
        "browser": "Discord Embedded",
        "device": "PlayStation 5",
        "system_locale": "en-US",
        "browser_user_agent": "Mozilla/5.0 (PlayStation 5 3.11) AppleWebKit/605.1.15 (KHTML, like Gecko)",
        "browser_version": "",
        "os_version": "",
        "referrer": "",
        "referring_domain": "",
    },
    "vr": {
        # despise PCVR variant (headers.py: DiscordVR/1.0.0 (Windows 10.0.22631),
        # os=Windows, browser=Discord VR, browser_version=1.0.0).
        "os": "Windows",
        "browser": "Discord VR",
        "device": "",
        "system_locale": "en-US",
        "browser_user_agent": "DiscordVR/1.0.0 (Windows 10.0.22631)",
        "browser_version": "1.0.0",
        "os_version": "10.0.22631",
        "referrer": "",
        "referring_domain": "",
        "release_channel": "stable",
    },
}


class GatewaySpoofer:
    """Manages Gateway IDENTIFY properties with shared platform state."""
    
    def __init__(self):
        self._platform = "desktop"
        self._patched = False
        self._original_identify = None
        self._original_presence = None
        self._original_from_client = None
        # kwargs the installed DiscordWebSocket.change_presence accepts.
        # discord.py-self 1.8 dropped `afk` (2.0-style signature); blindly
        # forwarding it raises TypeError on every presence push and the
        # callers' `except Exception: pass` hides it (status never changes).
        self._presence_kwargs = ("activity", "status", "since")
        # VR + iOS stay green even if you go idle (no notifs but green dot)
        self._force_online_platforms = {"vr", "ios"}
        
    def set_platform(self, platform: str):
        """Set the platform used by subsequent Gateway IDENTIFY payloads."""
        platform = platform.lower().strip()
        if platform not in PLATFORM_CONFIGS:
            raise ValueError(f"Unknown platform: {platform}")
        self._platform = platform
        
    def get_platform(self) -> str:
        """Get the currently selected platform."""
        return self._platform
        
    def get_platform_config(self, platform: str = None) -> Dict[str, Any]:
        """Get the configuration for a platform."""
        if platform is None:
            platform = self.get_platform()
        return PLATFORM_CONFIGS.get(platform, PLATFORM_CONFIGS["desktop"])
    
    def patch(self, bot=None):
        """Patch DiscordWebSocket.identify to use our platform properties.

        discord.py 1.7.3 uses `$os`/`$browser`/`$device` keys and preserves
        presence/intents/shards/guild_subscriptions. We keep that logic and
        only swap the properties dict (sending BOTH $ and plain keys so the
        server picks it up regardless of gateway version).
        """
        if self._patched:
            return
            
        try:
            from discord.gateway import DiscordWebSocket
            
            # Store original method
            self._original_identify = DiscordWebSocket.identify
            
            # Create patched method with closure access to spoofer instance
            spoofer = self
            
            async def _patched_identify(self):
                platform = spoofer.get_platform()
                props = spoofer.get_platform_config(platform)
                # 1.7.3 schema ($ keys) + new schema (plain keys, despise).
                # Every field a real client sends, because a payload missing
                # capabilities/client_state (or carrying a stale build number)
                # is how IDENTIFY ends in 4004 + a revoked token.
                try:
                    from core import versions as _versions

                    build_number = _versions.build_number()
                    user_agent = _versions.modernize_ua(
                        props.get("browser_user_agent", "")
                    )
                except Exception:
                    build_number = 693686
                    user_agent = props.get("browser_user_agent", "")
                browser_version = ""
                import re as _re

                _m = _re.search(r"Chrome/([0-9.]+)", user_agent or "")
                # Chromium surfaces report the Chrome version they run;
                # mobile/VR/console UAs have no Chrome/ token, so they keep
                # whatever the profile pins.
                browser_version = _m.group(1) if _m else props.get("browser_version", "")
                full_props = {
                    "$os": props.get("os", "Windows"),
                    "$browser": props.get("browser", "Discord Client"),
                    "$device": props.get("device", ""),
                    "$referrer": props.get("referrer", ""),
                    "$referring_domain": props.get("referring_domain", ""),
                    # plain-key duplicates for newer gateway parsing
                    "os": props.get("os", "Windows"),
                    "browser": props.get("browser", "Discord Client"),
                    "device": props.get("device", ""),
                    "system_locale": props.get("system_locale", "en-US"),
                    "browser_user_agent": user_agent,
                    "browser_version": browser_version,
                    "os_version": props.get("os_version", ""),
                    "referrer": props.get("referrer", ""),
                    "referring_domain": props.get("referring_domain", ""),
                    "release_channel": props.get("release_channel", "stable"),
                    "client_build_number": build_number,
                }
                print(f"[GatewaySpoofer] IDENTIFY as {platform}: {full_props.get('browser')} / {full_props.get('browser_user_agent')} (build {build_number})")
                payload = {
                    "op": self.IDENTIFY,
                    "d": {
                        "token": self.token,
                        "properties": full_props,
                        "compress": False,
                        "large_threshold": 250,
                        "capabilities": CAPABILITIES,
                        "client_state": {"guild_versions": {}, "api_code_version": 0},
                        "guild_subscriptions": self._connection.guild_subscriptions,
                    },
                }
                state = self._connection
                try:
                    from core.session_profiles import (
                        effective_status as _effective_status,
                    )
                    from core.session_profiles import (
                        get_status_override as _status_override,
                    )
                    _override = _status_override(platform)
                    _status = _effective_status(platform)
                except Exception:
                    _override, _status = None, "online"
                if _override is not None:
                    # Explicit per-platform choice wins over everything.
                    payload["d"]["presence"] = {
                        "status": _status,
                        "game": state._activity,
                        "since": 0,
                        "afk": _status == "idle",
                    }
                elif platform in spoofer._force_online_platforms:
                    # VR locked green: ignore local idle/invisible for gateway
                    payload["d"]["presence"] = {
                        "status": "online",
                        "game": state._activity,
                        "since": 0,
                        "afk": False,
                    }
                elif state._activity is not None or state._status is not None:
                    payload["d"]["presence"] = {
                        "status": state._status,
                        "game": state._activity,
                        "since": 0,
                        "afk": False,
                    }
                if state._intents is not None:
                    payload["d"]["intents"] = state._intents.value
                if self.shard_id is not None and self.shard_count is not None:
                    payload["d"]["shard"] = [self.shard_id, self.shard_count]
                await self.call_hooks("before_identify", self.shard_id, initial=self._initial_identify)
                await self.send_as_json(payload)

            async def _patched_change_presence(self, *, activity=None, status=None, afk=False, since=0.0):
                # Explicit per-platform choice wins; otherwise keep VR/iOS
                # green on later presence updates too (op 3).
                try:
                    from core.session_profiles import (
                        get_status_override as _status_override,
                    )
                    _override = _status_override(spoofer.get_platform())
                except Exception:
                    _override = None
                if _override is not None:
                    status = _override
                    afk = _override == "idle"
                elif spoofer.get_platform() in spoofer._force_online_platforms:
                    status = "online"
                    afk = False
                    since = 0.0
                # Forward only the kwargs this discord.py build accepts.
                kwargs = {
                    "activity": activity,
                    "status": status,
                    "since": since,
                    "afk": afk,
                }
                allowed = getattr(spoofer, "_presence_kwargs", ()) or ()
                kwargs = {k: v for k, v in kwargs.items() if k in allowed}
                return await spoofer._original_presence(self, **kwargs)
            
            DiscordWebSocket.identify = _patched_identify
            spoofer._original_presence = DiscordWebSocket.change_presence
            # Detect what this build's change_presence actually accepts so
            # the patched wrapper never forwards an unsupported kwarg.
            try:
                import inspect as _inspect
                params = set(_inspect.signature(spoofer._original_presence).parameters)
            except Exception:
                params = {"activity", "status", "since"}
            spoofer._presence_kwargs = tuple(
                name for name in ("activity", "status", "since", "afk")
                if name in params
            )
            DiscordWebSocket.change_presence = _patched_change_presence
            # Fresh-identify shortcut: after a session switch the loop asks
            # for RESUME with a nulled session id, which can only end in
            # INVALID_SESSION + a second full connection cycle. Identify
            # immediately instead. Same outcome (fresh IDENTIFY, no
            # restart), roughly one round trip faster.
            spoofer._original_from_client = DiscordWebSocket.from_client

            @classmethod
            async def _patched_from_client(cls, client, **kwargs):
                if kwargs.get("resume") and kwargs.get("session") is None:
                    kwargs["resume"] = False
                return await spoofer._original_from_client(client, **kwargs)

            DiscordWebSocket.from_client = _patched_from_client

            # Member-list presence extractor: discord.py 1.7.3 cannot parse
            # GUILD_MEMBER_LIST_UPDATE, so the activities riding along with
            # op-14 syncs are dropped. A minimal parser recovers them onto
            # the cached members (what profile cards are built from).
            from discord.state import ConnectionState

            def _parse_guild_member_list_update(self, data):
                try:
                    guild = self._get_guild(int(data.get("guild_id", 0)))
                except Exception:
                    return
                if guild is None:
                    return
                try:
                    from discord.activity import create_activity
                except Exception:
                    return
                try:
                    ops = data.get("ops", []) or []
                except Exception:
                    return
                for op in ops:
                    try:
                        items = op.get("items", []) or []
                    except Exception:
                        continue
                    for item in items:
                        try:
                            member_data = item.get("member") or {}
                            user_data = member_data.get("user") or {}
                            member_id = int(user_data.get("id", 0))
                        except Exception:
                            continue
                        if not member_id:
                            continue
                        try:
                            member = guild.get_member(member_id)
                        except Exception:
                            member = None
                        if member is None:
                            continue
                        try:
                            acts_data = (item.get("presence") or {}).get("activities") or []
                        except Exception:
                            continue
                        if not acts_data:
                            continue
                        try:
                            member.activities = tuple(
                                act for act in
                                (create_activity(dict(a)) for a in acts_data if isinstance(a, dict))
                                if act is not None
                            )
                        except Exception:
                            pass

            if not hasattr(ConnectionState, "parse_guild_member_list_update"):
                ConnectionState.parse_guild_member_list_update = _parse_guild_member_list_update
            # The live connection built its parsers dict at Client init,
            # before this patch ran - inject directly as well.
            try:
                from discord.state import ConnectionState as _ConnectionState
                _handler = getattr(_ConnectionState, "parse_guild_member_list_update", None)
                conn = getattr(bot, "_connection", None) if bot is not None else None
                live_parsers = getattr(conn, "parsers", None)
                if (
                    _handler is not None
                    and isinstance(live_parsers, dict)
                    and "GUILD_MEMBER_LIST_UPDATE" not in live_parsers
                ):
                    live_parsers["GUILD_MEMBER_LIST_UPDATE"] = _handler.__get__(conn, type(conn))
            except Exception:
                pass
            self._patched = True
            print(f"[GatewaySpoofer] Patched DiscordWebSocket.identify with platform: {self.get_platform()} "
                  f"(presence wrapper afk-safe, forwards {list(spoofer._presence_kwargs)})")
            
        except Exception as e:
            print(f"[GatewaySpoofer] Failed to patch: {e}")
            
    def unpatch(self):
        """Restore original DiscordWebSocket.identify."""
        if not self._patched:
            return
            
        try:
            from discord.gateway import DiscordWebSocket
            if self._original_identify:
                DiscordWebSocket.identify = self._original_identify
            if self._original_presence:
                DiscordWebSocket.change_presence = self._original_presence
            if self._original_from_client:
                DiscordWebSocket.from_client = self._original_from_client
            try:
                from discord.state import ConnectionState
                if hasattr(ConnectionState, "parse_guild_member_list_update"):
                    delattr(ConnectionState, "parse_guild_member_list_update")
            except Exception:
                pass
            self._patched = False
            print("[GatewaySpoofer] Unpatched DiscordWebSocket.identify")
        except Exception as e:
            print(f"[GatewaySpoofer] Failed to unpatch: {e}")


# Global instance for bot-wide use
_global_spoofer: Optional[GatewaySpoofer] = None


def get_gateway_spoofer() -> GatewaySpoofer:
    """Get or create the global gateway spoofer instance."""
    global _global_spoofer
    if _global_spoofer is None:
        _global_spoofer = GatewaySpoofer()
    return _global_spoofer


def set_gateway_platform(platform: str):
    """Set the gateway platform for the current context."""
    spoofer = get_gateway_spoofer()
    spoofer.set_platform(platform)


def get_gateway_platform_config(platform: str = None) -> Dict[str, Any]:
    """Get gateway platform configuration."""
    spoofer = get_gateway_spoofer()
    return spoofer.get_platform_config(platform)
