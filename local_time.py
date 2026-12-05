"""The time zone Usher uses for every local time it shows or schedules.

The Admin picks one in the panel (settings `time_zone`). When none is saved,
or the saved name is empty or unknown, the container's own zone is used.
Callers pass the saved name at the moment they need it, so a change applies
without a restart.
"""
from __future__ import annotations

import os
from datetime import datetime, tzinfo
from functools import lru_cache
from typing import Optional
from zoneinfo import ZoneInfo, available_timezones


@lru_cache(maxsize=None)
def _named(name: str) -> Optional[ZoneInfo]:
    try:
        return ZoneInfo(name)
    except Exception:  # unknown, malformed or no tz database
        return None


def container_zone() -> tzinfo:
    """The container's own zone: the TZ variable when it names a known
    zone, else the system's local offset."""
    env = os.environ.get("TZ", "").strip()
    named = _named(env) if env else None
    if named is not None:
        return named
    return datetime.now().astimezone().tzinfo or ZoneInfo("UTC")


def container_zone_label() -> str:
    zone = container_zone()
    return getattr(zone, "key", None) or (zone.tzname(None) or "UTC")


def local_zone(name: str = "") -> tzinfo:
    """The Admin's chosen zone, or the container's when `name` is empty or
    unknown."""
    named = _named(name.strip()) if name and name.strip() else None
    return named if named is not None else container_zone()


def zone_label(name: str = "") -> str:
    """The name of the zone `local_zone(name)` returns."""
    named = _named(name.strip()) if name and name.strip() else None
    return name.strip() if named is not None else container_zone_label()


def is_known_zone(name: str) -> bool:
    return bool(name) and _named(name) is not None


def zone_names() -> list[str]:
    return sorted(available_timezones())


def now_local(name: str = "") -> datetime:
    return datetime.now(local_zone(name))
