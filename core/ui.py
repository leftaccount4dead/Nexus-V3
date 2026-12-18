

from core.store import load_config

# ansi
R = "\033[0m"
D = "\033[2m"
W = "\033[37m"
C = "\033[36m"
M = "\033[35m"
B = "\033[34m"
G = "\033[32m"
Y = "\033[33m"

CATEGORY_STYLE = {
    "chatpack": {"icon": "◈", "title": "Chatpack", "color": M},
    "developer": {"icon": "◇", "title": "Developer", "color": Y},
    "general": {"icon": "◆", "title": "General", "color": B},
    "misc": {"icon": "◉", "title": "Misc", "color": M},
    "user": {"icon": "◎", "title": "User", "color": G},
    "utilities": {"icon": "◐", "title": "Utilities", "color": C},
    "pfp": {"icon": "◍", "title": "Profile", "color": "\033[33m"},
}

# Discord ANSI supports only the basic palette; yellow is its closest orange.
O = "\033[33m"
# Light green = bold green (Discord renders the bold attribute).
LG = "\033[1;32m"

PER_PAGE = 6


def prefix() -> str:
    return load_config()["prefix"]["main"]


def avatar_url(user, size: int = 1024, fmt: str = "png") -> str:
    """Stable avatar URL helper across discord.py builds.

    The installed discord build exposes ``display_avatar`` (an Asset) and a
    plain ``avatar_url`` string, while older builds expose ``avatar_url_as``.
    """
    if user is None:
        return ""
    display = getattr(user, "display_avatar", None)
    if display is not None:
        try:
            url = display
            if hasattr(url, "with_size"):
                url = url.with_size(size)
            if fmt and hasattr(url, "with_static_format"):
                url = url.with_static_format(fmt)
            return str(url)
        except Exception:
            pass
    try:
        return str(user.avatar_url_as(static_format=fmt or "png", size=size))
    except Exception:
        pass
    try:
        return str(user.avatar_url or "")
    except Exception:
        return ""


def _ansi_block(*lines: str) -> str:
    body = "\n".join(f"> {line}" for line in lines)
    return f"> ```ansi\n{body}\n> ```"


def panel(title: str, lines: list, footer: str = None) -> str:
    body = "\n".join(f"  {line}" for line in lines)
    foot = f"\n  · {footer}" if footer else ""
    return f"```\n— {title} —\n{body}{foot}\n```"


def config_menu(title: str, rows: list, footer: str = None) -> str:
    lines = [
        f"{M}╭────────────────────────────────────╮{R}",
        f"{M}│{R} {Y}⚙ {title}{R} {M}│{R}",
        f"{M}├────────────────────────────────────┤{R}",
    ]
    if rows:
        for label, value in rows:
            lines.append(f"{M}│{R} {C}›{R} {W}{label}{R} {D}{value}{R} {M}│{R}")
    else:
        lines.append(f"{M}│{R} {D}no settings in this section{R} {M}│{R}")
    if footer:
        lines.extend([
            f"{M}├────────────────────────────────────┤{R}",
            f"{M}│{R} {D}{footer}{R} {M}│{R}",
        ])
    lines.append(f"{M}╰────────────────────────────────────╯{R}")
    return _ansi_block(*lines)


