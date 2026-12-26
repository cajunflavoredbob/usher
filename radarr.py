"""Async Radarr v3 API client (just the bits we need for auto-fix)."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

import httpx

import http_util
from fix_result import (FixResult, file_name_of, file_size_of, ReleaseFingerprint, build_fingerprint,
                        find_grab_for_import, grab_marked_failed,
                        parse_queue_records, still_removing_text)
from media_languages import FileLanguages, from_file_record
from http_util import (AmbiguousWriteError, APIError, DeleteOutcome,
                       TransientAPIError, delete_file, execute, json_or_raise,
                       user_friendly_message)

logger = logging.getLogger("usher." + __name__)

_SERVICE = "Radarr"

PREVIEW_UNKNOWN_MOVIE = "Movie: couldn't check which movie this is."


@dataclass
class RadarrMovie:
    id: int
    title: str
    has_file: bool
    movie_file_id: Optional[int]
    file: Optional[dict] = None   # the movie's file record, as Radarr sent it


class RadarrClient:
    def __init__(self, base_url: str, api_key: str, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=f"{self.base_url}/api/v3",
            headers={"X-Api-Key": api_key, "Accept": "application/json"},
            timeout=timeout,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def ping(self) -> str:
        """Return Radarr's version string. Raises APIError on failure."""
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

    async def get_movie_by_tmdb(self, tmdb_id: int) -> Optional[RadarrMovie]:
        """Find a movie in Radarr's library by TMDb ID. None if not present."""
        r = await execute(self._client, "GET", "/movie", service=_SERVICE,
                          params={"tmdbId": tmdb_id})
        items = json_or_raise(r, service=_SERVICE, what="movie lookup", expect=list)
        # Identity guard: this result feeds a blocklist+delete workflow, and
        # Radarr silently ignores query params it doesn't recognize (the
        # /history movieId bug all over again). Never trust items[0] -- scan
        # for the requested ID so an unfiltered response can't select an
        # arbitrary movie for deletion.
        m = next((it for it in items if it.get("tmdbId") == tmdb_id), None)
        if m is None:
            return None
        mf = m.get("movieFile") or {}
        return RadarrMovie(
            id=m["id"],
            title=m.get("title", "?"),
            has_file=bool(m.get("hasFile")),
            movie_file_id=mf.get("id"),
            file=mf or None,
        )

    async def delete_movie_file(self, movie_file_id: int,
                                movie_id: int) -> DeleteOutcome:
        """Delete the movie's file, sent once and waited out (see
        http_util.delete_file)."""
        return await delete_file(
            self._client, f"/moviefile/{movie_file_id}", service=_SERVICE,
            has_file=lambda: self.movie_has_file(movie_id))

    async def trigger_search(self, movie_id: int) -> None:
        await execute(self._client, "POST", "/command", service=_SERVICE,
                      json={"name": "MoviesSearch", "movieIds": [movie_id]})

    async def refresh_monitored_downloads(self) -> None:
        """Ask the arr to sync with its download clients NOW. The arrs only
        poll their clients on their own schedule, so queue records (and the
        final import step) can lag a minute-plus behind reality; firing
        this before reading the queue keeps the Progress cards honest."""
        await execute(self._client, "POST", "/command", service=_SERVICE,
                      json={"name": "RefreshMonitoredDownloads"})

    async def get_queue_records(self, movie_id: int) -> list:
        """The movie's raw queue records, with the movie attached and the
        tracked download status and state fields the app reports."""
        r = await execute(self._client, "GET", "/queue/details",
                          service=_SERVICE,
                          params={"movieId": movie_id, "includeMovie": "true"})
        return json_or_raise(r, service=_SERVICE, what="queue details",
                             expect=list) or []

    async def get_all_queue_records(self) -> list:
        """Every raw queue record of the app, with the same fields as
        `get_queue_records` (used to find a download whose title is not
        known)."""
        r = await execute(self._client, "GET", "/queue/details",
                          service=_SERVICE, params={"includeMovie": "true"})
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

    async def get_queue_progress(self, movie_id: int):
        """Download progress for a movie's queue records, or None when the
        queue holds nothing for it."""
        r = await execute(self._client, "GET", "/queue/details",
                          service=_SERVICE, params={"movieId": movie_id})
        records = json_or_raise(r, service=_SERVICE, what="queue details",
                                expect=list)
        return parse_queue_records(records)

    async def movie_has_file(self, movie_id: int) -> bool:
        r = await execute(self._client, "GET", f"/movie/{movie_id}",
                          service=_SERVICE)
        return bool(json_or_raise(r, service=_SERVICE, what="movie detail").get("hasFile"))

    async def movie_new_file(
            self, movie_id: int) -> "Optional[tuple[str, Optional[int]]]":
        """The (file name, size) of the movie's file now on disk, None when
        it has none (the last part of its path, which is how Plex lists it too)."""
        r = await execute(self._client, "GET", f"/movie/{movie_id}",
                          service=_SERVICE)
        movie = json_or_raise(r, service=_SERVICE, what="movie detail")
        mf = movie.get("movieFile")
        name = file_name_of(mf)
        return (name, file_size_of(mf)) if name else None

    async def read_languages(self, movie_id: int) -> FileLanguages:
        """The audio and built-in subtitle languages of the movie's file now
        on disk and the movie's original language (GET /movie/{id}: the file's
        `movieFile.mediaInfo` and the movie's `originalLanguage`). Empty
        languages when there is no file; raises APIError when Radarr can't be
        read."""
        r = await execute(self._client, "GET", f"/movie/{movie_id}",
                          service=_SERVICE)
        movie = json_or_raise(r, service=_SERVICE, what="movie detail")
        return from_file_record(movie.get("movieFile"),
                                movie.get("originalLanguage"))

    async def _mark_grab_failed(self, movie_id: int, grab: dict) -> None:
        """POST /history/failed for the grab. When its answer is lost, the
        movie's history is read again: raises the error unless it shows the
        grab marked failed."""
        try:
            await execute(self._client, "POST", f"/history/failed/{grab['id']}",
                          service=_SERVICE)
        except (AmbiguousWriteError, TransientAPIError) as exc:
            try:
                landed = grab_marked_failed(
                    await self._movie_history(movie_id), grab)
            except APIError as recheck_exc:
                logger.warning("%s: blocklist answer lost (%s) and the re-check "
                               "failed too (%s)", _SERVICE, exc.user_message,
                               recheck_exc.user_message)
                landed = False
            if not landed:
                raise

    async def _movie_history(self, movie_id: int) -> list:
        # /history/movie is the per-movie endpoint (bare array, newest
        # first). The paginated /history endpoint has no singular
        # `movieId` filter -- Radarr silently ignores unknown params,
        # which made this query return library-wide history and could
        # blocklist a different movie's grab.
        r = await execute(
            self._client, "GET", "/history/movie", service=_SERVICE,
            params={"movieId": movie_id},
        )
        return json_or_raise(r, service=_SERVICE, what="movie history", expect=list) or []

    async def read_fingerprint(self, movie_id: int) -> ReleaseFingerprint:
        """Fingerprint of the movie's file now on disk (the poller reads it
        once a replacement lands). Empty when there is no file; raises
        APIError when Radarr can't be read."""
        r = await execute(self._client, "GET", f"/movie/{movie_id}",
                          service=_SERVICE)
        movie = json_or_raise(r, service=_SERVICE, what="movie detail")
        mf = movie.get("movieFile")
        if not isinstance(mf, dict) or not mf:
            return ReleaseFingerprint()
        return build_fingerprint(mf, await self._movie_history(movie_id))

    async def _run_movie_workflow(
        self, *, movie: RadarrMovie, blocklist: bool,
    ) -> FixResult:
        """Optional blocklist + delete + search workflow for a single movie.
        auto_fix calls with blocklist=False; mark_failed with blocklist=True.
        Status semantics match v0.11.3: ok if all steps succeed; partial if
        an early step succeeded but a later one failed (search is what makes
        the poller worth running); failed if nothing happened.
        """
        steps: list[str] = []
        poll_info = {"movie_id": movie.id}

        # One history read serves both the before-fingerprint and the
        # blocklist. A failed read only fails a Mark Failed (below); an
        # Auto-fix or Redownload carries on with an empty fingerprint.
        records: Optional[list] = None
        history_exc: Optional[APIError] = None
        if blocklist or movie.has_file:
            try:
                records = await self._movie_history(movie.id)
            except APIError as exc:
                history_exc = exc
                logger.warning("%s: couldn't read history before the fix: %s",
                               _SERVICE, exc.user_message)
        before = ReleaseFingerprint()
        if movie.has_file and records is not None:
            try:
                before = build_fingerprint(movie.file, records)
            except Exception:
                logger.warning("%s: couldn't build the release fingerprint",
                               _SERVICE, exc_info=True)

        blocklisted = False
        if blocklist:
            try:
                if history_exc is not None:
                    raise history_exc
                grab = find_grab_for_import(records or [])
                if grab is not None:
                    await self._mark_grab_failed(movie.id, grab)
                    steps.append("blocklist")
                    blocklisted = True
            except APIError as exc:
                return FixResult.failed(f"Couldn't blocklist release {user_friendly_message(exc)}")

        if movie.has_file and movie.movie_file_id:
            outcome = await self.delete_movie_file(movie.movie_file_id, movie.id)
            if outcome.status == "refused":
                reason = user_friendly_message(outcome.error)
                if not blocklisted:
                    return FixResult.failed(
                        f"Couldn't delete the file {reason}. Nothing was changed.")
                return FixResult.partial(
                    f"Blocklisted release but couldn't delete file {reason}",
                    steps_done=steps, poll_info=poll_info, before=before,
                )
            if outcome.status == "still_deleting":
                steps.append("deleting")
                text = still_removing_text(http_util.DELETE_WAIT_S)
                return FixResult.partial(
                    f"Blocklisted release but {text}" if blocklisted
                    else text[0].upper() + text[1:],
                    steps_done=steps, poll_info=poll_info, before=before,
                )
            steps.append("delete")

        try:
            await self.trigger_search(movie.id)
            steps.append("search")
        except APIError as exc:
            return FixResult.partial(
                f"Cleaned up but couldn't trigger search {user_friendly_message(exc)}",
                steps_done=steps, poll_info=poll_info, before=before,
            )

        deleted = "delete" in steps
        if blocklist:
            prefix = ("Blocklisted current release, " if blocklisted
                      else "Couldn't identify the release, so it wasn't blocklisted; ")
            did = (f"deleted '{movie.title}' file" if deleted
                   else f"found no file of '{movie.title}' to delete")
            message = f"{prefix}{did}, and triggered re-search."
        elif deleted:
            message = f"Deleted file and triggered re-search for '{movie.title}'."
        else:
            message = f"No file to delete; triggered re-search for '{movie.title}'."
        return FixResult.success(message, steps_done=steps, poll_info=poll_info,
                                 before=before)

    async def auto_fix(self, tmdb_id: int) -> FixResult:
        """Delete current file (if any) and trigger search."""
        try:
            movie = await self.get_movie_by_tmdb(tmdb_id)
        except APIError as exc:
            return FixResult.failed(f"Couldn't look up the movie {user_friendly_message(exc)}")
        if movie is None:
            return FixResult.failed("Movie isn't in the download system (not monitored).")
        return await self._run_movie_workflow(movie=movie, blocklist=False)

    async def mark_failed(self, tmdb_id: int) -> FixResult:
        """Blocklist the grab that produced the on-disk file (the "grabbed"
        record sharing the newest import's downloadId), delete the file, and
        trigger a new search. Skips the blocklist if that grab can't be found.
        """
        try:
            movie = await self.get_movie_by_tmdb(tmdb_id)
        except APIError as exc:
            return FixResult.failed(f"Couldn't look up the movie {user_friendly_message(exc)}")
        if movie is None:
            return FixResult.failed("Movie isn't in the download system (not monitored).")
        return await self._run_movie_workflow(movie=movie, blocklist=True)

    async def get_history_imports_since(self, since: str) -> list[dict]:
        """GET /history/since: imports (`downloadFolderImported`) recorded
        after the ISO time `since`. Each record has id, date, movieId and
        (asked for here) the movie."""
        r = await execute(self._client, "GET", "/history/since",
                          service=_SERVICE,
                          params={"date": since,
                                  "eventType": "downloadFolderImported",
                                  "includeMovie": "true"})
        return json_or_raise(r, service=_SERVICE, what="history since",
                             expect=list)

    async def get_import_records(self, movie_id: int,
                                 stop=None) -> list[dict]:
        """GET /history/movie: the movie's `downloadFolderImported` and
        `movieFileDeleted` records (each with id and date), newest first.
        Only records whose movieId is this movie are kept. The endpoint
        returns the whole history in one reply, so `stop` (used by the
        Sonarr client to stop paging) is accepted and ignored."""
        return [x for x in await self._movie_history(movie_id)
                if isinstance(x, dict) and x.get("movieId") == movie_id
                and x.get("eventType") in (
                    "downloadFolderImported", "movieFileDeleted")]

    async def get_calendar(self, start: str, end: str) -> list[dict]:
        """GET /calendar: movies with an `inCinemas`, `digitalRelease` or
        `physicalRelease` date from `start` to `end` (YYYY-MM-DD)."""
        r = await execute(self._client, "GET", "/calendar",
                          service=_SERVICE,
                          params={"start": start, "end": end})
        return json_or_raise(r, service=_SERVICE, what="calendar",
                             expect=list)
