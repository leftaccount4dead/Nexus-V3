import asyncio
import os
import platform
import signal
import subprocess
import sys
import time
from pathlib import Path

from core import store

_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if platform.system() == "Windows" else 0
HOSTED_PATH = store.HOSTED_REGISTRY_PATH
SUPERVISOR_INTERVAL = 20

# More forgiving restart limits for panel hosts (tolerates connection drops better)
RESTART_WINDOW = 30 * 60  # 30 minutes
RESTART_LIMIT = 15

_SUPERVISOR_TASK = None
_SUPERVISOR_BOT = None

# Track Popen objects directly to prevent "zombie process" illusions on Docker/Pterodactyl
_ACTIVE_PROCS = {}


def _entries():
    return store.load_json(HOSTED_PATH, [])


def _save(entries):
    store.save_json(HOSTED_PATH, entries)


def _status_path(host_id) -> Path:
    return Path(store.ROOT) / "data" / "host_logs" / f"{host_id}.status"


def token_rejected(entry: dict) -> bool:
    """True when this child last died because Discord refused its token.

    A revoked token is not retryable, so the supervisor must stop respawning
    it instead of relaunching a process that 401s and exits every 20 seconds.
    """
    try:
        return _status_path(entry.get("id")).read_text(encoding="utf-8").strip().startswith(
            "token_rejected"
        )
    except OSError:
        return False


def clear_status(entry: dict) -> None:
    try:
        _status_path(entry.get("id")).unlink()
    except OSError:
        pass