def _wrap_text(text: str, width: int) -> list:
    """Word-wrap a menu value to the box width (no hyphenation)."""
    words = str(text).split()
    if not words:
        return [""]
    lines, current = [], words[0]
    for word in words[1:]:
        if len(current) + 1 + len(word) <= width:
            current += " " + word
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def define_menu(word: str, rows: list, footer: list = None,
                color: str = None) -> str:
    """Boxed definition card for !define (config_menu frame, values wrapped
    to the box width). rows: (label, value) tuples; footer: command hints
    shown prefixed, one per line."""
    color = color or B
    lines = [
        f"{color}╭────────────────────────────────────╮{R}",
        f"{color}│{R}  {C}✦ {word} ✦{R}{color}│{R}",
        f"{color}├────────────────────────────────────┤{R}",
    ]
    for label, value in rows:
        label = str(label)
        width = max(16, 31 - len(label))
        wrapped = _wrap_text(value, width)
        lines.append(f"{color}│{R} {C}›{R} {W}{label}{R} {D}{wrapped[0]}{R} {color}│{R}")
        pad = " " * (len(label) + 1)
        for extra in wrapped[1:]:
            lines.append(f"{color}│{R} {C}›{R} {pad}{D}{extra}{R} {color}│{R}")
    if footer:
        lines.append(f"{color}├────────────────────────────────────┤{R}")
        p = prefix()
        for item in footer:
            for extra in _wrap_text(f"{p}{item}", 33):
                lines.append(f"{color}│{R} {W}{extra}{R} {color}│{R}")
    lines.append(f"{color}╰────────────────────────────────────╯{R}")
    return _ansi_block(*lines)


def boxed_menu(title: str, rows: list, footer: list = None,
               color: str = None) -> str:
    """Generic boxed card menu (config_menu frame with wrapped values)."""
    return define_menu(title, rows, footer, color)


def note(text: str, seconds: int = 5) -> tuple:
    return panel("note", [text]), seconds


def ok(text: str, seconds: int = 5) -> tuple:
    return panel("done", [text]), seconds


def warn(text: str, seconds: int = 5) -> tuple:
    return panel("heads up", [text]), seconds


def err(text: str, seconds: int = 5) -> tuple:
    return panel("error", [text]), seconds


async def send(ctx, text: str, seconds: int = None):
    if isinstance(text, tuple):
        text, seconds = text
    # delete_after (instead of msg.delete(delay)) lets the webhook-forward
    # path drop BOTH the webhook source and the account forward together.
    if seconds:
        msg = await ctx.send(text, delete_after=seconds)
    else:
        msg = await ctx.send(text)
    try:
        await ctx.message.delete()
    except Exception:
        pass
    return msg


def help_menu_root(categories: dict, bot_name: str) -> str:
    p = prefix()
    lines = [
        f"{M}╭────────────────────────────────────╮{R}",
        f"{M}│{R}  {C}✦ COMMAND INDEX ✦{R}            {M}│{R}",
        f"{M}│{R}  {W}{bot_name}{R}                    {M}│{R}",
        f"{M}├────────────────────────────────────┤{R}",
        f"{M}│{R} {D}type a category to view commands{R}  {M}│{R}",
        f"{M}├────────────────────────────────────┤{R}",
    ]
    for key, desc in categories.items():
        st = CATEGORY_STYLE.get(key, {})
        icon = st.get("icon", "•")
        col = st.get("color", C)
        title = st.get("title", key.title())
        lines.append(
            f"{M}│{R} {col}{icon} {title:<11}{R} {D}{desc}{R} {M}│{R}"
        )
        lines.append(f"{M}│{R}   {D}{p}{key}{R} {M}│{R}")
    lines.append(f"{M}├────────────────────────────────────┤{R}")
    lines.append(f"{M}│{R} {D}{p}cmdinfo <name>  ·  prefix {p}{R}     {M}│{R}")
    lines.append(f"{M}╰────────────────────────────────────╯{R}")
    return _ansi_block(*lines)


