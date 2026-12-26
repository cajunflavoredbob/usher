"""The Subtitle fix: a Subtitles Ticket on one episode or a movie asks the
subtitle service for a missing subtitle, a replacement or a re-timing instead
of deleting the video. Three kinds, chosen by the Reporter, or by the Admin
from the Fix menu:
- "none" (No subtitles): search for a missing language (KIND_SUBTITLE_SEARCH).
- "wrong" (Wrong subtitles): replace the separate subtitle in a language
  (KIND_SUBTITLE_REPLACE).
- "sync" (Out of sync): re-time the separate subtitle in a language
  (KIND_SUBTITLE_SYNC).

This module holds what the report flow (bot/ticket_flow.py) and the Admin's
Fix menu (bot/tickets.py) call, and the poller that finishes the fix.

Starting (`resolve_target`, `start_search`):
- The title is resolved to its Radarr movie or Sonarr episode, which must have
  a file. Radarr, Sonarr and the subtitle service are each called under a
  time limit (CALL_DEADLINE_S; the blacklist, which answers only after the
  service's own search ran, gets BLACKLIST_DEADLINE_S, which is longer).
  resolve_target turns every failure into a
  SubtitleFixError, and start_search turns a failure of its own into a
  StartOutcome.
- The video's subtitles are read first. A language the file already has (a
  non-forced subtitle, separate or built in) is refused before anything is
  sent: this fix is for a missing subtitle, and wrong subtitles are another
  case. A title the service does not know, or that has no language profile,
  is refused too (the client guards the profile as well).
- A replace and a sync both need a separate subtitle file in the language
  (not forced). With none, or only a built-in one, they are refused before
  anything is sent (`separate_state` tells the report flow which case it is).
- A replace needs the title's language profile (it searches afterwards); a
  sync does not. A replace reads the title's subtitle history first. When the
  newest non-forced row for the subtitle file other than a sync (same path
  and language) has a provider and a provider subtitle id, the subtitle is
  blacklisted through the service (`how` "blacklisted"), which deletes the
  file; otherwise (a hand upload, a delete, or no row) the file is deleted
  through the service (`how` "replaced").
  Either way one search for the language follows (the service's own re-search
  after a blacklist only fetches the profile's missing languages). If the
  first write is sent but the search is refused or lost, the outcome is MAYBE:
  the old subtitle may be gone, so the use is kept and the row is polled. A
  first write whose answer was lost is MAYBE and no search is sent (`how` is
  then ""). The Reporter is told the old subtitle was (or may have been)
  removed and that a new search couldn't be started (refused, or the first
  write's answer lost) or couldn't be confirmed to have started (the
  search's own answer lost).
- A sync is one PATCH with action sync for that file (path as the service
  reports it). The service queues the job and answers at once, and logs a
  "synced" history row for that subtitle file when it rewrote it: the baseline
  is the count of those rows for the language and file.
- A search (No subtitles; a replace sends its own, above) sends one search for
  the language through the same client calls the Subtitle fetch uses
  (start_movie_search, start_episode_search). Whether the
  search landed is known only when the answer came back: a lost answer, a
  timeout or a 5xx may have landed (outcome MAYBE), so the caller keeps the
  daily-limit use and polls; a refusal or a read that failed before the send
  is a definite FAILED and the caller gives the use back.

Finishing (`poll_subtitle_searches`, every minute from the job queue):
- The row lives in pending_subtitle_searches, so a restart resumes the poll.
- A tick reads the video's subtitles (a replace or sync row also reads the
  title's history). The fix is done when: for a search, the count of non-forced
  subtitles in the language is above the baseline (0: it is only started when
  the language is missing); for a replace, a separate non-forced subtitle in
  the language must be listed, and either one of them, hearing-impaired or
  not, has a path, size or row id that was not in the baseline list (so a
  subtitle replaced in place counts, and a deletion alone does not), or the
  count of distinct downloads for the language, either flag, is above the
  count at the start (a re-download to the same path, with no size or id to
  tell it apart). A row from before the baseline list held every flag
  compares only subtitles of the slot's flag with `ids` (a hearing-impaired
  slot also counts any plain separate subtitle as new) and counts download
  rows one per row: those of the slot's flag above the baseline, and for a
  hearing-impaired slot, when the marker holds `plain_downloads`, plain ones
  above it; for a sync, the count
  of "synced" history rows for the language and the picked subtitle's path is
  above the baseline. Then the Progress card is edited, a
  comment is added to the Seerr Ticket and the Reporter is DMed "Did this
  resolve the problem?" with Ask the Admin (the Admin, as Reporter, gets no
  Ask button). The Admin's Fix on someone else's Ticket, or when whose
  Ticket it is can't be told, asks the Admin to close it or add a note for
  the Reporter instead.
- A tick that finds the title gone from the subtitle service, or its file
  gone or replaced (the row keeps the file's name and size from the start),
  ends the fix with a neutral message: the file changed, so the check for the
  search (or replacement, or sync) stopped. The use is given back for a search or
  replace, and kept for a sync, which may have run.
- After SUBTITLE_FIX_TIMEOUT_MINUTES (SUBTITLE_SYNC_TIMEOUT_MINUTES for a
  sync) with nothing new, the fix times out: the Reporter is told none was
  found (a sync: it could not be confirmed), the daily-limit use is given back
  for a search or replace (never for a sync, which may have run; the Admin's
  Fixes are never counted), and a comment goes on the Ticket.
  When the last read failed, the search waits one more tick
  (SUBTITLE_GRACE_S) and, if the read still fails, says the check could not
  be made instead of "none was found".
- A search is ended once (finish_subtitle_search is a compare-and-set), so a
  slow tick that overlaps the next one cannot notify twice. Before the
  deadline, a failed read, a client closed by a settings reload mid-call, or
  a missing client leaves the row for the next tick. Text a Reporter sees
  never names the services."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

from bazarr import (BLACKLIST_TIMEOUT_S, HISTORY_ACTION_SYNCED,
                    HistoryEntry, SubtitleInfo, TitleNotSearchableError)
from fix_kinds import (KIND_SUBTITLE_REPLACE, KIND_SUBTITLE_SEARCH,
                       KIND_SUBTITLE_SYNC, OUTCOME_COMPLETE, OUTCOME_FAILED,
                       OUTCOME_TIMEOUT)
from http_util import APIError, user_friendly_message

from bot.ask_admin import SUBTITLE_ASK_LABEL, ask_admin_button
from bot.callback_prefixes import RESOLVE, SUBTITLE_CODE_PATTERN
from bot.ticket_reporter import completion_words, read_ticket_reporter
from bot.shared import send_result_by_dm
# The Subtitle fetch's time-limited call helpers and the "service did not
# answer" signal are reused so both jobs treat an outage the same way.
from bot.subtitle_fetch import CALL_DEADLINE_S, _BazarrDown, _bz, _other
from bot.subtitles import SUBTITLE_LABEL_MAX, _enabled_languages

logger = logging.getLogger("usher")

SUBTITLE_POLL_INTERVAL_S = 60
SUBTITLE_FIX_TIMEOUT_MINUTES = 30
SUBTITLE_SYNC_TIMEOUT_MINUTES = 15
# The blacklist answers after the service's own search ran: a longer wait.
BLACKLIST_DEADLINE_S = BLACKLIST_TIMEOUT_S + 10
# After the deadline a search whose read failed waits this long for one more
# tick before it gives up.
SUBTITLE_GRACE_S = SUBTITLE_POLL_INTERVAL_S
ASK_LABEL = SUBTITLE_ASK_LABEL

# What the Reporter chose.
CHOICE_NONE = "none"
CHOICE_WRONG = "wrong"
CHOICE_SYNC = "sync"
FIX_KIND_FOR_CHOICE = {CHOICE_NONE: KIND_SUBTITLE_SEARCH,
                       CHOICE_WRONG: KIND_SUBTITLE_REPLACE,
                       CHOICE_SYNC: KIND_SUBTITLE_SYNC}

STARTED = "started"
MAYBE = "maybe"
FAILED = "failed"

# Rows polled by a tick that has not finished them yet (a tick slower than
# the interval must not run a row twice at once).
_inflight: set[int] = set()


class SubtitleFixError(Exception):
    """The fix cannot start; `message` says why in words a Reporter can see."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class SubtitleTarget:
    """The video a Subtitle fix works on: `item_kind` is "movie" (item_id the
    Radarr movie id) or "episode" (item_id the Sonarr episode id, series_id
    its series)."""
    item_kind: str
    item_id: int
    series_id: Optional[int] = None


