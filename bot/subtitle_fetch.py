"""The Subtitle fetch: Usher asks Bazarr ahead of time for the subtitle
languages Linked users chose, on every Tracked title.

One job, every 6 hours (plus a pass shortly after start), scheduled only while
Bazarr is set up (see sync_subtitle_fetch_job; a settings change adds or
removes it). With "Fetch subtitles for tracked titles" off the job still runs
the language pass of bot.title_languages but starts no search.

A pass:
1. Reads each Linked user's Subtitle languages (their own picks, or the Admin's Default for users until they tap a language or None on their card). With none, it makes no call.
2. Builds the Tracked titles: Requests by the user in Seerr (any status),
   Follows that are not removed, and Subscriptions, whatever the notice
   settings. Per title it keeps the union of the languages wanted by every
   user tracking it.
3. Visits titles with a recent new-content record first, then the rest. A
   title is resolved to its Radarr movie or Sonarr series; one that is not
   there, or that Bazarr does not know, is skipped. A title with no Bazarr
   language profile is skipped and counted. A title gets a profile only through bot.title_languages.
4. For each movie, and each episode with a file, a wanted language is missing
   when it is neither a separate (not forced) subtitle nor a built-in one
   (Bazarr lists both) and is not covered by the title's profile (Bazarr's
   own searches cover profile languages; a profile item that is forced-only
   or tied to an audio condition does not cover its language). One search is started per missing
   language, at most the per-pass cap in all.
5. Bazarr's one-language search runs for unmonitored movies and episodes too
   (its source applies no monitored check there), so unmonitored items are
   not skipped.

Attempts per (movie or episode, language) are stored: after the first search
the next waits 1 day, then 3 days, then 7 days, then none. A language that is
now present, or in the title's profile, or no longer wanted, has its row
cleared when the title is visited and reaches the language check (found,
known to Bazarr, with a profile; an episode with a file that Bazarr lists);
a new file id starts the count again. A row names
what was asked of Bazarr for a file, not who wanted it, so an Unlink leaves no
user data in it.

A search Bazarr refuses with a 4xx other than 401, 403, 408 or 429 is
recorded like any other attempt, so it backs off and counts toward the cap.

Every call in a pass has a time limit, and the whole pass has one. Bazarr not
answering (a timeout, a connection or server error, a rejected key) ends the
pass with one warning; the next pass starts normally. A failure reading one
title from Radarr or Sonarr skips that title (one episode's failed search
skips only that episode); a failed Seerr Requests read skips that user's
Requests; five titles in a row failing ends the pass. A settings save that
replaces the clients ends the pass quietly."""
from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass
from typing import Optional

from bazarr import TitleNotSearchableError
from bot.title_languages import default_language, run_title_language_pass
from const import CALL_DEADLINE_S, PASS_DEADLINE_S
from http_util import AmbiguousWriteError, APIError, TransientAPIError

logger = logging.getLogger("usher")

SUBTITLE_FETCH_INTERVAL_S = 6 * 3600
SUBTITLE_FETCH_FIRST_DELAY_S = 180
JOB_NAME = "subtitle_fetch"

# Wait after the 1st, 2nd and 3rd search of one file and language; after the
# 4th there is no retry.
RETRY_AFTER_S = (1 * 86400, 3 * 86400, 7 * 86400)
EPISODE_BATCH = 50
REQUEST_PAGE = 100
REQUEST_MAX_PAGES = 20
NEW_CONTENT_READ = 500
TITLE_FAILURES_MAX = 5


def _flag(value) -> bool:
    """A Bazarr profile item flag: the strings "True" and "False" (any case),
    or a real boolean; a missing key is False."""
    return value is True or (isinstance(value, str)
                             and value.strip().lower() == "true")


