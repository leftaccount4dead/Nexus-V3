"""Searchable HTML channel export — the rm- themed format.

Renders the exact skeleton from the reference export (export_jvz.html):
search bar with match navigation, image lightbox, per-message copy/open
buttons, date dividers, live <t:...> timestamps, reply previews, code
blocks with ANSI colors, attachments, embeds and reactions.

core/export_assets/head.html + tail.html are the verbatim skeleton
(discord theme CSS + lightbox/menu/search scripts); this module fills in
the channel header and renders one <article> per message between them.
"""

import html as _html
import re
from datetime import datetime, timedelta

_ASSET_DIR = __file__.rsplit("/", 1)[0] + "/export_assets"
_head_cache = None
_tail_cache = None

# Solarized-ish palette — the same hexes the reference export uses.
_ANSI = {30: "#4f545c", 31: "#dc322f", 32: "#859900", 33: "#b58900",
         34: "#268bd2", 35: "#d33682", 36: "#2aa198", 37: "#ffffff",
         90: "#002b36", 91: "#cb4b16", 92: "#586e75", 93: "#657b83",
         94: "#839496", 95: "#6c71c4", 96: "#93a1a1", 97: "#fdf6e3"}

_COPY_SVG = ('<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" '
             'd="M8 4V2h9a3 3 0 0 1 3 3v11h-2V5a1 1 0 0 0-1-1H8Zm-3 4a1 1 0 0 1 1-1h9a1 1 0 '
             '0 1 1 1v12a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V8Zm2 1v10h7V9H7Z"/></svg>')
_LINK_SVG = ('<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" '
             'd="M14 3h7v7h-2V6.41l-8.3 8.3-1.4-1.42 8.29-8.29H14V3ZM5 5h6v2H5v12h12v-6h2v6a2 '
             '2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2Z"/></svg>')
_MENU_SVG = ('<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" '
             'd="M5 10a2 2 0 1 0 0 4 2 2 0 0 0 0-4Zm7 0a2 2 0 1 0 0 4 2 2 0 0 0 0-4Zm7 0a2 2 0 '
             '1 0 0 4 2 2 0 0 0 0-4Z"/></svg>')

_SGR = re.compile(r"\x1b\[([0-9;]*)m")
_LINK = re.compile(r"https?://[^\s<>\"']+")
# matched AFTER html escaping, hence the &lt;/&gt; entities
_MENTION = re.compile(r"&lt;@!?(\d+)&gt;")
_ROLE = re.compile(r"&lt;@&amp;(\d+)&gt;")
_CHANNEL = re.compile(r"&lt;#(\d+)&gt;")
_TSTAMP = re.compile(r"&lt;t:(\d+)(?::([RfDt]))?&gt;")


def esc(value) -> str:
    return _html.escape(str(value or ""), quote=True)


def _load_head() -> str:
    global _head_cache
    if _head_cache is None:
        with open(f"{_ASSET_DIR}/head.html", encoding="utf-8") as fh:
            _head_cache = fh.read()
    return _head_cache


def _load_tail() -> str:
    global _tail_cache
    if _tail_cache is None:
        with open(f"{_ASSET_DIR}/tail.html", encoding="utf-8") as fh:
            _tail_cache = fh.read()
    return _tail_cache


# ------------------------------------------------------------- ansi ----

def _sgr_span(chunk, color, bold, underline) -> str:
    if not (color or bold or underline):
        return chunk
    styles = []
    if color:
        styles.append(f"color:{color}")
    if bold:
        styles.append("font-weight:bold")
    if underline:
        styles.append("text-decoration:underline")
    return f'<span style="{";".join(styles)}">{chunk}</span>'


def ansi_to_html(text: str) -> str:
    """ANSI SGR codes → the reference export's inline <span style=...> form."""
    text = _html.escape(text, quote=False)
    out, pos = [], 0
    color, bold, underline = None, False, False
    for m in _SGR.finditer(text):
        chunk = text[pos:m.start()]
        if chunk:
            out.append(_sgr_span(chunk, color, bold, underline))
        for part in (m.group(1) or "0").split(";"):
            code = int(part or 0)
            if code == 0:
                color, bold, underline = None, False, False
            elif code == 1:
                bold = True
            elif code == 4:
                underline = True
            elif code == 22:
                bold = False
            elif code == 24:
                underline = False
            elif code == 39:
                color = None
            elif code in _ANSI:
                color = _ANSI[code]
        pos = m.end()
    out.append(_sgr_span(text[pos:], color, bold, underline))
    return "".join(out)