@dataclass(frozen=True)
class StartOutcome:
    """How starting a fix went: STARTED (queued), MAYBE (a send may have
    landed) or FAILED (nothing was changed or queued). `baseline` is the
    count the poll compares with: non-forced subtitles in the language before
    a search (0 for a search that was sent: a language the file has is
    refused), "synced" history rows of the picked file for a sync, or the
    distinct downloads of the picked slot for a replace. `marker` is a
    replace's JSON record of the slot's flag, the path, size and id of its
    separate subtitles (`ids`) and of every separate subtitle in the
    language (`all`), and the distinct downloads, any flag (`downloads`)
    (see `baseline_marker`), a sync's the path of the subtitle file it
    syncs (see `sync_marker`). `how` is a replace's first step:
    "blacklisted" or "replaced" ("" when it did not get that far, or when
    the answer to that first write was lost)."""
    status: str
    message: str = ""
    baseline: int = 0
    marker: str = ""
    how: str = ""


def _count(subtitles: list, language: str) -> int:
    """How many non-forced subtitles in `language` the service lists."""
    low = language.lower()
    return sum(1 for s in subtitles
               if not s.forced and s.code2.lower() == low)


async def resolve_target(bot_data: dict, media: dict, season: Optional[int],
                         episode: Optional[int]) -> SubtitleTarget:
    """The Radarr movie or Sonarr episode behind a picked title, which must
    have a file. Raises SubtitleFixError with a Reporter-safe message."""
    try:
        if media.get("type") == "movie":
            radarr = bot_data.get("radarr")
            if radarr is None:
                raise SubtitleFixError(
                    "The download system isn't set up for movies.")
            movie = await _other(radarr.get_movie_by_tmdb(media["tmdb_id"]))
            if movie is None or not movie.has_file:
                raise SubtitleFixError(
                    "There's no file for this movie to add subtitles to.")
            return SubtitleTarget("movie", movie.id)
        sonarr = bot_data.get("sonarr")
        tvdb = media.get("tvdb_id")
        if media.get("type") != "tv" or sonarr is None or not tvdb \
                or not episode or season is None:
            raise SubtitleFixError("I couldn't work out which episode this is.")
        series = await _other(sonarr.get_series_by_tvdb(tvdb))
        if series is None:
            raise SubtitleFixError("This show isn't in the library.")
        episodes = await _other(sonarr.get_episodes(series.id, season))
        match = next((e for e in episodes
                       if e.season == season and e.episode == episode), None)
        if match is None or not match.has_file:
            raise SubtitleFixError(
                "There's no file for this episode to add subtitles to.")
        return SubtitleTarget("episode", match.id, series.id)
    except SubtitleFixError:
        raise
    except Exception as exc:
        logger.warning("Subtitle fix: could not resolve the title (%s)",
                       type(exc).__name__, exc_info=True)
        raise SubtitleFixError(user_friendly_message(exc)) from exc


async def read_subtitles(bazarr, item_kind: str, item_id: int):
    """The subtitle service's row for a movie or episode (a TitleSubtitles),
    or None when it does not know the title. Time-limited; _BazarrDown when
    the service did not answer."""
    if item_kind == "movie":
        rows = await _bz(bazarr.get_movie_subtitles([item_id]))
    else:
        rows = await _bz(bazarr.get_episode_subtitles([item_id]))
    return rows[0] if rows else None


async def read_file_marker(bot_data: dict, item_kind: str,
                           item_id: int) -> Optional[str]:
    """"name|size" of the video's file now on disk, None when it has none.
    Time-limited. Raises when it cannot be read (no client, or any error)."""
    if item_kind == "movie":
        info = await _other(bot_data["radarr"].movie_new_file(item_id))
    else:
        _season, info = await _other(
            bot_data["sonarr"].episode_new_file(item_id))
    return None if info is None else f"{info[0]}|{info[1]}"


async def language_names(bazarr) -> Optional[dict[str, str]]:
    """{code2: name} for the languages the service has enabled; None when
    there is no client, the read fails, or it runs past the time limit."""
    try:
        enabled = await asyncio.wait_for(_enabled_languages(bazarr),
                                         CALL_DEADLINE_S)
    except Exception:
        return None
    return None if enabled is None else dict(enabled)


async def start_search(bot_data: dict, target: SubtitleTarget,
                       language: str,
                       language_name: Optional[str] = None) -> StartOutcome:
    """Send one search for `language` for the target. A failure comes back as
    a StartOutcome (see the module docstring for what FAILED and MAYBE
    mean); nothing is raised."""
    bazarr = bot_data.get("bazarr")
    if bazarr is None:
        return StartOutcome(FAILED, "Subtitles aren't set up right now.")
    try:
        row = await read_subtitles(bazarr, target.item_kind, target.item_id)
        baseline = _count(row.subtitles, language) if row is not None else 0
    except _BazarrDown:
        return StartOutcome(FAILED, _UNREACHABLE)
    except Exception as exc:
        logger.warning("Subtitle fix: could not read the subtitles (%s)",
                       type(exc).__name__, exc_info=True)
        return StartOutcome(FAILED, user_friendly_message(exc))
    if row is None:
        return StartOutcome(FAILED, _NOT_SET_UP)
    if baseline > 0:
        # The Ticket is already filed here (the early check could not read
        # the file), so there is no Report to Admin button to point at.
        return StartOutcome(
            FAILED, f"The file already has {language_name or language} "
            "subtitles, so no search was started." + _REPORT_OPEN)
    profile = row.profile_id
    if target.item_kind != "movie":
        # An episode row carries no profile: read the series' own first, as
        # the Subtitle fetch does, so a failed read is a definite FAILED and
        # not a MAYBE from the write path.
        try:
            _known, profile = await _bz(
                bazarr.get_series_profile(target.series_id))
        except _BazarrDown:
            return StartOutcome(FAILED, _UNREACHABLE)
        except Exception as exc:
            logger.warning("Subtitle fix: could not read the series profile "
                           "(%s)", type(exc).__name__, exc_info=True)
            return StartOutcome(FAILED, user_friendly_message(exc))
    if profile is None:
        return StartOutcome(FAILED, _NOT_SET_UP)
    return await _send_search(bazarr, target, language, profile, baseline)


