"""Headless Go Live: a real screen-share stream with no video source.

The Streaming badge ("hours streamed") is the one thing telemetry cannot
fake.  It is credited server-side off the SFU/RTC path, so a stream has to
actually exist: a voice websocket session, a ``STREAM_CREATE`` on the main
gateway, and a second voice websocket feeding the stream endpoint RTCP.  No
amount of ``/science`` events moves that counter.

This module reproduces the client's Go Live handshake end to end, minus the
video encoder.  What actually goes on the wire is:

    main gateway  op 4   VOICE_STATE_UPDATE  -> join the channel
    main gateway  <-     VOICE_SERVER_UPDATE -> rtc token + endpoint
    voice ws      op 0   identify (server_id/session_id/token)
    voice ws      <-     op 2 ready           -> ssrcs, modes, heartbeat
    voice ws      op 1   udp ip discovery
    voice ws      <-     op 2 ready           -> public ip/port, mode
    voice ws      op 1   select_protocol     -> udp + mode + codec
    voice ws      <-     op 4 session_description -> secret_key
    voice ws      op 12  media session       -> video_ssrc / rtx_ssrc
    main gateway  op 18  STREAM_CREATE
    main gateway  <-     STREAM_CREATE       -> stream_key
    main gateway  <-     STREAM_SERVER_UPDATE-> stream endpoint + token
    stream ws     op 0   identify (stream_key)
    stream ws     op 1   select_protocol
    stream ws     <-     op 4 session_description
    stream ws           RTCP sender reports on a fixed cadence

Silence is pumped as opus RTP on the audio SSRC so the connection is not
idle-dropped, and RTCP sender reports keep both the audio and stream
connections from being reaped.

Raw gateway traffic is captured by temporarily wrapping ``ws.log_receive``,
which the gateway calls with the undecoded JSON of *every* inbound frame.
That is the only hook that sees ``STREAM_CREATE`` / ``STREAM_SERVER_UPDATE``
before discord.py's state machine discards them (it only routes those to a
registered VoiceClient).
"""

import asyncio
import json
import logging
import struct
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

import aiohttp

try:
    from nacl.secret import SecretBox as _NaclSecretBox
except ImportError:  # pragma: no cover - optional
    _NaclSecretBox = None

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM as _AESGCM
except ImportError:  # pragma: no cover - optional
    _AESGCM = None

log = logging.getLogger("nexus.golive")

GATEWAY = "wss://gateway.discord.gg/?v=9&encoding=json"
VOICE_VERSION = 7
OPUS_PT = 120
RTP_EXT = b"\xbe\xde\x00\x00"          # one-byte header extension, 0 words
SILENCE_PAYLOAD = b"\xf8\xff\xfe"      # opus comfort-noise frame

# Ordered by what modern clients negotiate.  aead_aes256_gcm_rtpsize is what
# the desktop client asks for; the xsalsa20 variants are the older fallback.
MODE_PREFERENCE = [
    "aead_aes256_gcm_rtpsize",
    "xsalsa20_poly1305_lite",
    "xsalsa20_poly1305_suffix",
    "xsalsa20_poly1305",
]

VIDEO_RID = "100"
VIDEO_FPS = 30
VIDEO_WIDTH = 1280
VIDEO_HEIGHT = 720


class GoLiveError(RuntimeError):
    """Raised when a handshake step fails; message is user-facing."""


# --------------------------------------------------------------------------
# RTP + encryption
# --------------------------------------------------------------------------