class _BazarrDown(Exception):
    """Bazarr did not answer in a usable way. `maybe_sent` is True for a write
    whose outcome is unknown. A connect failure or a 429 is not that: the
    request did not go."""
    def __init__(self, maybe_sent: bool = False):
        super().__init__("no answer")
        self.maybe_sent = maybe_sent


class _PassEnd(Exception):
    """The pass stops here (the per-pass cap was reached)."""


class _ClientsSwapped(Exception):
    """A settings save replaced the clients this pass holds (the old ones are
    closed soon after), so the pass stops; the next one uses the new ones."""


class _EpisodesFailed(Exception):
    """Some episodes of a show could not be searched; the rest were."""


_STOPS = (_BazarrDown, _PassEnd, _ClientsSwapped)


@dataclass
class PassResult:
    searches: int = 0
    titles: int = 0
    no_profile: int = 0
    unknown_to_bazarr: int = 0
    failed_titles: int = 0
    capped: bool = False
    bazarr_down: bool = False


async def _other(coro):
    """A Radarr, Sonarr or Seerr call under the time limit."""
    return await asyncio.wait_for(coro, CALL_DEADLINE_S)


async def _bz(coro, *, write: bool = False,
              deadline: Optional[float] = None):
    """A Bazarr call under the time limit (`deadline` seconds, CALL_DEADLINE_S
    unless a caller needs longer). Anything that says Bazarr is down or
    unusable becomes _BazarrDown; other errors pass through."""
    try:
        return await asyncio.wait_for(
            coro, CALL_DEADLINE_S if deadline is None else deadline)
    except asyncio.TimeoutError as exc:
        raise _BazarrDown(maybe_sent=write) from exc
    except AmbiguousWriteError as exc:
        raise _BazarrDown(maybe_sent=True) from exc
    except TransientAPIError as exc:
        # A write may have landed only when the error came after the send: a
        # status that is not 429 (a 5xx or 408). For a write (never retried
        # after the send), a status-less error is a connect failure, and a 429
        # means the request was not taken.
        sent = exc.status_code is not None and exc.status_code != 429
        raise _BazarrDown(maybe_sent=write and sent) from exc
    except APIError as exc:
        if exc.status_code in (401, 403):
            raise _BazarrDown() from exc
        raise


def _due(attempt: Optional[tuple], file_id: int, now: float) -> bool:
    """True when a language may be searched now. attempt is (file_id, tries,
    last_tried) or None."""
    if attempt is None or attempt[0] != file_id:
        return True
    _, tries, last = attempt
    if tries > len(RETRY_AFTER_S):
        return False
    elapsed = now - last
    if elapsed < 0:  # the clock moved back: do not wait for it to catch up
        return True
    return elapsed >= RETRY_AFTER_S[max(tries, 1) - 1]