async def _send_search(bazarr, target: SubtitleTarget, language: str,
                       profile_id: Optional[int],
                       baseline: int) -> StartOutcome:
    """Send the one search. STARTED when the answer came back; MAYBE when the
    send may have landed (a timeout, a 5xx, a lost answer, a closed client);
    FAILED when the service refused it or could not be reached before the
    send. `profile_id` is the title's profile, which the caller has read
    (start_search reads a series' own, as a read, before this write)."""
    try:
        if target.item_kind == "movie":
            call = bazarr.start_movie_search(target.item_id, language,
                                             profile_id)
        else:
            call = bazarr.start_episode_search(target.series_id,
                                               target.item_id, language,
                                               profile_id)
        await _bz(call, write=True)
    except TitleNotSearchableError:
        return StartOutcome(FAILED, _NOT_SET_UP)
    except _BazarrDown as exc:
        if exc.maybe_sent:
            return StartOutcome(MAYBE, _UNCONFIRMED, baseline)
        return StartOutcome(FAILED, _UNREACHABLE)
    except APIError as exc:
        # The service answered and refused: nothing was queued.
        logger.warning("Subtitle fix: the search was refused (%s)",
                       type(exc).__name__, exc_info=True)
        return StartOutcome(FAILED, user_friendly_message(exc))
    except Exception:
        # Anything else (a client closed by a settings reload mid-send, an
        # unexpected error) leaves it unknown whether the send landed.
        logger.warning("Subtitle fix: the search send ended in an error; "
                       "treating it as maybe sent", exc_info=True)
        return StartOutcome(MAYBE, _UNCONFIRMED, baseline)
    return StartOutcome(STARTED, "", baseline)


# Wrong subtitles and Out of sync

def separate_subtitles(subtitles: list[SubtitleInfo],
                       language: str) -> list[SubtitleInfo]:
    """The title's separate (file on disk), non-forced subtitles in
    `language`."""
    low = language.lower()
    return [s for s in subtitles
            if s.path and not s.forced and s.code2.lower() == low]


def separate_state(subtitles: list[SubtitleInfo], language: str) -> str:
    """"ok" when a separate non-forced subtitle in `language` exists;
    otherwise "builtin" when only a built-in non-forced one exists, else
    "none"."""
    if separate_subtitles(subtitles, language):
        return "ok"
    return "builtin" if _count(subtitles, language) else "none"


def no_separate_text(name: str, state: str) -> str:
    """What a Reporter reads when a replace or sync has no separate subtitle
    to work on (`state` from separate_state: "builtin" or "none"); the flow
    shows Report to Admin beside it, and No subtitles too for "none"."""
    if state == "builtin":
        return (f"The {name} subtitles on this file are built into the "
                "video, so I can't replace or re-time them. Tap Report to "
                "Admin and the Admin will look at it.")
    return (f"This file has no {name} subtitles to fix. If they are missing, "
            "tap No subtitles; otherwise tap Report to Admin.")


def pick_separate(subtitles: list[SubtitleInfo],
                  language: str) -> Optional[SubtitleInfo]:
    """The separate subtitle a replace or sync works on: the first one that is
    not hearing-impaired, else the first. None when there is none."""
    found = separate_subtitles(subtitles, language)
    return next((s for s in found if not s.hi), found[0] if found else None)


def _identity(sub: SubtitleInfo) -> str:
    return f"{sub.path}|{sub.file_size}|{sub.sub_id}"


def baseline_marker(subtitles: list[SubtitleInfo], language: str,
                    hi: bool = False,
                    downloads: Optional[int] = None) -> str:
    """What a replace compares against: a JSON object holding the flag of the
    slot it replaces (`hi`, hearing-impaired or not), `ids`, the path,
    recorded size and row id of the separate subtitles in `language` with
    that flag now, and `all`, the same for every separate subtitle in
    `language` whatever its flag. `downloads` (download_count for the
    language, any flag) is kept when given."""
    found = separate_subtitles(subtitles, language)
    data = {"hi": hi,
            "ids": sorted(_identity(s) for s in found if s.hi == hi),
            "all": sorted(_identity(s) for s in found)}
    if downloads is not None:
        data["downloads"] = downloads
    return json.dumps(data)


def sync_marker(path: Optional[str]) -> str:
    """What a sync remembers: the path of the subtitle file it syncs."""
    return json.dumps({"path": path})


def _read_marker(marker: str) -> dict:
    """The JSON object a marker holds; {} for none or an unreadable one."""
    try:
        data = json.loads(marker) if marker else {}
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def has_new_separate(subtitles: list[SubtitleInfo], language: str,
                     marker: str) -> bool:
    """True when a separate subtitle in `language` has a path, size or row id
    that `marker` (see baseline_marker) does not hold. A subtitle replaced in
    place with a new size or row id counts; a deleted one does not. With an
    `all` list in the marker every separate subtitle in the language is
    compared with it, whatever its hearing-impaired flag.

    A marker with no `all` list (an older row) compares only
    subtitles with the flag it holds against `ids`, except that a
    hearing-impaired marker also counts any plain separate subtitle. An
    unreadable marker counts every plain separate subtitle as new."""
    data = _read_marker(marker)
    all_ids = data.get("all")
    if isinstance(all_ids, list):
        known = set(all_ids)
        return any(_identity(s) not in known
                   for s in separate_subtitles(subtitles, language))
    hi = bool(data.get("hi", False))
    ids = data.get("ids")
    before = set(ids) if isinstance(ids, list) else set()
    return any(_identity(s) not in before if s.hi == hi else hi
               for s in separate_subtitles(subtitles, language))


def match_history(history: list[HistoryEntry],
                  sub: SubtitleInfo) -> Optional[HistoryEntry]:
    """The download row behind `sub`: the newest history row, other than a
    sync, with the same file path and language, not forced, when it has a
    provider and a provider subtitle id. None when that newest row lacks either
    (a hand upload or a delete, say) or there is no such row. The rows come
    newest first."""
    newest = next((h for h in history
                   if sub.path and h.action != HISTORY_ACTION_SYNCED
                   and h.subtitles_path == sub.path and not h.forced
                   and h.code2.lower() == sub.code2.lower()), None)
    if newest is None or not (newest.provider and newest.subs_id):
        return None
    return newest