class Cipher:
    """Encrypts an RTP payload in whichever mode the server selected."""

    def __init__(self, mode: str, key: bytes):
        self.mode = mode
        self.key = bytes(key)
        self._counter = 0
        if mode.startswith("aead_aes256_gcm"):
            if _AESGCM is None:
                raise GoLiveError("cryptography is not installed (pip install cryptography)")
            self._aesgcm = _AESGCM(self.key)
        else:
            if _NaclSecretBox is None:
                raise GoLiveError("pynacl is not installed (pip install pynacl)")
            self._box = _NaclSecretBox(self.key)

    def _next_counter(self) -> int:
        self._counter = (self._counter + 1) & 0xFFFFFFFF
        return self._counter

    def encrypt(self, payload: bytes, header: bytes) -> bytes:
        if self.mode == "aead_aes256_gcm_rtpsize":
            # nonce is the RTP header with byte 0 forced to 0; the 4-byte
            # header extension doubles as the AAD.
            nonce = bytearray(header)
            nonce[0] = 0
            sealed = self._aesgcm.encrypt(bytes(nonce), payload, RTP_EXT)
            return header + RTP_EXT + sealed

        if self.mode == "aead_aes256_gcm":
            nonce = bytearray(header)
            nonce[0] = 0
            sealed = self._aesgcm.encrypt(bytes(nonce), payload, b"")
            return header + sealed

        if self.mode == "xsalsa20_poly1305":
            nonce = bytes(self._next_counter() & 0xFFFFFFFF).rjust(24, b"\x00")
            sealed = self._box.encrypt(payload, nonce)
            return header + sealed.ciphertext + sealed.nonce

        if self.mode == "xsalsa20_poly1305_suffix":
            nonce = uuid.uuid4().bytes[:24]
            sealed = self._box.encrypt(payload, nonce)
            return header + sealed.ciphertext + sealed.nonce

        if self.mode == "xsalsa20_poly1305_lite":
            counter = self._next_counter()
            nonce = bytes(counter).rjust(24, b"\x00")
            sealed = self._box.encrypt(payload, nonce)
            return header + sealed.ciphertext + struct.pack(">I", counter)

        raise GoLiveError(f"unsupported voice mode {self.mode!r}")


class RtpPacker:
    """Builds RTP headers and RTCP sender reports for one SSRC."""

    def __init__(self, ssrc: int):
        self.ssrc = int(ssrc) & 0xFFFFFFFF
        self.seq = 0
        self.timestamp = 0
        self.packets = 0
        self.octets = 0

    def header(self, *, marker: bool = False) -> bytes:
        b1 = OPUS_PT | (0x80 if marker else 0)
        hdr = struct.pack(
            ">BBHII",
            0x80,          # V=2, P=0, X=0, CC=0
            b1,
            self.seq & 0xFFFF,
            self.timestamp & 0xFFFFFFFF,
            self.ssrc,
        )
        return hdr

    def audio_frame(self, payload: bytes, cipher: Cipher, *, marker: bool = False) -> bytes:
        hdr = self.header(marker=marker)
        packet = cipher.encrypt(payload, hdr)
        self.seq = (self.seq + 1) & 0xFFFF
        self.timestamp = (self.timestamp + 960) & 0xFFFFFFFF   # 20ms @ 48k
        self.packets += 1
        self.octets += len(payload)
        return packet

    def sender_report(self) -> bytes:
        """28-byte RTCP SR (PT=200).  Keeps the connection from being reaped."""
        now = time.time()
        ntp = int((now + 2208988800) * 65536)
        return struct.pack(
            ">BBHIIIIII",
            0x80,        # V=2, P=0, RC=0
            200,         # PT = Sender Report
            6,           # length in 32-bit words minus one
            self.ssrc,
            (ntp >> 32) & 0xFFFFFFFF,
            ntp & 0xFFFFFFFF,
            self.timestamp & 0xFFFFFFFF,
            self.packets & 0xFFFFFFFF,
            self.octets & 0xFFFFFFFF,
        )

    def video_sr(self) -> bytes:
        """RTCP SR for the (silent) video SSRC — same shape, video ssrc."""
        now = time.time()
        ntp = int((now + 2208988800) * 65536)
        return struct.pack(
            ">BBHIIIIII",
            0x80, 200, 6,
            self.ssrc,
            (ntp >> 32) & 0xFFFFFFFF,
            ntp & 0xFFFFFFFF,
            0, 0, 0,
        )


# --------------------------------------------------------------------------
# gateway tap
# --------------------------------------------------------------------------


