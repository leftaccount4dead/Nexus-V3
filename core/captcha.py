"""hCaptcha solving for Discord quest claims (YesCaptcha, CapSolver, 2Captcha)."""

import asyncio
import os
import time
from typing import Optional

import aiohttp

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "discord/1.0.9236 Chrome/138.0.7204.251 Electron/37.6.0 Safari/537.36"
)
DISCORD_URL = "https://discord.com"


def is_captcha_response(body: dict) -> bool:
    if not isinstance(body, dict):
        return False
    key = body.get("captcha_key")
    if isinstance(key, list) and "captcha-required" in key:
        return True
    return bool(body.get("captcha_sitekey"))


def captcha_headers_from_body(body: dict, solution: str) -> dict:
    return {
        "x-captcha-key": solution,
        "x-captcha-rqtoken": body.get("captcha_rqtoken", ""),
        "x-captcha-session-id": body.get("captcha_session_id", ""),
    }


def _solver_name() -> Optional[str]:
    pref = (os.getenv("CAPTCHA_SOLVER") or "").strip().lower()
    if pref in ("yescaptcha", "capsolver", "2captcha"):
        return pref
    if os.getenv("YES_CAPTCHA_API_KEY"):
        return "yescaptcha"
    if os.getenv("CAPSOLVER_API_KEY"):
        return "capsolver"
    if os.getenv("TWOCAPTCHA_API_KEY") or os.getenv("2CAPTCHA_API_KEY"):
        return "2captcha"
    return None


async def solve_hcaptcha(body: dict, site_url: str = DISCORD_URL) -> Optional[str]:
    solver = _solver_name()
    if not solver:
        return None
    sitekey = body.get("captcha_sitekey")
    if not sitekey:
        return None
    rqdata = body.get("captcha_rqdata")
    try:
        if solver == "yescaptcha":
            return await _solve_yescaptcha(sitekey, site_url, rqdata)
        if solver == "capsolver":
            return await _solve_capsolver(sitekey, site_url, rqdata)
        return await _solve_2captcha(sitekey, site_url, rqdata)
    except Exception:
        return None


def solver_configured() -> bool:
    return _solver_name() is not None


async def _poll(coro_fn, timeout: float = 120, interval: float = 3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = await coro_fn()
        if result is not None:
            return result
        await asyncio.sleep(interval)
    return None


async def _solve_yescaptcha(sitekey: str, site_url: str, rqdata: Optional[str]) -> str:
    key = os.getenv("YES_CAPTCHA_API_KEY")
    if not key:
        raise RuntimeError("YES_CAPTCHA_API_KEY not set")
    base = "https://api.yescaptcha.com"
    task = {
        "type": "HCaptchaTaskProxyless",
        "websiteURL": site_url,
        "websiteKey": sitekey,
        "isInvisible": False,
        "userAgent": DESKTOP_UA,
    }
    if rqdata:
        task["rqdata"] = rqdata
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"{base}/createTask",
            json={"clientKey": key, "task": task},
        ) as resp:
            data = await resp.json()
        if data.get("errorId"):
            raise RuntimeError(data.get("errorDescription") or "yescaptcha create failed")
        task_id = data.get("taskId")

        async def check():
            async with session.post(
                f"{base}/getTaskResult",
                json={"clientKey": key, "taskId": task_id},
            ) as resp:
                result = await resp.json()
            if result.get("errorId"):
                raise RuntimeError(result.get("errorDescription") or "yescaptcha poll failed")
            if result.get("status") == "ready":
                sol = result.get("solution") or {}
                return sol.get("gRecaptchaResponse") or sol.get("token")
            return None

        token = await _poll(check)
        if not token:
            raise RuntimeError("yescaptcha timeout")
        return token


async def _solve_capsolver(sitekey: str, site_url: str, rqdata: Optional[str]) -> str:
    key = os.getenv("CAPSOLVER_API_KEY")
    if not key:
        raise RuntimeError("CAPSOLVER_API_KEY not set")
    base = "https://api.capsolver.com"
    task = {
        "type": "HCaptchaTaskProxyless",
        "websiteURL": site_url,
        "websiteKey": sitekey,
        "userAgent": DESKTOP_UA,
    }
    if rqdata:
        task["rqdata"] = rqdata
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"{base}/createTask",
            json={"clientKey": key, "task": task},
        ) as resp:
            data = await resp.json()
        if data.get("errorId"):
            raise RuntimeError(data.get("errorDescription") or "capsolver create failed")
        task_id = data.get("taskId")

        async def check():
            async with session.post(
                f"{base}/getTaskResult",
                json={"clientKey": key, "taskId": task_id},
            ) as resp:
                result = await resp.json()
            if result.get("errorId"):
                raise RuntimeError(result.get("errorDescription") or "capsolver poll failed")
            if result.get("status") == "ready":
                sol = result.get("solution") or {}
                return sol.get("gRecaptchaResponse") or sol.get("token")
            return None

        token = await _poll(check)
        if not token:
            raise RuntimeError("capsolver timeout")
        return token


async def _solve_2captcha(sitekey: str, site_url: str, rqdata: Optional[str]) -> str:
    key = os.getenv("TWOCAPTCHA_API_KEY") or os.getenv("2CAPTCHA_API_KEY")
    if not key:
        raise RuntimeError("TWOCAPTCHA_API_KEY not set")
    params = {
        "key": key,
        "method": "hcaptcha",
        "sitekey": sitekey,
        "pageurl": site_url,
        "json": 1,
    }
    if rqdata:
        params["data"] = rqdata
    async with aiohttp.ClientSession() as session:
        async with session.post("https://2captcha.com/in.php", params=params) as resp:
            data = await resp.json()
        if data.get("status") != 1:
            raise RuntimeError(data.get("request") or "2captcha create failed")
        req_id = data.get("request")

        async def check():
            async with session.get(
                "https://2captcha.com/res.php",
                params={"key": key, "action": "get", "id": req_id, "json": 1},
            ) as resp:
                result = await resp.json()
            if result.get("status") == 1:
                return result.get("request")
            if result.get("request") == "CAPCHA_NOT_READY":
                return None
            raise RuntimeError(result.get("request") or "2captcha poll failed")

        token = await _poll(check, interval=5)
        if not token:
            raise RuntimeError("2captcha timeout")
        return token
