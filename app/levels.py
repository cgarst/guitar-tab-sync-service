"""The highest level the service offers (stdlib only).

    MAX_LEVEL=N    1 to 6 (default 6): levels above N are not made, listed or served
"""
import os
import sys

LITE, GP, BAND, BACKING, AI, CUSTOM = range(1, 7)


def _max_level():
    value = os.environ.get("MAX_LEVEL", "").strip()
    if not value:
        return CUSTOM
    # A mistyped limit must not offer everything, so the service does not start.
    if value not in [str(n) for n in range(LITE, CUSTOM + 1)]:
        sys.exit(f"ERROR: MAX_LEVEL must be a number from {LITE} to {CUSTOM}, not {value!r}.")
    return int(value)


MAX_LEVEL = _max_level()