class GatewayTap:
    """Captures raw gateway frames by wrapping ``ws.log_receive``.

    discord.py only hands ``STREAM_CREATE`` / ``STREAM_SERVER_UPDATE`` to a
    registered VoiceClient, and we deliberately do not register one (that
    would make discord.py try to drive the connection itself).  ``log_receive``
    is called with every inbound frame before any routing, so wrapping it is
    the clean way in — and unwrapping restores the original exactly.
    """

    _WANTED = {
        "VOICE_STATE_UPDATE",
        "VOICE_SERVER_UPDATE",
        "STREAM_CREATE",
        "STREAM_DELETE",
        "STREAM_SERVER_UPDATE",
    }

    def __init__(self, bot):
        self.bot = bot
        self._queues: list = []
        self._installed = False
        self._original = None

    async def __aenter__(self):
        self.attach()
        return self

    async def __aexit__(self, *exc):
        self.detach()

    def attach(self):
        ws = getattr(self.bot, "ws", None)
        if ws is None or self._installed:
            return
        self._original = getattr(ws, "log_receive", None)

        def _hook(msg, _orig=self._original, _self=self):
            try:
                _self._ingest(msg)
            except Exception:
                pass
            if _orig is not None:
                try:
                    _orig(msg)
                except Exception:
                    pass

        ws.log_receive = _hook
        self._installed = True

    def detach(self):
        ws = getattr(self.bot, "ws", None)
        if ws is not None and self._installed and self._original is not None:
            try:
                ws.log_receive = self._original
            except Exception:
                pass
        self._installed = False
        self._original = None
        self._queues.clear()

    def _ingest(self, msg):
        if isinstance(msg, (bytes, bytearray)):
            msg = bytes(msg).decode("utf-8", "ignore")
        try:
            data = json.loads(msg)
        except Exception:
            return
        event = data.get("t")
        if not event or event not in self._WANTED:
            return
        for q in list(self._queues):
            try:
                q.put_nowait((event, data.get("d") or {}))
            except asyncio.QueueFull:
                pass

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        self._queues.append(q)
        return q

    def unsubscribe(self, q):
        try:
            self._queues.remove(q)
        except ValueError:
            pass

    async def wait(self, event: str, *, key: str = None, value=None, timeout: float = 20.0):
        """Wait for a specific event type, optionally matching a payload key."""
        deadline = time.monotonic() + timeout
        q = self.subscribe()
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise GoLiveError(f"timed out waiting for {event}")
                try:
                    name, payload = await asyncio.wait_for(q.get(), remaining)
                except asyncio.TimeoutError:
                    raise GoLiveError(f"timed out waiting for {event}") from None
                if name != event:
                    continue
                if key is not None and value is not None:
                    if str(payload.get(key)) != str(value):
                        continue
                return payload
        finally:
            self.unsubscribe(q)


# --------------------------------------------------------------------------
# voice websocket
# --------------------------------------------------------------------------


@dataclass
class VoiceState:
    ssrc: int = 0
    ip: str = ""
    port: int = 0
    mode: str = ""
    secret_key: bytes = b""
    heartbeat_interval: float = 5.0
    audio_ssrc: int = 0
    video_ssrc: int = 0
    rtx_ssrc: int = 0
    ready: dict = field(default_factory=dict)


