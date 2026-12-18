# Nexus V3

A Discord selfbot built on a patched `discord.py` client. It runs as your own
user account, responds to prefix commands (`!` by default), and ships with a
large command set: chat tools, group-DM management, RPC/game presence, profile
sniping, hosted-account supervision, a standalone profile tracker, and more.

> **Warning:** selfbots are against Discord's Terms of Service. Running
> automated actions on a user account can get the account limited, flagged, or
> terminated. Header/device spoofing only makes traffic look like an official
> client — it does not make the account safe or permitted. Use at your own
> risk, and never use someone else's token without permission.

## Requirements

- Python 3.10+ (the included `venv/` was built on Python 3.14)
- Dependencies from `requirements.txt`:

  ```bash
  python -m venv venv
  source venv/bin/activate          # Windows: venv\Scripts\activate
  pip install -r requirements.txt
  ```

`requirements.txt` pins `discord.py==1.7.3`. The code is written to tolerate
both that release and newer forks (for example via the avatar helper in
`core/ui.py`); the local `venv/` uses a 1.8.3-labelled build on Python 3.14.
If you install on a very new Python version and `discord.py==1.7.3` will not
build, use a compatible `discord.py` 1.x fork/build instead — the bot needs
the `discord.ext.commands` 1.x API.

## Setup

1. Copy the example env file and put your own token in it:

   ```bash
   cp .env.example .env
   # edit .env: token=...
   ```

   `.env` is git-ignored. Do not put tokens, webhook URLs, or proxies in files
   that will be committed.

2. Start the bot:

   ```bash
   python bot.py
   ```

   At boot the bot checks your token against Discord and reports whether it is
   valid. A 401 means the token was reset/logged out and must be replaced — it
   cannot be reused.

3. In Discord, run `!help` to see the command index.

## Configuration & data

- `.env` — only your token (or `DISCORD_TOKEN`).
- `data/config.json` — runtime settings (prefix, anti-GC, reactions, RPC,
  proxy, etc.). Created on first run if missing.
- `data/` — runtime state: hosted tokens, per-account settings, logs, snipes,
  exports, installation IDs. **Entirely git-ignored** because it can contain
  credentials and private data.
- `tracker/tokens.txt`, `tracker/watch.txt`, `tracker/*.db` — standalone
  tracker credentials, watchlist, and local profile history (git-ignored).
- `tracker/track.py` — standalone profile-change tracker that can run
  separately from the bot (`python tracker/track.py --help`).

## Feature areas

Commands live in `cogs/` and are loaded from `bot.py`:

| Cog | What it does |
| --- | --- |
| `chatpack` | Chat utilities, `gctrap`, `leavegc` / `lgc` |
| `gc` | Group-DM management, `leavegcs` / `massgcleave` (leave all group DMs) |
| `utilities` | General utilities, `gc` group, exports, tasks |
| `user` | Profile tools, anti-GC, status, avatars |
| `rpc`, `multirpc`, `session_profiles` | Rich Presence presets and device/session profiles |
| `history`, `sniper`, `friends` | Local history/snipe tracking and friend tools |
| `developer`, `general`, `misc`, `media`, `quotes`, `calc`, `productivity` | Misc tools, media, quotes, calculator, notes/reminders |
| `webhook`, `persona`, `copy_commands`, `autoapprove`, `badges`, `boost`, `pfp`, `widgets` | Extra integrations and profile tweaks |

Core client/device code is in `core/` (`api.py`, `device_spoofer.py`,
`gateway_spoofer.py`, `versions.py`, `fingerprint.py`, `hosting.py`, `store.py`,
and others).

### Leaving group DMs

- `!leavegc` (aliases `!lgc`, `!leavegroup`) — leave the current group DM.
- `!leavegcs` (aliases `!lgcs`, `!leaveallgc`, `!massgcleave`, `!gcleaveall`)
  — list every group DM and leave all of them, paced between requests.

Group membership is confirmed through Discord's channel payload (type 3), so
these work even on `discord.py` builds that deliver group-DM messages as plain
DM-like channels.

## Project layout

```
bot.py              entrypoint, token pre-flight, error handling, cog loader
cogs/               command groups
core/               REST client, device/gateway spoofing, version/fingerprint
                    resolution, storage, hosting/supervisor, UI panels
tracker/            standalone profile tracker (own tokens/db, git-ignored)
```

## License

MIT — see [LICENSE](LICENSE).

## Keeping secrets out of git

`.gitignore` excludes `.env*` (except `.env.example`), `data/`,
`tracker/tokens.txt`, `tracker/watch.txt`, `tracker/*.db`, virtualenvs, and
caches. Runtime files can contain tokens and private IDs, so never force-add
them (`git add -f`) unless you have removed every credential first.
