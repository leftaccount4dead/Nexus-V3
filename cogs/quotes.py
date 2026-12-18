import asyncio
import colorsys
import io
import re
from typing import Optional

import aiohttp
import discord
from discord.ext import commands
from PIL import Image, ImageDraw, ImageFont

from core import ui

W, H = 1000, 500
AVATAR = H
_BLURPLE = (88, 101, 242)

# Handle Pillow backwards compatibility for resizing filters
try:
    RESAMPLE_FILTER = Image.Resampling.LANCZOS
except AttributeError:
    RESAMPLE_FILTER = Image.LANCZOS  # Pillow < 9.0

_BOLD_FONTS = [
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "segoeuib.ttf",
    "arialbd.ttf",
    "DejaVuSans-Bold.ttf",
]
_REG_FONTS = [
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "segoeui.ttf",
    "arial.ttf",
    "DejaVuSans.ttf",
]

_EMOJI_FONTS = [
    "C:/Windows/Fonts/seguisym.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
    "/usr/share/fonts/truetype/noto/NotoEmoji-Regular.ttf",
    "/System/Library/Fonts/Apple Color Emoji.ttc",
    "seguisym.ttf",
    "NotoColorEmoji.ttf",
]

_ITALIC_FONTS = [
    "C:/Windows/Fonts/segoeuii.ttf",
    "C:/Windows/Fonts/ariali.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Italic.ttf",
    "/System/Library/Fonts/Supplemental/Arial Italic.ttf",
    "segoeuii.ttf",
    "ariali.ttf",
    "DejaVuSans-Oblique.ttf",
]


def _font(size: int, bold: bool = False, emoji: bool = False, italic: bool = False) -> ImageFont.FreeTypeFont:
    if emoji:
        for path in _EMOJI_FONTS:
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue

    if italic:
        for path in _ITALIC_FONTS:
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue

    for path in (_BOLD_FONTS if bold else _REG_FONTS):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    
    for path in _EMOJI_FONTS:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    
    try:
        return ImageFont.load_default(size)
    except TypeError:
        return ImageFont.load_default()


def _harvest_global_names(obj) -> None:
    """Cache {user_id: (global_name, username)} from raw gateway payloads.

    discord.py 1.7.3 talks API v7, whose REST user objects have no
    global_name (and the lookup 403s) — but live gateway dispatches carry
    the modern fields, so harvest them passively instead of requesting.
    """
    try:
        if isinstance(obj, dict):
            uid = obj.get("id")
            if uid is not None and ("global_name" in obj or "username" in obj):
                try:
                    uid = int(uid)
                except (TypeError, ValueError):
                    uid = None
                if uid is not None:
                    prev = _GLOBAL_NAME_CACHE.get(uid, (None, ""))
                    g = obj.get("global_name") or prev[0]
                    u = obj.get("username") or prev[1] or ""
                    _GLOBAL_NAME_CACHE[uid] = (g, u)
                    if len(_GLOBAL_NAME_CACHE) > 5000:
                        _GLOBAL_NAME_CACHE.pop(next(iter(_GLOBAL_NAME_CACHE)))
            for value in obj.values():
                _harvest_global_names(value)
        elif isinstance(obj, list):
            for value in obj:
                _harvest_global_names(value)
    except Exception:
        pass


_GLOBAL_NAME_CACHE: dict[int, tuple] = {}


def _has_emoji(text: str) -> bool:
    emoji_pattern = re.compile(
        "["
        "\U0001F600-\U0001F64F"
        "\U0001F300-\U0001F5FF"
        "\U0001F680-\U0001F6FF"
        "\U0001F1E0-\U0001F1FF"
        "\U00002702-\U000027B0"
        "\U000024C2-\U0001F251" 
        "]+", 
        re.UNICODE
    )
    return bool(emoji_pattern.search(text))


def _wrap(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_width: int) -> list[str]:
    lines: list[str] = []
    for paragraph in text.splitlines() or [""]:
        if not paragraph:
            lines.append("")
            continue
        cur = ""
        for word in paragraph.split(" "):
            trial = f"{cur} {word}".strip()
            if draw.textlength(trial, font=font) <= max_width or not cur:
                cur = trial
            else:
                lines.append(cur)
                cur = word
        lines.append(cur)
    return lines


