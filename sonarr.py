"""Async Sonarr v3 API client (just the bits we need for auto-fix)."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

import httpx

from fix_result import (FixResult, file_name_of, file_size_of, ReleaseFingerprint, build_fingerprint,
                        find_grab_for_import, grab_marked_failed,
                        parse_queue_records, reason_text, record_delete,
                        search_failed_result, search_failure,
                        still_removing_text)
from media_languages import FileLanguages, from_file_record
from http_util import (APIError, DeleteOutcome, NotFoundAPIError, delete_file,
                       execute, json_or_raise, keeps_client_open,
                       mark_grab_failed, user_friendly_message)

logger = logging.getLogger("usher." + __name__)

_SERVICE = "Sonarr"

# Mark-Failed history scan: page until the imported release's grab is found, capped so
# a pathological history can't spin forever (5 x 50 = 250 records deep).
_HISTORY_PAGE_SIZE = 50
_HISTORY_MAX_PAGES = 5
# The re-import check reads deeper: it needs the oldest import or delete.
_IMPORT_HISTORY_MAX_PAGES = 20
_IMPORT_EVENTS = ("downloadFolderImported", "episodeFileDeleted")


@dataclass
class SonarrSeries:
    id: int
    title: str


@dataclass
class SonarrEpisode:
    id: int
    season: int
    episode: int
    title: str
    has_file: bool
    episode_file_id: Optional[int]
    monitored: bool = True
    air_date: Optional[datetime] = None     # airDateUtc, None when unknown

    def is_missing(self, now: datetime) -> bool:
        """Missing as Sonarr calls it: monitored, aired by `now` (airDateUtc
        at or before it), and with no file."""
        return (not self.has_file and self.monitored
                and self.air_date is not None and self.air_date <= now)


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


class _GrabFailed(Exception):
    """A grab this run already failed to blocklist (a season pack's other
    files share it), so the file is left alone too."""


@dataclass
class FixScope:
    """A whole season (`season` set, 0 for the Specials) or a whole show
    (`season` None), for the Admin's whole-scope Fix: `episodes` holds the
    episodes with a file to delete, `missing` the missing episodes
    (monitored, already aired, no file). An episode listed with a file but
    no file id, and one with no file that is unaired, undated or unmonitored,
    is in neither. The Fix searches `missing` and the episodes of `episodes`
    whose file it deleted, once at least one file is deleted; with
    `episodes` empty it only searches `missing`."""
    series: SonarrSeries
    season: Optional[int]
    episodes: list[SonarrEpisode]
    missing: list[SonarrEpisode] = field(default_factory=list)

    @property
    def search_only(self) -> bool:
        return not self.episodes

    @property
    def files(self) -> int:
        return len({e.episode_file_id for e in self.episodes})

    @property
    def seasons(self) -> int:
        return len({e.season for e in self.episodes})

    @property
    def where(self) -> str:
        return _scope_name(self.season)

    @property
    def count_text(self) -> str:
        """"10 episode files across 1 season", as the confirm step says it,
        or "3 missing episodes" for a search-only scope."""
        if self.search_only:
            return f"{_plural(len(self.missing), 'missing episode')}"
        return (f"{_plural(self.files, 'episode file')} across "
                f"{_plural(self.seasons, 'season')}")

    @property
    def line(self) -> str:
        """The Fix menu's line for this scope."""
        count = (self.count_text if self.search_only
                 else _plural(self.files, 'episode file'))
        if self.season == 0:
            return f"Specials: {count}"
        if self.season is not None:
            return f"Season {self.season}: {count}"
        return f"Whole show: {self.count_text}"


def _scope_name(season: Optional[int], whole: str = "whole show") -> str:
    """"season 2" for a season, "Specials" for season 0, `whole` for none."""
    if season == 0:
        return "Specials"
    return f"season {season}" if season is not None else whole


# How many episode codes and distinct reasons a whole-scope result names.
_MAX_CODES = 30
_MAX_REASONS = 3


def _scope_failure(failed: list[SonarrEpisode], reasons: list[str]) -> str:
    """"Couldn't handle S01E02, S01E03: reason; reason." naming at most
    _MAX_CODES episodes and _MAX_REASONS reasons, with a count of the rest."""
    codes = [episode_code(e) for e in failed]
    shown = ", ".join(codes[:_MAX_CODES])
    if len(codes) > _MAX_CODES:
        shown += f" and {len(codes) - _MAX_CODES} more"
    distinct = list(dict.fromkeys(reasons))
    why = "; ".join(distinct[:_MAX_REASONS])
    if len(distinct) > _MAX_REASONS:
        why += f"; and {_plural(len(distinct) - _MAX_REASONS, 'other error')}"
    return f"Couldn't handle {shown}: {why}." if why else f"Couldn't handle {shown}."


def _searched_text(ids: list[int], missing: list[SonarrEpisode]) -> str:
    """"3 episodes", or "3 episodes (2 with no file before this run)" when
    the search also covers `missing`."""
    text = _plural(len(ids), "episode")
    if missing:
        text += f" ({len(missing)} with no file before this run)"
    return text


