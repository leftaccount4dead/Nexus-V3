

import asyncio
import base64
import json
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

import aiohttp

from core import api

from core import captcha

API = api.API

TASK_TYPES = (
    "WATCH_VIDEO",
    "PLAY_ON_DESKTOP",
    "PLAY_ON_DESKTOP_V2",
    "PLAY_ON_XBOX",
    "PLAY_ON_PLAYSTATION",
    "STREAM_ON_DESKTOP",
    "PLAY_ACTIVITY",
    "WATCH_VIDEO_ON_MOBILE",
    "ACHIEVEMENT_IN_ACTIVITY",
)

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "discord/1.0.9236 Chrome/138.0.7204.251 Electron/37.6.0 Safari/537.36"
)
ANDROID_UA = "Discord-Android/316011;RNA"

_LAUNCH_ID = str(uuid.uuid4())
_HEARTBEAT_SESSION = str(uuid.uuid4())
_BUILD_NUMBER = 539951


def _super_properties(android: bool = False) -> str:
    if android:
        props = {
            "os": "Android",
            "browser": "Discord Android",
            "device": "b0q",
            "system_locale": "en-US",
            "has_client_mods": False,
            "client_version": "316.11 - rn",
            "release_channel": "googleRelease",
            "device_vendor_id": str(uuid.uuid4()),
            "design_id": 2,
            "browser_user_agent": "",
            "browser_version": "",
            "os_version": "28",
            "client_build_number": 5169,
            "client_event_source": None,
            "client_launch_id": _LAUNCH_ID,
            "client_app_state": "active",
            "client_heartbeat_session_id": _HEARTBEAT_SESSION,
        }
    else:
        props = {
            "os": "Windows",
            "browser": "Discord Client",
            "release_channel": "stable",
            "client_version": "1.0.9236",
            "os_version": "10.0.19045",
            "os_arch": "x64",
            "app_arch": "x64",
            "system_locale": "en-US",
            "has_client_mods": False,
            "client_launch_id": _LAUNCH_ID,
            "browser_user_agent": DESKTOP_UA,
            "browser_version": "37.6.0",
            "os_sdk_version": "19045",
            "client_build_number": _BUILD_NUMBER,
            "native_build_number": 81687,
            "client_event_source": None,
            "launch_signature": str(uuid.uuid4()),
            "client_heartbeat_session_id": _HEARTBEAT_SESSION,
            "client_app_state": "focused",
        }
    return base64.b64encode(json.dumps(props, separators=(",", ":")).encode()).decode()


def quest_headers(token: str, android: bool = False) -> dict:
    h = {
        "Authorization": token,
        "Content-Type": "application/json",
        "accept-language": "en-US",
        "x-debug-options": "bugReporterEnabled",
        "x-discord-locale": "en-US",
        "x-discord-timezone": "America/New_York",
        "x-super-properties": _super_properties(android),
    }
    if android:
        h["User-Agent"] = ANDROID_UA
    else:
        h.update(
            {
                "User-Agent": DESKTOP_UA,
                "origin": "https://discord.com",
                "referer": "https://discord.com/channels/@me",
                "sec-ch-ua": '"Not)A;Brand";v="8", "Chromium";v="138"',
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": '"Windows"',
                "sec-fetch-dest": "empty",
                "sec-fetch-mode": "cors",
                "sec-fetch-site": "same-origin",
            }
        )
    return h


async def refresh_build_number():
    global _BUILD_NUMBER
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                "https://discord.com/app", headers={"User-Agent": DESKTOP_UA}
            ) as resp:
                if resp.status != 200:
                    return
                html = await resp.text()
            scripts = re.findall(r"/assets/web\.([a-f0-9]+)\.js", html)
            for script_hash in scripts[:5]:
                url = f"https://discord.com/assets/web.{script_hash}.js"
                async with session.get(url, headers={"User-Agent": DESKTOP_UA}) as resp:
                    if resp.status != 200:
                        continue
                    js = await resp.text()
                m = re.search(r"buildNumber[\"'\s:]+[\"'\s]*(\d{5,7})", js)
                if m:
                    _BUILD_NUMBER = int(m.group(1))
                    return
    except Exception:
        pass