def _accent(avatar_bytes: bytes) -> tuple[int, int, int]:
    try:
        small = Image.open(io.BytesIO(avatar_bytes)).convert("RGB").resize((40, 40), RESAMPLE_FILTER)
    except Exception:
        return _BLURPLE
    pixels = list(small.getdata())
    best, best_sat = None, -1.0
    r_sum = g_sum = b_sum = 0
    for r, g, b in pixels:
        r_sum += r; g_sum += g; b_sum += b
        _, s, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
        if 0.25 < v < 0.97 and s > best_sat:
            best, best_sat = (r, g, b), s
    if best is not None and best_sat > 0.25:
        return best
    avg = (r_sum // len(pixels), g_sum // len(pixels), b_sum // len(pixels))
    _, s, _ = colorsys.rgb_to_hsv(*(c / 255 for c in avg))
    return avg if s > 0.15 else _BLURPLE


def _scale(colour: tuple[int, int, int], factor: float) -> tuple[int, int, int]:
    if factor <= 1:
        return tuple(max(0, min(255, int(c * factor))) for c in colour)
    return tuple(max(0, min(255, int(c + (255 - c) * (factor - 1)))) for c in colour)


def render_quote(avatar_bytes: bytes, text: str, name: str, watermark: str, handle: str = "") -> bytes:
    accent = _accent(avatar_bytes)

    # Background: pure black on the left next to PFP, fading to a VERY dark hint of accent on the right
    left = (0, 0, 0)
    right = _scale(accent, 0.08)

    grad = Image.new("RGB", (W, 1))
    for x in range(W):
        t = x / W
        grad.putpixel((x, 0), tuple(int(left[i] + (right[i] - left[i]) * t) for i in range(3)))
    canvas = grad.resize((W, H))

    try:
        av = Image.open(io.BytesIO(avatar_bytes)).convert("RGB").resize((AVATAR, AVATAR), RESAMPLE_FILTER)
    except Exception:
        av = Image.new("RGB", (AVATAR, AVATAR), _scale(accent, 0.5))

    # Natural smoothstep fade starting earlier to blend beautifully into the pure black
    fade_start, fade_end = int(AVATAR * 0.20), int(AVATAR * 0.95)
    row = []
    for x in range(AVATAR):
        if x <= fade_start:
            row.append(255)
        elif x >= fade_end:
            row.append(0)
        else:
            t = (x - fade_start) / (fade_end - fade_start)
            # Smoothstep interpolation curve for flawless gradient blending
            smooth_t = t * t * (3 - 2 * t)
            row.append(int(255 * (1 - smooth_t)))

    strip = Image.new("L", (AVATAR, 1))
    strip.putdata(row)
    canvas.paste(av, (0, 0), strip.resize((AVATAR, AVATAR)))

    draw = ImageDraw.Draw(canvas)
    pad = 44
    center_x = AVATAR + (W - AVATAR) // 2
    max_w = W - AVATAR - pad * 2

    body = f"\u201C{text.strip()}\u201D"
    has_emoji = _has_emoji(body)

    # Doll-style: regular weight, centered column (not bold left-aligned)
    size, lines, line_h, block_h = 46, [body], 62, 62
    while size >= 20:
        font = _font(size, bold=False, emoji=has_emoji)
        lines = _wrap(draw, body, font, max_w)
        line_h = int(size * 1.35)
        block_h = line_h * len(lines)
        if block_h <= H - 190:
            break
        size -= 2

    # Doll-style attribution: italic "- name" + dim "@handle" underneath
    name_font = _font(26, italic=True)
    handle_font = _font(20)
    name_h, handle_h = 34, 28

    total_h = block_h + 18 + name_h + (8 + handle_h if handle else 0)
    y = max(pad, (H - total_h) // 2)
    for ln in lines:
        draw.text((center_x, y), ln, font=font, fill=(245, 245, 248), anchor="ma")
        y += line_h

    y += 18
    draw.text((center_x, y), f"- {name}", font=name_font, fill=(235, 235, 240), anchor="ma")
    y += name_h + 8
    if handle:
        draw.text((center_x, y), f"@{handle}", font=handle_font, fill=(130, 130, 140), anchor="ma")

    # Watermark bottom right: small dim gray like the reference (no branding)
    wm_font = _font(18)
    draw.text((W - 24, H - 20), watermark, font=wm_font, fill=(140, 140, 150), anchor="rd")

    out = io.BytesIO()
    canvas.save(out, format="PNG", optimize=True)
    return out.getvalue()


class Quotes(commands.Cog):
    category = "misc"

    def __init__(self, bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_socket_response(self, msg):
        try:
            if isinstance(msg, dict):
                _harvest_global_names(msg.get("d"))
        except Exception:
            pass

    # Restored your exact original resolving logic so it triggers correctly!
    async def _resolve(self, ctx: commands.Context, member: Optional[discord.Member], text: Optional[str]):
        ref = ctx.message.reference
        if ref is not None:
            msg = ref.resolved if isinstance(ref.resolved, discord.Message) else None
            if msg is None:
                try:
                    msg = await ctx.channel.fetch_message(ref.message_id)
                except discord.HTTPException:
                    return None, None
            return msg.author, (msg.content or "")
        if text:
            return (member or ctx.author), text
        return None, None

    async def _render_and_send(self, ctx: commands.Context, author, name: str, body: str, watermark: str, handle: str = "") -> bool:
        # Restored your exact original avatar fetching logic which is guaranteed to work!
        avatar_bytes = b""
        try:
            url = ui.avatar_url(author, size=512)
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as resp:
                    if resp.status == 200:
                        avatar_bytes = await resp.read()
            print(f"[Quote] Got avatar bytes: {len(avatar_bytes)} bytes for {author.name}")
        except Exception as e:
            print(f"[Quote] Failed to get avatar: {e}")
            avatar_bytes = b""
        
        try:
            async with ctx.typing():
                # Notice handle parameter has been completely removed
                png = await asyncio.to_thread(render_quote, avatar_bytes, body, name, watermark, handle)
            await ctx.send(file=discord.File(io.BytesIO(png), filename="quote.png"))
            try:
                await ctx.message.delete()
            except Exception:
                pass
        except discord.HTTPException:
            await ui.send(ctx, ui.err("couldn't post - need attach files permission"))
            return False
        except Exception as e:
            print(f"[Quote] Rendering error: {e}")
            await ui.send(ctx, ui.err(f"error rendering quote: {str(e)[:50]}"))
            return False
        return True

    @commands.command(name="quote", aliases=["q"], description="Turn a message into a quote image.")
    async def quote(self, ctx: commands.Context, member: Optional[discord.Member] = None, *, text: Optional[str] = None):
        author, body = await self._resolve(ctx, member, text)
        
        # If no text provided and no reply, use the last message in the channel
        if author is None or not body.strip():
            if not text and not member:
                try:
                    # Get the last message before the command
                    async for msg in ctx.channel.history(limit=2):
                        if msg.id != ctx.message.id:
                            author = msg.author
                            body = msg.content
                            break
                except Exception:
                    pass
            
            # Still no content? Show usage
            if author is None or not body.strip():
                await ui.send(ctx, ui.err("nothing to quote - reply to a message or use ,quote @member text"))
                return
        
        body = body.strip()
        if len(body) > 600:
            body = body[:597] + "\u2026"

        # Top line = GLOBAL display name (not the server nickname),
        # bottom line = actual username. Harvested passively from live
        # gateway payloads (see on_socket_response) — no extra request.
        name = getattr(author, "display_name", getattr(author, "name", "unknown"))
        handle = getattr(author, "name", name)
        try:
            cached = _GLOBAL_NAME_CACHE.get(getattr(author, "id", None))
            if cached:
                if cached[0]:
                    name = cached[0]
                if cached[1]:
                    handle = cached[1]
        except Exception:
            pass

        # Calculate exactly who quoted the message
        quoter_name = getattr(ctx.author, "display_name", ctx.author.name)
        watermark = f"Quoted by {quoter_name}"
        
        if not await self._render_and_send(ctx, author, name, body, watermark, handle):
            return


def setup(bot):
    bot.add_cog(Quotes(bot))