class VoiceConnection:
    """One Discord voice websocket: handshake, encryption, RTP pump."""

    def __init__(self, *, endpoint: str, token: str, server_id, user_id,
                 session_id: str, stream_key: str = None):
        self.endpoint = (endpoint or "").replace(":80", "")
        self.token = token
        self.server_id = str(server_id)
        self.user_id = str(user_id)
        self.session_id = session_id
        self.stream_key = stream_key

        self.ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self.session: Optional[aiohttp.ClientSession] = None
        self.state = VoiceState()
        self.cipher: Optional[Cipher] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._pump_task: Optional[asyncio.Task] = None
        self._rtcp_task: Optional[asyncio.Task] = None
        self._closed = False
        self._seq = 0

    # -- lifecycle ---------------------------------------------------------

    async def connect(self, *, want_video: bool = False) -> VoiceState:
        url = f"wss://{self.endpoint}/?v={VOICE_VERSION}"
        self.session = aiohttp.ClientSession()
        try:
            self.ws = await self.session.ws_connect(url, max_msg_size=0)
        except Exception as exc:
            await self.close()
            raise GoLiveError(f"could not reach the voice server: {exc}") from exc

        await self._identify(want_video=want_video)
        await self._wait_ready()
        await self._udp_discover()
        await self._select_protocol()
        await self._wait_session_description()
        return self.state

    async def close(self):
        self._closed = True
        for task in (self._heartbeat_task, self._pump_task, self._rtcp_task):
            if task and not task.done():
                task.cancel()
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:
                pass
        if self.session is not None:
            try:
                await self.session.close()
            except Exception:
                pass
        self.ws = None
        self.session = None

    # -- sending -----------------------------------------------------------

    async def send(self, op: int, data: dict):
        if self.ws is None or self.ws.closed:
            raise GoLiveError("voice connection dropped")
        await self.ws.send_json({"op": op, "d": data})

    async def _recv(self, want_op=None, *, timeout: float = 20.0) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise GoLiveError("voice server stopped responding")
            try:
                msg = await asyncio.wait_for(self.ws.receive(), remaining)
            except asyncio.TimeoutError:
                raise GoLiveError("voice server stopped responding") from None
            if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                raise GoLiveError("voice connection closed unexpectedly")
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except Exception:
                continue
            if want_op is None or data.get("op") == want_op:
                return data

    # -- handshake ---------------------------------------------------------

    async def _identify(self, *, want_video: bool):
        payload = {
            "server_id": self.server_id,
            "user_id": self.user_id,
            "session_id": self.session_id,
            "token": self.token,
            "video": bool(want_video),
            "streams": [],
        }
        await self.send(0, payload)

    async def _wait_ready(self):
        data = await self._recv(2)
        d = data.get("d") or {}
        self.state.ready = d
        self.state.ssrc = int(d.get("ssrc") or 0)
        self.state.heartbeat_interval = float(d.get("heartbeat_interval") or 5000) / 1000.0
        modes = list(d.get("modes") or [])
        picked = next((m for m in MODE_PREFERENCE if m in modes), None)
        if not picked:
            raise GoLiveError(f"voice server offered no usable encryption mode ({modes})")
        self.state.mode = picked

        # UDP discovery wants an SSRC to echo back; reuse the audio one.
        self.state.audio_ssrc = int(d.get("ssrc") or 1)

    async def _udp_discover(self):
        """op 1 asks the server to reflect our public ip/port back to us.

        The socket is opened only so the server has a real local port to
        echo; nothing is ever written to it.
        """
        loop = asyncio.get_running_loop()
        transport, _protocol = await loop.create_datagram_endpoint(
            asyncio.DatagramProtocol, local_addr=("0.0.0.0", 0)
        )
        try:
            local = transport.get_extra_info("sockname") or ("0.0.0.0", 0)
            await self.send(
                1,
                {
                    "request_ssrc": self.state.audio_ssrc,
                    "address": local[0] or "127.0.0.1",
                    "port": int(local[1] or 0),
                    "mode": self.state.mode,
                },
            )
            data = await self._recv(2)
            d = data.get("d") or {}
            self.state.ip = str(d.get("ip") or "")
            self.state.port = int(d.get("port") or 0)
            self.state.ssrc = int(d.get("ssrc") or self.state.ssrc)
            if d.get("mode"):
                self.state.mode = str(d["mode"])
            if not self.state.ip or not self.state.port:
                raise GoLiveError("voice server did not return a UDP endpoint")
        finally:
            transport.close()

    async def _select_protocol(self):
        await self.send(
            1,
            {
                "protocol": "udp",
                "data": {
                    "address": self.state.ip,
                    "port": self.state.port,
                    "mode": self.state.mode,
                    "codecs": [
                        {
                            "name": "opus",
                            "type": "audio",
                            "priority": 1000,
                            "payload_type": OPUS_PT,
                        }
                    ],
                },
            },
        )

    async def _wait_session_description(self):
        data = await self._recv(4)
        d = data.get("d") or {}
        key = d.get("secret_key") or []
        self.state.secret_key = bytes(int(b) & 0xFF for b in key)
        if len(self.state.secret_key) != 32:
            raise GoLiveError("voice server sent an invalid secret key")
        if d.get("mode"):
            self.state.mode = str(d["mode"])
        self.cipher = Cipher(self.state.mode, self.state.secret_key)
        await self._start_heartbeat()

    async def _start_heartbeat(self):
        async def _loop():
            while not self._closed:
                await asyncio.sleep(max(1.0, self.state.heartbeat_interval))
                try:
                    await self.send(3, int(time.time() * 1000))
                except Exception:
                    return

        self._heartbeat_task = asyncio.create_task(_loop())

    # -- media -------------------------------------------------------------

    async def setup_media(self, *, video_ssrc: int, rtx_ssrc: int, audio_ssrc: int = None):
        """op 12: register the video/rtx SSRCs so the SFU accepts the stream."""
        self.state.video_ssrc = int(video_ssrc)
        self.state.rtx_ssrc = int(rtx_ssrc)
        if audio_ssrc:
            self.state.audio_ssrc = int(audio_ssrc)
        await self.send(
            12,
            {
                "audio_ssrc": self.state.audio_ssrc,
                "video_ssrc": self.state.video_ssrc,
                "rtx_ssrc": self.state.rtx_ssrc,
            },
        )

    async def start_silence(self):
        """Pump opus comfort-noise on the audio SSRC + RTCP SRs.

        Discord reaps voice connections that go fully quiet, and the SFU
        needs periodic sender reports before it will relay anything.  This is
        the same trick the real client uses when nothing is audible.
        """
        packer = RtpPacker(self.state.audio_ssrc)

        async def _silence():
            while not self._closed:
                try:
                    packet = packer.audio_frame(SILENCE_PAYLOAD, self.cipher)
                    if self.ws is not None and not self.ws.closed:
                        await self.ws.send_bytes(packet)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    return
                await asyncio.sleep(0.02)

        async def _rtcp():
            while not self._closed:
                try:
                    if self.ws is not None and not self.ws.closed:
                        await self.ws.send_bytes(packer.sender_report())
                except asyncio.CancelledError:
                    raise
                except Exception:
                    return
                await asyncio.sleep(1.0)

        self._pump_task = asyncio.create_task(_silence())
        self._rtcp_task = asyncio.create_task(_rtcp())

    async def start_video_rtcp(self):
        """RTCP sender reports on the video SSRC for the stream connection."""
        packer = RtpPacker(self.state.video_ssrc or 1)

        async def _loop():
            while not self._closed:
                try:
                    if self.ws is not None and not self.ws.closed:
                        await self.ws.send_bytes(packer.video_sr())
                except asyncio.CancelledError:
                    raise
                except Exception:
                    return
                await asyncio.sleep(1.0)

        self._rtcp_task = asyncio.create_task(_loop())


