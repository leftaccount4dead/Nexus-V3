import asyncio
import copy
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO

import discord
from discord.ext import commands

from core import api, hosting, lifecycle, store, ui


def _config_display_value(value):
    if isinstance(value, bool):
        return "on" if value else "off"
    if value is None:
        return "not set"
    if isinstance(value, dict):
        return f"{len(value)} settings" if value else "empty"
    if isinstance(value, list):
        if not value:
            return "empty"
        if len(value) <= 3 and all(not isinstance(item, (dict, list)) for item in value):
            return ", ".join(_config_display_value(item) for item in value)
        return f"{len(value)} items"
    if isinstance(value, str):
        value = " ".join(value.split())
        return value[:48] + ("…" if len(value) > 48 else "") or "empty"
    return str(value)


class Developer(commands.Cog):
    category = "developer"

    def __init__(self, bot):
        self.bot = bot
        self._last_tb = None

    def _is_dev(self, user_id: int) -> bool:
        if getattr(self.bot, "is_host_child", False):
            return False
        cfg = store.load_config()
        devs = cfg.get("developer_ids", [])
        return user_id in devs or user_id == self.bot.user.id

    async def _dev_only(self, ctx):
        if not self._is_dev(ctx.author.id):
            await ui.send(ctx, ui.err("developer only"))
            return False
        return True

    # ---------------------------------------------------------
    # NEW COMMANDS: SUDO, CONFIG, BACKUP
    # ---------------------------------------------------------
    
    @commands.command(name="sudo", aliases=["su"])
    async def sudo(self, ctx, target: discord.User, *, command: str):
        """Run a command as if another user sent it."""
        if not await self._dev_only(ctx):
            return
            
        # Copy the message and fake the author
        msg = copy.copy(ctx.message)
        msg.author = target
        msg.content = f"{ctx.prefix}{command}"
        
        # Get the new context and invoke it
        new_ctx = await self.bot.get_context(msg, cls=type(ctx))
        if new_ctx.command is None:
            await ui.send(ctx, ui.err(f"command not found: {command.split()[0]}"))
            return
            
        await ui.send(ctx, ui.ok(f"Running `{new_ctx.command.name}` as **{target.name}**..."), 2)
        await self.bot.invoke(new_ctx)

    @commands.command(name="config", aliases=["cfg", "settings"])
    async def config_cmd(self, ctx, key: str = None, *, value: str = None):
        """View or live-edit config settings."""
        if not await self._dev_only(ctx):
            return

        cfg = store.load_config()

        footer = f"{ui.prefix()}config <section> · {ui.prefix()}config <key> <value> to edit"

        # 1. No arguments: Show the config overview
        if not key:
            rows = [
                (name, _config_display_value(value))
                for name, value in cfg.items()
            ]
            await ui.send(
                ctx,
                ui.config_menu("CONFIG OVERVIEW", rows, footer)
            )
            return

        # 2. Key provided but no value: View a section
        if not value:
            val = cfg.get(key)

            if val is None:
                await ui.send(
                    ctx,
                    ui.warn(f"key `{key}` not found in config")
                )
                return

            if isinstance(val, dict):
                rows = [
                    (f"{key} · {name}", _config_display_value(item))
                    for name, item in val.items()
                ]
            else:
                rows = [(key, _config_display_value(val))]

            await ui.send(
                ctx,
                ui.config_menu(f"CONFIG · {key.upper()}", rows, footer)
            )
            return

        # 3. Edit config key
        try:
            parsed_value = json.loads(value)
        except json.JSONDecodeError:
            parsed_value = value

        cfg[key] = parsed_value
        store.save_config(cfg)

        await ui.send(
            ctx,
            ui.ok(
                f"set `{key}` to `{json.dumps(parsed_value, ensure_ascii=False)}`"
            )
        )

    @commands.command(name="backup")
    async def backup(self, ctx):
        """Create a full zip backup of the bot."""
        if not await self._dev_only(ctx):
            return
            
        await ui.send(ctx, ui.note("creating backup, this might take a moment..."), 3)
        
        try:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            tmp_dir = tempfile.gettempdir()
            base_name = os.path.join(tmp_dir, f"bot_backup_{timestamp}")
            
            # Zip the root folder in a background thread to prevent the bot from freezing
            out_path = await asyncio.to_thread(
                shutil.make_archive, 
                base_name, 
                "zip", 
                str(store.ROOT)
            )
            
            size_mb = os.path.getsize(out_path) / (1024 * 1024)
            
            # Discord max upload is usually 25MB without nitro
            if size_mb < 25:
                await ctx.send(file=discord.File(out_path))
                await ui.send(ctx, ui.ok(f"backup complete and uploaded! ({size_mb:.2f} MB)"))
                
                # Delete temp file after successful upload
                try:
                    os.remove(out_path)
                except OSError:
                    pass
            else:
                # If too large, move it to data/backups/ so they can download it via the Wispbyte panel
                save_dir = store.ROOT / "data" / "backups"
                save_dir.mkdir(parents=True, exist_ok=True)
                final_dest = save_dir / os.path.basename(out_path)
                shutil.move(out_path, str(final_dest))
                
                await ui.send(ctx, ui.ok(f"Backup too large for discord ({size_mb:.2f} MB).\nSaved locally on the panel at: `{final_dest}`"))
                
        except Exception as e:
            await ui.send(ctx, ui.err(f"backup failed: {e}"))

    # ---------------------------------------------------------
    # EXISTING HOSTING / DEV COMMANDS BELOW
    # ---------------------------------------------------------

    @commands.command(name="host", description="Host another account as a child bot process")
    async def host(self, ctx, token: str = None):
        if not await self._dev_only(ctx):
            return
        if not token:
            entries = store.load_json(hosting.HOSTED_PATH, [])
            running = sum(1 for e in entries if hosting.is_alive(e))
            await ui.send(
                ctx,
                ui.note(f"{len(entries)} hosted · {running} online · host <token> to add"),
            )
            return
        if not await api.validate_token(token):
            await ui.send(ctx, ui.err("invalid token"))
            return
        me = await api.get_me(token)
        entries = store.load_json(hosting.HOSTED_PATH, [])
        if any(str(e.get("id")) == str(me["id"]) for e in entries):
            await ui.send(ctx, ui.warn("already hosted — use unhost then host again"))
            return
        entry = {
            "id": str(me["id"]),
            "username": me.get("username"),
            "token": token,
        }
        hosting.add_and_start(entry)
        await ui.send(ctx, ui.ok(f"hosted {me.get('username')} · bot started"))

    @commands.command(name="unhost", aliases=["uh"], description="Stop and remove a hosted account")
    async def unhost(self, ctx, target: str):
        if not await self._dev_only(ctx):
            return
        if not hosting.remove_and_stop(target):
            await ui.send(ctx, ui.warn("not found"))
            return
        await ui.send(ctx, ui.ok("unhosted · process stopped"))

    @commands.command(name="hostlist", aliases=["lh", "listhosted"], description="List hosted accounts and their status")
    async def hostlist(self, ctx):
        if not await self._dev_only(ctx):
            return
        entries = store.load_json(hosting.HOSTED_PATH, [])
        if not entries:
            await ui.send(ctx, ui.note("no hosted tokens"))
            return
        lines = []
        now = time.time()
        for e in entries:
            is_alive = hosting.is_alive(e)
            if is_alive:
                status = "online"
            elif hosting.token_rejected(e):
                status = "offline · token rejected (re-host it)"
            else:
                restarts = [
                    float(v) for v in e.get("restart_times", []) 
                    if now - float(v) < hosting.RESTART_WINDOW
                ]
                if len(restarts) >= hosting.RESTART_LIMIT:
                    status = "offline (cooldown/crashing)"
                else:
                    status = "offline (restarting...)"
                    
            lines.append(f"{e.get('username')} ({e.get('id')}) · {status}")
        await ui.send(ctx, ui.panel("hosted", lines))

    @commands.command(name="resetcooldowns", aliases=["rcd", "retryhosted"], description="Reset crash cooldowns so children restart")
    async def resetcooldowns(self, ctx):
        if not await self._dev_only(ctx):
            return
        entries = store.load_json(hosting.HOSTED_PATH, [])
        reset_count = 0
        for e in entries:
            if "restart_times" in e:
                e["restart_times"] = []
                reset_count += 1
        
        if reset_count:
            store.save_json(hosting.HOSTED_PATH, entries)
            await ui.send(ctx, ui.ok(f"reset crash cooldowns for {reset_count} accounts. Supervisor will re-attempt start shortly."))
        else:
            await ui.send(ctx, ui.note("no cooldowns needed resetting"))

    @commands.command(name="validateall", aliases=["valall", "va"], description="Drop dead tokens from the hosted registry")
    async def validateall(self, ctx):
        if not await self._dev_only(ctx):
            return
        entries = store.load_json(hosting.HOSTED_PATH, [])
        valid = []
        dead = 0
        for e in entries:
            if await api.validate_token(e["token"]):
                valid.append(e)
            else:
                dead += 1
        store.save_json(hosting.HOSTED_PATH, valid)
        await ui.send(ctx, ui.ok(f"valid {len(valid)} · removed {dead} dead"))

    @commands.command(name="checktokens", description="Check hosted tokens, optionally pruning dead ones")
    async def checktokens(self, ctx, mode: str = "show"):
        if not await self._dev_only(ctx):
            return
        entries = store.load_json(hosting.HOSTED_PATH, [])
        if not entries:
            await ui.send(ctx, ui.note("no hosted tokens"))
            return
        valid = []
        invalid = []
        for e in entries:
            token = e.get("token")
            if not token:
                invalid.append(e)
                continue
            if await api.validate_token(token):
                valid.append(e)
            else:
                invalid.append(e)
        if mode.lower() in {"remove", "cleanup", "clear"}:
            store.save_json(hosting.HOSTED_PATH, valid)
            await ui.send(ctx, ui.ok(f"checked {len(entries)} · kept {len(valid)} · removed {len(invalid)}"))
            return
        labels = [f"{e.get('username') or e.get('id')} {'ok' if e in valid else 'bad'}" for e in entries]
        await ui.send(ctx, ui.panel("hosted tokens", labels or ["none"]))

    @commands.command(name="removehosted", aliases=["rmhosted", "remove_tokens_from_hosted", "clearhosted"], description="Remove hosted token(s) by id, name, or all")
    async def removehosted(self, ctx, target: str = None):
        if not await self._dev_only(ctx):
            return
        if not target:
            await ui.send(ctx, ui.note("removehosted <id|username|all>"))
            return
        if target.lower() == "all":
            store.save_json(hosting.HOSTED_PATH, [])
            await ui.send(ctx, ui.ok("removed all hosted tokens"))
            return
        if not hosting.remove_and_stop(target):
            await ui.send(ctx, ui.warn("not found in hosted registry"))
            return
        await ui.send(ctx, ui.ok(f"removed hosted token {target}"))

    @commands.command(name="setstatusall", aliases=["statusall", "allstatus"], description="Set custom status on all hosted accounts except devs")
    async def setstatusall(self, ctx, *, text: str = ""):
        import re as _re
        if not await self._dev_only(ctx):
            return
        # clear mode: wipe global status + clear each account
        if text.strip().lower() in ("clear", "off", "none"):
            store.save_json(store.GLOBAL_STATUS_PATH, {})
            entries = store.load_json(hosting.HOSTED_PATH, [])
            ok = 0
            failed = []
            for e in entries:
                try:
                    success, status, body = await api.clear_custom_status(e.get("token", ""))
                    if success:
                        ok += 1
                    else:
                        failed.append(f"{e.get('username') or e.get('id')} HTTP {status}")
                except Exception as exc:
                    failed.append(f"{e.get('username') or e.get('id')} {str(exc)[:80]}")
            lines = [f"cleared {ok}/{len(entries)}"]
            lines += failed[:8]
            await ui.send(ctx, ui.panel("setstatusall", lines), 12)
            return
        if not text.strip():
            cur = store.load_json(store.GLOBAL_STATUS_PATH, {})
            if cur.get("text"):
                await ui.send(ctx, ui.note(f"global status: {cur.get('text','')[:100]}"))
            else:
                await ui.send(ctx, ui.note("setstatusall <text> [emoji] · or setstatusall clear"))
            return
        # parse trailing emoji like setstatus does
        parts = text.split()
        emoji = {}
        m = _re.match(r"<a?:(\w+):(\d+)>", parts[-1]) if parts else None
        if m:
            emoji = {"name": m.group(1), "id": m.group(2)}
            parts = parts[:-1]
        elif parts and len(parts) >= 2 and not _re.search(r"[A-Za-z0-9]", parts[-1]):
            # trailing unicode emoji (e.g. 😎) with no letters/digits
            emoji = {"name": parts[-1]}
            parts = parts[:-1]
        body_text = " ".join(parts).strip() or text.strip()
        # persist so hosted children apply it on (re)start and keep it
        store.save_json(store.GLOBAL_STATUS_PATH, {"text": body_text[:128], "emoji": emoji or {}})
        cfg = store.load_config()
        skipped_ids = {str(v) for v in cfg.get("developer_ids", [])}
        if getattr(self.bot, "user", None) is not None:
            skipped_ids.add(str(self.bot.user.id))
        entries = store.load_json(hosting.HOSTED_PATH, [])
        if not entries:
            await ui.send(ctx, ui.warn("no hosted accounts · use host <token> first"))
            return
        ok = 0
        skipped = 0
        failed = []
        ok_ids = []
        for e in entries:
            if str(e.get("id")) in skipped_ids:
                skipped += 1
                continue
            token = e.get("token") or ""
            if not token:
                failed.append(f"{e.get('username') or e.get('id')} no token")
                continue
            try:
                success, status, body = await api.set_custom_status(token, body_text, emoji or None)
            except Exception as exc:
                failed.append(f"{e.get('username') or e.get('id')} {str(exc)[:80]}")
                continue
            if success:
                ok += 1
                ok_ids.append(str(e.get("id")))
            else:
                detail = ""
                try:
                    detail = str((body or {}).get("message", body))[:100] if isinstance(body, dict) else str(body)[:100]
                except Exception:
                    detail = ""
                failed.append(f"{e.get('username') or e.get('id')} HTTP {status} {detail}")
        # bounce live children so on_ready re-applies status + presence now
        bounced = 0
        if ok_ids:
            try:
                live = store.load_json(hosting.HOSTED_PATH, [])
                changed = False
                for e in live:
                    if str(e.get("id")) in ok_ids and hosting.is_alive(e):
                        try:
                            hosting.stop(e)
                        except Exception:
                            pass
                        try:
                            hosting.start_entry(e)
                            changed = True
                            bounced += 1
                        except Exception as exc:
                            failed.append(f"{e.get('username') or e.get('id')} restart {str(exc)[:60]}")
                if changed:
                    store.save_json(hosting.HOSTED_PATH, live)
            except Exception as exc:
                failed.append(f"bounce {str(exc)[:60]}")
        lines = [f"set {ok}/{len(entries)} · skipped {skipped} dev · bounced {bounced}"]
        lines += failed[:8]
        if failed:
            lines.append("run checktokens to prune 401s")
        lines.append("live children restarted to show now")
        await ui.send(ctx, ui.panel("setstatusall", lines), 12)

    @commands.group(name="jsk", invoke_without_command=True, description="Developer toolkit menu")
    async def jsk(self, ctx):
        lines = [
            f"{ui.Y}◇ JASK (DEV TOOLS){ui.R}",
            f"{ui.M}├─ py{ui.R}       execute python code",
            f"{ui.M}├─ reload{ui.R}   hot-reload extension",
            f"{ui.M}├─ cogs{ui.R}     list loaded cogs",
            f"{ui.M}└─ shutdown{ui.R} exit bot",
        ]
        await ui.send(ctx, ui.panel("jsk", lines))

    @jsk.command(name="py", description="Execute Python code on the bot")
    async def jsk_py(self, ctx, *, code: str):
        if not await self._dev_only(ctx):
            return
        out = StringIO()
        try:
            with redirect_stdout(out):
                result = eval(code, {"bot": self.bot, "ctx": ctx})
            if asyncio.iscoroutine(result):
                result = await result
            if result is not None:
                out.write(str(result))
        except Exception as e:
            self._last_tb = traceback.format_exc()
            await ui.send(ctx, ui.err(str(e)), 8)
            return
        text = out.getvalue() or "ok"
        await ui.send(ctx, ui.panel("eval", [text[:500]]), 10)

    @jsk.command(name="reload", aliases=["rl"], description="Hot-reload an extension")
    async def jsk_reload(self, ctx, ext: str):
        if not await self._dev_only(ctx):
            return
        name = ext if ext.startswith("cogs.") else f"cogs.{ext}"
        try:
            self.bot.reload_extension(name)
            await ui.send(ctx, ui.ok(f"reloaded {name}"))
        except Exception as e:
            await ui.send(ctx, ui.err(str(e)))

    @jsk.command(name="cogs", description="List loaded cogs")
    async def jsk_cogs(self, ctx):
        if not await self._dev_only(ctx):
            return
        lines = sorted(self.bot.cogs.keys())
        await ui.send(ctx, ui.panel("cogs", lines or ["none"]))

    @jsk.command(name="shutdown", description="Shut the bot down")
    async def jsk_shutdown(self, ctx):
        if not await self._dev_only(ctx):
            return
        await ui.send(ctx, ui.ok("shutting down"), 2)
        await lifecycle.shutdown(self.bot)

    @jsk.command(name="shell", aliases=["sh", "cmd"], description="Run a shell command")
    async def jsk_shell(self, ctx, *, command: str = ""):
        """Ported from zipp plugins/developer/management.py shell."""
        if not await self._dev_only(ctx):
            return
        if not command:
            await ui.send(ctx, ui.err("jsk shell <command>"))
            return
        try:
            proc = await asyncio.create_subprocess_shell(
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(store.ROOT),
            )
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
            except asyncio.TimeoutError:
                proc.kill()
                await ui.send(ctx, ui.err("timed out after 30s"))
                return
            text = (out or b"").decode("utf-8", "ignore").strip() or "(no output)"
            await ui.send(ctx, ui.panel(f"shell · exit {proc.returncode}", [text[:1500]]), 12)
        except Exception as exc:
            await ui.send(ctx, ui.err(str(exc)[:150]))

    @jsk.command(name="source", aliases=["src", "inspect"], description="Show source of a command or cog")
    async def jsk_source(self, ctx, *, target: str = ""):
        if not await self._dev_only(ctx):
            return
        if not target:
            await ui.send(ctx, ui.err("jsk source <command|cog>"))
            return
        import inspect as _inspect

        obj = self.bot.get_command(target) or self.bot.get_cog(target)
        if obj is None:
            await ui.send(ctx, ui.err("not found"))
            return
        try:
            src = _inspect.getsource(obj.callback if hasattr(obj, "callback") else type(obj))
        except Exception as exc:
            await ui.send(ctx, ui.err(f"no source: {exc}"[:120]))
            return
        if len(src) > 1800:
            src = src[-1800:]
        await ui.send(ctx, f"```py\n{src}\n```", 15)

    @jsk.command(name="traceback", aliases=["tb", "trace"], description="Show the last eval/command traceback")
    async def jsk_traceback(self, ctx):
        if not await self._dev_only(ctx):
            return
        tb = getattr(self, "_last_tb", None)
        if not tb:
            await ui.send(ctx, ui.note("no traceback recorded"))
            return
        await ui.send(ctx, f"```py\n{tb[-1800:]}\n```", 15)

    @jsk.command(name="botinfo", aliases=["bi", "about"], description="Show loaded cogs, commands, latency")
    async def jsk_botinfo(self, ctx):
        if not await self._dev_only(ctx):
            return
        total = 0

        def _walk(cmds):
            n = 0
            for c in cmds:
                n += 1
                sub = getattr(c, "commands", None)
                if sub:
                    n += _walk(sub)
            return n

        total = _walk(self.bot.commands)
        lines = [
            f"commands {total}",
            f"cogs {len(self.bot.cogs)} · {', '.join(sorted(self.bot.cogs))[:120]}",
            f"ws {int(self.bot.latency * 1000)}ms",
            f"guilds {len(self.bot.guilds)}",
        ]
        await ui.send(ctx, ui.panel("botinfo", lines), 10)

    @jsk.command(name="rtt", description="Measure API round-trip latency")
    async def jsk_rtt(self, ctx):
        if not await self._dev_only(ctx):
            return
        import time as _time

        t0 = _time.perf_counter()
        status, _ = await api.request("GET", "/gateway", self.bot.http.token)
        ms = int((_time.perf_counter() - t0) * 1000)
        await ui.send(ctx, ui.panel("rtt", [f"api {ms}ms (HTTP {status})", f"ws {int(self.bot.latency * 1000)}ms"]))

    @commands.command(name="kill", aliases=["stop", "exit", "shutdown", "die"], description="Stop hosted processes by scope")
    async def kill_cmd(self, ctx, scope: str = None):
        if not await self._dev_only(ctx):
            return
        kill_hosted = scope and scope.lower() in ("all", "hosted", "everything")
        if kill_hosted and getattr(self.bot, "is_host_child", False):
            kill_hosted = False
        await ui.send(
            ctx,
            ui.ok("killed" if not kill_hosted else "killed all processes"),
            2,
        )
        await lifecycle.shutdown(self.bot, kill_hosted=kill_hosted)

    @commands.command(name="killall", aliases=["stopall"], description="Stop every hosted process")
    async def killall_cmd(self, ctx):
        if not await self._dev_only(ctx):
            return
        await ui.send(ctx, ui.ok("killing all bot processes"), 2)
        await lifecycle.shutdown(self.bot, kill_hosted=True)

    @commands.command(name="reload", aliases=["rl", "refresh"], description="Hot-reload an extension")
    async def reload_cmd(self, ctx, target: str = None):
        if not await self._dev_only(ctx):
            return
        try:
            result = await lifecycle.reload_all(self.bot, target)
            if isinstance(result, list):
                await ui.send(ctx, ui.ok(f"reloaded {len(result)} modules"))
            else:
                await ui.send(ctx, ui.ok(f"reloaded {result}"))
        except Exception as exc:
            await ui.send(ctx, ui.err(str(exc)[:200]))

    @commands.command(name="autoreload", aliases=["hotreload", "watch"], description="Toggle hot-reload on file changes")
    async def autoreload_cmd(self, ctx, mode: str = None):
        if not await self._dev_only(ctx):
            return
        if mode is None:
            on = lifecycle.autoreload_enabled()
            await ui.send(ctx, ui.note(f"autoreload {'on' if on else 'off'}"))
            return
        mode = mode.lower()
        if mode in ("on", "true", "enable", "1"):
            lifecycle.set_autoreload(True)
            lifecycle.start_autoreload(self.bot)
            await ui.send(ctx, ui.ok("autoreload on · edits apply automatically"))
        elif mode in ("off", "false", "disable", "0"):
            lifecycle.set_autoreload(False)
            await ui.send(ctx, ui.ok("autoreload off"))
        else:
            await ui.send(ctx, ui.err("use on or off"))

    @commands.command(name="restart", aliases=["reboot", "rs", "rb"], description="Restart the bot process")
    async def restart(self, ctx):
        if not await self._dev_only(ctx):
            return
        await ui.send(ctx, ui.ok("restarting"), 2)
        await lifecycle.restart(self.bot)

    @commands.command(name="update", aliases=["upgrade", "pull"], description="Git pull, reinstall deps, and restart")
    async def update(self, ctx):
        if not await self._dev_only(ctx):
            return
        root = str(store.ROOT)
        git = subprocess.run("git pull", shell=True, cwd=root, capture_output=True, text=True)
        pip = subprocess.run(
            f"{sys.executable} -m pip install -r requirements.txt",
            shell=True,
            cwd=root,
            capture_output=True,
            text=True,
        )
        await ui.send(
            ctx,
            ui.panel(
                "update",
                [
                    (git.stdout or git.stderr or "git done")[:200],
                    (pip.stdout or pip.stderr or "pip done")[:200],
                ],
            ),
            12,
        )

    @commands.command(name="clearconsole", aliases=["cls", "clear"], description="Clear the console window")
    async def clearconsole(self, ctx):
        os.system("cls" if platform.system() == "Windows" else "clear")
        await ui.send(ctx, ui.ok("console cleared"), 2)

    @commands.command(name="cmdstats", description="Show most-used commands")
    async def cmdstats(self, ctx):
        if not await self._dev_only(ctx):
            return
        stats = {}
        for cmd in self.bot.commands:
            stats[cmd.name] = getattr(cmd, "_invoke_count", 0)
        sorted_stats = sorted(stats.items(), key=lambda x: x[1], reverse=True)
        lines = [f"{name} · {count}" for name, count in sorted_stats[:20]]
        total_invokes = sum(stats.values())
        lines.insert(0, f"total invokes: {total_invokes}")
        await ui.send(ctx, ui.panel("cmd stats", lines or ["no data"]), 12)

    @commands.command(name="logview", description="Show recent lines of bot.log")
    async def logview(self, ctx, lines: int = 20):
        if not await self._dev_only(ctx):
            return
        log_file = store.ROOT / "bot.log"
        if not log_file.exists():
            await ui.send(ctx, ui.note("no log file found"))
            return
        try:
            with open(log_file, "r", encoding="utf-8", errors="ignore") as f:
                content = f.readlines()
            last_lines = content[-max(1, lines):]
            text = "".join(last_lines)
            if len(text) > 1900:
                text = text[-1900:]
            await ui.send(ctx, f"```\n{text}\n```", 12)
        except Exception as e:
            await ui.send(ctx, ui.err(str(e)))

    @commands.command(name="settoken", description="Replace the login token in .env")
    async def settoken(self, ctx, new_token: str):
        if not await self._dev_only(ctx):
            return
        if await api.validate_token(new_token):
            import os
            from dotenv import dotenv_values
            env_path = store.ROOT / ".env"
            env_dict = dotenv_values(env_path) if env_path.exists() else {}
            env_dict["token"] = new_token
            with open(env_path, "w") as f:
                for k, v in env_dict.items():
                    f.write(f"{k}={v}\n")
            await ui.send(ctx, ui.ok("token updated in .env"), 4)
        else:
            await ui.send(ctx, ui.err("invalid token"))


def setup(bot):
    bot.add_cog(Developer(bot))
