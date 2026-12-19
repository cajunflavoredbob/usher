"""The Plex wait of a Fix: reading where Plex keeps the title when the Fix is
enqueued, and checking later whether Plex lists the new file.

With the Plex server connected, a Fix is complete only once Plex lists a file
whose name and size match the new file the download system reports. Everything here
is best effort: an unreachable Plex never raises out of the enqueue read (the
Fix still waits, with less known) and the poll-time check raises so the
poller can keep waiting and let the timeout speak.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from fix_result import split_path

logger = logging.getLogger("usher")


@dataclass
class PlexTarget:
    """What the enqueue read learned. `wait` is True whenever the Plex server
    was connected; the rest is "" when Plex could not say."""
    wait: bool = False
    rating_key: str = ""
    section: str = ""
    folder: str = ""

    def as_kwargs(self) -> dict:
        return {"plex_wait": self.wait, "plex_rating_key": self.rating_key,
                "plex_section": self.section, "plex_folder": self.folder}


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
            return target
        target.section = item.section_id or ""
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


async def plex_lists_new_files(plex, fix, radarr, sonarr) -> bool:
    """True when Plex lists a file with the new file's name and size for every tracked
    item: the movie, or each tracked episode (of a whole season or show, every
    episode in scope). False while the download system
    has no name for a file or Plex lists none that matches. Raises when Plex
    or the download system cannot be read, so the caller keeps waiting."""
    if not fix.plex_rating_key:
        return False
    if fix.media_type == "movie":
        if radarr is None or not fix.radarr_movie_id:
            return False
        new = await radarr.movie_new_file(fix.radarr_movie_id)
        if not new:
            return False
        item = await plex.get_item(fix.plex_rating_key)
        return item is not None and new in _listed(item.parts)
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
    # One read of the show's season list, then one read per season in scope.
    seasons = await plex.get_children(fix.plex_rating_key)
    for season, names in wanted.items():
        listed = set()
        for e in await _season_episodes(plex, fix.plex_rating_key, season,
                                        seasons):
            listed |= _listed(e.parts)
        if not names <= listed:
            return False
    return True