class _Pass:
    def __init__(self, app, bazarr, store, cap: int, now: float):
        bd = app.bot_data
        self.bazarr = bazarr
        self.store = store
        self.cap = cap
        self.now = now
        self.radarr = bd.get("radarr")
        self.sonarr = bd.get("sonarr")
        self.seerr = bd.get("seerr")
        self._bot_data = bd
        self.result = PassResult()
        self._profiles: Optional[dict[int, set[str]]] = None
        # Item ids this pass found in the library, per kind, and how many
        # tracked titles it could not list the items of.
        self.seen: dict[str, set[int]] = {"movie": set(), "episode": set()}
        self.unlisted = 0

    def clients_swapped(self) -> bool:
        """True when bot_data no longer holds the clients this pass holds."""
        bd = self._bot_data
        return (bd.get("bazarr") is not self.bazarr
                or bd.get("radarr") is not self.radarr
                or bd.get("sonarr") is not self.sonarr
                or bd.get("seerr") is not self.seerr)

    async def profile_languages(self, profile_id: int) -> Optional[set[str]]:
        """The languages one Bazarr language profile covers (lower case), or
        None when Bazarr's profile list has no such profile. A profile item
        covers its language unless it is forced-only or tied to an audio
        condition (its forced, audio_exclude or audio_only_include flag is
        "True"); a hearing-impaired item still covers it."""
        if self._profiles is None:
            profiles: dict[int, set[str]] = {}
            for p in await _bz(self.bazarr.get_language_profiles()):
                if not isinstance(p, dict) or not isinstance(
                        p.get("profileId"), int):
                    continue
                items = p.get("items")
                profiles[p["profileId"]] = {
                    str(i["language"]).lower()
                    for i in (items if isinstance(items, list) else [])
                    if isinstance(i, dict) and i.get("language")
                    and not any(_flag(i.get(k)) for k in (
                        "forced", "audio_exclude", "audio_only_include"))}
            self._profiles = profiles
        return self._profiles.get(profile_id)

    async def search_missing(self, kind: str, item_id: int, file_id: int,
                             wanted: set[str], subtitles: list,
                             profile_langs: set[str], attempts: dict,
                             start) -> bool:
        """Start a search for each wanted language that is missing and due.
        Returns False when the title cannot be searched (no profile, or
        unknown to Bazarr), so the caller stops with it. First deletes the
        item's attempt rows for languages that are present, in the profile or
        no longer wanted."""
        present = {s.code2.lower() for s in subtitles if not s.forced}
        await self.clear_stale(kind, item_id, wanted, present | profile_langs,
                               attempts)
        for lang in sorted(wanted):
            low = lang.lower()
            if low in present or low in profile_langs:
                continue
            if not _due(attempts.get((item_id, lang)), file_id, self.now):
                continue
            if self.result.searches >= self.cap:
                self.result.capped = True
                raise _PassEnd()
            try:
                await _bz(start(lang), write=True)
            except TitleNotSearchableError as exc:
                self._not_searchable(exc.reason)
                return False
            except _BazarrDown as exc:
                if exc.maybe_sent:
                    await self.store.record_subtitle_attempt(
                        kind, item_id, lang, file_id, int(self.now))
                    self.result.searches += 1
                raise
            except APIError as exc:
                # A 4xx other than 401, 403, 408 or 429 (_BazarrDown above)
                # refuses this search: record it like any other attempt.
                if exc.status_code is None or not 400 <= exc.status_code < 500:
                    raise
                logger.warning("Subtitle fetch: Bazarr refused a search "
                               "(HTTP %d)", exc.status_code)
            await self.store.record_subtitle_attempt(
                kind, item_id, lang, file_id, int(self.now))
            self.result.searches += 1
        return True

    async def clear_stale(self, kind: str, item_id: int, wanted: set[str],
                          covered: set[str], attempts: dict) -> None:
        """Delete the item's attempt rows whose language is covered (lower
        case: present or in the profile) or no longer wanted, and drop them
        from `attempts`."""
        stale = [lang for (iid, lang) in attempts
                 if iid == item_id
                 and (lang not in wanted or lang.lower() in covered)]
        if stale:
            await self.store.clear_subtitle_attempts(kind, item_id, stale)
            for lang in stale:
                del attempts[(item_id, lang)]

    def _not_searchable(self, reason: str) -> None:
        if reason == TitleNotSearchableError.UNKNOWN:
            self.result.unknown_to_bazarr += 1
        else:
            self.result.no_profile += 1

    async def movie(self, tmdb_id: int, wanted: set[str]) -> None:
        if self.radarr is None:
            self.unlisted += 1
            return
        movie = await _other(self.radarr.get_movie_by_tmdb(tmdb_id))
        if movie is None or not movie.has_file:
            return
        self.seen["movie"].add(movie.id)
        rows = await _bz(self.bazarr.get_movie_subtitles([movie.id]))
        if not rows:
            self.result.unknown_to_bazarr += 1
            return
        row = rows[0]
        if row.profile_id is None:
            self.result.no_profile += 1
            return
        profile_langs = await self.profile_languages(row.profile_id)
        if profile_langs is None:
            self.result.no_profile += 1
            return
        file_id = movie.movie_file_id or 0
        attempts = await self.store.get_subtitle_attempts("movie", [movie.id])
        await self.search_missing(
            "movie", movie.id, file_id, wanted, row.subtitles, profile_langs,
            attempts, lambda lang: self.bazarr.start_movie_search(
                movie.id, lang, row.profile_id))

    async def show(self, tmdb_id: int, wanted: set[str], tvdb_hint: int,
                   new_numbers: set) -> None:
        if self.sonarr is None:
            self.unlisted += 1
            return
        tvdb = tvdb_hint
        if not tvdb and self.seerr is not None:
            tvdb = (await _other(self.seerr.get_tv_seasons(tmdb_id)))[1]
        if not tvdb:
            self.unlisted += 1
            return
        series = await _other(self.sonarr.get_series_by_tvdb(tvdb))
        if series is None:
            return
        known, profile_id = await _bz(self.bazarr.get_series_profile(series.id))
        if not known:
            self.result.unknown_to_bazarr += 1
            self.unlisted += 1
            return
        if profile_id is None:
            self.result.no_profile += 1
            self.unlisted += 1
            return
        profile_langs = await self.profile_languages(profile_id)
        if profile_langs is None:
            self.result.no_profile += 1
            self.unlisted += 1
            return
        episodes = [e for e in await _other(
            self.sonarr.get_series_episodes(series.id)) if e.has_file]
        self.seen["episode"].update(e.id for e in episodes)
        if not any(w.lower() not in profile_langs for w in wanted):
            # Nothing to search; only stale attempt rows are cleaned up.
            ids = [e.id for e in episodes]
            for i in range(0, len(ids), EPISODE_BATCH):
                chunk = ids[i:i + EPISODE_BATCH]
                attempts = await self.store.get_subtitle_attempts(
                    "episode", chunk)
                for item_id in chunk:
                    await self.clear_stale("episode", item_id, wanted,
                                           profile_langs, attempts)
            return
        episodes.sort(key=lambda e: (
            (e.season, e.episode) not in new_numbers,
            -(e.season or 0), -(e.episode or 0)))
        failed = 0
        for i in range(0, len(episodes), EPISODE_BATCH):
            batch = episodes[i:i + EPISODE_BATCH]
            ids = [e.id for e in batch]
            by_id = {r.item_id: r for r in await _bz(
                self.bazarr.get_episode_subtitles(ids))}
            attempts = await self.store.get_subtitle_attempts("episode", ids)
            for e in batch:
                row = by_id.get(e.id)
                if row is None:
                    continue
                try:
                    ok = await self.search_missing(
                        "episode", e.id, e.episode_file_id or 0, wanted,
                        row.subtitles, profile_langs, attempts,
                        lambda lang, e=e: self.bazarr.start_episode_search(
                            series.id, e.id, lang, profile_id))
                except _STOPS:
                    raise
                except Exception:
                    if self.clients_swapped():
                        raise _ClientsSwapped()
                    failed += 1
                    logger.warning("Subtitle fetch: an episode search failed "
                                   "(tmdb=%d, episode=%d); going on with the "
                                   "next episode", tmdb_id, e.id,
                                   exc_info=True)
                    continue
                if not ok:
                    return
        if failed:
            raise _EpisodesFailed(failed)