def _parse_utc(value) -> Optional[datetime]:
    """An ISO 8601 time (dateAdded, airDateUtc) as an aware UTC time (one
    without an offset is read as UTC), or None."""
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc)


def episode_code(e: "SonarrEpisode") -> str:
    return f"S{e.season:02d}E{e.episode:02d}"


PREVIEW_UNKNOWN = "Episode: couldn't check which episode this is."
PREVIEW_UNKNOWN_SCOPE = "Couldn't check which episode files this covers."


def _sibling_note(siblings: "list[SonarrEpisode]") -> str:
    """User text for the episodes a deleted file also held, or ''."""
    if not siblings:
        return ""
    codes = ", ".join(episode_code(e) for e in siblings)
    return f"This file also holds {codes}; all of them will be searched again."


class SonarrClient:
    def __init__(self, base_url: str, api_key: str, timeout: float = 10.0,
                 clock: Optional[Callable[[], datetime]] = None):
        self.base_url = base_url.rstrip("/")
        # "Now" for which episodes have aired.
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._client = httpx.AsyncClient(
            base_url=f"{self.base_url}/api/v3",
            headers={"X-Api-Key": api_key, "Accept": "application/json"},
            timeout=timeout,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def ping(self) -> str:
        """Return Sonarr's version string. Raises APIError on failure."""
        r = await execute(self._client, "GET", "/system/status", service=_SERVICE)
        return json_or_raise(r, service=_SERVICE, what="system status").get("version", "?")

    async def get_health(self) -> list[dict]:
        """GET /health: the warnings the app shows on its System page.
        Each item has source, type (ok, notice, warning, error), message and
        wikiUrl."""
        r = await execute(self._client, "GET", "/health", service=_SERVICE)
        return json_or_raise(r, service=_SERVICE, what="health", expect=list)

    async def get_disk_space(self) -> list[dict]:
        """GET /diskspace: path, label, freeSpace and totalSpace (bytes)."""
        r = await execute(self._client, "GET", "/diskspace", service=_SERVICE)
        return json_or_raise(r, service=_SERVICE, what="disk space", expect=list)

    async def get_series_by_tvdb(self, tvdb_id: int) -> Optional[SonarrSeries]:
        r = await execute(self._client, "GET", "/series", service=_SERVICE,
                          params={"tvdbId": tvdb_id})
        items = json_or_raise(r, service=_SERVICE, what="series lookup", expect=list)
        # Identity guard: same reasoning as radarr.get_movie_by_tmdb -- the
        # result feeds a delete workflow and Sonarr ignores unknown query
        # params, so scan for the requested ID instead of trusting items[0].
        s = next((it for it in items if it.get("tvdbId") == tvdb_id), None)
        if s is None:
            return None
        return SonarrSeries(id=s["id"], title=s.get("title", "?"))

    async def get_episodes(self, series_id: int, season: int) -> list[SonarrEpisode]:
        r = await execute(self._client, "GET", "/episode", service=_SERVICE,
                          params={"seriesId": series_id, "seasonNumber": season})
        out: list[SonarrEpisode] = []
        for e in json_or_raise(r, service=_SERVICE, what="episode list", expect=list):
            out.append(SonarrEpisode(
                id=e["id"],
                season=e.get("seasonNumber"),
                episode=e.get("episodeNumber"),
                title=e.get("title", "?"),
                has_file=bool(e.get("hasFile")),
                episode_file_id=e.get("episodeFileId") if e.get("hasFile") else None,
                monitored=bool(e.get("monitored")),
                air_date=_parse_utc(e.get("airDateUtc")),
            ))
        return out

    async def get_series_episodes(self, series_id: int) -> list[SonarrEpisode]:
        """GET /episode?seriesId=: every episode of a series, all seasons.
        A row that names another series is dropped, so a server that ignored
        the filter cannot hand back other shows' episodes."""
        r = await execute(self._client, "GET", "/episode", service=_SERVICE,
                          params={"seriesId": series_id})
        out: list[SonarrEpisode] = []
        for e in json_or_raise(r, service=_SERVICE, what="episode list", expect=list):
            if not isinstance(e, dict) or not isinstance(e.get("id"), int):
                continue
            if e.get("seriesId") not in (None, series_id):
                continue
            has_file = bool(e.get("hasFile"))
            out.append(SonarrEpisode(
                id=e["id"],
                season=e.get("seasonNumber"),
                episode=e.get("episodeNumber"),
                title=e.get("title", "?"),
                has_file=has_file,
                episode_file_id=e.get("episodeFileId") if has_file else None,
                monitored=bool(e.get("monitored")),
                air_date=_parse_utc(e.get("airDateUtc")),
            ))
        return out

    async def get_episode_file_dates(self, series_id: int
                                     ) -> list[Optional[datetime]]:
        """GET /episodefile?seriesId=: when each episode file of a series was
        added (UTC), one entry per file the server holds, None for a file
        whose dateAdded is missing or unreadable. A row that names another
        series is dropped."""
        r = await execute(self._client, "GET", "/episodefile",
                          service=_SERVICE, params={"seriesId": series_id})
        out: list[Optional[datetime]] = []
        for f in json_or_raise(r, service=_SERVICE, what="episode files",
                               expect=list):
            if not isinstance(f, dict):
                continue
            if f.get("seriesId") not in (None, series_id):
                continue
            out.append(_parse_utc(f.get("dateAdded")))
        return out

    async def delete_episode_file(self, episode_file_id: int,
                                  episode_id: int) -> DeleteOutcome:
        """Delete an episode's file and wait it out (see
        http_util.delete_file). The DELETE is resent only after a connect
        failure or a 429; delete_file sends none for a file it holds in
        _still_removing."""
        return await delete_file(
            self._client, f"/episodefile/{episode_file_id}", service=_SERVICE,
            has_file=lambda: self.episode_has_file(episode_id))

    async def trigger_episode_search(self, episode_ids: list[int]) -> None:
        await execute(self._client, "POST", "/command", service=_SERVICE,
                      json={"name": "EpisodeSearch", "episodeIds": episode_ids})


    async def _mark_grab_failed(self, episode_id: int, grab: dict) -> None:
        """Mark the grab failed (see http_util.mark_grab_failed), checked
        against the episode's history when the answer is lost."""
        async def landed() -> bool:
            records, _ = await self._episode_history(episode_id)
            return grab_marked_failed(records, grab)
        await mark_grab_failed(self._client, grab["id"], service=_SERVICE,
                               landed=landed)

    async def _episode_history(self, episode_id: int) -> "tuple[list[dict], Optional[dict]]":
        """Newest-first history for one episode and the grab behind the
        newest import. Pages until that grab is found: a churn-heavy episode
        (repeated imports/upgrades) can push it past the first
        _HISTORY_PAGE_SIZE records, and silently skipping the blocklist
        re-grabs the exact release Mark Failed was meant to bury."""
        grab = None
        records: list[dict] = []
        for page in range(1, _HISTORY_MAX_PAGES + 1):
            r = await execute(
                self._client, "GET", "/history", service=_SERVICE,
                params={"episodeId": episode_id, "page": page,
                        "pageSize": _HISTORY_PAGE_SIZE,
                        "sortKey": "date", "sortDirection": "descending"},
            )
            page_records = json_or_raise(r, service=_SERVICE, what="episode history").get("records") or []
            records.extend(page_records)
            grab = find_grab_for_import(records)
            if grab is not None or len(page_records) < _HISTORY_PAGE_SIZE:
                break
        return records, grab

    async def _episode_file(self, episode_file_id: int) -> dict:
        r = await execute(self._client, "GET", f"/episodefile/{episode_file_id}",
                          service=_SERVICE)
        return json_or_raise(r, service=_SERVICE, what="episode file")

    async def read_languages(self, episode_id: int, *,
                             with_original: bool = True) -> FileLanguages:
        """The audio and built-in subtitle languages of the episode's file now
        on disk (GET /episode/{id}, then the file's `mediaInfo` from
        GET /episodefile/{id}) and, when `with_original`, the show's original
        language (GET /series/{id}, `originalLanguage`; None when Sonarr's
        version does not send it or that read fails). Empty languages when
        there is no file; raises APIError when the episode or its file can't
        be read."""
        r = await execute(self._client, "GET", f"/episode/{episode_id}",
                          service=_SERVICE)
        episode = json_or_raise(r, service=_SERVICE, what="episode detail")
        file_id = episode.get("episodeFileId") if episode.get("hasFile") else None
        if not file_id:
            return FileLanguages()
        record = await self._episode_file(file_id)
        original = None
        series_id = episode.get("seriesId")
        if with_original and series_id:
            try:
                r = await execute(self._client, "GET", f"/series/{series_id}",
                                  service=_SERVICE)
                original = json_or_raise(
                    r, service=_SERVICE, what="series detail"
                ).get("originalLanguage")
            except APIError:
                logger.info("%s: couldn't read the show's original language",
                            _SERVICE, exc_info=True)
        return from_file_record(record, original)

    async def read_fingerprint(self, episode_id: int) -> ReleaseFingerprint:
        """Fingerprint of the episode's file now on disk (the poller reads it
        once a replacement lands). Empty when there is no file; raises
        APIError when Sonarr can't be read."""
        r = await execute(self._client, "GET", f"/episode/{episode_id}",
                          service=_SERVICE)
        episode = json_or_raise(r, service=_SERVICE, what="episode detail")
        file_id = episode.get("episodeFileId") if episode.get("hasFile") else None
        if not file_id:
            return ReleaseFingerprint()
        records, _ = await self._episode_history(episode_id)
        return build_fingerprint(await self._episode_file(file_id), records)

    @keeps_client_open
    async def _run_episode_workflow(
        self, *, series: SonarrSeries, match: SonarrEpisode, blocklist: bool,
        siblings: "Optional[list[SonarrEpisode]]" = None,
    ) -> FixResult:
        """Optional blocklist + delete + search workflow for an episode and any
        siblings that share its file.
        auto_fix_episode calls with blocklist=False; mark_failed_episode with
        blocklist=True. Status semantics match v0.11.3: ok if all steps
        succeed; partial if an early step succeeded but search failed;
        failed if nothing happened.
        """
        steps: list[str] = []
        # One file can hold several episodes; deleting it removes it for all,
        # so every one of them is searched and polled, not just the reported one.
        siblings = list(siblings or []) if (
            match.has_file and match.episode_file_id) else []
        episode_ids = [match.id] + [e.id for e in siblings]
        poll_info = {"series_id": series.id, "episode_id": match.id,
                     "episode_ids": episode_ids}

        # One history read serves both the before-fingerprint and the
        # blocklist. A failed read only fails a Mark Failed (below); an
        # Auto-fix or Redownload carries on with an empty fingerprint.
        records: Optional[list] = None
        grab = None
        history_exc: Optional[APIError] = None
        if blocklist or match.has_file:
            try:
                records, grab = await self._episode_history(match.id)
            except APIError as exc:
                history_exc = exc
                logger.warning("%s: couldn't read history before the fix: %s",
                               _SERVICE, exc.user_message)
        before = ReleaseFingerprint()
        if match.has_file and match.episode_file_id and records is not None:
            try:
                before = build_fingerprint(
                    await self._episode_file(match.episode_file_id), records)
            except Exception:
                logger.warning("%s: couldn't read the release fingerprint",
                               _SERVICE, exc_info=True)

        blocklisted = False
        if blocklist:
            try:
                if history_exc is not None:
                    raise history_exc
                if grab is not None:
                    await self._mark_grab_failed(match.id, grab)
                    steps.append("blocklist")
                    blocklisted = True
            except APIError as exc:
                return FixResult.failed(f"Couldn't blocklist release {user_friendly_message(exc)}")

        if match.has_file and match.episode_file_id:
            ended = record_delete(
                await self.delete_episode_file(match.episode_file_id, match.id),
                steps, blocklisted=blocklisted, poll_info=poll_info,
                before=before)
            if ended is not None:
                return ended

        try:
            await self.trigger_episode_search(episode_ids)
            steps.append("search")
        except APIError as exc:
            gone = (f" The deleted file also held "
                    f"{', '.join(episode_code(e) for e in siblings)}."
                    if siblings and "delete" in steps else "")
            return search_failed_result(exc, steps, poll_info=poll_info,
                                        before=before, extra=gone)

        also = (f" It also held {', '.join(episode_code(e) for e in siblings)},"
                " searched again too." if siblings else "")
        title = f' "{match.title}"' if match.title and match.title != "?" else ""
        which = f"'{series.title}' {episode_code(match)}{title}"
        deleted = "delete" in steps
        if blocklist:
            prefix = ("Blocklisted current release, " if blocklisted
                      else "Couldn't identify the release, so it wasn't blocklisted; ")
            did = (f"deleted {which} file" if deleted
                   else f"found no file of {which} to delete")
            message = f"{prefix}{did}, and triggered re-search.{also}"
        elif deleted:
            message = f"Deleted {which} file and triggered re-search.{also}"
        else:
            message = f"No file of {which} to delete; triggered re-search."
        return FixResult.success(message, steps_done=steps, poll_info=poll_info,
                                 before=before)

    async def _resolve_episode(
        self, tvdb_id: int, season: int, episode: int
    ) -> tuple[Optional[SonarrSeries], Optional[SonarrEpisode],
               list[SonarrEpisode], Optional[FixResult]]:
        """Common prelude for episode-level workflows: locate series + match.
        Returns (series, match, siblings, error_result): siblings are the
        other episodes of the season list that share match's file. Caller
        bails when error_result is not None."""
        try:
            series = await self.get_series_by_tvdb(tvdb_id)
        except APIError as exc:
            return None, None, [], FixResult.failed(f"Couldn't look up the series {user_friendly_message(exc)}")
        if series is None:
            return None, None, [], FixResult.failed("Series isn't in the download system.")
        try:
            episodes = await self.get_episodes(series.id, season)
        except APIError as exc:
            return series, None, [], FixResult.failed(
                f"Couldn't look up the episode {user_friendly_message(exc)}"
            )
        # Match on BOTH season and episode: if Sonarr ever ignores the
        # seasonNumber filter (or it serializes empty), an episode-only match
        # could pick the same episode number from a different season and feed
        # the wrong file to the delete workflow below.
        match = next(
            (e for e in episodes if e.season == season and e.episode == episode),
            None,
        )
        if match is None:
            return series, None, [], FixResult.failed(
                f"S{season:02d}E{episode:02d} not found in the download system."
            )
        siblings: list[SonarrEpisode] = []
        if match.has_file and match.episode_file_id:
            siblings = [e for e in episodes
                        if e.id != match.id and e.has_file
                        and e.episode_file_id == match.episode_file_id]
        return series, match, siblings, None

    async def describe_episode(self, tvdb_id: int, season: int,
                               episode: int) -> str:
        """Read-only: one line (plus a note when the file holds more
        episodes) saying which Sonarr episode a Fix on this number would
        hit, or why Sonarr can't say. Never raises."""
        try:
            _series, match, siblings, err = await self._resolve_episode(
                tvdb_id, season, episode)
        except Exception:
            logger.warning("%s: couldn't preview the episode", _SERVICE,
                           exc_info=True)
            return PREVIEW_UNKNOWN
        if err is not None:
            return f"Episode: {err.message}"
        title = f' "{match.title}"' if match.title and match.title != "?" else ""
        line = f"Episode: {episode_code(match)}{title}"
        note = _sibling_note(siblings)
        return f"{line}\n{note}" if note else line

    async def auto_fix_episode(
        self, tvdb_id: int, season: int, episode: int
    ) -> FixResult:
        """Delete current file (if any) and trigger a new search."""
        series, match, siblings, err = await self._resolve_episode(tvdb_id, season, episode)
        if err is not None:
            return err
        return await self._run_episode_workflow(
            series=series, match=match, blocklist=False, siblings=siblings)

    # NOTE: the old whole-season workflow (auto_fix_season / SeasonSearch /
    # season_files_present) was removed in 0.12.0 as dead code. The Admin's
    # whole-scope workflow is below (read_scope, _run_scope_workflow): it
    # writes one poll_info naming every episode it asks to search, and the
    # pending row keeps the run's season (0 for a whole show or the
    # Specials) in sonarr_season.

    async def mark_failed_episode(
        self, tvdb_id: int, season: int, episode: int
    ) -> FixResult:
        """Blocklist the grab that produced the on-disk file (the "grabbed"
        record sharing the newest import's downloadId), delete the file, and
        trigger a new search. Skips the blocklist if that grab can't be found.
        """
        series, match, siblings, err = await self._resolve_episode(tvdb_id, season, episode)
        if err is not None:
            return err
        return await self._run_episode_workflow(
            series=series, match=match, blocklist=True, siblings=siblings)

    # --- whole season / whole show (Admin Fix only) ---

    async def read_scope(
        self, tvdb_id: int, season: Optional[int]
    ) -> tuple[Optional[FixScope], Optional[FixResult]]:
        """The episodes of one season (season >= 1), of the Specials
        (season 0) or of every season from 1 up (season None): those with a
        file and a file id in `episodes`, the missing ones (monitored, aired,
        no file) in `missing`. Specials of a whole show are left out.
        Returns (scope, None), or (None, a failed FixResult saying why): the
        show or its episodes can't be read, or both lists are empty (no
        episode in scope, each one listed with a file but no file id, or no
        file to delete and no missing episode)."""
        try:
            series = await self.get_series_by_tvdb(tvdb_id)
        except APIError as exc:
            return None, FixResult.failed(
                f"Couldn't look up the series {user_friendly_message(exc)}")
        if series is None:
            return None, FixResult.failed("Series isn't in the download system.")
        try:
            if season is not None:
                found = await self.get_episodes(series.id, season)
            else:
                found = await self.get_series_episodes(series.id)
        except APIError as exc:
            return None, FixResult.failed(
                f"Couldn't look up the episodes {user_friendly_message(exc)}")
        in_scope = sorted(
            (e for e in found
             if e.season is not None
             and (e.season == season if season is not None
                  else e.season >= 1)),
            key=lambda e: (e.season, e.episode or 0))
        episodes = [e for e in in_scope if e.has_file and e.episode_file_id]
        now = self._clock()
        missing = [e for e in in_scope if e.is_missing(now)]
        if not episodes and not missing:
            where = ("the Specials" if season == 0
                     else _scope_name(season, "the show"))
            if any(not e.has_file for e in in_scope):
                return None, FixResult.failed(
                    f"No episode in {where} has a file to delete, and none "
                    "with no file has aired and is wanted yet, so there is "
                    "nothing to fix.")
            if in_scope:
                return None, FixResult.failed(
                    f"The download system lists a file for each episode in "
                    f"{where} but no file to delete, so there is nothing to "
                    "fix.")
            return None, FixResult.failed(
                f"The download system lists no episode in {where}, so there "
                "is nothing to fix.")
        return FixScope(series=series, season=season, episodes=episodes,
                        missing=missing), None

    async def describe_scope(self, tvdb_id: int, season: Optional[int]) -> str:
        """Read-only: the line the Fix menu shows for a whole season or show
        ("Season 2: 10 episode files"), or why Sonarr can't say. Never
        raises."""
        try:
            scope, err = await self.read_scope(tvdb_id, season)
        except Exception:
            logger.warning("%s: couldn't preview the scope", _SERVICE,
                           exc_info=True)
            return PREVIEW_UNKNOWN_SCOPE
        if err is not None:
            return err.message
        return scope.line

    async def auto_fix_scope(self, tvdb_id: int,
                             season: Optional[int]) -> FixResult:
        """Redownload every episode file of a season or a whole show."""
        scope, err = await self.read_scope(tvdb_id, season)
        if err is not None:
            return err
        return await self._run_scope_workflow(scope=scope, blocklist=False)

    async def mark_failed_scope(self, tvdb_id: int,
                                season: Optional[int]) -> FixResult:
        """Mark Failed on every episode file of a season or a whole show."""
        scope, err = await self.read_scope(tvdb_id, season)
        if err is not None:
            return err
        return await self._run_scope_workflow(scope=scope, blocklist=True)

    @keeps_client_open
    async def _run_scope_workflow(self, *, scope: FixScope,
                                  blocklist: bool) -> FixResult:
        """The episode workflow over many files: per distinct file, an
        optional blocklist of its grab (each distinct grab once, so a season
        pack is blocklisted once) and a delete (a file several episodes
        share is deleted once); then one search over every episode whose file
        went and every episode in `missing`, when any file went. A file that
        fails to blocklist or delete is left alone and the run carries on:
        the result is partial and says which episodes
        failed. Failed only when nothing ran. A search-only scope gets one
        search over its `missing` episodes, with no blocklist or delete. The
        before-fingerprint is left empty, so a whole-scope Fix is never
        judged a Repeat of one file."""
        series = scope.series
        if scope.search_only:
            return await self._search_scope(scope)
        by_file: dict[int, list[SonarrEpisode]] = {}
        for e in scope.episodes:
            by_file.setdefault(e.episode_file_id, []).append(e)
        steps: list[str] = []
        touched: list[SonarrEpisode] = []
        failed: list[SonarrEpisode] = []
        reasons: list[str] = []
        grabs: dict = {}        # grab key -> True when blocklisted, False when it failed
        blocklisted = 0
        unidentified = 0       # files deleted with no release found to blocklist
        still_removing = 0
        for group in by_file.values():
            anchor = group[0]
            grab = None
            if blocklist:
                try:
                    _records, grab = await self._episode_history(anchor.id)
                    if grab is not None:
                        key = grab.get("downloadId") or grab["id"]
                        if key not in grabs:
                            await self._mark_grab_failed(anchor.id, grab)
                            grabs[key] = True
                            blocklisted += 1
                        elif not grabs[key]:
                            raise _GrabFailed()
                except _GrabFailed:
                    failed.extend(group)
                    continue
                except APIError as exc:
                    if grab is not None:
                        grabs[grab.get("downloadId") or grab["id"]] = False
                    failed.extend(group)
                    reasons.append(f"couldn't blocklist {reason_text(exc)}")
                    continue
            outcome = await self.delete_episode_file(anchor.episode_file_id,
                                                     anchor.id)
            if outcome.status == "refused":
                failed.extend(group)
                reasons.append(f"couldn't delete a file "
                               f"{reason_text(outcome.error)}")
                continue
            if outcome.status == "still_deleting":
                still_removing += 1
                failed.extend(group)
                reasons.append(still_removing_text().rstrip("."))
                continue
            touched.extend(group)
            if blocklist and grab is None:
                unidentified += 1
        if blocklisted:
            steps.append("blocklist")
        if touched:
            steps.append("delete")
        if still_removing:
            steps.append("deleting")
        if not touched and not steps:
            return FixResult.failed(
                f"{_scope_failure(failed, reasons)} Nothing was changed.")
        searched = sorted(touched + scope.missing,
                          key=lambda e: (e.season, e.episode or 0))
        ids = [e.id for e in searched]
        poll_info = ({"series_id": series.id, "episode_id": ids[0],
                      "episode_ids": ids} if ids else None)
        if not touched:
            head = (f"Blocklisted {_plural(blocklisted, 'release')} but "
                    "couldn't delete any file. " if blocklisted else "")
            return FixResult.partial(head + _scope_failure(failed, reasons),
                                     steps_done=steps)
        did = f"deleted {_plural(len({e.episode_file_id for e in touched}), 'episode file')}"
        if blocklist:
            note = (f" (no release found for "
                    f"{_plural(unidentified, 'episode file')})"
                    if unidentified else "")
            if blocklisted:
                did = f"blocklisted {_plural(blocklisted, 'release')}{note}, {did}"
            elif False in grabs.values():
                did = f"nothing was blocklisted{note}, {did}"
            else:
                did = ("couldn't identify a release, so nothing was "
                       f"blocklisted; {did}")
        try:
            await self.trigger_episode_search(ids)
            steps.append("search")
        except APIError as exc:
            what = f"the search for {_searched_text(ids, scope.missing)}"
            message = f"'{series.title}' {scope.where}: {did}, but {search_failure(exc, what)}."
            if failed:
                message += f" {_scope_failure(failed, reasons)}"
            return FixResult.partial(message, steps_done=steps,
                                     poll_info=poll_info, search_failed=True)
        message = (f"'{series.title}' {scope.where}: {did}, and triggered "
                   f"re-search for {_searched_text(ids, scope.missing)}.")
        if failed:
            return FixResult.partial(
                f"{message} {_scope_failure(failed, reasons)}",
                steps_done=steps, poll_info=poll_info)
        return FixResult.success(message, steps_done=steps, poll_info=poll_info)

    async def _search_scope(self, scope: FixScope) -> FixResult:
        """The search-only run of a scope with no file to delete (`episodes`
        empty): one search over its `missing` episodes."""
        ids = [e.id for e in scope.missing]
        where = f"'{scope.series.title}' {scope.where}"
        try:
            await self.trigger_episode_search(ids)
        except APIError as exc:
            clause = search_failure(exc)
            return FixResult.failed(
                f"{where}: no episode has a file to delete, and {clause}. Nothing was "
                "deleted.")
        return FixResult.success(
            f"{where}: no episode had a file to delete, so nothing was deleted; "
            f"triggered a search for {_plural(len(ids), 'episode')}.",
            steps_done=["search"],
            poll_info={"series_id": scope.series.id, "episode_id": ids[0],
                       "episode_ids": ids})

    async def refresh_monitored_downloads(self) -> None:
        """Ask the arr to sync with its download clients NOW. The arrs only
        poll their clients on their own schedule, so queue records (and the
        import that ends them) can lag a minute-plus behind reality; firing
        this before reading the queue keeps the Progress cards honest."""
        await execute(self._client, "POST", "/command", service=_SERVICE,
                      json={"name": "RefreshMonitoredDownloads"})

    async def get_queue_records(self, series_id: int) -> list:
        """The series' raw queue records, with the series and the episode
        attached (includeSeries, includeEpisode) and the tracked download status and state fields the app reports."""
        r = await execute(self._client, "GET", "/queue/details",
                          service=_SERVICE,
                          params={"seriesId": series_id, "includeSeries": "true",
                                  "includeEpisode": "true"})
        return json_or_raise(r, service=_SERVICE, what="queue details",
                             expect=list) or []

    async def get_all_queue_records(self) -> list:
        """Every raw queue record of the app, with the same fields as
        `get_queue_records` (used to find a download whose title is not
        known)."""
        r = await execute(self._client, "GET", "/queue/details",
                          service=_SERVICE, params={"includeSeries": "true",
                                  "includeEpisode": "true"})
        return json_or_raise(r, service=_SERVICE, what="queue details",
                             expect=list) or []

    async def remove_queue_records(self, ids: list) -> None:
        """Remove queue records in one call: remove from the download client,
        blocklist the release, and let the app search again (skipRedownload
        off). One call covers every record a season pack spreads across."""
        await execute(self._client, "DELETE", "/queue/bulk",
                      service=_SERVICE,
                      params={"removeFromClient": "true", "blocklist": "true",
                              "skipRedownload": "false"},
                      json={"ids": list(ids)})

    async def get_manual_import(self, download_id: str) -> list:
        """The app's manual-import preview for one download: the files it
        found and what it would match them to (and why not, in `rejections`)."""
        r = await execute(self._client, "GET", "/manualimport",
                          service=_SERVICE,
                          params={"downloadId": download_id,
                                  "filterExistingFiles": "false"})
        return json_or_raise(r, service=_SERVICE, what="manual import preview",
                             expect=list) or []

    async def manual_import(self, files: list) -> None:
        """Send the manual import command for the given files (each with its
        path and match). The app moves them in as it does for any import."""
        await execute(self._client, "POST", "/command", service=_SERVICE,
                      json={"name": "ManualImport", "files": list(files),
                            "importMode": "auto"})

    async def get_queue_progress(self, series_id: int,
                                 episode_ids: "list[int] | None" = None):
        """Download progress for a series' queue records (optionally only
        the given episode ids), or None when nothing is queued."""
        r = await execute(self._client, "GET", "/queue/details",
                          service=_SERVICE, params={"seriesId": series_id})
        records = json_or_raise(r, service=_SERVICE, what="queue details",
                                expect=list)
        if episode_ids:
            wanted = set(episode_ids)
            filtered = [rec for rec in records or []
                        if isinstance(rec, dict)
                        and (rec.get("episodeId") in wanted
                             or any((e or {}).get("id") in wanted
                                    for e in rec.get("episodes") or []))]
            # Season packs and some indexer grabs carry no per-episode ids;
            # a strict filter would report "nothing downloading" while the
            # replacement is in fact in the queue. Fall back to just those
            # id-less records; a record naming other episodes never counts.
            if not filtered:
                filtered = [rec for rec in records or []
                            if isinstance(rec, dict)
                            and rec.get("episodeId") is None
                            and not rec.get("episodes")]
            records = filtered
        return parse_queue_records(records)

    async def episode_file_states(self, episode_ids: list[int]) -> list[tuple[str, bool]]:
        """(episode code, has a file) for each id. An episode Sonarr no
        longer knows (404) is left out."""
        out: list[tuple[str, bool]] = []
        for episode_id in episode_ids:
            try:
                r = await execute(self._client, "GET", f"/episode/{episode_id}",
                                  service=_SERVICE)
            except NotFoundAPIError:
                continue
            e = json_or_raise(r, service=_SERVICE, what="episode detail")
            code = f"S{e.get('seasonNumber') or 0:02d}E{e.get('episodeNumber') or 0:02d}"
            out.append((code, bool(e.get("hasFile"))))
        return out

    async def episode_new_file(
            self, episode_id: int
    ) -> "tuple[Optional[int], Optional[tuple[str, Optional[int]]]]":
        """(season number, (file name, size)) of the episode's file now on
        disk; the second is None when it has no file or no name. The name is the last part of the
        file's path (either slash), which is how Plex lists it too."""
        r = await execute(self._client, "GET", f"/episode/{episode_id}",
                          service=_SERVICE)
        episode = json_or_raise(r, service=_SERVICE, what="episode detail")
        season = episode.get("seasonNumber")
        file_id = episode.get("episodeFileId") if episode.get("hasFile") else None
        if not file_id:
            return season, None
        record = await self._episode_file(file_id)
        name = file_name_of(record)
        return season, (name, file_size_of(record)) if name else None

    async def episodes_new_files(
            self, series_id: int, episode_ids: list[int]
    ) -> "dict[int, tuple[Optional[int], Optional[tuple[str, Optional[int]]]]]":
        """For each of `episode_ids`, the (season, (name, size)) that
        episode_new_file gives, from two reads of the whole series (GET
        /episode?seriesId= and GET /episodefile?seriesId=) instead of two per
        episode. One with no file, or whose file has no name, is (season,
        None). An episode Sonarr no longer lists, and an episode whose file
        row is missing, give a value ((None, None) and (season, None)) where
        episode_new_file would raise NotFoundAPIError on its 404."""
        episodes = {e.id: e for e in await self.get_series_episodes(series_id)}
        r = await execute(self._client, "GET", "/episodefile",
                          service=_SERVICE, params={"seriesId": series_id})
        files = {}
        for f in json_or_raise(r, service=_SERVICE, what="episode files",
                               expect=list):
            if (isinstance(f, dict) and isinstance(f.get("id"), int)
                    and f.get("seriesId") in (None, series_id)):
                files[f["id"]] = f
        out: dict = {}
        for episode_id in episode_ids:
            episode = episodes.get(episode_id)
            if episode is None:
                out[episode_id] = (None, None)
                continue
            record = files.get(episode.episode_file_id)
            name = file_name_of(record) if record else None
            out[episode_id] = (episode.season,
                               (name, file_size_of(record)) if name else None)
        return out

    async def episode_has_file(self, episode_id: int) -> bool:
        r = await execute(self._client, "GET", f"/episode/{episode_id}",
                          service=_SERVICE)
        return bool(json_or_raise(r, service=_SERVICE, what="episode detail").get("hasFile"))


    async def get_history_imports_since(self, since: str) -> list[dict]:
        """GET /history/since: imports (`downloadFolderImported`) recorded
        after the ISO time `since`. Each record has id, date, seriesId,
        episodeId and (asked for here) the episode."""
        r = await execute(self._client, "GET", "/history/since",
                          service=_SERVICE,
                          params={"date": since,
                                  "eventType": "downloadFolderImported",
                                  "includeEpisode": "true"})
        return json_or_raise(r, service=_SERVICE, what="history since",
                             expect=list)

    async def get_import_records(self, episode_id: int,
                                 stop=None) -> list[dict]:
        """GET /history for one episode: its `downloadFolderImported` and
        `episodeFileDeleted` records (each with id and date), newest first.
        Only records whose episodeId is this episode are kept (Sonarr
        ignores a filter it does not know and then returns library-wide
        history). Pages up to _IMPORT_HISTORY_MAX_PAGES x _HISTORY_PAGE_SIZE
        records deep, and stops early once `stop(record)` is true for a kept
        record, so the poller reads only as far as the record it needs."""
        out: list[dict] = []
        for page in range(1, _IMPORT_HISTORY_MAX_PAGES + 1):
            r = await execute(
                self._client, "GET", "/history", service=_SERVICE,
                params={"episodeId": episode_id, "page": page,
                        "pageSize": _HISTORY_PAGE_SIZE,
                        "sortKey": "date", "sortDirection": "descending"})
            records = json_or_raise(
                r, service=_SERVICE, what="episode history").get("records") or []
            kept = [x for x in records if isinstance(x, dict)
                    and x.get("episodeId") == episode_id
                    and x.get("eventType") in _IMPORT_EVENTS]
            out.extend(kept)
            if len(records) < _HISTORY_PAGE_SIZE:
                break
            if stop is not None and any(stop(x) for x in kept):
                break
        return out

    async def get_series_ids(self, series_id: int) -> Optional[dict]:
        """GET /series/{id}: {tmdb_id, tvdb_id, title} for a series id, or
        None when Sonarr has no such series."""
        try:
            r = await execute(self._client, "GET", f"/series/{series_id}",
                              service=_SERVICE)
        except APIError as exc:
            if exc.status_code == 404:
                return None
            raise
        d = json_or_raise(r, service=_SERVICE, what="series detail")
        return {"tmdb_id": d.get("tmdbId") or 0,
                "tvdb_id": d.get("tvdbId") or 0,
                "title": d.get("title") or "?"}

    async def get_episode_numbers(self, episode_id: int) -> Optional[tuple]:
        """GET /episode/{id}: (season, episode) numbers."""
        r = await execute(self._client, "GET", f"/episode/{episode_id}",
                          service=_SERVICE)
        d = json_or_raise(r, service=_SERVICE, what="episode detail")
        if d.get("seasonNumber") is None or d.get("episodeNumber") is None:
            return None
        return d["seasonNumber"], d["episodeNumber"]

    async def get_calendar(self, start: str, end: str) -> list[dict]:
        """GET /calendar: episodes airing from `start` to `end` (dates,
        YYYY-MM-DD), each with its series (`includeSeries`)."""
        r = await execute(self._client, "GET", "/calendar",
                          service=_SERVICE,
                          params={"start": start, "end": end,
                                  "includeSeries": "true"})
        return json_or_raise(r, service=_SERVICE, what="calendar",
                             expect=list)