# --------------------------------------------------------- markup ----

def _clock(dt: datetime) -> str:
    return dt.strftime("%-I:%M:%S %p")


def _clock_min(dt: datetime) -> str:
    return dt.strftime("%-I:%M %p")


def _relative(unix: int, now: datetime) -> str:
    delta = now - datetime.utcfromtimestamp(unix)
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} minute{'s' if seconds // 60 != 1 else ''} ago"
    if seconds < 86400:
        return f"{seconds // 3600} hour{'s' if seconds // 3600 != 1 else ''} ago"
    return f"{seconds // 86400} day{'s' if seconds // 86400 != 1 else ''} ago"


def _timestamp_span(unix: int, style, now: datetime) -> str:
    dt = datetime.utcfromtimestamp(unix)
    full = dt.strftime("%a, %d %b %Y %H:%M:%S") + " UTC"
    if style == "R":
        label = _relative(unix, now)
    else:
        label = dt.strftime("%m/%d/%Y")
    return (f'<span class="timestamp_md" data-rm-timestamp="{unix}" '
            f'data-rm-timestamp-style="{style or "f"}" title="{esc(full)}">{esc(label)}</span>')


def _render_line(line: str, meta: dict) -> str:
    line = _html.escape(line, quote=True)
    # inline code first so its contents stay literal
    chunks = re.split(r"(`[^`]+`)", line)
    out = []
    for chunk in chunks:
        if len(chunk) > 2 and chunk.startswith("`") and chunk.endswith("`"):
            out.append("<code>" + chunk[1:-1] + "</code>")
            continue
        chunk = _LINK.sub(
            lambda m: (f'<a href="{esc(m.group(0))}" target="_blank" '
                       f'rel="noreferrer">{esc(m.group(0))}</a>'), chunk)
        chunk = _MENTION.sub(
            lambda m: "@" + meta.get("mentions", {}).get(m.group(1), "user"), chunk)
        chunk = _ROLE.sub(
            lambda m: "@" + meta.get("roles", {}).get(m.group(1), "role"), chunk)
        chunk = _CHANNEL.sub(
            lambda m: "#" + meta.get("channels", {}).get(m.group(1), "channel"), chunk)
        chunk = _TSTAMP.sub(
            lambda m: _timestamp_span(int(m.group(1)), m.group(2),
                                      meta.get("now") or datetime.utcnow()), chunk)
        out.append(chunk)
    return "".join(out)


def render_content(content: str, meta: dict) -> str:
    """Message text → html: fenced blocks → rm-code-container (ANSI kept),
    the rest → inline markup with <br> line breaks."""
    parts = re.split(r"```(?:[a-zA-Z0-9_+-]*)\n?(.*?)```", content or "", flags=re.S)
    out = []
    for i, part in enumerate(parts):
        if i % 2:
            body = ansi_to_html(part.rstrip("\n"))
            out.append('<div class="rm-code-container"><pre><code class="hljs nohighlight">'
                       + body + "</code></pre>"
                       + f'<button class="rm-code-copy" type="button" data-rm-copy-code '
                         f'aria-label="Copy code" title="Copy code">{_COPY_SVG}</button></div>')
        else:
            out.append("<br>".join(_render_line(line, meta) for line in part.split("\n")))
    return "".join(out)


# ------------------------------------------------------- attachments ----

def _human_size(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


_IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif")


def _attachments_html(attachments: list) -> str:
    if not attachments:
        return ""
    images, files = [], []
    for a in attachments:
        url = a.get("url", "")
        content_type = (a.get("content_type") or "").lower()
        is_image = (content_type.startswith("image/")
                    or url.split("?")[0].lower().endswith(_IMAGE_EXT))
        (images if is_image else files).append(a)
    out = []
    if images:
        n = min(len(images), 5)
        out.append(f'<div class="rm-media-grid rm-media-grid-{n} rm-media-known">')
        for a in images[:5]:
            out.append(f'<div class="rm-media-attachment"><a class="rm-media-open" '
                       f'href="{esc(a.get("url"))}" target="_blank" rel="noreferrer">'
                       f'<img src="{esc(a.get("url"))}" alt="{esc(a.get("filename"))}" '
                       f'loading="lazy"></a></div>')
        out.append("</div>")
    if files:
        out.append('<div class="rm-attachments">')
        for a in files:
            size = _human_size(a.get("size"))
            out.append(f'<div class="rm-file-card"><a class="rm-file-download" '
                       f'href="{esc(a.get("url"))}" target="_blank" rel="noreferrer">'
                       f'<span class="rm-file-info"><span class="rm-file-name">'
                       f'{esc(a.get("filename"))}</span>'
                       + (f'<span class="rm-file-meta">{esc(size)}</span>' if size else "")
                       + "</span></a></div>")
        out.append("</div>")
    return "".join(out)


def _embeds_html(embeds: list) -> str:
    out = []
    for em in embeds:
        if not any(em.get(k) for k in ("title", "description", "image")):
            continue
        color = em.get("color")
        border = f' style="border-left-color:#{color:06x}"' if isinstance(color, int) else ""
        out.append(f'<div class="rm-embed"{border}><div class="rm-embed-body">'
                   '<div class="rm-embed-grid"><div class="rm-embed-content">')
        if em.get("title"):
            href = f' href="{esc(em["url"])}" target="_blank" rel="noreferrer"' if em.get("url") else ""
            out.append(f'<a class="rm-embed-title"{href}>{esc(em["title"])}</a>'
                       if href else f'<span class="rm-embed-title">{esc(em["title"])}</span>')
        if em.get("description"):
            out.append(f'<div class="rm-embed-description">{esc(em["description"])}</div>')
        out.append("</div>")
        if em.get("image"):
            out.append(f'<div class="rm-embed-visual"><img class="rm-embed-image" '
                       f'src="{esc(em["image"])}" alt="" loading="lazy"></div>')
        out.append("</div></div></div>")
    return "".join(out)


def _reactions_html(reactions: list) -> str:
    if not reactions:
        return ""
    out = ['<div class="rm-reactions">']
    for r in reactions:
        cls = "rm-reaction rm-reaction-me" if r.get("me") else "rm-reaction"
        emoji = (f'<img class="rm-reaction-emoji" src="{esc(r.get("url"))}" alt="" loading="lazy">'
                 if r.get("url") else
                 f'<span class="rm-reaction-emoji">{esc(r.get("name"))}</span>')
        out.append(f'<button type="button" class="{cls}">{emoji}'
                   f'<span class="rm-reaction-count">{int(r.get("count") or 0)}</span></button>')
    out.append("</div>")
    return "".join(out)


def _stickers_html(stickers: list) -> str:
    if not stickers:
        return ""
    out = ['<div class="rm-stickers rm-sticker-fallback">']
    for s in stickers:
        out.append(f'<img class="rm-sticker" src="{esc(s.get("url"))}" '
                   f'alt="{esc(s.get("name"))}" loading="lazy">')
    out.append("</div>")
    return "".join(out)


# --------------------------------------------------------- message ----

def _groupable(entry: dict) -> bool:
    return not (entry.get("reply") or entry.get("attachments")
                or entry.get("embeds") or entry.get("stickers")
                or entry.get("reactions"))


def _short_label(dt: datetime, now: datetime) -> str:
    day = dt.date()
    if day == now.date():
        return "Today at " + _clock_min(dt)
    if day == now.date() - timedelta(days=1):
        return "Yesterday at " + _clock_min(dt)
    return dt.strftime("%m/%d/%Y")


def render_message(entry: dict, prev, location: str, meta: dict) -> str:
    dt = entry["dt"]
    now = meta.get("now") or datetime.utcnow()
    iso = dt.strftime("%Y-%m-%dT%H:%M:%S") + "Z"
    full = dt.strftime("%A, %B %d, %Y at ") + _clock(dt) + " UTC"
    guild = entry.get("guild_id") or ""
    link = f"https://discord.com/channels/{guild or '@me'}/{entry['channel_id']}/{entry['id']}"

    same_group = (prev is not None
                  and _groupable(prev) and _groupable(entry)
                  and prev.get("author_id") == entry.get("author_id")
                  and prev["dt"].date() == dt.date()
                  and (dt - prev["dt"]) <= timedelta(minutes=7))
    cls = "rm-message rm-continuation" if same_group else "rm-message rm-group-start"

    parts = [f'<article class="{cls}" id="{entry["id"]}" data-message-id="{entry["id"]}" '
             f'data-message-type="{19 if entry.get("reply") else 0}" '
             f'data-author-id="{entry["author_id"]}" data-channel-id="{entry["channel_id"]}" '
             f'data-guild-id="{guild}" data-message-link="{link}" '
             f'data-username="{esc(entry.get("author_user"))}" '
             f'data-display-name="{esc(entry.get("author_name"))}">']

    reply = entry.get("reply")
    if reply:
        parts.append(
            f'<section class="rm-reply" aria-label="Replying to a message" '
            f'data-reply-user-id="{reply.get("author_id") or ""}">'
            f'<a class="rm-reply-jump" href="#{reply["id"]}" '
            f'aria-label="Jump to referenced message" title="Jump to referenced message">'
            f'<img class="rm-reply-avatar" src="{esc(reply.get("avatar"))}" alt="" loading="lazy">'
            f'<strong class="rm-reply-author" data-rm-reply-author '
            f'title="Right-click for reply author actions">{esc(reply.get("author"))}</strong>'
            f'<span class="rm-reply-preview">{esc(reply.get("preview"))}</span></a></section>')

    content_html = render_content(entry.get("content") or "", meta)
    content_html += _attachments_html(entry.get("attachments") or [])
    content_html += _embeds_html(entry.get("embeds") or [])
    content_html += _stickers_html(entry.get("stickers") or [])
    content_html += _reactions_html(entry.get("reactions") or [])
    if entry.get("edited"):
        content_html += ('<span class="rm-edited" title="This message was edited">'
                         "(edited)</span>")

    if same_group:
        parts.append(f'<span class="rm-hover-timestamp" title="{esc(full)}">'
                     f"{_clock_min(dt)}</span>")
        parts.append('<div class="rm-message-body"><div class="rm-content rm-markup">'
                     + content_html + "</div></div>")
    else:
        parts.append(f'<img class="rm-avatar" src="{esc(entry.get("avatar"))}" '
                     f'alt="{esc(entry.get("author_name"))}" loading="lazy">')
        parts.append(
            '<div class="rm-message-body"><header class="rm-message-header">'
            f'<strong class="rm-author">{esc(entry.get("author_name"))}</strong>'
            f'<a class="rm-timestamp" href="{link}" target="_blank" rel="noreferrer">'
            f'<time datetime="{iso}" title="{esc(full)}">'
            f"{_short_label(dt, now)}</time></a></header>"
            '<div class="rm-content rm-markup">' + content_html + "</div></div>")

    parts.append(f'<footer class="rm-message-location" data-channel-id="{entry["channel_id"]}" '
                 f'data-guild-id="{guild}"><span class="rm-location-hash" aria-hidden="true">#'
                 f"</span><span>{esc(location)}</span></footer>")
    parts.append(
        '<div class="rm-message-actions" role="group" aria-label="Message actions">'
        f'<button type="button" data-rm-action="copy-text" aria-label="Copy Text" '
        f'title="Copy Text">{_COPY_SVG}</button>'
        f'<button type="button" data-rm-action="open-link" aria-label="Open Message Link" '
        f'title="Open Message Link">{_LINK_SVG}</button>'
        f'<button type="button" data-rm-menu aria-label="More" title="More">{_MENU_SVG}'
        "</button></div>")
    parts.append(f'<span class="rm-copy-content" hidden>{esc(entry.get("content"))}'
                 '</span><span class="rm-copy-original" hidden></span>')
    parts.append("</article>")
    return "".join(parts)


# --------------------------------------------------------- document ----

def render_document(entries: list, meta: dict) -> str:
    """entries: list of entry dicts (oldest first). meta: title/topic/
    location/channel_id/guild_id/mentions/roles/channels/now."""
    head = (_load_head()
            .replace("Export: #jvz</title>", f"Export: #{esc(meta['title'])}</title>")
            .replace("<h1>jvz</h1>", f"<h1>{esc(meta['title'])}</h1>")
            .replace('<span class="rm-header-topic">Direct Messages</span>',
                     f'<span class="rm-header-topic">{esc(meta.get("topic") or "Direct Messages")}</span>'))
    out = [head]
    prev, day = None, None
    for entry in entries:
        day_now = entry["dt"].date()
        if day_now != day:
            day = day_now
            out.append(f'<div class="rm-date-divider" role="separator"><span>'
                       f'<time datetime="{day_now.isoformat()}">'
                       f'{day_now.strftime("%B %-d, %Y")}</time></span></div>')
        out.append(render_message(entry, prev, meta.get("location", ""), meta))
        prev = entry
    out.append(_load_tail())
    return "".join(out)
