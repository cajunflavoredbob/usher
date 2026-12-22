"""The time zone Usher uses for the local times it shows or schedules: the
Digest schedule hours, the episode days in Coming this week, the "tested" times
on the panel, the "Played" date on a Ticket, the date on an older Request or
Ticket, Share Expiry dates, the backup download name and the pre-restore
folder name.

The Admin picks one in the panel (settings `time_zone`). When none is saved,
or the saved name is unknown, the container's own zone is used. A zone here is
a `tzinfo`, or None for "the system's own rules, date by date" (what the
`astimezone()` and `fromtimestamp()` calls do when given no zone). With no
zone chosen and no usable TZ, times are aware on the system's own zone, asked
date by date (`now_local(None)`). Callers read
the saved name at the moment they need it, so a change applies without a
restart.

Not on the chosen zone, on purpose: log times, the dates Usher sends to
Tautulli in its queries, and the movie release days in Coming this week, which
are taken as written.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone, tzinfo
from functools import lru_cache
from typing import Optional
from zoneinfo import ZoneInfo, available_timezones


@lru_cache(maxsize=1024)
def _named(name: str) -> Optional[ZoneInfo]:
    """The zone `name` (already stripped) names, or None when it is empty,
    malformed or unknown."""
    try:
        return ZoneInfo(name)
    except Exception:  # unknown, malformed or no tz database
        return None


@lru_cache(maxsize=1)
def _names() -> dict[str, str]:
    """Every zone name, keyed by its lower-case form."""
    return {n.lower(): n for n in available_timezones()}


def container_zone() -> Optional[tzinfo]:
    """The container's own zone: the TZ variable when it names a known zone,
    else None, so the system's rules apply to each date (daylight saving
    included)."""
    env = os.environ.get("TZ", "").strip()
    return _named(env) if env else None


def container_zone_label() -> str:
    """The name of the container's own zone, for the panel."""
    zone = container_zone()
    if zone is not None:
        return getattr(zone, "key", None) or "UTC"
    return datetime.now().astimezone().tzname() or "UTC"


def local_zone(name: str = "") -> Optional[tzinfo]:
    """The Admin's chosen zone, or the container's when `name` is empty or
    unknown."""
    listed = canonical_zone(name)
    named = _named(listed) if listed is not None else None
    return named if named is not None else container_zone()


def zone_for(settings) -> Optional[tzinfo]:
    """The zone to use for these settings: the one place that reads
    `time_zone`."""
    return local_zone(settings.time_zone)


def canonical_zone(name: str) -> Optional[str]:
    """The listed spelling of a zone name (matched without regard to case),
    or None when `name` is not in `zone_names()`."""
    return _names().get((name or "").strip().lower())


def is_known_zone(name: str) -> bool:
    """Whether `name` is one of the listed zone names (any letter case)."""
    return canonical_zone(name) is not None


def zone_names() -> list[str]:
    """Every zone name the panel's dropdown lists, sorted."""
    return sorted(_names().values())


def zone_note(saved: str) -> str:
    """Which zone is in effect for the saved name `saved`, and where it came
    from. The panel and the bot's Time zone card show it."""
    saved = saved.strip()
    known = canonical_zone(saved)
    if known:
        return f"In use: {known}"
    why = "the saved zone is not known" if saved else "none is chosen"
    return (f"In use: {container_zone_label()}, the container's own zone, "
            f"because {why}")


def find_zones(text: str) -> list[str]:
    """The listed zones that typed `text` names, sorted. The text is read
    without regard to case and with spaces as underscores. A zone whose full
    name it is wins alone; otherwise every zone with a part after a slash that
    it is. Empty when it names none."""
    key = "_".join((text or "").lower().split())
    if not key:
        return []
    exact = canonical_zone(key)
    if exact:
        return [exact]
    return [name for name in zone_names()
            if key in (part.lower() for part in name.split("/")[1:])]


def _wall_to_local(naive: datetime) -> datetime:
    """The system's reading of a wall-clock time (fold respected)."""
    return naive.astimezone()


def _utc_to_local(aware: datetime) -> datetime:
    """An aware instant on the system's clock."""
    return aware.astimezone()


class _SystemZone(tzinfo):
    """The system's own zone, asked afresh for each date, so wall-clock
    arithmetic (adding days, `replace`) follows its daylight saving the way a
    named zone's does."""

    def utcoffset(self, dt):
        return _wall_to_local(dt.replace(tzinfo=None)).utcoffset()

    def dst(self, dt):
        return _wall_to_local(dt.replace(tzinfo=None)).dst()

    def tzname(self, dt):
        return _wall_to_local(dt.replace(tzinfo=None)).tzname()

    def fromutc(self, dt):
        local = _utc_to_local(dt.replace(tzinfo=timezone.utc))
        wall = local.replace(tzinfo=None, fold=0)
        first = _wall_to_local(wall).utcoffset()
        # The second occurrence of a repeated hour reads differently at fold=0.
        return wall.replace(tzinfo=self,
                            fold=int(local.utcoffset() != first))


_SYSTEM_ZONE = _SystemZone()


def now_local(zone: Optional[tzinfo] = None) -> datetime:
    """The current time in `zone`; with no zone, in the system's own zone,
    still following its daylight saving date by date."""
    return datetime.now(zone or _SYSTEM_ZONE)


def date_text(when: datetime, zone: Optional[tzinfo] = None) -> str:
    """The calendar date of the aware instant `when` in `zone`, as YYYY-MM-DD
    (the system's zone when none)."""
    return when.astimezone(zone).strftime("%Y-%m-%d")