def help_menu_category(cat: str, desc: str, commands: list, page: int, total_pages: int) -> str:
    st = CATEGORY_STYLE.get(cat, {})
    icon = st.get("icon", "•")
    col = st.get("color", C)
    title = st.get("title", cat.title())
    p = prefix()

    lines = [
        f"{M}╭────────────────────────────────────╮{R}",
        f"{M}│{R} {col}{icon} {title}{R}  {D}{desc}{R} {M}│{R}",
        f"{M}├────────────────────────────────────┤{R}",
        f"{M}│{R} {D}page {page}/{total_pages}{R} {M}│{R}",
        f"{M}├────────────────────────────────────┤{R}",
    ]
    if commands:
        for cmd_name, cmd_desc in commands:
            lines.append(f"{M}│{R} {W}{p}{cmd_name:<14}{R} {D}{cmd_desc or ''}{R} {M}│{R}")
    else:
        lines.append(f"{M}│{R} {D}no commands here{R} {M}│{R}")

    lines.append(f"{M}├────────────────────────────────────┤{R}")
    nav = f"{D}{p}menu for index  ·  {p}cmdinfo <name>{R}"
    if total_pages > 1:
        nav = f"{D}{p}{cat} <page>  ·  {nav}{R}"
    lines.append(f"{M}│{R} {nav} {M}│{R}")
    lines.append(f"{M}╰────────────────────────────────────╯{R}")
    return _ansi_block(*lines)


def help_menu_command(cmd, health: str = None) -> str:
    p = prefix()
    aliases = ", ".join(cmd.aliases) if cmd.aliases else "none"
    usage = f"{p}{cmd.name}"
    if cmd.clean_params:
        usage += " " + " ".join(f"<{x}>" for x in cmd.clean_params)

    cog = cmd.cog
    cat = getattr(cog, "category", "general") if cog else "general"
    col = CATEGORY_STYLE.get(cat, {}).get("color", C)
    health_col = {"stable": G, "beta": Y, "bad": "\033[31m"}.get(health or "", D)
    health_label = health or "stable"

    lines = [
        f"{M}╭────────────────────────────────────╮{R}",
        f"{M}│{R} {col}◆ {p}{cmd.name}{R} {M}│{R}",
        f"{M}├────────────────────────────────────┤{R}",
        f"{M}│{R} {W}{cmd.help or cmd.description or 'no description'}{R} {M}│{R}",
        f"{M}├────────────────────────────────────┤{R}",
        f"{M}│{R} {D}usage{R}    {W}{usage}{R} {M}│{R}",
        f"{M}│{R} {D}aliases{R}  {W}{aliases}{R} {M}│{R}",
        f"{M}│{R} {D}status{R}   {health_col}{health_label}{R} {M}│{R}",
        f"{M}╰────────────────────────────────────╯{R}",
    ]
    return _ansi_block(*lines)


def _wrap_names(names, width: int = 32) -> list:
    rows, cur = [], ""
    for name in names:
        piece = name if not cur else cur + ", " + name
        if len(piece) > width and cur:
            rows.append(cur)
            cur = name
        else:
            cur = piece
    if cur:
        rows.append(cur)
    return rows or ["none"]


def health_menu(total: int, stable_n: int, beta: list, bad: list) -> str:
    """Bot health overview: counts plus beta/bad command lists."""
    red = "\033[31m"
    lines = [
        f"{M}╭────────────────────────────────────╮{R}",
        f"{M}│{R}  {C}✦ BOT HEALTH ✦{R}               {M}│{R}",
        f"{M}├────────────────────────────────────┤{R}",
        f"{M}│{R} {W}commands {total}{R}  {D}stable {stable_n}{R}      {M}│{R}",
        f"{M}├────────────────────────────────────┤{R}",
        f"{M}│{R} {Y}beta · new/unproven{R}              {M}│{R}",
    ]
    for row in _wrap_names(sorted(beta)):
        lines.append(f"{M}│{R} {Y}{row:<32}{R} {M}│{R}")
    lines.append(f"{M}├────────────────────────────────────┤{R}")
    lines.append(f"{M}│{R} {red}bad · destructive/spam-risk{R}       {M}│{R}")
    for row in _wrap_names(sorted(bad)):
        lines.append(f"{M}│{R} {red}{row:<32}{R} {M}│{R}")
    lines.append(f"{M}╰────────────────────────────────────╯{R}")
    return _ansi_block(*lines)