# --------------------------------------------------------------------------
# session
# --------------------------------------------------------------------------


def _random_ssrc(seed: int) -> int:
    """Deterministic-per-session SSRC. 0 is rejected by the SFU."""
    return (uuid.uuid4().int ^ (seed * 2654435761)) & 0x7FFFFFFF or 1


@dataclass
class GoLiveSession:
    bot: object
    guild_id: str
    channel_id: str
    user_id: str
    started_at: float = 0.0
    voice: Optional[VoiceConnection] = None
    stream: Optional[VoiceConnection] = None
    stream_key: str = ""
    viewers: int = 0
    running: bool = False
    error: Optional[str] = None
    _tap: Optional[GatewayTap] = None
    _task: Optional[asyncio.Task] = None

    @property
    def uptime(self) -> float:
        return max(0.0, time.time() - self.started_at) if self.started_at else 0.0

    @property
    def hours(self) -> float:
        return self.uptime / 3600.0

    async def start(self, *, join: bool = True):
        """Full Go Live handshake.  Raises GoLiveError on any failure."""
        self.started_at = time.time()
        self.running = True
        self.error = None
        tap = GatewayTap(self.bot)
        self._tap = tap
        tap.attach()

        try:
            # 1. Join the VC (op 4).  Reuses an existing join when possible.
            await self._ensure_joined(join=join)

            # 2. Wait for the voice server credentials for our channel.
            vs = await tap.wait(
                "VOICE_SERVER_UPDATE", key="channel_id", value=self.channel_id, timeout=20
            )
            endpoint = vs.get("endpoint")
            rtc_token = vs.get("token")
            if not endpoint or not rtc_token:
                raise GoLiveError("Discord did not hand back a voice endpoint")

            # 3. Main voice websocket (audio).
            self.voice = VoiceConnection(
                endpoint=endpoint,
                token=rtc_token,
                server_id=self.guild_id or self.channel_id,
                user_id=self.user_id,
                session_id=self._session_id,
            )
            state = await self.voice.connect(want_video=True)
            await self.voice.setup_media(video_ssrc=_random_ssrc(1), rtx_ssrc=_random_ssrc(2))
            await self.voice.start_silence()

            # 4. Ask Discord to create the stream.
            self.stream_key = (
                f"guild:{self.guild_id}:{self.channel_id}:{self.user_id}:streaming"
            )
            await self.bot.ws.send(
                json.dumps({"op": 18, "d": {"type": 1, "stream_key": self.stream_key}})
            )

            # 5. Discord confirms and points us at the stream endpoint.
            created = await tap.wait("STREAM_CREATE", timeout=20)
            self.stream_key = str(created.get("stream_key") or self.stream_key)
            self.viewers = len(created.get("viewers") or [])

            srv = await tap.wait(
                "STREAM_SERVER_UPDATE",
                key="stream_key",
                value=self.stream_key,
                timeout=25,
            )
            stream_endpoint = srv.get("endpoint")
            stream_token = srv.get("token")
            if not stream_endpoint or not stream_token:
                raise GoLiveError("Discord did not hand back a stream endpoint")

            # 6. Second voice websocket dedicated to the video stream.
            self.stream = VoiceConnection(
                endpoint=stream_endpoint,
                token=stream_token,
                server_id=self.guild_id or self.channel_id,
                user_id=self.user_id,
                session_id=self._session_id,
                stream_key=self.stream_key,
            )
            await self.stream.connect(want_video=True)
            await self.stream.setup_media(
                video_ssrc=self.voice.state.video_ssrc,
                rtx_ssrc=self.voice.state.rtx_ssrc,
                audio_ssrc=self.voice.state.audio_ssrc,
            )
            await self.stream.start_video_rtcp()

            self._watch_viewers(tap)
        except asyncio.CancelledError:
            await self.stop()
            raise
        except Exception as exc:
            self.error = str(exc)
            self.running = False
            await self.stop()
            raise

    # -- helpers -----------------------------------------------------------

    @property
    def _session_id(self) -> str:
        session = getattr(self.bot, "_nexus_voice_session_id", None)
        if not session:
            session = uuid.uuid4().hex
            self.bot._nexus_voice_session_id = session
        return session

    async def _ensure_joined(self, *, join: bool):
        """Send op 4 and wait for our VOICE_STATE_UPDATE to confirm."""
        if not join:
            return
        await self.bot.ws.send(
            json.dumps(
                {
                    "op": 4,
                    "d": {
                        "guild_id": str(self.guild_id) or None,
                        "channel_id": str(self.channel_id),
                        "self_mute": False,
                        "self_deaf": False,
                        "self_video": False,
                        "flags": 0,
                    },
                }
            )
        )
        # VOICE_STATE_UPDATE for *us* carries the session_id the voice
        # websocket identify needs; it may already have arrived if the
        # caller joined via !vc, so poll a short window either way.
        if self._tap:
            try:
                state = await self._tap.wait(
                    "VOICE_STATE_UPDATE", key="user_id", value=self.user_id, timeout=15
                )
                sid = state.get("session_id")
                if sid:
                    self.bot._nexus_voice_session_id = str(sid)
            except GoLiveError:
                pass

    def _watch_viewers(self, tap: GatewayTap):
        """Track viewer count off STREAM_CREATE / STREAM_DELETE.

        Hours reportedly only accrue while at least one other user is
        watching, so surfacing the live count is the useful part.
        """
        async def _loop():
            q = tap.subscribe()
            try:
                while self.running:
                    try:
                        name, payload = await asyncio.wait_for(q.get(), 15)
                    except asyncio.TimeoutError:
                        continue
                    if name == "STREAM_DELETE":
                        self.running = False
                        return
                    if name == "STREAM_CREATE":
                        viewers = payload.get("viewers")
                        if viewers is not None:
                            self.viewers = len(viewers)
            finally:
                tap.unsubscribe(q)

        self._task = asyncio.create_task(_loop())

    async def stop(self):
        """Tear down the stream and leave the channel cleanly."""
        self.running = False
        for task in (self._task,):
            if task and not task.done():
                task.cancel()

        # op 19 STREAM_DESTROY first — order matters, Discord logs a
        # stream_key mismatch if the channel is left before the stream ends.
        if self.stream_key:
            try:
                await self.bot.ws.send(
                    json.dumps({"op": 19, "d": {"stream_key": self.stream_key}})
                )
            except Exception:
                pass

        if self.stream is not None:
            try:
                await self.stream.close()
            except Exception:
                pass
            self.stream = None

        if self.voice is not None:
            try:
                await self.voice.close()
            except Exception:
                pass
            self.voice = None

        # Then op 4 with a null channel to leave the VC.
        try:
            await self.bot.ws.send(
                json.dumps(
                    {
                        "op": 4,
                        "d": {
                            "guild_id": str(self.guild_id) or None,
                            "channel_id": None,
                            "self_mute": False,
                            "self_deaf": False,
                            "self_video": False,
                            "flags": 0,
                        },
                    }
                )
            )
        except Exception:
            pass

        if self._tap is not None:
            self._tap.detach()
            self._tap = None


def get_session(bot) -> Optional[GoLiveSession]:
    return getattr(bot, "_nexus_golive", None)


def set_session(bot, session: Optional[GoLiveSession]):
    bot._nexus_golive = session