def synced_count(history: list[HistoryEntry], language: str,
                 path: Optional[str] = None) -> int:
    """How many finished-sync rows the history holds for `language`, for the
    subtitle file at `path` (any file when `path` is None)."""
    low = language.lower()
    return sum(1 for h in history
               if h.action == HISTORY_ACTION_SYNCED and not h.forced
               and h.code2.lower() == low
               and (path is None or h.subtitles_path == path))


def download_count(history: list[HistoryEntry], language: str,
                   hi: Optional[bool] = None) -> int:
    """How many distinct downloads (rows with a provider and a provider
    subtitle id, not a sync, not forced) the history holds for `language`,
    with the hearing-impaired flag `hi` (any flag when None). The service
    lists a download once per blacklist entry with its subtitle id, so rows
    that share the action, flag, provider, subtitle id, path and time are
    one download."""
    low = language.lower()
    return len({(h.action, h.hi, h.provider, h.subs_id, h.subtitles_path,
                 h.when)
                for h in history
                if h.provider and h.subs_id
                and h.action != HISTORY_ACTION_SYNCED and not h.forced
                and (hi is None or h.hi == hi) and h.code2.lower() == low})


def _download_rows(history: list[HistoryEntry], language: str,
                   hi: bool) -> int:
    """How many download rows the history lists for `language` and the flag
    `hi`, each row counted, as a replace started by an older version counts them."""
    low = language.lower()
    return sum(1 for h in history
               if h.provider and h.subs_id
               and h.action != HISTORY_ACTION_SYNCED and not h.forced
               and h.hi == hi and h.code2.lower() == low)


async def read_history(bazarr, item_kind: str, item_id: int
                       ) -> list[HistoryEntry]:
    """The title's subtitle history, time-limited; _BazarrDown when the
    service did not answer."""
    if item_kind == "movie":
        return await _bz(bazarr.get_movie_history(item_id))
    return await _bz(bazarr.get_episode_history(item_id))


async def _prepare(bazarr, target: SubtitleTarget, language: str,
                   need_profile: bool):
    """The reads a replace or sync makes before it writes anything: the
    title's row, the separate subtitle to work on and the history. Returns
    ((row, profile), pick, history, None) or (None, None, None, a FAILED
    outcome). With `need_profile` (a replace, which searches afterwards) the
    title's language profile is checked too, so a fix never removes a
    subtitle for want of a language profile; a sync reads no profile and
    `profile` is None."""
    try:
        row = await read_subtitles(bazarr, target.item_kind, target.item_id)
        if row is None:
            return None, None, None, StartOutcome(FAILED, _NOT_SET_UP)
        profile = None
        if need_profile:
            if target.item_kind == "movie":
                profile = row.profile_id
            else:
                _known, profile = await _bz(
                    bazarr.get_series_profile(target.series_id))
            if profile is None:
                return None, None, None, StartOutcome(FAILED, _NOT_SET_UP)
        pick = pick_separate(row.subtitles, language)
        if pick is None:
            return None, None, None, StartOutcome(
                FAILED, _NO_SEPARATE_STARTED)
        history = await read_history(bazarr, target.item_kind, target.item_id)
    except _BazarrDown:
        return None, None, None, StartOutcome(FAILED, _UNREACHABLE)
    except Exception as exc:
        logger.warning("Subtitle fix: could not read the title (%s)",
                       type(exc).__name__, exc_info=True)
        return None, None, None, StartOutcome(
            FAILED, user_friendly_message(exc))
    return (row, profile), pick, history, None


async def start_replace(bot_data: dict, target: SubtitleTarget, language: str
                        ) -> StartOutcome:
    """Wrong subtitles: blacklist the title's separate subtitle in `language`
    when the history shows which download it was (`how` "blacklisted"), else
    delete it ("replaced"), then send one search for the language. The
    baseline is the count of distinct downloads for the subtitle's slot, and
    the marker holds the count for either flag. Nothing is raised. See the
    module docstring for FAILED and MAYBE: before the first write only a
    definite refusal or a failed read is FAILED; after it, a search that did
    not start is MAYBE, because the old subtitle may be gone."""
    bazarr = bot_data.get("bazarr")
    if bazarr is None:
        return StartOutcome(FAILED, "Subtitles aren't set up right now.")
    state, pick, history, failed = await _prepare(bazarr, target, language, True)
    if failed is not None:
        return failed
    row, profile = state
    marker = baseline_marker(row.subtitles, language, pick.hi,
                             download_count(history, language))
    downloads = download_count(history, language, pick.hi)
    entry = match_history(history, pick)
    how = "blacklisted" if entry is not None else "replaced"
    try:
        if entry is not None:
            if target.item_kind == "movie":
                call = bazarr.blacklist_movie_subtitle(
                    target.item_id, entry.provider, entry.subs_id, language,
                    pick.path)
            else:
                call = bazarr.blacklist_episode_subtitle(
                    target.series_id, target.item_id, entry.provider,
                    entry.subs_id, language, pick.path)
            await _bz(call, write=True, deadline=BLACKLIST_DEADLINE_S)
        else:
            if target.item_kind == "movie":
                call = bazarr.delete_movie_subtitle(
                    target.item_id, language, False, pick.hi, pick.path)
            else:
                call = bazarr.delete_episode_subtitle(
                    target.series_id, target.item_id, language, False,
                    pick.hi, pick.path)
            await _bz(call, write=True)
    except _BazarrDown as exc:
        if exc.maybe_sent:
            return StartOutcome(MAYBE, _REPLACE_UNCONFIRMED, downloads, marker)
        return StartOutcome(FAILED, _UNREACHABLE)
    except APIError as exc:
        logger.warning("Subtitle fix: the %s was refused (%s)", how,
                       type(exc).__name__, exc_info=True)
        return StartOutcome(FAILED, user_friendly_message(exc))
    except Exception:
        logger.warning("Subtitle fix: the %s ended in an error; treating it "
                       "as maybe sent", how, exc_info=True)
        return StartOutcome(MAYBE, _REPLACE_UNCONFIRMED, downloads, marker)
    sent = await _send_search(bazarr, target, language, profile, 0)
    if sent.status == MAYBE:
        return StartOutcome(MAYBE, _SEARCH_AFTER_REMOVAL_UNSURE, downloads,
                            marker, how)
    if sent.status != STARTED:
        return StartOutcome(MAYBE, _SEARCH_AFTER_REMOVAL, downloads, marker,
                            how)
    return StartOutcome(STARTED, "", downloads, marker, how)


