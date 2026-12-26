"""The Plex wait of a Fix: reading where Plex keeps the title when the Fix is
enqueued, and checking later whether Plex lists the new file.

With the Plex server connected, a Fix is complete only once Plex lists a file
whose name and size match the new file the download system reports. Everything here
is best effort: an unreachable Plex never raises out of the enqueue read (the
Fix still waits, with less known) and the poll-time check raises so the
poller can keep waiting and let the timeout speak.

Plex can drop a title when the Fix deletes its file and list the new file as
a new item under a new rating key. When the stored key stops answering, the
title is found again by its guid, exact match only (its Plex guid, else
another guid it listed or the TMDb or TVDb id from Seerr's media record),
never by name.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Optional

from fix_result import split_path
from http_util import PermanentAPIError

logger = logging.getLogger("usher")


@dataclass
class PlexTarget:
    """What the enqueue read learned. `wait` is True whenever the Plex server
    was connected; the rest is "" when Plex could not say."""
    wait: bool = False
    rating_key: str = ""
    section: str = ""
    folder: str = ""
    guids: list[str] = field(default_factory=list)   # Plex guid first

    def as_kwargs(self) -> dict:
        return {"plex_wait": self.wait, "plex_rating_key": self.rating_key,
                "plex_section": self.section, "plex_folder": self.folder,
                "plex_guids": list(self.guids)}


_PLEX_KIND = {"movie": "movie", "tv": "show"}
_REFIND_EVERY_S = 60.0
_found: dict[int, list[str]] = {}   # fix id -> rating keys found by guid
_searched_at: dict[int, float] = {}   # fix id -> when its last guid search ran


async def _library_keys(plex, kind: str) -> list[str]:
    """The section key of every Library of `kind` ("movie" or "show")."""
    return [str(lib.get("key")) for lib in await plex.get_libraries()
            if lib.get("type") == kind and lib.get("key") not in (None, "")]


def _folder_of(files: list[str]) -> str:
    return split_path(files[0])[0] if files else ""


async def read_plex_target(plex, *, rating_key: Optional[str], media_type: str,
                           season: Optional[int],
                           episode: Optional[int],
                           whole: bool = False) -> PlexTarget:
    """Where Plex keeps the title now (before the Fix deletes anything): the
    Library it sits in and the folder to scan (a movie's own file folder, an
    episode's own file folder). For a whole season (`whole`, with a season)
    it is the folder all the season's files share, else the show's folder;
    for a whole show (`whole`, no season) it is the show's own folder as Plex
    names it, never a guess from a file's folder (a show with no season
    folders would give the Library root). "" means scan the whole Library.
    The title's guids are kept to find it again under a new rating key. When
    Plex has no item under the rating key, the section is every Library of
    the title's kind, comma-joined ("" when there is none).
    With no Plex connection, or no rating key to look the title up by, the
    target does not wait.
    Never raises."""
    if plex is None:
        return PlexTarget()
    if not rating_key:
        # Nothing to look the title up by, so nothing could ever be checked:
        # complete as today instead of waiting out the timeout.
        return PlexTarget()
    target = PlexTarget(wait=True, rating_key=str(rating_key))
    try:
        item = await plex.get_item(rating_key)
        if item is None:
            target.section = ",".join(await _library_keys(
                plex, _PLEX_KIND.get(media_type, "")))
            return target
        target.section = item.section_id or ""
        target.guids = [g for g in [item.guid, *item.guids] if g]
        if media_type == "movie":
            target.folder = _folder_of(item.files)
            return target
        if whole:
            # One folder Plex names for the show; with several, none is
            # right, so the whole Library is scanned.
            show_dir = item.locations[0] if len(item.locations) == 1 else ""
            target.folder = show_dir
            if season:
                episodes = await _season_episodes(plex, rating_key, season)
                folders = {_folder_of(e.files) for e in episodes if e.files}
                if len(folders) == 1:
                    target.folder = folders.pop()
            return target
        episodes = await _season_episodes(plex, rating_key, season)
        with_files = [e for e in episodes if e.files]
        pick = next((e for e in with_files if e.index == episode),
                    with_files[0] if with_files else None)
        target.folder = _folder_of(pick.files) if pick else ""
    except Exception as exc:
        logger.warning("couldn't read where Plex keeps %s: %s", rating_key, exc)
    return target


async def _season_episodes(plex, show_key, season: Optional[int],
                           seasons: Optional[list] = None) -> list:
    """The episodes Plex lists for one season of a show ([] when it has no
    such season). `seasons` is the show's season list when the caller
    already has it, which saves asking for it again."""
    if seasons is None:
        seasons = await plex.get_children(show_key)
    for s in seasons:
        if s.index == season:
            return await plex.get_children(s.rating_key)
    return []


def _listed(parts) -> set[tuple[str, int]]:
    """(file name, size) of each Plex part that reports a size. A part with
    no size is left out: it cannot be told from the deleted file's part, which
    Plex keeps listing under the same name until it rescans."""
    return {(split_path(f)[1], size)
            for f, size in parts if size}


def _wanted_guids(fix) -> tuple[str, set[str]]:
    """The Fix's Plex guid ("" = unknown) and its other guids: a legacy
    agent's guid or an outside id Plex listed, and Seerr's TMDb and TVDb ids."""
    plex_guid = next((g for g in fix.plex_guids if g.startswith("plex://")),
                     "")
    outside = {g for g in fix.plex_guids if not g.startswith("plex://")}
    if fix.seerr_tmdb_id:
        outside.add(f"tmdb://{fix.seerr_tmdb_id}")
    if fix.seerr_tvdb_id:
        outside.add(f"tvdb://{fix.seerr_tvdb_id}")
    return plex_guid, outside


async def _search_section(plex, section: str, kind: str, plex_guid: str,
                          outside: set[str]) -> list[str]:
    """The rating keys one Library lists the title under: by the Plex guid,
    else by an other guid matching the item's own guid or one of its outside
    ids. An exact guid match only."""
    found = []
    if plex_guid:
        found = [i for i in await plex.section_items(
                     section, kind, guid=plex_guid)
                 if i.type == kind and i.guid == plex_guid]
    if not found and outside:
        found = [i for i in await plex.section_items(section, kind)
                 if i.type == kind and outside & {i.guid, *i.guids}]
    return [i.rating_key for i in found]


async def _refind(plex, fix, kind: str) -> list[str]:
    """The rating keys Plex lists the Fix's title under now, found by guid in
    the Fix's sections (every Library of its kind when none is stored). One
    search per _REFIND_EVERY_S at most, whatever it found or raised: []
    in between. A Library that raises is skipped; when none found the title,
    the first error is raised."""
    now = time.monotonic()
    last = _searched_at.get(fix.id)
    if last is not None and now - last < _REFIND_EVERY_S:
        return []
    _searched_at[fix.id] = now
    plex_guid, outside = _wanted_guids(fix)
    if not (plex_guid or outside):
        return []
    sections = (fix.plex_section.split(",") if fix.plex_section
                else await _library_keys(plex, kind))
    keys: list[str] = []
    errors: list[Exception] = []
    for section in sections:
        try:
            keys += await _search_section(plex, section, kind, plex_guid,
                                          outside)
        except Exception as exc:
            errors.append(exc)
    if not keys:
        if errors:
            raise errors[0]
        return []
    if errors:
        logger.warning("couldn't search %d Plex Libraries for fix %d: %s",
                       len(errors), fix.id, errors[0])
    logger.info("Plex lists fix %d's title under %s now", fix.id,
                ", ".join(keys))
    _found[fix.id] = keys
    return keys


async def _lists_now(plex, fix, kind: str, read, lists) -> bool:
    """Whether `lists` holds for what `read` gives under the stored rating
    key. When that key reads nothing: under the keys a guid search found
    (kept from an earlier check), then, while those list nothing new, under
    the keys a new search finds."""
    got = await read(plex, [fix.plex_rating_key])
    if got:
        return await lists(got)
    cached = _found.get(fix.id, [])
    if cached and await lists(await read(plex, cached)):
        return True
    fresh = [k for k in await _refind(plex, fix, kind) if k not in cached]
    return bool(fresh) and await lists(await read(plex, fresh))


def forget(fix_id: int) -> None:
    """Drop what the wait keeps in memory for a Fix that left the wait."""
    _found.pop(fix_id, None)
    _searched_at.pop(fix_id, None)


async def _movie_items(plex, keys: list[str]) -> list:
    items = [await plex.get_item(k) for k in keys]
    return [i for i in items if i is not None]


async def _show_seasons(plex, keys: list[str]) -> list[tuple[str, list]]:
    """(show key, its season list) for each key Plex lists seasons under. A
    key Plex answers 404 for, or lists no season under, is left out."""
    out = []
    for key in keys:
        try:
            seasons = await plex.get_children(key)
        except PermanentAPIError as exc:
            if exc.status_code != 404:
                raise
            continue
        if seasons:
            out.append((key, seasons))
    return out


async def plex_lists_new_files(plex, fix, radarr, sonarr) -> bool:
    """True when Plex lists a file with the new file's name and size for every tracked
    item: the movie, or each tracked episode (of a whole season or show, every
    episode in scope). False while the download system
    has no name for a file or Plex lists none that matches. When the stored
    rating key no longer answers, the title is read under the keys a guid
    search found, kept for the next check. Raises when Plex or the download
    system cannot be read, so the caller keeps waiting."""
    if not fix.plex_rating_key:
        return False
    if fix.media_type == "movie":
        if radarr is None or not fix.radarr_movie_id:
            return False
        new = await radarr.movie_new_file(fix.radarr_movie_id)
        if not new:
            return False

        async def movie_lists(items) -> bool:
            return any(new in _listed(i.parts) for i in items)
        return await _lists_now(plex, fix, "movie", _movie_items, movie_lists)
    if sonarr is None:
        return False
    wanted: dict[Optional[int], set[tuple[str, Optional[int]]]] = {}
    tracked = fix.tracked_episode_ids()
    if len(tracked) > 1 and fix.sonarr_series_id:
        # Several episodes: two reads of the series, not two per episode on
        # every tick.
        news = await sonarr.episodes_new_files(fix.sonarr_series_id, tracked)
    else:
        news = None
    for episode_id in tracked:
        season, new = (news[episode_id] if news is not None
                       else await sonarr.episode_new_file(episode_id))
        if not new:
            return False
        wanted.setdefault(season, set()).add(new)
    if not wanted:
        return False

    async def show_lists(shows) -> bool:
        for show_key, seasons in shows:
            if await _show_lists(plex, show_key, seasons, wanted):
                return True
        return False
    return await _lists_now(plex, fix, "show", _show_seasons, show_lists)


async def _show_lists(plex, show_key, seasons, wanted) -> bool:
    """True when the show lists every wanted (name, size) in its season."""
    # One read of the show's season list (the caller's), then at most one
    # read per season in scope.
    for season, names in wanted.items():
        listed = set()
        for e in await _season_episodes(plex, show_key, season, seasons):
            listed |= _listed(e.parts)
        if not names <= listed:
            return False
    return True
