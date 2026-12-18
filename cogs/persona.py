"""Config profiles (personas): swap whole behavior sets with one command.

A persona stores: main prefix, custom status text, session platform.
!persona save <name> / !persona <name> / !persona list / !persona del <name>

Recovered from the old bot's compiled cogs/persona.py and adapted to this
codebase (api.set/clear_custom_status return (ok, status, body); the session
manager applies gateway spoofing itself).
"""

from discord.ext import commands

from core import api, store, ui
from core.session_profiles import SessionProfileManager, platform_names

PERSONA_PATH = store.DATA_DIR / "personas.json"


def _load():
    return store.load_json(PERSONA_PATH, {})


def _save(data):
    store.save_json(PERSONA_PATH, data)


class Persona(commands.Cog):
    """Swap prefix, status and session platform with one command."""

    category = "general"

    def __init__(self, bot):
        self.bot = bot
        self.manager = SessionProfileManager()

    @commands.group(
        name="persona",
        aliases=["personas", "mode"],
        invoke_without_command=True,
        description="Swap saved behavior profiles (prefix, status, session)",
    )
    async def persona(self, ctx, name: str = None):
        if not name:
            data = _load()
            await ui.send(ctx, ui.panel("personas", list(data) or ["none saved"]))
            return
        await self._apply(ctx, name)

    async def _apply(self, ctx, name: str):
        data = _load()
        persona = data.get(name)
        if not persona:
            await ui.send(ctx, ui.err(f"no persona '{name}'"))
            return
        applied = []
        if persona.get("prefix"):
            store.set_main_prefix(persona["prefix"])
            applied.append(f"prefix {persona['prefix']}")
        if persona.get("status") is not None:
            if persona["status"]:
                ok, _, _ = await api.set_custom_status(
                    self.bot.http.token, persona["status"])
            else:
                ok, _, _ = await api.clear_custom_status(self.bot.http.token)
            applied.append("status " + ("set" if ok else "failed"))
        if persona.get("platform"):
            profile, error = self.manager.set_profile(
                ctx.author.id, persona["platform"])
            if error:
                applied.append(f"session failed: {error}")
            else:
                applied.append(
                    f"session {persona['platform']} (reconnect to take effect)")
        await ui.send(
            ctx,
            ui.ok(f"persona '{name}' · "
                  + (" · ".join(applied) or "nothing set")),
        )

    @persona.command(name="save", description="Save current prefix and session as a persona")
    async def persona_save(self, ctx, name: str):
        data = _load()
        cfg = store.load_config()
        profile = self.manager.get_profile(ctx.author.id)
        data[name] = {
            "prefix": cfg["prefix"]["main"],
            "status": None,
            "platform": profile.get("platform", "desktop"),
        }
        _save(data)
        await ui.send(
            ctx,
            ui.ok(f"persona '{name}' saved (status not captured — set with persona set)"),
        )

    @persona.command(name="set", description="Set one field: prefix, status or platform")
    async def persona_set(self, ctx, name: str, field: str, value: str = ""):
        data = _load()
        if name not in data:
            await ui.send(ctx, ui.err(f"no persona '{name}' — save it first"))
            return
        field = field.lower()
        if field not in ("prefix", "status", "platform"):
            await ui.send(ctx, ui.err("field must be prefix, status, or platform"))
            return
        if field == "platform" and value.lower() not in platform_names():
            await ui.send(
                ctx,
                ui.err(f"platform must be one of: {', '.join(platform_names())}"),
            )
            return
        # an empty status means "clear the custom status"
        data[name][field] = value if field != "status" else (value or None)
        _save(data)
        await ui.send(ctx, ui.ok(f"persona '{name}' · {field} updated"))

    @persona.command(name="del", aliases=["delete", "remove"], description="Delete a persona")
    async def persona_del(self, ctx, name: str):
        data = _load()
        if not data.pop(name, None):
            await ui.send(ctx, ui.err(f"no persona '{name}'"))
            return
        _save(data)
        await ui.send(ctx, ui.ok(f"persona '{name}' deleted"))

    @persona.command(name="list", description="List saved personas")
    async def persona_list(self, ctx):
        data = _load()
        lines = [f"{n}: prefix {p.get('prefix')} · session {p.get('platform')}"
                 for n, p in data.items()]
        await ui.send(ctx, ui.panel("personas", lines or ["none saved"]))


def setup(bot):
    bot.add_cog(Persona(bot))