def calc_menu() -> str:
    """Advanced calculator menu in cyan."""
    p = prefix()
    lines = [
        f"{C}╭────────────────────────────────────╮{R}",
        f"{C}│  ✦ CALCULATOR ✦                  │{R}",
        f"{C}├────────────────────────────────────┤{R}",
        f"{C}│ {p}calc 2*(3+4)^2                   │{R}",
        f"{C}│ {p}calc solve x**2 - 4 = 0 | x      │{R}",
        f"{C}│ {p}calc factor x**2 - 4             │{R}",
        f"{C}│ {p}calc expand (x + 1)**2           │{R}",
        f"{C}│ {p}calc diff x**3 | x               │{R}",
        f"{C}│ {p}calc integrate x**2 | x          │{R}",
        f"{C}│ {p}calc integrate x|x|0|1(definite) │{R}",
        f"{C}│ {p}calc limit sin(x)/x | x | 0      │{R}",
        f"{C}├────────────────────────────────────┤{R}",
        f"{C}│ vars x y z t · pi e oo · needs     │{R}",
        f"{C}│ sympy: pip install sympy           │{R}",
        f"{C}╰────────────────────────────────────╯{R}",
    ]
    return _ansi_block(*lines)

# legacy names used by general cog
help_embed_root = help_menu_root
help_embed_category = help_menu_category
help_embed_command = help_menu_command


def rpc_menu(state: dict) -> str:
    """Colorful RPC menu matching the help menu style."""
    p = prefix()
    buttons = []
    for btn in (state.get("buttons") or []):
        label = btn.get("label", "")
        url = btn.get("url", "")
        if label and url:
            buttons.append(f"{label[:20]} → {url[:30]}")
    
    button_text = "\n".join([f"  {btn}" for btn in buttons]) if buttons else "  no buttons set"
    
    timer_status = f"{G}frozen{R}" if state.get("timer_frozen") else f"{G}live{R}"
    large_status = f"{G}set{R}" if state.get("large_image") else f"{D}not set{R}"
    small_status = f"{G}set{R}" if state.get("small_image") else f"{D}not set{R}"
    
    lines = [
        f"{M}╭────────────────────────────────────╮{R}",
        f"{M}│{R}  {C}✦ RICH PRESENCE ✦{R}            {M}│{R}",
        f"{M}├────────────────────────────────────┤{R}",
        f"{M}│{R} {D}current status{R}                   {M}│{R}",
        f"{M}│{R} {W}type{R}    {G}{state.get('type') or 'playing'}{R}          {M}│{R}",
        f"{M}│{R} {W}name{R}    {G}{state.get('name') or '-'}{R}          {M}│{R}",
        f"{M}│{R} {W}details{R} {G}{state.get('details') or '-'}{R}          {M}│{R}",
        f"{M}│{R} {W}state{R}   {G}{state.get('state') or '-'}{R}          {M}│{R}",
        f"{M}│{R} {W}large{R}   {large_status}               {M}│{R}",
        f"{M}│{R} {W}small{R}   {small_status}               {M}│{R}",
        f"{M}│{R} {W}timer{R}   {timer_status}                {M}│{R}",
        f"{M}│{R} {W}buttons{R} {len(buttons)}/2                     {M}│{R}",
        f"{M}├────────────────────────────────────┤{R}",
        f"{M}│{R} {D}buttons configured{R}              {M}│{R}",
        f"{M}│{R} {button_text}           {M}│{R}",
        f"{M}├────────────────────────────────────┤{R}",
        f"{M}│{R} {D}commands{R}                        {M}│{R}",
        f"{M}│{R} {W}{p}rpc name/details/state <text>{R}    {M}│{R}",
        f"{M}│{R} {W}{p}rpc large/small <url>{R}          {M}│{R}",
        f"{M}│{R} {W}{p}rpc name <text> · type supports spotify (listening ∞){R} {M}│{R}",
        f"{M}│{R} {W}{p}rpc type playing|listening|watching...{R} {M}│{R}",
        f"{M}│{R} {W}{p}rpc btn1 <label> | <url>{R}      {M}│{R}",
        f"{M}│{R} {W}{p}rpc timer on/off{R}               {M}│{R}",
        f"{M}│{R} {W}{p}rpc apply{R}                       {M}│{R}",
        f"{M}│{R} {W}{p}rpc clear{R}                       {M}│{R}",
        f"{M}│{R} {W}{p}rpc steal @user{R}                 {M}│{R}",
        f"{M}│{R} {W}{p}cr for Crunchyroll preset{R}        {M}│{R}",
        f"{M}╰────────────────────────────────────╯{R}",
    ]
    return _ansi_block(*lines)