async def _user_requests(seerr, seerr_id: int) -> tuple[list, bool]:
    """(a user's Seerr Requests, any status, paged; whether the list is
    complete). A page with nothing new ends the paging (a server that
    ignores `skip` sends the same page), and only requests that name this
    user are kept. The list is incomplete when REQUEST_MAX_PAGES full pages
    ended the paging, or a repeated page came before the reported total."""
    seen: set[int] = set()
    out: list = []
    for page in range(REQUEST_MAX_PAGES):
        items, total = await _other(seerr.list_requests(
            filter="all", take=REQUEST_PAGE, requested_by=seerr_id,
            skip=page * REQUEST_PAGE))
        fresh = [i for i in items if i.id not in seen]
        if not fresh:
            return out, len(seen) >= total
        for i in fresh:
            seen.add(i.id)
            if i.requested_by_id == seerr_id:
                out.append(i)
        if len(items) < REQUEST_PAGE:
            return out, True
    return out, False


async def _tracked(store, seerr, by_user: dict[int, list[str]]):
    """({(media_type, tmdb_id): wanted languages}, {tmdb_id: tvdb_id},
    complete) with media_type "movie" or "tv". A source that fails for one
    user is logged and skipped, and `complete` is then False; the rest still
    count. `complete` is also False for a user with a Seerr id when there is
    no Seerr client, or a Request list was cut off."""
    tracked: dict[tuple[str, int], set[str]] = {}
    tvdb: dict[int, int] = {}
    complete = True
    seerr_ids = {t: s for t, s, _ in await store.list_linked_users()}

    def add(media_type: str, tmdb_id, langs) -> None:
        if media_type in ("movie", "tv") and isinstance(tmdb_id, int) \
                and tmdb_id > 0:
            tracked.setdefault((media_type, tmdb_id), set()).update(langs)

    for telegram_id, langs in by_user.items():
        try:
            for tmdb_id, tvdb_id in await store.list_follow_ids(telegram_id):
                add("tv", tmdb_id, langs)
                if tvdb_id:
                    tvdb[tmdb_id] = tvdb_id
            for _sid, media_type, tmdb_id, _title in \
                    await store.list_subscriptions(telegram_id):
                add(media_type, tmdb_id, langs)
        except Exception:
            complete = False
            logger.warning("Subtitle fetch: could not read follows or "
                           "subscriptions (telegram_id=%d)", telegram_id,
                           exc_info=True)
        seerr_id = seerr_ids.get(telegram_id)
        if seerr_id is None:
            continue
        if seerr is None:
            complete = False
            continue
        try:
            reqs, listed = await _user_requests(seerr, seerr_id)
            if not listed:
                complete = False
            for req in reqs:
                add(req.media_type, req.tmdb_id, langs)
        except Exception:
            complete = False
            logger.warning("Subtitle fetch: could not read Requests "
                           "(telegram_id=%d)", telegram_id, exc_info=True)
    return tracked, tvdb, complete


