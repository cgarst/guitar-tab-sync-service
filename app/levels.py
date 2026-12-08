"""Which levels the service offers (stdlib only).

    MAX_LEVEL=N     1 to 6 (default 6): levels above N are not made, listed or served
    ONLY_LEVEL=N    1 to 6 (default none): level N is the one download, and no level numbers are shown. MAX_LEVEL is
                    then ignored.
"""
import os
import sys

LITE, GP, BAND, BACKING, AI, CUSTOM = range(1, 7)


def _setting(name):
    value = os.environ.get(name, "").strip()
    if not value:
        return None
    # A mistyped limit must not offer everything, so the service does not start.
    if value not in [str(n) for n in range(LITE, CUSTOM + 1)]:
        sys.exit(f"ERROR: {name} must be a number from {LITE} to {CUSTOM}, not {value!r}.")
    return int(value)


ONLY_LEVEL = _setting("ONLY_LEVEL")
MAX_LEVEL = ONLY_LEVEL or _setting("MAX_LEVEL") or CUSTOM   # the highest level offered


def offers(level):
    """Whether this level is listed and served."""
    return level == ONLY_LEVEL if ONLY_LEVEL else level <= MAX_LEVEL


def makes(level):
    """Whether a job makes this level's file. Custom stems are aligned to the full band pack, so offering only them still
    makes that pack."""
    return offers(level) or (ONLY_LEVEL == CUSTOM and level == BAND)