async def start_sync(bot_data: dict, target: SubtitleTarget, language: str
                     ) -> StartOutcome:
    """Out of sync: send one sync of the title's separate subtitle in
    `language`. The baseline is the count of finished-sync history rows for
    the language and that subtitle file, and the marker names the file.
    Needs no language profile. Nothing is raised."""
    bazarr = bot_data.get("bazarr")
    if bazarr is None:
        return StartOutcome(FAILED, "Subtitles aren't set up right now.")
    _state, pick, history, failed = await _prepare(bazarr, target, language,
                                                   False)
    if failed is not None:
        return failed
    baseline = synced_count(history, language, pick.path)
    marker = sync_marker(pick.path)
    try:
        await _bz(bazarr.start_subtitle_sync(
            target.item_kind, target.item_id, language, pick.path, False,
            pick.hi), write=True)
    except _BazarrDown as exc:
        if exc.maybe_sent:
            return StartOutcome(MAYBE, _SYNC_UNCONFIRMED, baseline, marker)
        return StartOutcome(FAILED, _UNREACHABLE)
    except APIError as exc:
        logger.warning("Subtitle fix: the sync was refused (%s)",
                       type(exc).__name__, exc_info=True)
        return StartOutcome(FAILED, user_friendly_message(exc))
    except Exception:
        logger.warning("Subtitle fix: the sync send ended in an error; "
                       "treating it as maybe sent", exc_info=True)
        return StartOutcome(MAYBE, _SYNC_UNCONFIRMED, baseline, marker)
    return StartOutcome(STARTED, "", baseline, marker)


def already_has_text(name: str, fixable: bool = True) -> str:
    """What a Reporter reads when the file already has the language and no
    Ticket has been filed yet. `fixable` is whether the file has a separate
    subtitle in it: Wrong subtitles and Out of sync are offered beside Report
    to Admin then, and only Report to Admin when the subtitles are built in."""
    if fixable:
        return (f"The file already has {name} subtitles. If they are wrong "
                "or out of sync, tap Wrong subtitles, Out of sync or Report "
                "to Admin and the Admin will look at it.")
    return (f"The file already has {name} subtitles, built into the video. "
            "If they are wrong or out of sync, tap Report to Admin and the "
            "Admin will look at it.")


_UNREACHABLE = ("I couldn't reach the subtitle service just now, so nothing "
                "was started.")
_NOT_SET_UP = ("This title isn't set up for subtitle searches yet, so nothing "
               "was started.")
_UNCONFIRMED = ("I couldn't confirm the search started, so I'll keep "
                "checking for a while.")
_REPLACE_UNCONFIRMED = ("The old subtitle may have been removed, but I "
                        "couldn't start a search for a new one. The subtitle "
                        "service may still find one on its own, so I'll keep "
                        "checking for a while.")
_SEARCH_AFTER_REMOVAL = ("The old subtitle was removed, but I couldn't start a "
                         "search for a new one. The subtitle service may "
                         "still find one on its own, so I'll keep checking "
                         "for a while.")
_SEARCH_AFTER_REMOVAL_UNSURE = ("The old subtitle was removed, and I couldn't "
                                "confirm the search for a new one started, so "
                                "I'll keep checking for a while.")
_SYNC_UNCONFIRMED = ("I couldn't confirm the sync started, so I'll keep "
                     "checking for a while.")
# The Reporter's tail on a refusal; the Admin is not told it (run_fix).
_REPORT_OPEN = " Your report stays open for the Admin."
_NO_SEPARATE_STARTED = ("The file has no separate subtitles in that language "
                        "to fix, so nothing was started." + _REPORT_OPEN)


def timeout_minutes_text(choice: str = CHOICE_NONE) -> str:
    """The wait a fix of this kind is polled for, in words."""
    minutes = (SUBTITLE_SYNC_TIMEOUT_MINUTES if choice == CHOICE_SYNC
               else SUBTITLE_FIX_TIMEOUT_MINUTES)
    return f"{minutes} minutes"


def timeout_minutes(choice: str) -> int:
    return (SUBTITLE_SYNC_TIMEOUT_MINUTES if choice == CHOICE_SYNC
            else SUBTITLE_FIX_TIMEOUT_MINUTES)


def _choice_of(search) -> str:
    """The Reporter's choice behind a row, from the Fix kind it logged."""
    for choice, kind in FIX_KIND_FOR_CHOICE.items():
        if kind == search.fix_kind:
            return choice
    return CHOICE_NONE


# What the report flow and the Admin's Fix menu share

# The most languages a picker lists (two buttons a row), and the codes a
# button can carry (the longest name a button shows is SUBTITLE_LABEL_MAX).
SUBTITLE_PICKER_MAX = 30
_SUBTITLE_CODE = re.compile(SUBTITLE_CODE_PATTERN)
# The picker's question, by what was chosen.
PICKER_QUESTION = {CHOICE_NONE: "Which language is missing?",
                   CHOICE_WRONG: "Which language has the wrong subtitles?",
                   CHOICE_SYNC: "Which language is out of sync?"}


def language_buttons(options: list[tuple[str, str]], callback_data
                     ) -> list[list[InlineKeyboardButton]]:
    """The picker's language buttons, two to a row: one per (code, name) of
    `options`, its label cut at SUBTITLE_LABEL_MAX and its callback data
    `callback_data(code)`."""
    buttons = [InlineKeyboardButton(
        (name if len(name) <= SUBTITLE_LABEL_MAX
         else name[:SUBTITLE_LABEL_MAX - 1] + "…"),
        callback_data=callback_data(code)) for code, name in options]
    return [buttons[i:i + 2] for i in range(0, len(buttons), 2)]


async def language_options(bot_data: dict, media: dict, season: Optional[int],
                           episode: Optional[int], user_langs: list[str]
                           ) -> list[tuple[str, str]]:
    """[(code2, name)] for a language picker: `user_langs` (the Reporter's own
    languages) first, then the languages already on the title's file, then
    every language the subtitle service has enabled; at most
    SUBTITLE_PICKER_MAX, each code once and only codes a button can carry.
    Reads that fail leave their part out."""
    bazarr = bot_data.get("bazarr")
    names = await language_names(bazarr) or {}
    ordered: list[str] = []

    def add(code) -> None:
        if (isinstance(code, str) and _SUBTITLE_CODE.fullmatch(code)
                and code not in ordered):
            ordered.append(code)

    for code in user_langs:
        add(code)
    try:
        target = await resolve_target(bot_data, media, season, episode)
        row = await read_subtitles(bazarr, target.item_kind, target.item_id)
        for s in (row.subtitles if row is not None else []):
            add(s.code2)
    except Exception:
        logger.info("Subtitle fix: could not read the languages on the file",
                    exc_info=True)
    for code in sorted(names, key=lambda c: names[c].lower()):
        add(code)
    return [(c, names.get(c, c)) for c in ordered[:SUBTITLE_PICKER_MAX]]


@dataclass(frozen=True)
class Refusal:
    """Why a language cannot be fixed this way: the text, whether No
    subtitles is offered beside Report to Admin (the Reporter's flow), and
    whether Wrong subtitles and Out of sync are (the file already has a
    separate subtitle in the language)."""
    text: str
    offer_missing: bool = False
    offer_fixes: bool = False


def admin_already_has_text(name: str, builtin: bool = False) -> str:
    """What the Admin reads when Search subtitles meets a language the file
    already has. `builtin`: only a built-in subtitle has it, which Replace
    and Sync refuse."""
    if builtin:
        return (f"The file already has {name} subtitles, built into the "
                "video, so a search would find nothing new and they can't "
                "be replaced or re-timed.")
    return (f"The file already has {name} subtitles, so a search would find "
            "nothing new. Use Replace subtitles or Sync subtitles for them "
            "instead.")