async def _prune_attempts(store, seen: dict[str, set[int]]) -> None:
    """Delete the attempt rows of items this pass did not find under a
    tracked title. Only called after a pass that read every title tracked for
    Users who have a Subtitle language (their own pick, or the Admin's
    default), and listed each one's files, in full, so a row of a file that a
    tracked title still has is never deleted."""
    try:
        await store.prune_subtitle_attempts(seen)
    except Exception:
        logger.warning("Subtitle fetch: could not prune old attempts",
                       exc_info=True)


async def run_subtitle_fetch(app, now: Optional[float] = None) -> PassResult:
    """One pass. Never raises for a failure of Bazarr, Radarr, Sonarr or
    Seerr; the result says what happened."""
    bd = app.bot_data
    bazarr = bd.get("bazarr")
    settings = bd["settings_store"].settings
    result = PassResult()
    if bazarr is None or not settings.bazarr_fetch_subtitles:
        return result
    store = bd["store"]
    by_user = await store.effective_subtitle_languages_by_user(
        default_language(bd))
    if not by_user:
        return result
    cap = max(1, int(settings.bazarr_searches_per_pass))
    run = _Pass(app, bazarr, store, cap,
                time.time() if now is None else now)
    run.result = result
    try:
        async with asyncio.timeout(PASS_DEADLINE_S):
            tracked, tvdb, complete = await _tracked(
                store, run.seerr, by_user)
            recent = await store.list_recent_new_content(NEW_CONTENT_READ)
            rank: dict[tuple[str, int], int] = {}
            new_numbers: dict[int, set] = {}
            for n, (media_type, tmdb_id, season, episode) in enumerate(recent):
                key = ("movie" if media_type == "movie" else "tv", tmdb_id)
                rank.setdefault(key, n)
                if media_type == "episode":
                    new_numbers.setdefault(tmdb_id, set()).add(
                        (season, episode))
            order = sorted(tracked, key=lambda k: (
                rank.get(k, math.inf), k[0], k[1]))
            consecutive_failures = 0
            for media_type, tmdb_id in order:
                result.titles += 1
                try:
                    if run.clients_swapped():
                        raise _ClientsSwapped()
                    if media_type == "movie":
                        await run.movie(tmdb_id, tracked[(media_type, tmdb_id)])
                    else:
                        await run.show(
                            tmdb_id, tracked[(media_type, tmdb_id)],
                            tvdb.get(tmdb_id, 0),
                            new_numbers.get(tmdb_id, set()))
                    consecutive_failures = 0
                except _STOPS:
                    raise
                except Exception:
                    if run.clients_swapped():
                        raise _ClientsSwapped()
                    result.failed_titles += 1
                    consecutive_failures += 1
                    logger.warning("Subtitle fetch: a %s could not be "
                                   "fully processed (tmdb=%d)", media_type, tmdb_id,
                                   exc_info=True)
                    if consecutive_failures >= TITLE_FAILURES_MAX:
                        logger.warning("Subtitle fetch: %d titles in a row "
                                       "failed; ending this pass",
                                       consecutive_failures)
                        break
            if (complete and not run.unlisted
                    and not result.failed_titles
                    and not run.clients_swapped()):
                await _prune_attempts(store, run.seen)
    except _BazarrDown:
        result.bazarr_down = True
        logger.warning("Subtitle fetch: Bazarr did not answer; ending this "
                       "pass, the next one starts normally")
    except _PassEnd:
        pass
    except _ClientsSwapped:
        logger.info("Subtitle fetch: the settings changed during the pass; "
                    "ending it, the next one uses the new connections")
    except TimeoutError:
        logger.warning("Subtitle fetch: the pass ran past %d minutes; "
                       "ending it", PASS_DEADLINE_S // 60)
    logger.info("Subtitle fetch: %d searches started over %d titles "
                "(%d without a language profile, %d unknown to Bazarr, "
                "%d failed%s)", result.searches, result.titles,
                result.no_profile, result.unknown_to_bazarr,
                result.failed_titles, ", cap reached" if result.capped else "")
    return result


async def subtitle_fetch_job(ctx) -> None:
    # The language pass runs first, so titles have their profiles before the
    # fetch looks at them. It runs whether or not the fetch switch is on.
    try:
        await run_title_language_pass(ctx.application)
    except Exception:
        logger.exception("Subtitle languages pass failed")
    try:
        await run_subtitle_fetch(ctx.application)
    except Exception:
        logger.exception("Subtitle fetch job failed")


def sync_subtitle_fetch_job(app) -> None:
    """Make the job exist exactly while Bazarr is set up: schedule it when it
    should run and is absent, remove it when it should not run and is there.
    An existing job is left alone. The fetch switch only gates the fetch pass
    inside the job; the language pass (bot.title_languages) runs either way."""
    queue = getattr(app, "job_queue", None)
    if queue is None:
        return
    wanted = app.bot_data.get("bazarr") is not None
    existing = queue.get_jobs_by_name(JOB_NAME)
    if wanted and not existing:
        queue.run_repeating(subtitle_fetch_job,
                            interval=SUBTITLE_FETCH_INTERVAL_S,
                            first=SUBTITLE_FETCH_FIRST_DELAY_S,
                            name=JOB_NAME)
    elif not wanted:
        for job in existing:
            job.schedule_removal()