def cr_menu(state: dict) -> str:
    """Render the custom activity menu in Discord's closest supported orange."""
    p = prefix()
    
    activity_name = state.get('name') or '-'
    details = state.get('details') or '-'
    activity_state = state.get('state') or '-'
    image_status = "set" if state.get('large_image') else "not set"
    
    link = ""
    if state.get("buttons"):
        btn = state["buttons"][0] if state["buttons"] else {}
        if btn.get("url"):
            link = btn.get("url", "")[:30]
    
    lines = [
        f"{O}╭────────────────────────────────────╮{R}",
        f"{O}│  ✦ CUSTOM ACTIVITY ✦               │{R}",
        f"{O}├────────────────────────────────────┤{R}",
        f"{O}│ current status                     │{R}",
        f"{O}│ activity {activity_name}           │{R}",
        f"{O}│ details  {details}                │{R}",
        f"{O}│ state    {activity_state}         │{R}",
        f"{O}│ image   {image_status}                    │{R}",
        f"{O}│ link    {link or 'not set'}       │{R}",
        f"{O}├────────────────────────────────────┤{R}",
        f"{O}│ commands                           │{R}",
        f"{O}│ {p}cr start                          │{R}",
        f"{O}│ {p}cr name <text>                   │{R}",
        f"{O}│ {p}cr details <text>                │{R}",
        f"{O}│ {p}cr state <text>                 │{R}",
        f"{O}│ {p}cr cover <url|pfp>             │{R}",
        f"{O}│ {p}cr link <url>                   │{R}",
        f"{O}│ {p}cr clear                         │{R}",
        f"{O}╰────────────────────────────────────╯{R}",
    ]
    return _ansi_block(*lines)


def mq_menu(state: dict) -> str:
    """Meta Quest activity menu, same style as the Crunchyroll menu."""
    p = prefix()

    activity_name = state.get('name') or '-'
    details = state.get('details') or '-'
    activity_state = state.get('state') or '-'
    image_status = "set" if state.get('large_image') else "not set"

    link = ""
    if state.get("buttons"):
        btn = state["buttons"][0] if state["buttons"] else {}
        if btn.get("url"):
            link = btn.get("url", "")[:30]

    lines = [
        f"{B}╭────────────────────────────────────╮{R}",
        f"{B}│  ✦ META QUEST ✦                  │{R}",
        f"{B}├────────────────────────────────────┤{R}",
        f"{B}│ current status                     │{R}",
        f"{B}│ activity {activity_name}           │{R}",
        f"{B}│ details  {details}                │{R}",
        f"{B}│ state    {activity_state}         │{R}",
        f"{B}│ image   {image_status}                    │{R}",
        f"{B}│ link    {link or 'not set'}       │{R}",
        f"{B}├────────────────────────────────────┤{R}",
        f"{B}│ commands                           │{R}",
        f"{B}│ {p}metaquest start                   │{R}",
        f"{B}│ {p}metaquest name <text>            │{R}",
        f"{B}│ {p}metaquest details <text>         │{R}",
        f"{B}│ {p}metaquest state <text>           │{R}",
        f"{B}│ {p}metaquest set Details | State    │{R}",
        f"{B}│ {p}metaquest image <url|attach>     │{R}",
        f"{B}│ {p}metaquest badge <url|emoji>      │{R}",
        f"{B}│ {p}metaquest type <type>            │{R}",
        f"{B}│ {p}metaquest off                    │{R}",
        f"{B}│ key=value style:                    │{R}",
        f"{B}│ {p}metaquest details=\"..\" state=\"..\"  │{R}",
        f"{B}│   imglink=<url> small_image=<url>   │{R}",
        f"{B}╰────────────────────────────────────╯{R}",
    ]
    return _ansi_block(*lines)


