"""Snowflake nonce for raw Discord message / interaction sends.

Ported from zipp (__framework__/discord/nonce.py + vesta.py nonce()):
Discord snowflakes are ((ms_since_discord_epoch) << 22). Using a real
snowflake-shaped nonce instead of a random int makes raw REST sends look
exactly like client sends.
"""

import time

DISCORD_EPOCH_MS = 1420070400000


def calculate_nonce(when: float = None) -> str:
    ms = int((when if when is not None else time.time()) * 1000)
    return str((ms - DISCORD_EPOCH_MS) << 22)


# Backwards-compatible alias (zipp called it `nonce()` in some plugins).
def nonce(when: float = None) -> str:
    return calculate_nonce(when)