def admin_no_separate_text(name: str, state: str) -> str:
    """What the Admin reads when Replace or Sync subtitles has no separate
    subtitle to work on (`state` from separate_state: "builtin" or "none")."""
    if state == "builtin":
        return (f"The {name} subtitles on this file are built into the "
                "video, so they can't be replaced or re-timed.")
    return (f"This file has no {name} subtitles to fix. Use Search subtitles "
            "to look for them.")


async def language_refusal(bot_data: dict, media: dict, season: Optional[int],
                           episode: Optional[int], choice: str, code: str,
                           *, admin: bool = False) -> Optional[Refusal]:
    """None when the chosen fix can go ahead for `code`. No subtitles is
    refused when the title's file already has the language (this fix is for
    a missing one); Wrong subtitles and Out of sync are refused when the file
    has no separate subtitle in it (none, or only a built-in one), and for a
    Reporter, when it has none, No subtitles is offered too. A file that
    cannot be read is not a refusal: the Fix checks again before it sends
    anything. `admin` words the refusal for the Admin's Fix menu."""
    bazarr = bot_data.get("bazarr")
    if bazarr is None and choice == CHOICE_NONE:
        return None
    try:
        target = await resolve_target(bot_data, media, season, episode)
        row = await read_subtitles(bazarr, target.item_kind, target.item_id)
    except Exception:
        logger.info("Subtitle fix: could not read the languages on the file",
                    exc_info=True)
        return None
    if row is None:
        return None
    if choice == CHOICE_NONE:
        if _count(row.subtitles, code) == 0:
            return None
        name = (await language_names(bazarr) or {}).get(code, code)
        if admin:
            return Refusal(admin_already_has_text(
                name, separate_state(row.subtitles, code) == "builtin"))
        # Wrong subtitles and Out of sync can only be refused again when the
        # language is built in only, so they are offered for a separate one.
        fixable = separate_state(row.subtitles, code) == "ok"
        return Refusal(already_has_text(name, fixable), offer_fixes=fixable)
    state = separate_state(row.subtitles, code)
    if state == "ok":
        return None
    name = (await language_names(bazarr) or {}).get(code, code)
    if admin:
        return Refusal(admin_no_separate_text(name, state))
    # No subtitles only helps when the file has none in the language: with a
    # built-in one it would be refused as already on the file.
    return Refusal(no_separate_text(name, state),
                   offer_missing=state == "none")


def started_text(choice: str, outcome: StartOutcome, name: str
                 ) -> tuple[list[str], str]:
    """The reply lines and the Seerr note for a fix that started (or may
    have), by choice and by how a replace began (`outcome.how`)."""
    maybe = outcome.status == MAYBE
    if maybe:
        what = {CHOICE_NONE: f"a search for {name} subtitles",
                CHOICE_WRONG: f"a replacement of the {name} subtitles",
                CHOICE_SYNC: f"a sync of the {name} subtitles"}[choice]
        return ([f"⚠️ Subtitle fix: {outcome.message}"],
                f"Subtitle fix requested by reporter: {what} may have "
                "started (it could not be confirmed). The video was not "
                "touched.")
    if choice == CHOICE_WRONG and outcome.how == "blacklisted":
        return ([f"🔧 Subtitle fix: removed the {name} subtitle and marked "
                 "it so it won't be picked again, and started a search for a "
                 "new one. The video is left alone."],
                f"Subtitle fix requested by reporter: the {name} subtitle "
                "was removed and marked so it won't be picked again, and a "
                "search for a new one was started. The video was not "
                "touched.")
    if choice == CHOICE_WRONG:
        return ([f"🔧 Subtitle fix: removed the {name} subtitle and started "
                 "a search for a new one. The video is left alone."],
                f"Subtitle fix requested by reporter: the {name} subtitle "
                "was removed and a search for a new one was started. The "
                "video was not touched.")
    if choice == CHOICE_SYNC:
        return ([f"🔧 Subtitle fix: sync started for the {name} subtitles. "
                 "The video is left alone."],
                f"Subtitle fix requested by reporter: a sync of the {name} "
                "subtitles was started. The video was not touched.")
    return ([f"🔧 Subtitle fix: searching for {name} subtitles. The video is "
             "left alone."],
            f"Subtitle fix requested by reporter: a search for {name} "
            "subtitles was started. The video was not touched.")


def watch_line(choice: str) -> str:
    """The line that says a DM comes when the fix has shown its result (or
    after the poll's time limit)."""
    return ("🔔 I'll DM you when "
            + ("the sync is done" if choice == CHOICE_SYNC
               else "the new subtitle turns up" if choice == CHOICE_WRONG
               else "the subtitle turns up")
            + f" (or after {timeout_minutes_text(choice)}).")


_NOT_FOLLOWED = ("⚠️ This fix can't be followed. No completion message will "
                 "come, so check the subtitles later")
NOT_FOLLOWED_LINE = _NOT_FOLLOWED + " and ask the Admin if they don't turn up."
ADMIN_NOT_FOLLOWED_LINE = _NOT_FOLLOWED + "."


@dataclass(frozen=True)
class FixRun:
    """How `run_fix` went. `started` is True when the fix started or may have
    (a lost answer): `message` is then empty and `outcome` says which. When it
    did not start, `message` says why in words a Reporter or the Admin can
    read.
    `pending_id` is the poller row, None when it could not be saved
    (`started` is still True: the fix may be running unwatched)."""
    started: bool
    message: str = ""
    outcome: Optional[StartOutcome] = None
    name: str = ""
    pending_id: Optional[int] = None


async def run_fix(bot_data: dict, store, *, user_id: int, chat_id: int,
                  media: dict, season: Optional[int], episode: Optional[int],
                  language: str, label: str, ticket_id: int,
                  ticket_url: str, choice: str,
                  event_id: Optional[int]) -> FixRun:
    """Start one subtitle fix of `choice` for `language` on a title whose Fix
    use (`event_id`, the autofix_events row) is already logged, and save the
    poller row. The caller holds the per-title lock and logs the use. A fix
    that did not start gives the use back (release_autofix); one that may have
    started keeps it. A fix for the same title and language while another is
    pending is refused. Never raises."""
    started = False
    name = language
    outcome: Optional[StartOutcome] = None
    try:
        target = await resolve_target(bot_data, media, season, episode)
        names = await language_names(bot_data.get("bazarr")) or {}
        name = names.get(language, language)
        if await store.has_pending_subtitle_search(
                target.item_kind, target.item_id, language):
            msg = (f"a fix for {name} subtitles is already running for "
                   "this title, so I didn't start another.")
        else:
            if choice == CHOICE_WRONG:
                outcome = await start_replace(bot_data, target, language)
            elif choice == CHOICE_SYNC:
                outcome = await start_sync(bot_data, target, language)
            else:
                outcome = await start_search(bot_data, target, language, name)
            started = outcome.status != FAILED
            if not started:
                msg = outcome.message
    except SubtitleFixError as exc:
        msg = exc.message
    except Exception as exc:
        logger.exception("subtitle fix raised")
        msg = user_friendly_message(exc)
    if not started:
        if user_id == bot_data.get("admin_id"):
            msg = msg.removesuffix(_REPORT_OPEN)
        if event_id is not None:
            try:
                await store.release_autofix(event_id)
            except Exception:
                logger.exception("couldn't release the subtitle fix use")
        return FixRun(False, msg, None, name)
    try:
        # The file the search starts on: a poll that finds another file, or
        # none, stops the search.
        file_marker = await read_file_marker(
            bot_data, target.item_kind, target.item_id) or ""
    except Exception:
        file_marker = ""
    try:
        pending_id = await store.add_pending_subtitle_search(
            chat_id=chat_id, user_id=user_id, item_kind=target.item_kind,
            item_id=target.item_id, language=language, language_name=name,
            baseline=outcome.baseline, label=label, ticket_id=ticket_id,
            ticket_url=ticket_url, timeout_minutes=timeout_minutes(choice),
            event_id=event_id, file_marker=file_marker,
            fix_kind=FIX_KIND_FOR_CHOICE[choice],
            baseline_marker=outcome.marker)
    except Exception:
        logger.exception("failed to enqueue the subtitle search")
        return FixRun(True, "", outcome, name, None)
    return FixRun(True, "", outcome, name, pending_id)