def multirpc_menu(data: dict) -> str:
    """Multi-RPC slot overview, same box style as the other menus."""
    p = prefix()
    slots = (data or {}).get("slots") or []
    status = "live" if (data or {}).get("active") else "idle"

    lines = [
        f"{M}╭────────────────────────────────────╮{R}",
        f"{M}│  ✦ MULTI RPC ✦ [{status}]          │{R}",
        f"{M}├────────────────────────────────────┤{R}",
    ]
    if not slots:
        lines.append(f"{M}│ no slots yet - add one below       │{R}")
    app_counts = {}
    for slot in slots:
        app = str(slot.get("application_id") or "")
        if app:
            app_counts[app] = app_counts.get(app, 0) + 1
    for i, slot in enumerate(slots, 1):
        name = str(slot.get("name") or "-")[:22]
        kind = str(slot.get("type") or "playing")[:10]
        details = str(slot.get("details") or "-")[:22]
        state = str(slot.get("state") or "-")[:22]
        img = "set" if slot.get("large_image") else "-"
        btns = len([b for b in (slot.get("buttons") or []) if isinstance(b, dict)])
        app = str(slot.get("application_id") or "")
        if not app:
            app_label = "none"
        elif app_counts.get(app, 0) > 1:
            app_label = f"…{app[-4:]} DUP!"
        else:
            app_label = f"…{app[-4:]}"
        lines.append(f"{M}│ #{i} [{kind}] {name} │{R}")
        lines.append(f"{M}│   {details} | {state} │{R}")
        lines.append(f"{M}│   img {img} · btn {btns}/2 · app {app_label} │{R}")
    lines.extend([
        f"{M}├────────────────────────────────────┤{R}",
        f"{M}│ {p}multirpc add <type> <name>       │{R}",
        f"{M}│   [| details | state]              │{R}",
        f"{M}│ {p}multirpc set <#> <field> <val>  │{R}",
        f"{M}│   name/details/state/type/url  │{R}",
        f"{M}│   app/image                    │{R}",
        f"{M}│ {p}multirpc btn <#> <1|2> L | url  │{R}",
        f"{M}│ {p}multirpc del <#>                │{R}",
        f"{M}│ {p}multirpc start/stop/clear       │{R}",
        f"{M}╰────────────────────────────────────╯{R}",
    ])
    return _ansi_block(*lines)


def session_menu(current: str, available: list) -> str:
    """Session profile menu in light green."""
    p = prefix()
    avail = ", ".join(available) if available else "-"
    lines = [
        f"{LG}╭────────────────────────────────────╮{R}",
        f"{LG}│  ✦ SESSION ✦                    │{R}",
        f"{LG}├────────────────────────────────────┤{R}",
        f"{LG}│ current status                     │{R}",
        f"{LG}│ profile {current}                  │{R}",
        f"{LG}│ platforms {avail}   │{R}",
        f"{LG}├────────────────────────────────────┤{R}",
        f"{LG}│ commands                           │{R}",
        f"{LG}│ {p}session <platform>               │{R}",
        f"{LG}│ {p}session activity <status>       │{R}",
        f"{LG}│ {p}session list                     │{R}",
        f"{LG}│ {p}session info                     │{R}",
        f"{LG}│ {p}session debug                    │{R}",
        f"{LG}│ {p}session custom <json>             │{R}",
        f"{LG}│ {p}session reset                    │{R}",
        f"{LG}│ {p}session clear                    │{R}",
        f"{LG}│ {p}session reconnect                │{R}",
        f"{LG}╰────────────────────────────────────╯{R}",
    ]
    return _ansi_block(*lines)