def report_auth_failure(host_id, reason: str = "token_rejected") -> None:
    """Called by a child process so the parent stops relaunching a dead token."""
    if host_id is None:
        return
    try:
        path = _status_path(host_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{reason}\n{int(time.time())}\n", encoding="utf-8")
    except OSError:
        pass


def is_alive(entry: dict) -> bool:
    """Check if a hosted bot process is genuinely running, avoiding zombie false-positives."""
    host_id = str(entry.get("id"))
    pid = entry.get("pid")
    
    # 1. Primary Check: If we own the process, check it directly. 
    # This automatically reaps zombies and is 100% accurate.
    if host_id in _ACTIVE_PROCS:
        proc = _ACTIVE_PROCS[host_id]
        if proc.poll() is None:
            return True  # Process is actively running
        else:
            del _ACTIVE_PROCS[host_id]  # Process died, cleanup
            return False

    # 2. Fallback Check: For orphaned processes (e.g. if the main bot restarted but children survived)
    if not pid:
        return False

    if platform.system() == "Windows":
        r = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}"],
            capture_output=True,
            text=True,
        )
        return str(pid) in r.stdout and "No tasks" not in r.stdout

    try:
        # Check for zombies explicitly on Linux
        with open(f"/proc/{int(pid)}/stat", "r", encoding="utf-8") as f:
            if ") Z " in f.read():
                return False
    except FileNotFoundError:
        return False
    except OSError:
        pass

    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def spawn(host_id: str, token: str) -> int:
    env = os.environ.copy()
    env["token"] = token
    env["HOSTED_CHILD"] = "1"
    args = [sys.executable, "bot.py", "--host-id", str(host_id)]
    
    log_dir = Path(store.ROOT) / "data" / "host_logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"{host_id}.log"
    log_handle = open(log_file, "a", encoding="utf-8")
    
    try:
        proc = subprocess.Popen(
            args,
            cwd=str(store.ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            creationflags=_FLAGS,
            start_new_session=platform.system() != "Windows",
        )
        # Store the Popen object so we can use .poll() and prevent zombies
        _ACTIVE_PROCS[str(host_id)] = proc
    finally:
        log_handle.close()
        
    return proc.pid


def stop(entry: dict):
    host_id = str(entry.get("id"))
    pid = entry.get("pid")
    
    # Check if we have direct control over the process
    proc = _ACTIVE_PROCS.pop(host_id, None)
    if proc:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
        except OSError:
            pass
        return

    # Fallback to OS commands if orphaned
    if not pid:
        return
        
    if platform.system() == "Windows":
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass


def start_entry(entry: dict) -> int:
    clear_status(entry)
    pid = spawn(str(entry["id"]), entry["token"])
    entry["pid"] = pid
    entry["last_start"] = time.time()
    return pid


# Entries already reported this process, so a skipping supervisor stays quiet.
_WARNED = set()


def _skip_reason(bot, entry: dict):
    """Why this entry must not be (re)started, or None to start it."""
    host_id = str(entry.get("id"))
    own_id = getattr(getattr(bot, "user", None), "id", None)
    if own_id is not None and host_id == str(own_id):
        return (
            f"{entry.get('username') or host_id} is the account this bot is already "
            f"logged into — not spawning a duplicate child (remove it with !unhost {host_id})"
        )
    if token_rejected(entry):
        return (
            f"{entry.get('username') or host_id}: Discord rejected the stored token. "
            f"Re-host it with a fresh token (!unhost {host_id} then !host <token>)"
        )
    return None


def _report_skip(bot, entry: dict, reason: str):
    key = (str(entry.get("id")), reason.split(":")[0][:24])
    if key in _WARNED:
        return
    _WARNED.add(key)
    print(f"[Supervisor] skipping hosted {reason}")


def ensure_running(entry: dict) -> bool:
    if is_alive(entry):
        return True
    start_entry(entry)
    return True


def ensure_all_running(bot=None):
    entries = _entries()
    changed = False
    for entry in entries:
        reason = _skip_reason(bot, entry)
        if reason:
            _report_skip(bot, entry, reason)
            continue
        if not is_alive(entry):
            start_entry(entry)
            changed = True
    if changed:
        _save(entries)


def _restart_allowed(entry: dict, now: float) -> bool:
    """Record restarts and prevent a bad token from causing a tight loop."""
    restarts = [
        float(value)
        for value in entry.get("restart_times", [])
        if isinstance(value, (int, float)) and now - float(value) < RESTART_WINDOW
    ]
    if len(restarts) >= RESTART_LIMIT:
        entry["restart_times"] = restarts
        return False
    restarts.append(now)
    entry["restart_times"] = restarts
    return True


async def _supervise_loop():
    """Keep hosted children running while the primary bot remains online."""
    while True:
        try:
            await asyncio.sleep(SUPERVISOR_INTERVAL)
            entries = _entries()
            changed = False
            now = time.time()
            
            for entry in entries:
                if is_alive(entry):
                    continue
                reason = _skip_reason(_SUPERVISOR_BOT, entry)
                if reason:
                    _report_skip(_SUPERVISOR_BOT, entry, reason)
                    continue
                if not _restart_allowed(entry, now):
                    continue
                    
                try:
                    old_pid = entry.get("pid")
                    start_entry(entry)
                    entry["last_exit"] = now
                    print(
                        f"[Supervisor] Restarted hosted {entry.get('username') or entry.get('id')} "
                        f"(previous pid {old_pid})"
                    )
                    changed = True
                except Exception as exc:
                    entry["last_error"] = str(exc)[:200]
                    changed = True
                    print(f"[Supervisor] Failed to restart hosted {entry.get('id')}: {exc}")
                    
            if changed:
                _save(entries)
                
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"hosting supervisor error: {exc}")


def start_supervisor(bot):
    """Start one child-process watchdog for the primary bot."""
    global _SUPERVISOR_TASK, _SUPERVISOR_BOT
    if _SUPERVISOR_TASK and not _SUPERVISOR_TASK.done():
        return
    _SUPERVISOR_BOT = bot
    _SUPERVISOR_TASK = asyncio.create_task(_supervise_loop())
    bot._hosting_supervisor = _SUPERVISOR_TASK


def stop_supervisor(bot=None):
    """Stop the watchdog during shutdown/restart without touching children."""
    global _SUPERVISOR_TASK
    task = _SUPERVISOR_TASK or getattr(bot, "_hosting_supervisor", None)
    if task and not task.done():
        task.cancel()
    _SUPERVISOR_TASK = None


def add_and_start(entry: dict):
    entries = _entries()
    entries.append(entry)
    start_entry(entry)
    _save(entries)


def remove_and_stop(target: str) -> bool:
    entries = _entries()
    kept = []
    removed = False
    for e in entries:
        if str(e.get("id")) == target or e.get("username") == target:
            stop(e)
            removed = True
        else:
            kept.append(e)
    if removed:
        _save(kept)
    return removed