# The poller

def _card_text(search, line: str) -> str:
    return (f"🔧 Subtitle fix for #{search.ticket_id}: "
            f"<b>{html.escape(search.label)}</b>\n{line}")


def _ticket_line(search) -> list[str]:
    return [f"Ticket: {html.escape(search.ticket_url)}"] if search.ticket_url \
        else []


async def _paint_card(ctx, search, line: str) -> None:
    """Edit the Progress card to its final line, keeping its keyboard.
    Non-fatal: the DM is the guaranteed message."""
    if not search.message_id:
        return
    try:
        markup = (InlineKeyboardMarkup.de_json(json.loads(search.reply_markup),
                                               ctx.bot)
                  if search.reply_markup else None)
        await ctx.bot.edit_message_text(
            chat_id=search.chat_id, message_id=search.message_id,
            text=_card_text(search, line), parse_mode="HTML",
            reply_markup=markup)
    except Exception as exc:
        logger.debug("subtitle fix card paint failed (non-fatal)",
                     exc_info=exc)


async def _comment(ctx, search, text: str) -> None:
    """Add a comment to the Seerr Ticket as the person who started the fix
    when they are still Linked, else as the Admin. A note written "requested
    by reporter" says "requested by the Admin" when the Admin started it.
    Never raises."""
    seerr = ctx.bot_data.get("seerr")
    if seerr is None:
        return
    if search.user_id == ctx.bot_data.get("admin_id"):
        # A fix the Admin started (their own report, or their Fix menu).
        text = text.replace("requested by reporter", "requested by the Admin",
                            1)
    try:
        link = await ctx.bot_data["store"].get(search.user_id)
        token = link.plex_token if link is not None else None
        await seerr.add_issue_comment(search.ticket_id, text,
                                      as_plex_token=token)
    except Exception:
        logger.exception("couldn't add the subtitle note to ticket #%d",
                         search.ticket_id)


async def _send(ctx, search, lines: list[str],
                keyboard: list[list[InlineKeyboardButton]]) -> None:
    try:
        await send_result_by_dm(
            ctx, chat_id=search.chat_id, user_id=search.user_id,
            text="\n".join(lines),
            reply_markup=InlineKeyboardMarkup(keyboard))
    except Exception as exc:
        logger.exception("subtitle fix DM failed for search %d", search.id,
                         exc_info=exc)


async def _finish_found(ctx, search) -> None:
    if not await ctx.bot_data["store"].finish_subtitle_search(
            search.id, OUTCOME_COMPLETE):
        return
    name = html.escape(search.language_name)
    choice = _choice_of(search)
    if choice == CHOICE_WRONG:
        card = f"🎉 The {name} subtitles were replaced."
        note = (f"Subtitle fix requested by reporter: the "
                f"{search.language_name} subtitles were replaced with a new "
                "one. The video was not touched.")
        head = (f"🎉 Subtitle fix complete: <b>{html.escape(search.label)}"
                f"</b> has new {name} subtitles.")
    elif choice == CHOICE_SYNC:
        card = f"🎉 The {name} subtitles were synced."
        note = (f"Subtitle fix requested by reporter: the "
                f"{search.language_name} subtitles were synced. The video "
                "was not touched.")
        head = (f"🎉 Subtitle fix complete: the {name} subtitles for "
                f"<b>{html.escape(search.label)}</b> were synced.")
    else:
        card = f"🎉 Found {name} subtitles."
        note = (f"Subtitle fix requested by reporter: "
                f"{search.language_name} subtitles were found and added. "
                "The video was not touched.")
        head = (f"🎉 Subtitle fix complete: <b>{html.escape(search.label)}"
                f"</b> now has {name} subtitles.")
    await _paint_card(ctx, search, card)
    await _comment(ctx, search, note)
    # The Admin's Fix on a Ticket the Admin did not file is worded as the
    # fixer, like the completion DM of an Admin's Redownload.
    reporter = (await read_ticket_reporter(ctx, search.ticket_id)
                if search.user_id == ctx.bot_data.get("admin_id") else None)
    words = completion_words(reporter)
    keyboard = [[
        InlineKeyboardButton(
            words.yes_label,
            callback_data=f"{RESOLVE}:{search.ticket_id}:yes"),
        InlineKeyboardButton(
            words.no_label,
            callback_data=f"{RESOLVE}:{search.ticket_id}:no")]]
    if search.user_id != ctx.bot_data.get("admin_id"):
        keyboard.append([ask_admin_button(search.ticket_id, ASK_LABEL)])
    await _send(ctx, search, [
        head, *_ticket_line(search), "",
        words.question], keyboard)


async def _finish_unfound(ctx, search, outcome: str, card: str, head: str,
                          note: str, give_back: bool = True) -> None:
    """End a fix that did not finish (timeout, or the file changed): the use
    is given back to a Reporter unless `give_back` is False, the card, the
    Ticket and the Reporter's DM say `card`, `note` and `head`."""
    admin_id = ctx.bot_data.get("admin_id")
    refund = give_back and search.user_id != admin_id
    if not await ctx.bot_data["store"].finish_subtitle_search(
            search.id, outcome, refund=refund):
        return
    await _paint_card(ctx, search, card)
    await _comment(ctx, search, note)
    settings = ctx.bot_data["settings_store"].settings
    lines = [head]
    if refund and not getattr(settings, "daily_autofix_unlimited", False):
        lines.append("That use was given back, so it doesn't count against "
                     "your daily limit.")
    lines += [*_ticket_line(search), "",
              "Want to add a note to the ticket?"
              if search.user_id == admin_id
              else "Want to add a comment for the admin to follow up?"]
    keyboard = [[InlineKeyboardButton(
        "💬 Add a comment",
        callback_data=f"{RESOLVE}:{search.ticket_id}:no"),
        InlineKeyboardButton(
            "🙅 No, leave it",
            callback_data=f"{RESOLVE}:{search.ticket_id}:skip")]]
    if search.user_id != admin_id:
        keyboard.append([ask_admin_button(search.ticket_id, ASK_LABEL)])
    await _send(ctx, search, lines, keyboard)