def _short(value, limit: int = 22) -> str:
    text = str(value if value is not None else "n/a") or "n/a"
    return text if len(text) <= limit else text[:limit - 3] + "..."


def session_list_menu(current: str, available: list) -> str:
    """Available session profiles in light green, current marked with ●."""
    p = prefix()
    lines = [
        f"{LG}╭────────────────────────────────────╮{R}",
        f"{LG}│  ✦ SESSION PROFILES ✦            │{R}",
        f"{LG}├────────────────────────────────────┤{R}",
    ]
    for name in (available or []):
        mark = "●" if name == current else "›"
        lines.append(f"{LG}│{R} {LG}{mark} {name}{R} {D}{'(current)' if name == current else ''}{R} {LG}│{R}")
    lines.extend([
        f"{LG}├────────────────────────────────────┤{R}",
        f"{LG}│ {p}session <platform> to switch     │{R}",
        f"{LG}╰────────────────────────────────────╯{R}",
    ])
    return _ansi_block(*lines)


def session_info_menu(profile: dict) -> str:
    """Full current profile detail in light green."""
    rows = (
        ("platform", "platform"),
        ("os", "os"),
        ("browser", "client"),
        ("device", "device"),
        ("system_locale", "locale"),
        ("browser_user_agent", "user-agent"),
        ("browser_version", "client version"),
        ("os_version", "os version"),
        ("referrer", "referrer"),
        ("referring_domain", "referring domain"),
    )
    lines = [
        f"{LG}╭────────────────────────────────────╮{R}",
        f"{LG}│  ✦ SESSION DETAIL ✦              │{R}",
        f"{LG}├────────────────────────────────────┤{R}",
    ]
    for key, label in rows:
        lines.append(f"{LG}│{R} {W}{label:<16}{R} {LG}{_short(profile.get(key))}{R} {LG}│{R}")
    lines.append(f"{LG}╰────────────────────────────────────╯{R}")
    return _ansi_block(*lines)


def _feature_menu(title: str, color: str, rows: list, footer: list = None) -> str:
    """Generic boxed feature menu used by the newer cogs.

    rows: list of (label, value) tuples rendered as `label  value`.
    """
    p = prefix()
    lines = [
        f"{color}╭────────────────────────────────────╮{R}",
        f"{color}│{R}  {C}✦ {title} ✦{R}{color}│{R}",
        f"{color}├────────────────────────────────────┤{R}",
    ]
    for label, value in rows:
        lines.append(f"{color}│{R} {W}{label}{R} {D}{value}{R} {color}│{R}")
    if footer:
        lines.append(f"{color}├────────────────────────────────────┤{R}")
        for item in footer:
            lines.append(f"{color}│{R} {W}{p}{item}{R} {color}│{R}")
    lines.append(f"{color}╰────────────────────────────────────╯{R}")
    return _ansi_block(*lines)


def boost_menu() -> str:
    """Boost help — nested under the user category, not the root menu."""
    p = prefix()
    return _feature_menu(
        "SERVER BOOST",
        G,
        [
            ("slots", "list your boost slots"),
            ("use", "<server_id> · boost a server"),
            ("move", "<from> <to> · transfer boosts"),
            ("remove", "<server_id> · unboost a server"),
        ],
        footer=[
            f"{p}boostslots",
            f"{p}boost <server_id>",
            f"{p}boosttransfer <from> <to>",
            f"{p}boostremove <server_id>",
        ],
    )


def badge_menu() -> str:
    """Badge-farm command index (!badge)."""
    p = prefix()
    return _feature_menu(
        "BADGE FARMER",
        G,
        [
            ("time", "<game|all> [hours] · farm Game Time"),
            ("variety", "[count] [hours] · claim many games"),
            ("games", "<query> · search detectable PC games"),
            ("catalog", "[refresh] · manage the game catalog"),
            ("status", "what has been claimed so far"),
        ],
        footer=[
            f"{p}badge time Valorant 2000",
            f"{p}badge time all 5000",
            f"{p}badge variety 125 1.5",
            f"{p}badge games rocket",
        ],
    )