async def quest_request(
    method: str,
    path: str,
    token: str,
    android: bool = False,
    extra_headers: dict = None,
    **kwargs,
):
    url = path if path.startswith("http") else f"{API}{path}"
    headers = quest_headers(token, android=android)
    if extra_headers:
        headers.update(extra_headers)
    async with aiohttp.ClientSession() as session:
        async with session.request(method, url, headers=headers, **kwargs) as resp:
            text = await resp.text()
            try:
                body = json.loads(text) if text else {}
            except json.JSONDecodeError:
                body = {"raw": text}
            return resp.status, body


def _parse_ts(value: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def get_task(quest: dict):
    cfg = quest.get("config") or {}
    tc = cfg.get("task_config_v2") or cfg.get("task_config") or {}
    tasks = tc.get("tasks") or {}
    for name in TASK_TYPES:
        if name in tasks:
            return name, tasks[name]
    return None, None


def quest_name(quest: dict) -> str:
    cfg = quest.get("config") or {}
    return (cfg.get("messages") or {}).get("quest_name") or quest.get("id", "quest")


def is_expired(quest: dict) -> bool:
    cfg = quest.get("config") or {}
    expires = _parse_ts(cfg.get("expires_at"))
    return expires is not None and datetime.now(timezone.utc) > expires


def is_completed(quest: dict) -> bool:
    us = quest.get("user_status") or {}
    return bool(us.get("completed_at"))


def is_enrolled(quest: dict) -> bool:
    us = quest.get("user_status") or {}
    return bool(us.get("enrolled_at"))


def is_claimed(quest: dict) -> bool:
    us = quest.get("user_status") or {}
    return bool(us.get("claimed_at"))


def progress_value(quest: dict, task_name: str) -> int:
    us = quest.get("user_status") or {}
    prog = (us.get("progress") or {}).get(task_name) or {}
    return int(prog.get("value") or 0)


def format_quest_line(quest: dict) -> str:
    name = quest_name(quest)
    qid = quest.get("id", "?")
    task, task_cfg = get_task(quest)
    if is_claimed(quest):
        status = "claimed"
    elif is_completed(quest):
        status = "done · claim reward"
    elif is_expired(quest):
        status = "expired"
    elif not task:
        status = "unknown task"
    else:
        target = int((task_cfg or {}).get("target") or 0)
        done = progress_value(quest, task)
        if target:
            pct = min(100, int(done * 100 / target))
            status = f"{task} {done}/{target}s ({pct}%)"
        else:
            status = task
        if not is_enrolled(quest):
            status = f"not enrolled · {status}"
    return f"{name} [{qid}] — {status}"


async def fetch_quest_feed(token: str):
    status, body = await quest_request("GET", "/quests/@me", token)
    if status != 200:
        return None, body
    quests = body.get("quests") or []
    if isinstance(body, list):
        quests = body
    return quests, body


async def enroll(token: str, quest: dict, android: bool = False):
    body = {
        "location": 12 if android else 11,
        "is_targeted": False,
        "metadata_sealed": None,
        "traffic_metadata_raw": quest.get("traffic_metadata_raw"),
        "traffic_metadata_sealed": quest.get("traffic_metadata_sealed"),
    }
    qid = quest.get("id")
    return await quest_request(
        "POST",
        f"/quests/{qid}/enroll",
        token,
        android=android,
        data=json.dumps(body),
    )


async def claim_reward(token: str, quest: dict, captcha_headers: dict = None):
    cfg = quest.get("config") or {}
    rewards = (cfg.get("rewards_config") or {}).get("platforms") or ["desktop"]
    body = {
        "platform": rewards[0],
        "location": 11,
        "is_targeted": False,
        "metadata_raw": None,
        "metadata_sealed": None,
        "traffic_metadata_raw": quest.get("traffic_metadata_raw"),
        "traffic_metadata_sealed": quest.get("traffic_metadata_sealed"),
    }
    qid = quest.get("id")
    return await quest_request(
        "POST",
        f"/quests/{qid}/claim-reward",
        token,
        extra_headers=captcha_headers,
        data=json.dumps(body),
    )


async def video_progress(token: str, quest_id: str, timestamp: float, android: bool = False):
    return await quest_request(
        "POST",
        f"/quests/{quest_id}/video-progress",
        token,
        android=android,
        data=json.dumps({"timestamp": timestamp}),
    )


async def heartbeat(
    token: str,
    quest_id: str,
    application_id: str = None,
    stream_key: str = None,
    terminal: bool = False,
):
    body = {"terminal": terminal}
    if application_id:
        body["application_id"] = application_id
    if stream_key:
        body["stream_key"] = stream_key
    return await quest_request(
        "POST",
        f"/quests/{quest_id}/heartbeat",
        token,
        data=json.dumps(body),
    )


# Task types we can't spoof from a user token alone.
UNPLAYABLE = (
    "PLAY_ON_XBOX",
    "PLAY_ON_PLAYSTATION",
    "STREAM_ON_DESKTOP",
    "ACHIEVEMENT_IN_ACTIVITY",
)

SPEED_MIN, SPEED_MAX = 0.25, 5.0


def clamp_speed(speed) -> float:
    try:
        value = float(speed)
    except (TypeError, ValueError):
        return 1.0
    return max(SPEED_MIN, min(SPEED_MAX, value))


def pacing(speed: float):
    """(seconds of video per tick, tick interval, seconds allowed ahead).

    speed=1 → (7, 7, 10), the original pacing. Higher speed advances more
    video per tick and ticks sooner, with a proportionally larger window of
    allowed future progress.
    """
    speed = clamp_speed(speed)
    return 7 * speed, max(1.0, 7 / speed), 10 * speed


def pick_quest(feed):
    """First runnable quest: not completed/expired, has a task we can spoof."""
    for quest in feed or []:
        if is_completed(quest) or is_expired(quest):
            continue
        task_name, _cfg = get_task(quest)
        if not task_name or task_name in UNPLAYABLE:
            continue
        return quest
    return None


def feed_summary(feed):
    """(active, claimable, total) counts for a quest feed."""
    feed = feed or []
    active = sum(1 for q in feed if not is_completed(q) and not is_expired(q))
    claimable = sum(1 for q in feed if is_completed(q) and not is_claimed(q))
    return active, claimable, len(feed)


class QuestRunner:
    """Runs quests one at a time: enroll → spoof progress → (maybe) claim.

    Claiming is opt-in (`claim=True`): Discord gates claim-reward behind an
    hCaptcha, so the default behaviour is to complete the quest and leave the
    reward unclaimed — no captcha, no channel spam. Progress is reported by
    editing ONE message into the shape `quest: <name> <done>/<target>`.

    `speed` is a multiplier (0.25–5x) on the video-progress pacing; heartbeat
    quests count real seconds server-side, so speed only polls them faster.
    """

    # Minimum gap between live-line edits (Discord allows ~5 edits / 5s per
    # channel; stay well under it).
    STATUS_THROTTLE = 3.0

    def __init__(self, token: str, ws=None, speed: float = 1.0, claim: bool = False):
        self.token = token
        self.ws = ws
        self.speed = clamp_speed(speed)
        self.claim = bool(claim)
        self.running = False
        self._task = None
        self.status_channel = None
        self._status_msg = None
        self._last_line = None
        self._last_edit = 0.0
        self._spoofing_app = None

    async def status(self, text: str, *, final: bool = False):
        """Edit one live `quest: …` line instead of sending new messages.

        Non-final updates are throttled to STATUS_THROTTLE seconds; finals
        (done/failed/stopped) always go through. A deleted message is
        re-created on the next update.
        """
        if not self.status_channel:
            return
        line = f"quest: {text}"
        if line == self._last_line:
            return
        now = time.monotonic()
        if not final and (now - self._last_edit) < self.STATUS_THROTTLE:
            return
        try:
            if self._status_msg is None:
                self._status_msg = await self.status_channel.send(line)
            else:
                try:
                    await self._status_msg.edit(content=line)
                except Exception:
                    self._status_msg = await self.status_channel.send(line)
            self._last_line = line
            self._last_edit = now
        except Exception:
            pass

    async def start(self):
        if self.running:
            return
        await refresh_build_number()
        self.running = True
        await self.status("starting…")
        self._task = asyncio.create_task(self._loop())

    async def stop(self):
        self.running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await self._clear_presence()
        await self.status("stopped ✓", final=True)

    async def _clear_presence(self):
        if self.ws and self._spoofing_app:
            try:
                await api.clear_presence_ws(self.ws)
            except Exception:
                pass
            self._spoofing_app = None

    async def _spoof_play_presence(self, quest: dict):
        if not self.ws:
            return
        app = (quest.get("config") or {}).get("application") or {}
        app_id = app.get("id")
        if not app_id:
            return
        name = app.get("name") or "Game"
        activity = {
            "name": name,
            "type": 0,
            "application_id": str(app_id),
        }
        try:
            await api.push_presence(self.ws, [activity])
            self._spoofing_app = app_id
        except Exception:
            pass

    async def _loop(self):
        try:
            while self.running:
                feed, meta = await fetch_quest_feed(self.token)
                if feed is None:
                    msg = (meta or {}).get("message") or "could not fetch quests"
                    await self.status(f"fetch failed · {msg}")
                    await asyncio.sleep(60)
                    continue

                blocked = meta.get("quest_enrollment_blocked_until")
                if blocked:
                    await self.status(f"enrollment blocked · until {blocked}")
                    await asyncio.sleep(120)
                    continue

                if self.claim:
                    for quest in feed:
                        if not self.running:
                            break
                        if is_completed(quest) and not is_claimed(quest):
                            await self._claim(quest)

                quest = pick_quest(feed)
                if quest is None:
                    active, claimable, _total = feed_summary(feed)
                    if not active and not claimable:
                        await self.status("no active quests", final=True)
                    elif claimable and not self.claim:
                        await self.status(
                            f"all done ✓ · {claimable} ready to claim"
                            " (quest claim <id>)", final=True)
                    else:
                        await self.status("nothing runnable", final=True)
                    await asyncio.sleep(60)
                    continue

                await self._do_quest(quest)
                await asyncio.sleep(15)
        except asyncio.CancelledError:
            pass
        finally:
            await self._clear_presence()
            self.running = False

    async def run_one(self, quest_id: str):
        await refresh_build_number()
        feed, _ = await fetch_quest_feed(self.token)
        if feed is None:
            return False, "could not fetch quests"
        quest = next((q for q in feed if str(q.get("id")) == str(quest_id)), None)
        if not quest:
            return False, f"quest {quest_id} not in feed"
        if is_completed(quest):
            if not is_claimed(quest):
                return await self._claim(quest)
            return False, "already completed and claimed"
        return await self._do_quest(quest)

    async def _claim(self, quest: dict, retries: int = 3):
        name = quest_name(quest)
        captcha_headers = None

        for attempt in range(retries):
            status, body = await claim_reward(self.token, quest, captcha_headers)
            if status == 200:
                quest.setdefault("user_status", {}).update(
                    body if isinstance(body, dict) else {})
                await self.status(f"{name} claimed ✓", final=True)
                return True, f"claimed {name}"

            if not isinstance(body, dict) or not captcha.is_captcha_response(body):
                err = (body or {}).get("message") or str(body)
                await self.status(f"{name} · claim failed · {err}", final=True)
                return False, err

            if not captcha.solver_configured():
                await self.status(
                    f"{name} · claim needs captcha — set YES_CAPTCHA_API_KEY, "
                    "CAPSOLVER_API_KEY or TWOCAPTCHA_API_KEY in .env", final=True)
                return False, "captcha required — no solver API key"

            solution = await captcha.solve_hcaptcha(body)
            if not solution:
                await self.status(f"{name} · captcha solve failed", final=True)
                return False, "captcha solve failed"
            captcha_headers = captcha.captcha_headers_from_body(body, solution)

        await self.status(f"{name} · claim failed after captcha retries", final=True)
        return False, "claim failed after captcha retries"

    async def _do_quest(self, quest: dict):
        name = quest_name(quest)
        task_name, task_cfg = get_task(quest)
        if not task_name:
            await self.status(f"{name} · unknown task", final=True)
            return False, f"unknown task for {name}"

        if task_name in UNPLAYABLE:
            msg = f"{task_name} needs the desktop app or linked account · {name}"
            await self.status(f"{name} · unsupported ({task_name})", final=True)
            return False, msg

        android = task_name == "WATCH_VIDEO_ON_MOBILE"
        cfg = quest.get("config") or {}
        tc = cfg.get("task_config_v2") or cfg.get("task_config") or {}
        tasks = tc.get("tasks") or {}
        if "WATCH_VIDEO" in tasks:
            android = False

        if not is_enrolled(quest):
            await self.status(f"{name} · enrolling…")
            status, body = await enroll(self.token, quest, android=android)
            if status != 200:
                err = (body or {}).get("message") or str(body)
                await self.status(f"{name} · enroll failed · {err}", final=True)
                return False, err
            quest["user_status"] = body

        target = int((task_cfg or {}).get("target") or 0)
        done = progress_value(quest, task_name)
        await self.status(f"{name} {done}/{target}")

        if task_name in ("WATCH_VIDEO", "WATCH_VIDEO_ON_MOBILE"):
            ok = await self._video_loop(quest, task_name, target, android)
        elif task_name in ("PLAY_ON_DESKTOP", "PLAY_ON_DESKTOP_V2"):
            ok = await self._heartbeat_loop(quest, task_name, target, play=True)
        elif task_name == "PLAY_ACTIVITY":
            ok = await self._heartbeat_loop(quest, task_name, target, play=False)
        else:
            await self.status(f"{name} · unsupported ({task_name})", final=True)
            return False, f"unsupported task {task_name}"

        if ok:
            await self.status(f"{name} done ✓", final=True)
            if self.claim:
                feed, _ = await fetch_quest_feed(self.token)
                if feed:
                    updated = next(
                        (q for q in feed if q.get("id") == quest.get("id")), quest)
                    if is_completed(updated) and not is_claimed(updated):
                        await self._claim(updated)
        elif not self.running:
            await self.status(f"{name} · stopped", final=True)
        return ok, name

    async def _video_loop(self, quest: dict, task_name: str, target: int,
                          android: bool) -> bool:
        qid = quest.get("id")
        name = quest_name(quest)
        us = quest.get("user_status") or {}
        enrolled_at = _parse_ts(us.get("enrolled_at"))
        if not enrolled_at:
            await self.status(f"{name} · not enrolled", final=True)
            return False

        done = progress_value(quest, task_name)
        rejects = 0

        while self.running and done < target:
            step, interval, max_future = pacing(self.speed)
            max_allowed = int(
                (datetime.now(timezone.utc) - enrolled_at).total_seconds()
            ) + max_future
            if max_allowed - done >= step:
                ts = min(target, done + step)
                status, body = await video_progress(
                    self.token, qid, min(target, ts + 0.5), android=android
                )
                if status == 200 and isinstance(body, dict):
                    rejects = 0
                    quest["user_status"] = body
                    done = progress_value(quest, task_name)
                    await self.status(f"{name} {done}/{target}")
                    if body.get("completed_at"):
                        break
                elif status == 401:
                    await self.status(f"{name} · rejected (auth)", final=True)
                    return False
                else:
                    rejects += 1
                    if rejects >= 3:
                        await self.status(f"{name} · progress rejected", final=True)
                        return False
            if done >= target:
                break
            await asyncio.sleep(interval)

        if self.running and done < target:
            status, body = await video_progress(
                self.token, qid, target, android=android)
            if status == 200 and isinstance(body, dict):
                quest["user_status"] = body
        return is_completed(quest) or progress_value(quest, task_name) >= target

    async def _heartbeat_loop(self, quest: dict, task_name: str, target: int,
                              play: bool) -> bool:
        qid = quest.get("id")
        name = quest_name(quest)
        app = (quest.get("config") or {}).get("application") or {}
        app_id = app.get("id")
        stream_key = f"call:{qid}:1"

        if play:
            await self._spoof_play_presence(quest)

        # Play quests tick in real time server-side — speed only changes how
        # often we poll (and thus how fresh the live line is).
        interval = max(1.0, 20 / self.speed)
        while self.running and not is_completed(quest):
            done = progress_value(quest, task_name)
            await self.status(f"{name} {done}/{target}")
            if play and app_id:
                status, body = await heartbeat(
                    self.token, qid, application_id=str(app_id))
            else:
                status, body = await heartbeat(self.token, qid, stream_key=stream_key)

            if status == 200 and isinstance(body, dict):
                quest["user_status"] = body
            elif status == 401:
                await self.status(f"{name} · rejected — needs desktop client headers",
                                  final=True)
                return False

            if is_completed(quest):
                break
            await asyncio.sleep(interval)

        if self.running and is_completed(quest):
            if play and app_id:
                await heartbeat(self.token, qid, application_id=str(app_id),
                                terminal=True)
            else:
                await heartbeat(self.token, qid, stream_key=stream_key, terminal=True)

        await self._clear_presence()
        return is_completed(quest)
