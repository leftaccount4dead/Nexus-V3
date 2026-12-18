"""Multi-RPC: several simultaneous rich presences."""

import asyncio

from discord.ext import commands

from core import multi_rpc, rpc, store, ui


def _parse_add(args: str):
    """add <type> <name> [| details [| state]] -> (kind, name, details, state)."""
    head, _, rest = args.partition(" ")
    kind = head.strip().lower()
    name_details_state = rest.strip()
    if "|" in name_details_state:
        name, _, tail = name_details_state.partition("|")
        if "|" in tail:
            details, _, state = tail.partition("|")
        else:
            details, state = tail, ""
    else:
        name, details, state = name_details_state, "", ""
    return kind, name.strip(), details.strip(), state.strip()


class MultiRpc(commands.Cog):
    category = "user"

    def __init__(self, bot):
        self.bot = bot
        self._ready = False

    def _is_dev(self, user_id: int) -> bool:
        # Hosted children can never use multi-RPC, even their own owner.
        if getattr(self.bot, "is_host_child", False):
            return False
        try:
            cfg = store.load_config()
            devs = cfg.get("developer_ids", []) or []
        except Exception:
            devs = []
        try:
            own = self.bot.user.id if getattr(self.bot, "user", None) is not None else None
        except Exception:
            own = None
        return user_id in devs or (own is not None and user_id == own)

    @commands.Cog.listener()
    async def on_ready(self):
        if self._ready:
            return
        self._ready = True
        if getattr(self.bot, "is_host_child", False):
            return
        try:
            data = multi_rpc.load_data()
        except Exception:
            return
        if data.get("active") and data.get("slots"):
            try:
                await multi_rpc.apply(self.bot, data)
            except Exception:
                pass

    async def _apply(self, ctx, label, delete_invoke=True):
        if delete_invoke or ctx is None:
            await ui.send(ctx, ui.ok(f"{label} - updating presence"), 5)
        else:
            text, seconds = ui.ok(f"{label} - updating presence")
            try:
                await ctx.send(text, delete_after=seconds)
            except Exception:
                try:
                    await ctx.send(text)
                except Exception:
                    pass

        async def run():
            try:
                await multi_rpc.apply(self.bot)
            except Exception as exc:
                try:
                    await ctx.send(f"multirpc error: {exc}", delete_after=6)
                except Exception:
                    pass

        asyncio.create_task(run())

    @staticmethod
    def _slot_ref(text):
        text = (text or "").strip().lstrip("#")
        try:
            return int(text)
        except (TypeError, ValueError):
            return 0

    def _set_button(self, slot, index, value):
        label, separator, url = value.partition("|")
        if not separator:
            bits = value.split(maxsplit=1)
            if len(bits) == 2:
                label, url = bits
        label, url = label.strip(), url.strip()
        if not label or not url.startswith(("https://", "http://")):
            return False
        buttons = list(slot.get("buttons") or [])
        while len(buttons) <= index:
            buttons.append({"label": "", "url": ""})
        buttons[index] = {"label": label[:32], "url": url[:512]}
        slot["buttons"] = buttons[:2]
        return True

    @commands.command(name="multirpc", aliases=["mrpc"], description="Multiple simultaneous RPC activities")
    async def multirpc_command(self, ctx, *, args: str = ""):
        try:
            author_id = ctx.author.id
        except Exception:
            author_id = None
        if not self._is_dev(author_id):
            await ui.send(ctx, ui.err("developer only"))
            return
        args = (args or "").strip()
        if not args or args.lower() in ("menu", "help", "show", "list"):
            try:
                await ctx.send(ui.multirpc_menu(multi_rpc.load_data()))
            except Exception:
                pass
            return
        sub, _, value = args.partition(" ")
        sub, value = sub.lower(), value.strip()

        if sub == "add":
            kind, name, details, state = _parse_add(value)
            if not name:
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}multirpc add <type> <name> [| details | state]"))
                return
            index, err = multi_rpc.add_slot(kind, name, details, state)
            if err:
                await ui.send(ctx, ui.err(err))
                return
            await ui.send(ctx, ui.ok(f"slot #{index} added ({kind} {name[:32]})"), 5)
            return

        if sub == "set":
            slot_n, _, rest = value.partition(" ")
            field, _, field_value = rest.partition(" ")
            slot_n, field = self._slot_ref(slot_n), field.lower()
            data = multi_rpc.load_data()
            if not 1 <= slot_n <= len(data["slots"]):
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}multirpc set <#> <field> <value>"))
                return
            slot = data["slots"][slot_n - 1]
            field_value = field_value.strip()
            if field in ("name", "details", "state"):
                if not field_value:
                    await ui.send(ctx, ui.err(f"usage: {ui.prefix()}multirpc set <#> {field} <text>"))
                    return
                slot[field] = field_value[:128]
            elif field == "type":
                kind = field_value.lower().split(maxsplit=1)[0] if field_value else ""
                if kind not in rpc.TYPES:
                    await ui.send(ctx, ui.err("type: playing, listening, watching, streaming, competing"))
                    return
                slot["type"] = kind
            elif field == "url":
                if not field_value.startswith(("https://", "http://")):
                    await ui.send(ctx, ui.err(f"usage: {ui.prefix()}multirpc set <#> url <https-url>"))
                    return
                slot["url"] = field_value[:512]
            elif field in ("app", "appid", "application"):
                low_app = field_value.lower()
                if low_app in ("none", "clear", "remove", "off"):
                    slot["application_id"] = ""
                elif low_app.isdigit() and 15 <= len(low_app) <= 22:
                    slot["application_id"] = low_app
                else:
                    await ui.send(ctx, ui.err(f"usage: {ui.prefix()}multirpc set <#> app <application-id|none>"))
                    return
            elif field in ("image", "cover", "large"):
                cleaned = field_value
                if len(cleaned) >= 2 and cleaned.startswith("<") and cleaned.endswith(">"):
                    cleaned = cleaned[1:-1].strip()
                image = rpc.image_from_message(ctx.message, cleaned)
                if not image:
                    await ui.send(ctx, ui.err(f"usage: {ui.prefix()}multirpc set <#> image <url> (or attach an image)"))
                    return
                if not image.startswith(("http://", "https://", "mp:")):
                    await ui.send(ctx, ui.err(f"usage: {ui.prefix()}multirpc set <#> image <url> (or attach an image)"))
                    return
                direct = rpc.normalize_image(image)
                if direct is not None and not image.startswith(("http://", "https://")):
                    image = direct
                elif direct is not None and rpc.CDN_RE.match(image.strip()):
                    image = direct
                elif image.startswith(("http://", "https://")):
                    http = getattr(self.bot, "http", None)
                    token = getattr(http, "token", None) if http else None
                    if token:
                        try:
                            image = await rpc.upload_image(
                                token, image, str(slot.get("application_id") or rpc.APP_ID)
                            )
                        except Exception as exc:
                            await ui.send(
                                ctx,
                                ui.err(f"Discord rejected that image ({exc}) - attach the "
                                       "image to your message instead"),
                            )
                            return
                slot["large_image"] = image
                multi_rpc.save_data(data)
                await self._apply(ctx, f"slot #{slot_n} image saved", delete_invoke=bool(cleaned))
                return
            else:
                await ui.send(ctx, ui.err("field: name, details, state, type, url, app, image"))
                return
            multi_rpc.save_data(data)
            await ui.send(ctx, ui.ok(f"slot #{slot_n} {field} saved"), 5)
            return

        if sub == "btn":
            slot_n, _, rest = value.partition(" ")
            which, _, btn_value = rest.partition(" ")
            slot_n, which = self._slot_ref(slot_n), which.strip()
            data = multi_rpc.load_data()
            if not 1 <= slot_n <= len(data["slots"]) or which not in ("1", "2"):
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}multirpc btn <#> <1|2> Label | https://url"))
                return
            if not self._set_button(data["slots"][slot_n - 1], int(which) - 1, btn_value):
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}multirpc btn <#> <1|2> Label | https://url"))
                return
            multi_rpc.save_data(data)
            await ui.send(ctx, ui.ok(f"slot #{slot_n} button {which} saved"), 5)
            return

        if sub in ("del", "delete", "remove", "rm"):
            slot_n = self._slot_ref(value)
            if not multi_rpc.remove_slot(slot_n):
                await ui.send(ctx, ui.err(f"usage: {ui.prefix()}multirpc del <slot#>"))
                return
            await ui.send(ctx, ui.ok(f"slot #{slot_n} removed"), 5)
            return

        if sub in ("start", "on", "enable", "apply"):
            data = multi_rpc.load_data()
            if not data["slots"]:
                await ui.send(ctx, ui.err(f"no slots yet - {ui.prefix()}multirpc add <type> <name> first"))
                return
            await self._apply(ctx, f"multi-RPC started ({len(data['slots'])} activities)")
            return

        if sub in ("stop", "off", "disable"):
            await ui.send(ctx, ui.ok("multi-RPC stopped"), 5)

            async def run():
                try:
                    await multi_rpc.stop(self.bot)
                except Exception as exc:
                    try:
                        await ctx.send(f"multirpc error: {exc}", delete_after=6)
                    except Exception:
                        pass

            asyncio.create_task(run())
            return

        if sub in ("clear", "reset", "wipe"):
            multi_rpc.deactivate(self.bot)
            multi_rpc.clear_all()

            async def run():
                try:
                    await multi_rpc.stop(self.bot)
                except Exception:
                    pass

            asyncio.create_task(run())
            await ui.send(ctx, ui.ok("multi-RPC cleared"), 5)
            return

        await ui.send(ctx, ui.err(f"unknown multi-RPC option - try {ui.prefix()}multirpc"))


def setup(bot):
    bot.add_cog(MultiRpc(bot))