def pfp_menu() -> str:
    """Profile command index (!pfpmenu)."""
    p = prefix()
    return _feature_menu(
        "PROFILE COMMANDS",
        O,
        [
            ("serverpfp", "[@u] · server avatar url"),
            ("setserverpfp", "<url> · set server avatar"),
            ("stealserverpfp", "@u · copy server avatar"),
            ("serverbanner", "[@u] · server banner url"),
            ("setserverbanner", "<url> · set server banner"),
            ("stealserverbanner", "@u · copy server banner"),
            ("setservername", "<name> · server nickname"),
            ("stealservername", "@u · copy their nick"),
            ("setserverbio", "<text> · server profile bio"),
            ("statusrotate", "a | b | c · rotating status"),
            ("checkname", "<username> · availability"),
            ("setusername", "<name> <password>"),
        ],
        footer=[
            f"{p}pfpmenu · this menu",
            f"{p}pfp / banner / bio for globals",
        ],
    )


def webhook_menu(state: dict) -> str:
    """Webhook output configuration menu."""
    enabled = f"{G}on{R}" if state.get("enabled") else f"{Y}off{R}"
    url = state.get("url") or ""
    tail = f"...{url[-18:]}" if len(url) > 18 else (url or "not set")
    return _feature_menu(
        "WEBHOOK OUTPUT",
        M,
        [
            ("status", enabled),
            ("url", tail),
            ("name", state.get("name") or "nexus"),
            ("color", state.get("color") or "0x9B59B6"),
            ("image", "set" if state.get("img") else "not set"),
        ],
        footer=[
            "webhook set <url>",
            "webhook on · command replies post via",
            "  the webhook, then your account",
            "  forwards them into that channel",
            "webhook off · replies come from",
            "  your account directly again",
            "webhook post <text> · webhook clear",
        ],
    )


def history_menu(tracking: bool, db_exists: bool) -> str:
    """History tracker status menu."""
    state = f"{G}tracking{R}" if tracking else f"{D}stopped{R}"
    db = f"{G}present{R}" if db_exists else f"{Y}will be created{R}"
    return _feature_menu(
        "PROFILE HISTORY",
        C,
        [
            ("tracker", state),
            ("database", db),
            ("records", "tracker/history.db"),
        ],
        footer=[
            "history start/stop/status",
            "history <@user> · their log",
            "histsnipe / histedit",
            "db info · db stats · db user <@u>",
        ],
    )


def friends_menu(state: dict) -> str:
    """Friends command index."""
    lines = [
        ("count", "friend / pending / blocked totals"),
        ("friendlist", "list your friends (paged)"),
        ("pending", "incoming + outgoing requests"),
        ("massunfriend", "remove every friend"),
        ("dmreply", "@u <text> · auto DM reply"),
        ("dmreplystop", "[@u] · stop replying"),
    ]
    if state:
        lines = list(state.items()) + lines
    return _feature_menu("FRIENDS", G, lines, footer=["friendcount", "pending", "friendlist"])


def react_menu() -> str:
    """React command index (normal + super)."""
    p = prefix()
    return _feature_menu(
        "REACTIONS",
        M,
        [
            ("react", "@u <e...> · cycle normal"),
            ("multireact", "@u <e...> · all normal"),
            ("sreact", "@u <e...> · cycle super"),
            ("smreact", "@u <e...> · all super"),
            ("reactstop", "[@u] · stop normal rules"),
            ("sreactstop", "[@u] · stop super rules"),
        ],
        footer=[
            f"{p}react @u 🎉 😂",
            f"{p}sreactstop @u",
            f"{p}listreacts / listsuperreact",
            f"{p}reactdelay · {p}reactdelay super <s>",
        ],
    )