async def _finish_timeout(ctx, search, checked: bool) -> None:
    """The deadline passed. `checked` is True when the last read worked; when
    it did not, the text says the check could not be made."""
    name = html.escape(search.language_name)
    choice = _choice_of(search)
    window = timeout_minutes_text(choice)
    label = html.escape(search.label)
    plain = search.language_name
    if not checked:
        card = f"⏱️ Couldn't check for {name} subtitles in {window}."
        head = (f"⏱️ Couldn't check whether {name} subtitles turned up for "
                f"<b>{label}</b> in {window}.")
        note = (f"Subtitle fix requested by reporter: no {plain} subtitle "
                f"was confirmed within {window} (the check itself could not "
                "be made).")
    elif choice == CHOICE_SYNC:
        card = (f"⏱️ I couldn't confirm the {name} subtitles were synced "
                f"after {window}.")
        head = (f"⏱️ I couldn't confirm the {name} subtitles for "
                f"<b>{label}</b> were synced after {window}.")
        note = (f"Subtitle fix requested by reporter: a sync of the {plain} "
                f"subtitles was not confirmed within {window}.")
    elif choice == CHOICE_WRONG:
        card = f"⏱️ No new {name} subtitle was found after {window}."
        head = (f"⏱️ No new {name} subtitle was found for <b>{label}</b> "
                f"after {window}.")
        note = (f"Subtitle fix requested by reporter: no new {plain} "
                f"subtitle was found within {window}.")
    else:
        card = f"⏱️ No {name} subtitle was found after {window}."
        head = f"⏱️ No {name} subtitle was found for <b>{label}</b> after {window}."
        note = (f"Subtitle fix requested by reporter: no {plain} subtitle "
                f"was found within {window}.")
    # A sync may have run without a history row, so its use is kept.
    await _finish_unfound(ctx, search, OUTCOME_TIMEOUT, card, head, note,
                          give_back=choice != CHOICE_SYNC)


_STOPPED_WORD = {CHOICE_NONE: "search", CHOICE_WRONG: "replacement",
                 CHOICE_SYNC: "sync"}


async def _finish_file_changed(ctx, search) -> None:
    """The title's file is gone or was replaced: the baseline no longer
    describes it, so the fix stops without a verdict. The use is given back
    for a search or replace; a sync keeps it, like its timeout, because it
    may have run."""
    label = html.escape(search.label)
    choice = _choice_of(search)
    word = _STOPPED_WORD[choice]
    await _finish_unfound(
        ctx, search, OUTCOME_FAILED,
        f"⏹️ The file changed, so I stopped waiting for the {word}.",
        f"⏹️ The file for <b>{label}</b> changed, so I stopped waiting for "
        f"the {word}.",
        f"Subtitle fix requested by reporter: the video's file changed, so "
        f"I stopped waiting for the subtitle {word}.",
        give_back=choice != CHOICE_SYNC)


def _seconds_past_deadline(search) -> float:
    """Seconds since the row's deadline (negative before it). A deadline that
    cannot be read counts as long passed: it is the only time bound, and a
    row without one would be polled for ever."""
    try:
        deadline = datetime.fromisoformat(
            search.timeout_at.replace(" ", "T")).replace(tzinfo=timezone.utc)
    except Exception:
        logger.exception("timeout parse failed for subtitle search %d; "
                         "treating it as timed out", search.id)
        return float("inf")
    return (datetime.now(timezone.utc) - deadline).total_seconds()


async def _file_changed(ctx, search) -> bool:
    """True when the video's file is gone or is not the one the search
    started on. A check that cannot be made, or a row that never read the
    file, is not a change."""
    try:
        marker = await read_file_marker(ctx.bot_data, search.item_kind,
                                        search.item_id)
    except Exception:
        logger.debug("subtitle search %d: the file check failed", search.id,
                     exc_info=True)
        return False
    return marker is None or (bool(search.file_marker)
                              and marker != search.file_marker)


def _is_done(search, row, history: list) -> bool:
    """True when the title now shows what the fix was after (see the module
    docstring). `history` is the title's history, read for a replace or sync."""
    if search.fix_kind == KIND_SUBTITLE_REPLACE:
        if not separate_subtitles(row.subtitles, search.language):
            return False
        if has_new_separate(row.subtitles, search.language,
                            search.baseline_marker):
            return True
        marker = _read_marker(search.baseline_marker)
        if isinstance(marker.get("all"), list):
            downloads_before = marker.get("downloads")
            return (isinstance(downloads_before, int)
                    and download_count(history, search.language)
                    > downloads_before)
        # An older row: its counts were of rows, so rows are counted here
        # too: those of its slot's flag, and plain ones for a
        # hearing-impaired slot.
        hi = bool(marker.get("hi", False))
        plain_before = marker.get("plain_downloads")
        return (_download_rows(history, search.language, hi)
                > search.baseline
                or (hi and isinstance(plain_before, int)
                    and _download_rows(history, search.language, False)
                    > plain_before))
    if search.fix_kind == KIND_SUBTITLE_SYNC:
        path = _read_marker(search.baseline_marker).get("path")
        return synced_count(history, search.language, path) > search.baseline
    return _count(row.subtitles, search.language) > search.baseline


async def _tick_one(ctx, search) -> None:
    bazarr = ctx.bot_data.get("bazarr")
    row = None
    history: list = []
    read_ok = False
    if bazarr is not None:
        try:
            row = await read_subtitles(bazarr, search.item_kind,
                                       search.item_id)
            if row is not None and search.fix_kind in (KIND_SUBTITLE_REPLACE,
                                                       KIND_SUBTITLE_SYNC):
                history = await read_history(bazarr, search.item_kind,
                                             search.item_id)
            read_ok = True
        except _BazarrDown:
            logger.debug("subtitle search %d: the check got no answer",
                         search.id)
        except Exception:
            # A client closed by a settings reload mid-call lands here too:
            # the next tick uses the new one.
            logger.warning("subtitle search %d: the check failed",
                           search.id, exc_info=True)
    if read_ok and (row is None or await _file_changed(ctx, search)):
        await _finish_file_changed(ctx, search)
        return
    if read_ok and _is_done(search, row, history):
        await _finish_found(ctx, search)
        return
    late = _seconds_past_deadline(search)
    if late >= 0 and (read_ok or late >= SUBTITLE_GRACE_S):
        await _finish_timeout(ctx, search, read_ok)


async def poll_subtitle_searches(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """One tick over the searches still pending. Never raises."""
    try:
        pending = await ctx.bot_data["store"].list_pending_subtitle_searches()
    except Exception:
        logger.exception("couldn't list the pending subtitle searches")
        return
    for search in pending:
        if search.id in _inflight:
            continue
        _inflight.add(search.id)
        try:
            await _tick_one(ctx, search)
        except Exception:
            logger.exception("subtitle search %d: the tick failed", search.id)
        finally:
            _inflight.discard(search.id)
