"""Async Bazarr API client: the reads the connection Test needs, the reads of a
title's subtitles, history and language profile, and the calls that change a
title's subtitles (a one-language search, a blacklist, a delete and a sync).

Bazarr takes its key in the `X-API-KEY` header and answers under `/api`. Its
list endpoints wrap rows as `{"data": [...]}`; the languages and language
profiles lists are bare arrays. Every shape here was read from Bazarr's source
(commit bfe4593), not from a live Bazarr.

The calls here that change anything in Bazarr: the search start
(`start_episode_search`, `start_movie_search`), which queues a search inside
Bazarr and answers at once whether or not the job later finds anything; the
subtitle blacklist (`blacklist_*_subtitle`), which deletes the subtitle file,
records it as blacklisted and then runs Bazarr's own search for the title's
missing languages before it answers; the subtitle delete (`delete_*_subtitle`);
and the sync start (`start_subtitle_sync`), which queues a job and answers 204
at once.

Two writes to Bazarr's settings. `set_enabled_languages` is called only from
the Admin panel, never from a User's tap. Bazarr's save replaces its whole list
of enabled languages with the one sent (read from `post` in
bazarr/api/system/settings.py, commit bfe4593), so the client sends the full
list and no other settings field. `set_language_profiles` writes Bazarr's
language profiles, and the same `post` makes that a replace of the whole
profile table: a profile missing from the list sent is deleted, one present is
updated from the fields sent. A caller therefore reads the profiles fresh and
sends every one back plus the new one, content kept: a basic profile as
listed, an enhanced one in the grouped form the save takes (see
bot/title_languages.py).
Both settings writes run under `settings_write_lock()`. `set_series_profile`
and `set_movie_profile` give one title a profile (POST /series and /movies,
whose form fields are `seriesid`, `radarrid` and `profileid`).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import weakref
from dataclasses import dataclass, field
from typing import Optional

import httpx

from http_util import PermanentAPIError, execute, json_or_raise

logger = logging.getLogger("usher." + __name__)

_SERVICE = "Bazarr"

_WRITE_LOCKS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


ANY_CUTOFF = 65535


def profile_item_flag(item: dict, key: str) -> str:
    """A profile item's flag (forced, hi, audio_exclude, audio_only_include)
    as lower case text: Bazarr sends "True" and "False" as strings, and a
    missing or null flag reads as "false"."""
    value = item.get(key)
    return str(value if value is not None else "False").strip().lower()


def _plain_language(item) -> Optional[str]:
    """The lower case language of a profile item Bazarr looks for whatever the
    audio and not forced-only (hearing-impaired counts), else None."""
    if not isinstance(item, dict) or not isinstance(item.get("language"), str):
        return None
    if not item["language"] or any(
            profile_item_flag(item, k) == "true"
            for k in ("forced", "audio_exclude", "audio_only_include")):
        return None
    return item["language"].lower()


def _group_needs_language(items: list, operator, code: str) -> bool:
    """True when a group of `items` joined by `operator` can only be
    satisfied once a `code` subtitle is there: an OR group whose every item is
    a plain `code` item, or any other group holding one."""
    langs = [_plain_language(i) for i in items]
    if operator == "OR":
        return bool(langs) and all(lang == code for lang in langs)
    return code in langs


def _groups_and_stops(profile: dict) -> tuple[list, list]:
    """(groups, stops) of a profile, each a list of (items, operator). A basic
    profile is one AND group of its items. The stops are what meets its
    cutoff: none without one; for 65535 each item (basic) or each group
    (enhanced); otherwise the item or group of that id, none when no id
    matches."""
    cutoff = profile.get("cutoff")
    if not isinstance(cutoff, int) or isinstance(cutoff, bool):
        cutoff = None
    groups = profile.get("groups")
    if isinstance(groups, list):
        pairs = [(g, (g["items"], g.get("operator"))) for g in groups
                 if isinstance(g, dict) and isinstance(g.get("items"), list)]
        if not cutoff:
            return [p for _, p in pairs], []
        return [p for _, p in pairs], [
            p for g, p in pairs if cutoff == ANY_CUTOFF or g.get("id") == cutoff]
    items = profile.get("items")
    items = [i for i in items if isinstance(i, dict)] if isinstance(
        items, list) else []
    if not cutoff:
        return [(items, "AND")], []
    return [(items, "AND")], [
        ([i], "OR") for i in items
        if cutoff == ANY_CUTOFF or i.get("id") == cutoff]


def searched_languages(profile: dict) -> set[str]:
    """The languages (lower case) Bazarr keeps looking for on a title with
    this profile (as get_language_profiles lists it) until a subtitle in that
    language is there: a plain item in a group that needs it, when every way
    the profile's cutoff can be met needs it too. Bazarr's rule, read at
    v1.6.2 (bazarr/app/database.py get_profile_cutoff, bazarr/subtitles/
    indexer/series.py list_missing_subtitles) and at v1.6.3 and v1.6.4-beta.8
    (bazarr/subtitles/indexer/profile_requirements.py): a met cutoff leaves
    nothing missing, and an OR group is satisfied by any one of its items."""
    groups, stops = _groups_and_stops(profile)
    found: set[str] = set()
    for items, operator in groups:
        for code in {_plain_language(i) for i in items} - {None}:
            if _group_needs_language(items, operator, code) and all(
                    _group_needs_language(s_items, s_op, code)
                    for s_items, s_op in stops):
                found.add(code)
    return found


def _as_saved(profile: dict) -> dict:
    """A profile as listed, in the form Bazarr's settings save takes: an
    enhanced one (listed with `groups`) sends {"groups": [...]} as its items
    and profileType "enhanced"; any other is sent as listed."""
    groups = profile.get("groups")
    if not isinstance(groups, list):
        return profile
    out = {k: v for k, v in profile.items() if k != "groups"}
    out["items"] = {"groups": groups}
    out["profileType"] = "enhanced"
    return out


def settings_write_lock() -> asyncio.Lock:
    """The lock every write to Bazarr's settings route runs under (the Admin
    panel's language changes and Usher's profile changes), one for each event
    loop. A write that replaces a whole list reads it fresh inside the lock,
    so two of them cannot each send a list the other has made stale."""
    loop = asyncio.get_running_loop()
    lock = _WRITE_LOCKS.get(loop)
    if lock is None:
        lock = _WRITE_LOCKS[loop] = asyncio.Lock()
    return lock


class SettingsBusy(Exception):
    """settings_write_lock() could not be taken in time."""


@contextlib.asynccontextmanager
async def settings_write_lock_within(seconds: float):
    """settings_write_lock(), held for the block, but waited for at most
    `seconds`: raises SettingsBusy when another writer still holds it."""
    lock = settings_write_lock()
    try:
        await asyncio.wait_for(lock.acquire(), seconds)
    except asyncio.TimeoutError:
        raise SettingsBusy() from None
    try:
        yield
    finally:
        lock.release()


# Series and movie lists are read a page at a time, capped so a pathological
# answer cannot spin forever (200 x 500 = 100,000 titles).
_PAGE_SIZE = 500
_MAX_PAGES = 200

# The `profileid` filter on the series and movies lists arrived in Bazarr 1.6.1.
_PROFILE_FILTER_SINCE = (1, 6, 1)
# From 1.6.4 the settings save takes enhanced (grouped) profiles only.
_GROUPS_REQUIRED_SINCE = (1, 6, 4)

# The blacklist call answers only after Bazarr ran its own search, so it gets
# a longer wait than the client's other calls (the shared request ceiling in
# http_util still applies).
BLACKLIST_TIMEOUT_S = 55.0


class TitleNotSearchableError(Exception):
    """A search was refused before any call to Bazarr's search route: Bazarr
    does not know the title, or the title has no language profile (Bazarr's
    queued job would fail for it). `reason` is UNKNOWN or NO_PROFILE."""
    UNKNOWN = "unknown"
    NO_PROFILE = "no_profile"

    def __init__(self, reason: str):
        super().__init__("unknown to Bazarr" if reason == self.UNKNOWN
                         else "no language profile")
        self.reason = reason


@dataclass(frozen=True)
class SubtitleInfo:
    """One subtitle of a title: its language (Bazarr's code2), the forced and
    hearing-impaired flags, and the path of the separate file (None when the
    subtitle is built into the video). `file_size` and `sub_id` are Bazarr's
    recorded size and row id for it (None when Bazarr leaves them out)."""
    code2: str
    forced: bool = False
    hi: bool = False
    path: Optional[str] = None
    file_size: Optional[int] = None
    sub_id: Optional[int] = None


@dataclass(frozen=True)
class HistoryEntry:
    """One row of a title's subtitle history: Bazarr's `action` number (5 is a
    finished sync, 0 a delete; a download carries a provider and subtitle
    id), the language's code2 and flags, the provider and provider subtitle
    id (None when the row has none), the subtitle file's path and `when`,
    Bazarr's parsed_timestamp text for the row (None when it has none)."""
    action: int
    code2: str
    forced: bool = False
    hi: bool = False
    provider: Optional[str] = None
    subs_id: Optional[str] = None
    subtitles_path: Optional[str] = None
    when: Optional[str] = None


# Bazarr's history `action` for a subtitle that a sync finished on (what the
# subtitle syncer logs after it rewrote the file).
HISTORY_ACTION_SYNCED = 5

# Bazarr's history `action` for a subtitle file it deleted (logged with no
# provider and no subtitle id, only when the file was removed).
HISTORY_ACTION_DELETED = 0


@dataclass
class TitleSubtitles:
    """What Bazarr holds for one episode or movie: `item_id` is the Sonarr
    episode id or the Radarr movie id, `subtitles` are the subtitles it
    lists, and `profile_id` the title's language profile (None for none; only movies
    carry it, episodes are None)."""
    item_id: int
    subtitles: list[SubtitleInfo] = field(default_factory=list)
    profile_id: Optional[int] = None


class BazarrClient:
    def __init__(self, base_url: str, api_key: str, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=f"{self.base_url}/api",
            headers={"X-API-KEY": api_key, "Accept": "application/json"},
            timeout=timeout,
        )
        self._version: Optional[tuple[int, int, int]] = None
        self._version_read = False
        self._version_lock = asyncio.Lock()

    async def close(self) -> None:
        await self._client.aclose()

    async def _get(self, path: str, what: str, *, expect=dict,
                   params: Optional[dict] = None, retries: int = 3):
        r = await execute(self._client, "GET", path, service=_SERVICE,
                          params=params, retries=retries)
        return json_or_raise(r, service=_SERVICE, what=what, expect=expect)

    async def ping(self) -> str:
        """Return Bazarr's version string. Raises APIError on failure."""
        body = await self._get("/system/status", "system status")
        data = body.get("data")
        if not isinstance(data, dict):
            raise PermanentAPIError(
                "returned an unexpected response shape for system status",
                service=_SERVICE)
        return str(data.get("bazarr_version") or "?")

    async def get_health(self) -> list[dict]:
        """GET /system/health: Bazarr's own health issues, each with an
        `object` (what is affected) and an `issue` (what is wrong)."""
        body = await self._get("/system/health", "health")
        return _rows(body, "health")

    async def get_language_profiles(self) -> list[dict]:
        """GET /system/languages/profiles (a bare list): each profile has a
        profileId, a name and its `items` (one per language). From 1.6.3 a
        profile also has a profileType, and an enhanced one a `groups` list
        (each an id, an AND or OR operator and its items) with `items` the
        flat list of every group's items; on 1.6.4 every profile is
        enhanced (bazarr/app/database.py update_profile_id_list at v1.6.3 and
        v1.6.4-beta.8)."""
        return await self._get("/system/languages/profiles",
                               "language profiles", expect=list)

    async def get_languages(self) -> list[dict]:
        """GET /system/languages (a bare list): name, code2, code3 and
        `enabled` for every language Bazarr knows."""
        return await self._get("/system/languages", "languages", expect=list)

    async def set_enabled_languages(self, codes: list[str]) -> None:
        """POST /system/settings with only the `languages-enabled` form field,
        one value for each code2 in `codes`. Bazarr's save switches off every
        language and then switches on the ones sent, so `codes` is the whole
        list that should end up enabled, and an empty list is refused here
        because Bazarr ignores it. No other settings field is sent, so Bazarr
        leaves its other settings and its language profiles as they are. The
        list is absolute, so a retry after a failed attempt is safe."""
        if not codes:
            raise ValueError("at least one language must stay enabled")
        for code in codes:
            _check_language(code)
        await execute(self._client, "POST", "/system/settings",
                      service=_SERVICE, idempotent=True,
                      data={"languages-enabled": list(codes)})

    async def set_language_profiles(self, profiles: list[dict]) -> None:
        """POST /system/settings with only the `languages-profiles` form field:
        the JSON list of every profile that should exist afterwards. Bazarr
        replaces its whole profile table with it (a profile left out is
        deleted), so `profiles` must be every profile as just read from
        get_language_profiles, with any new one added. Each goes in the form
        the save takes (_as_saved): 1.6.3 and later list an enhanced profile
        with flat `items` plus `groups` but refuse it back flat with a 400
        (bazarr/api/system/settings.py validate_languages_profiles at v1.6.3
        and v1.6.4-beta.8). An empty list is refused here: Bazarr would
        delete every profile. No other settings field is sent. The list is
        absolute, so a retry after a failed attempt is safe."""
        if not profiles:
            raise ValueError("at least one language profile must be sent")
        await execute(self._client, "POST", "/system/settings",
                      service=_SERVICE, idempotent=True,
                      data={"languages-profiles": json.dumps(
                          [_as_saved(p) for p in profiles])})

    async def set_series_profile(self, series_ids: list[int],
                                 profile_ids: list[int]) -> None:
        """POST /series: give each Sonarr series id the language profile id at
        the same position (Bazarr pairs the two lists by position)."""
        await self._set_title_profiles("/series", "seriesid", series_ids,
                                       profile_ids)

    async def set_movie_profile(self, radarr_ids: list[int],
                                profile_ids: list[int]) -> None:
        """POST /movies: the movie form of set_series_profile (`radarrid`)."""
        await self._set_title_profiles("/movies", "radarrid", radarr_ids,
                                       profile_ids)

    async def _set_title_profiles(self, path: str, id_field: str,
                                  ids: list[int],
                                  profile_ids: list[int]) -> None:
        if not ids or len(ids) != len(profile_ids):
            raise ValueError("one profile id for each title is required")
        await execute(self._client, "POST", path, service=_SERVICE,
                      idempotent=True,
                      data={id_field: [int(i) for i in ids],
                            "profileid": [int(i) for i in profile_ids]})

    async def get_providers(self) -> list[dict]:
        """GET /providers: one row for each provider switched on in Bazarr,
        with `status` ("Good" unless throttled, then the reason) and `retry`
        (a phrase like "in 3 hours", "-" when none)."""
        body = await self._get("/providers", "providers")
        return _rows(body, "providers")

    async def count_titles_without_profile(self, kind: str) -> tuple[int, int]:
        """(titles with no language profile, titles in all) for "series" or
        "movies". A Bazarr of version 1.6.1 or later filters with
        `profileid=none` and sends the list's `total`, so two one-row requests
        (made together) give both numbers. An older Bazarr, a version that
        cannot be read, or a reply with no `total` is read in full: it pages
        through the list (at most 200 pages of 500) and counts a null profileId
        itself."""
        if await self._has_profile_filter():
            without, total = await self._filtered_totals(kind)
            if without is not None and total is not None:
                return without, total
        return await self._count_by_paging(kind)

    async def _parsed_version(self) -> Optional[tuple[int, int, int]]:
        """Bazarr's version as (major, minor, patch), read once per client
        from /system/status. None when it cannot be parsed, or when the read
        fails (a failed read is tried again next time)."""
        async with self._version_lock:
            if not self._version_read:
                try:
                    text = await self.ping()
                except Exception:
                    return None
                self._version = _parse_version(text)
                self._version_read = True
            return self._version

    async def _has_profile_filter(self) -> bool:
        """True when Bazarr's version is 1.6.1 or later; a version that cannot
        be read or parsed is False."""
        version = await self._parsed_version()
        return version is not None and version >= _PROFILE_FILTER_SINCE

    async def profiles_need_groups(self) -> bool:
        """True when Bazarr's version is 1.6.4 or later (betas included),
        whose settings save takes enhanced profiles only and reads a profile
        with no profileType as enhanced (bazarr/api/system/settings.py
        validate_languages_profiles, from v1.6.4-beta.0). A version that
        cannot be read or parsed is False."""
        version = await self._parsed_version()
        return version is not None and version >= _GROUPS_REQUIRED_SINCE

    async def _filtered_totals(self, kind: str
                               ) -> tuple[Optional[int], Optional[int]]:
        """(titles with no profile, titles in all), each None when Bazarr sent
        no whole-number `total` for it."""
        whole, without = await asyncio.gather(
            self._title_list(kind, length=1),
            self._title_list(kind, profileid="none", length=1))
        return _total(without), _total(whole)

    async def _count_by_paging(self, kind: str) -> tuple[int, int]:
        total = without = 0
        async for rows in self._title_pages(kind):
            total += len(rows)
            without += sum(1 for row in rows
                           if isinstance(row, dict)
                           and row.get("profileId") is None)
        return without, total

    async def _title_list(self, kind: str, **params) -> dict:
        """One call to the "series" or "movies" list (ValueError for any
        other kind)."""
        if kind not in ("series", "movies"):
            raise ValueError(kind)
        return await self._get(f"/{kind}", f"{kind} list", params=params)

    async def list_titles_without_profile(self, kind: str) -> list[int]:
        """The ids (Sonarr series ids for "series", Radarr movie ids for
        "movies") of the titles Bazarr holds with no language profile, paged
        the way count_titles_without_profile pages, asking for only those
        rows (`profileid=none`) and still dropping any row with a profile, for
        a Bazarr older than 1.6.1."""
        id_key = "sonarrSeriesId" if kind == "series" else "radarrId"
        out: list[int] = []
        async for rows in self._title_pages(kind, only_without=True):
            out += [row[id_key] for row in rows
                    if isinstance(row, dict) and row.get("profileId") is None
                    and isinstance(row.get(id_key), int)]
        return out

    async def _title_pages(self, kind: str, only_without: bool = False):
        """Yield each page of rows of the "series" or "movies" list, a page of
        _PAGE_SIZE at a time and at most _MAX_PAGES pages (ValueError for any
        other kind). `only_without` adds `profileid=none`, which a Bazarr
        older than 1.6.1 ignores."""
        previous = None
        for page in range(_MAX_PAGES):
            params = {"start": page * _PAGE_SIZE, "length": _PAGE_SIZE}
            if only_without:
                params["profileid"] = "none"
            body = await self._title_list(kind, **params)
            rows = _rows(body, f"{kind} list")
            if rows and rows == previous:
                break  # the server ignored start/length: same page again
            previous = rows
            yield rows
            if len(rows) < _PAGE_SIZE:
                break

    async def get_plex_refresh(self) -> dict:
        """Bazarr's Plex refresh switches, read only from GET /system/settings:
        {"use_plex", "update_movies", "update_series"} as booleans. The
        settings body is `{"general": {"use_plex"}, "plex":
        {"update_movie_library", "update_series_library"}}`."""
        body = await self._get("/system/settings", "settings")
        general = body.get("general") if isinstance(body.get("general"), dict) else {}
        plex = body.get("plex") if isinstance(body.get("plex"), dict) else {}
        return {
            "use_plex": bool(general.get("use_plex")),
            "update_movies": bool(plex.get("update_movie_library")),
            "update_series": bool(plex.get("update_series_library")),
        }

    async def _title_rows(self, path: str, id_param: str, id_key: str,
                          ids: list[int], what: str) -> list[dict]:
        """GET a list route filtered to `ids`, keeping only the rows whose
        `id_key` is one asked for (a server that ignored the filter cannot
        hand back other titles)."""
        wanted = {int(i) for i in ids}
        body = await self._get(path, what, params={id_param: sorted(wanted)})
        return [row for row in _rows(body, what)
                if isinstance(row, dict) and row.get(id_key) in wanted]

    async def get_episode_subtitles(
            self, episode_ids: list[int]) -> list[TitleSubtitles]:
        """GET /episodes?episodeid[]=...: the subtitles and missing subtitles
        of each given Sonarr episode id that Bazarr knows. An episode Bazarr
        does not know is left out; an empty list of ids makes no call."""
        if not episode_ids:
            return []
        rows = await self._title_rows("/episodes", "episodeid[]",
                                      "sonarrEpisodeId", episode_ids,
                                      "episode subtitles")
        return [_title_subtitles(row, row["sonarrEpisodeId"]) for row in rows]

    async def get_movie_subtitles(
            self, radarr_ids: list[int]) -> list[TitleSubtitles]:
        """GET /movies?radarrid[]=...: the subtitles, missing subtitles and
        language profile of each given Radarr movie id that Bazarr knows."""
        if not radarr_ids:
            return []
        rows = await self._title_rows("/movies", "radarrid[]", "radarrId",
                                      radarr_ids, "movie subtitles")
        return [_title_subtitles(row, row["radarrId"]) for row in rows]

    async def get_series_profile(
            self, series_id: int) -> tuple[bool, Optional[int]]:
        """(known to Bazarr, language profile id) of a Sonarr series, from
        GET /series?seriesid[]=. The profile id is None when the series has
        none. The episodes route does not carry the profile id."""
        rows = await self._title_rows("/series", "seriesid[]",
                                      "sonarrSeriesId", [series_id],
                                      "series profile")
        if not rows:
            return False, None
        return True, _profile_id(rows[0])

    async def get_movie_profile(
            self, radarr_id: int) -> tuple[bool, Optional[int]]:
        """(known to Bazarr, language profile id) of a Radarr movie, from
        GET /movies?radarrid[]=."""
        rows = await self._title_rows("/movies", "radarrid[]", "radarrId",
                                      [radarr_id], "movie profile")
        if not rows:
            return False, None
        return True, _profile_id(rows[0])

    async def start_episode_search(self, series_id: int, episode_id: int,
                                   language: str,
                                   profile_id: Optional[int] = None) -> None:
        """Queue a search for one plain (not forced, not hearing-impaired)
        subtitle language of an episode: PATCH /episodes/subtitles. Bazarr
        answers 204 with no body whatever the job later finds, so this says
        only that the search was queued. The series' profile is read first;
        a series Bazarr does not know, or that has no profile, raises
        TitleNotSearchableError before the PATCH is sent. A caller that has
        just read the profile passes `profile_id` and saves the second read;
        without one the client reads it itself, and a missing profile is
        refused either way."""
        _check_language(language)
        if profile_id is None:
            known, profile_id = await self.get_series_profile(series_id)
            if not known:
                raise TitleNotSearchableError(TitleNotSearchableError.UNKNOWN)
        if profile_id is None:
            raise TitleNotSearchableError(TitleNotSearchableError.NO_PROFILE)
        await execute(self._client, "PATCH", "/episodes/subtitles",
                      service=_SERVICE,
                      params={"seriesid": series_id, "episodeid": episode_id,
                              "language": language, "forced": "false",
                              "hi": "false"})

    async def start_movie_search(self, radarr_id: int, language: str,
                                 profile_id: Optional[int] = None) -> None:
        """Queue a search for one plain subtitle language of a movie:
        PATCH /movies/subtitles, with the same 204 and profile rules as
        start_episode_search (including `profile_id`)."""
        _check_language(language)
        if profile_id is None:
            known, profile_id = await self.get_movie_profile(radarr_id)
            if not known:
                raise TitleNotSearchableError(TitleNotSearchableError.UNKNOWN)
        if profile_id is None:
            raise TitleNotSearchableError(TitleNotSearchableError.NO_PROFILE)
        await execute(self._client, "PATCH", "/movies/subtitles",
                      service=_SERVICE,
                      params={"radarrid": radarr_id, "language": language,
                              "forced": "false", "hi": "false"})

    async def get_episode_history(self, episode_id: int) -> list[HistoryEntry]:
        """GET /episodes/history?episodeid=...: the subtitle history of one
        Sonarr episode, newest first. Rows of other episodes are dropped."""
        return await self._history("/episodes/history", "episodeid",
                                   "sonarrEpisodeId", episode_id,
                                   "episode history")

    async def get_movie_history(self, radarr_id: int) -> list[HistoryEntry]:
        """GET /movies/history?radarrid=...: the subtitle history of one
        Radarr movie, newest first. Rows of other movies are dropped."""
        return await self._history("/movies/history", "radarrid", "radarrId",
                                   radarr_id, "movie history")

    async def _history(self, path: str, id_param: str, id_key: str,
                       item_id: int, what: str) -> list[HistoryEntry]:
        body = await self._get(path, what, params={id_param: int(item_id)})
        return [e for e in (_history_entry(row) for row in _rows(body, what)
                            if isinstance(row, dict)
                            and row.get(id_key) == int(item_id))
                if e is not None]

    async def blacklist_episode_subtitle(
            self, series_id: int, episode_id: int, provider: str,
            subs_id: str, language: str, subtitles_path: str) -> None:
        """POST /episodes/blacklist: delete the episode's subtitle file at
        `subtitles_path` (as Bazarr's subtitles read reports it), blacklist
        the provider's subtitle `subs_id` for it and let Bazarr search for
        the profile's missing languages. Bazarr answers only after that
        search ran, so the request gets BLACKLIST_TIMEOUT_S."""
        _check_language(language)
        await execute(self._client, "POST", "/episodes/blacklist",
                      service=_SERVICE, timeout=BLACKLIST_TIMEOUT_S,
                      params={"seriesid": series_id, "episodeid": episode_id,
                              "provider": provider, "subs_id": subs_id,
                              "language": language,
                              "subtitles_path": subtitles_path})

    async def blacklist_movie_subtitle(
            self, radarr_id: int, provider: str, subs_id: str, language: str,
            subtitles_path: str) -> None:
        """POST /movies/blacklist: the movie form of
        blacklist_episode_subtitle."""
        _check_language(language)
        await execute(self._client, "POST", "/movies/blacklist",
                      service=_SERVICE, timeout=BLACKLIST_TIMEOUT_S,
                      params={"radarrid": radarr_id, "provider": provider,
                              "subs_id": subs_id, "language": language,
                              "subtitles_path": subtitles_path})

    async def delete_episode_subtitle(
            self, series_id: int, episode_id: int, language: str,
            forced: bool, hi: bool, subtitles_path: str) -> None:
        """DELETE /episodes/subtitles: delete one separate subtitle file of an
        episode through Bazarr. Not retried after the request was sent: a
        second delete of a file that is already gone would answer 500."""
        _check_language(language)
        await execute(self._client, "DELETE", "/episodes/subtitles",
                      service=_SERVICE, idempotent=False,
                      params={"seriesid": series_id, "episodeid": episode_id,
                              "language": language, "forced": _flag(forced),
                              "hi": _flag(hi), "path": subtitles_path})

    async def delete_movie_subtitle(
            self, radarr_id: int, language: str, forced: bool, hi: bool,
            subtitles_path: str) -> None:
        """DELETE /movies/subtitles: the movie form of
        delete_episode_subtitle."""
        _check_language(language)
        await execute(self._client, "DELETE", "/movies/subtitles",
                      service=_SERVICE, idempotent=False,
                      params={"radarrid": radarr_id, "language": language,
                              "forced": _flag(forced), "hi": _flag(hi),
                              "path": subtitles_path})

    async def start_subtitle_sync(
            self, item_kind: str, item_id: int, language: str,
            subtitles_path: str, forced: bool = False,
            hi: bool = False) -> None:
        """PATCH /subtitles with action=sync: queue a sync of one separate
        subtitle file against the video. `item_kind` is "episode" (item_id the
        Sonarr episode id) or "movie" (the Radarr id); `subtitles_path` is the
        path as Bazarr's subtitles read reports it (Bazarr checks it on its
        own disk). Bazarr answers 204 at once; no reference is sent, so its
        defaults pick one. A sync that worked shows later as a history row of
        action HISTORY_ACTION_SYNCED."""
        _check_language(language)
        if item_kind not in ("episode", "movie"):
            raise ValueError(f"not a title kind: {item_kind!r}")
        await execute(self._client, "PATCH", "/subtitles", service=_SERVICE,
                      params={"action": "sync", "type": item_kind,
                              "id": item_id, "language": language,
                              "path": subtitles_path,
                              "forced": "True" if forced else "False",
                              "hi": "True" if hi else "False"})


def _flag(value: bool) -> str:
    return "true" if value else "false"


def _history_entry(row: dict) -> Optional[HistoryEntry]:
    action = row.get("action")
    lang = row.get("language")
    if (not isinstance(action, int) or isinstance(action, bool)
            or not isinstance(lang, dict)
            or not isinstance(lang.get("code2"), str)):
        return None

    def text(key: str) -> Optional[str]:
        value = row.get(key)
        return value if isinstance(value, str) and value else None

    return HistoryEntry(action=action, code2=lang["code2"],
                        forced=bool(lang.get("forced")),
                        hi=bool(lang.get("hi")), provider=text("provider"),
                        subs_id=text("subs_id"),
                        subtitles_path=text("subtitles_path"),
                        when=text("parsed_timestamp"))


def _check_language(language: str) -> None:
    if not isinstance(language, str) or not (1 <= len(language) <= 16):
        raise ValueError(f"not a subtitle language code: {language!r}")


def _profile_id(row: dict) -> Optional[int]:
    value = row.get("profileId")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _subtitle_info(row) -> Optional[SubtitleInfo]:
    if not isinstance(row, dict):
        return None
    code2 = row.get("code2")
    if not isinstance(code2, str) or not code2:
        return None
    path = row.get("path")
    return SubtitleInfo(code2=code2, forced=bool(row.get("forced")),
                        hi=bool(row.get("hi")),
                        path=path if isinstance(path, str) and path else None,
                        file_size=_int_or_none(row.get("file_size")),
                        sub_id=_int_or_none(row.get("id")))


def _int_or_none(value) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _subtitle_list(rows) -> list[SubtitleInfo]:
    if not isinstance(rows, list):
        return []
    return [i for i in map(_subtitle_info, rows) if i is not None]


def _title_subtitles(row: dict, item_id: int) -> TitleSubtitles:
    return TitleSubtitles(item_id=item_id,
                          subtitles=_subtitle_list(row.get("subtitles")),
                          profile_id=_profile_id(row))


def _parse_version(text: str) -> Optional[tuple[int, int, int]]:
    """(major, minor, patch) from a Bazarr version such as "1.6.2", "v1.6.2"
    or "1.6.3-beta.54", else None."""
    found = re.match(r"v?(\d+)\.(\d+)\.(\d+)", text.strip())
    return tuple(int(n) for n in found.groups()) if found else None


def _total(body: dict) -> Optional[int]:
    """The list's `total` when Bazarr sent a whole number, else None."""
    return _int_or_none(body.get("total"))


def _rows(body: dict, what: str) -> list:
    rows = body.get("data")
    if not isinstance(rows, list):
        raise PermanentAPIError(
            f"returned an unexpected response shape for {what}",
            service=_SERVICE)
    return rows


def failure_text(exc: BaseException) -> str:
    """A plain reason a Bazarr Test failed, for the Admin: says a rejected
    key is a rejected key, and otherwise falls back to the shared wording."""
    from http_util import user_friendly_message
    status = getattr(exc, "status_code", None)
    if status in (401, 403):
        return (f"Bazarr rejected the API key (HTTP {status}). Check it in "
                "Bazarr: Settings, General, Security.")
    return user_friendly_message(exc, admin=True)


async def _no_read() -> None:
    return None


class _ReadTimedOut(Exception):
    """A read in collect_warnings ran past its own wait."""


async def collect_warnings(client: BazarrClient,
                           chosen_languages: Optional[list[str]] = None,
                           read_deadline_s: Optional[float] = None
                           ) -> list[str]:
    """What Bazarr is missing, as short sentences for the Test's detail line.
    `chosen_languages` are the code2s Users chose; when there are any, the
    languages list is read too and each one Bazarr has not enabled is a
    warning.
    Every read is its own try: a read that fails adds a warning saying so,
    and never turns a Test that reached Bazarr into a FAIL. The reads run
    together so a slow one does not add up. With `read_deadline_s`, each read
    has that long on its own: one that runs over adds its own "in time"
    warning and the others still report."""
    async def bound(read):
        if read_deadline_s is None:
            return await read
        task = asyncio.ensure_future(read)
        try:
            done, _ = await asyncio.wait({task}, timeout=read_deadline_s)
            if not done:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                raise _ReadTimedOut
        finally:
            task.cancel()
        return task.result()

    results = await asyncio.gather(
        bound(client.get_health()), bound(client.get_language_profiles()),
        bound(client.get_providers()),
        bound(client.count_titles_without_profile("series")),
        bound(client.count_titles_without_profile("movies")),
        bound(client.get_plex_refresh()),
        bound(client.get_languages() if chosen_languages else _no_read()),
        return_exceptions=True)
    health, profiles, providers, series, movies, plex, languages = results
    out: list[str] = []

    def unread(label: str, exc: BaseException) -> None:
        logger.info("Bazarr Test: could not read %s (%s)", label,
                    type(exc).__name__)
        late = " in time" if isinstance(exc, _ReadTimedOut) else ""
        out.append(f"Could not read Bazarr's {label}{late}.")

    if isinstance(health, BaseException):
        unread("health", health)
    else:
        for item in health:
            if not isinstance(item, dict):
                continue
            what, issue = item.get("object"), item.get("issue")
            out.append(f"Bazarr health: {what}: {issue}" if what and issue
                       else f"Bazarr health: {what or issue or 'an issue'}")

    if isinstance(profiles, BaseException):
        unread("language profiles", profiles)
    elif not profiles:
        out.append("Bazarr has no language profiles.")

    for label, noun, result in (("shows", "series", series),
                                ("movies", "movies", movies)):
        if isinstance(result, BaseException):
            unread(f"{noun} list", result)
            continue
        without, total = result
        if without:
            out.append(f"No language profile on {without} of {total} {label}.")

    if isinstance(providers, BaseException):
        unread("providers", providers)
    elif not providers:
        out.append("No subtitle providers are on in Bazarr.")
    else:
        for p in providers:
            if not isinstance(p, dict):
                continue
            status = p.get("status")
            if status and status != "Good":
                retry = p.get("retry")
                when = f", retry {retry}" if retry and retry != "-" else ""
                out.append(f"Provider {p.get('name', '?')} is throttled "
                           f"({status}{when}).")

    if isinstance(plex, BaseException):
        unread("settings", plex)
    else:
        if not plex["use_plex"]:
            out.append("Bazarr's Plex connection is off, so new subtitles "
                       "won't show in Plex until a scan.")
        else:
            off = [n for n, k in (("movies", "update_movies"),
                                  ("shows", "update_series")) if not plex[k]]
            if off:
                out.append("Bazarr's Plex library refresh is off for "
                           f"{' and '.join(off)}, so new subtitles won't "
                           "show in Plex until a scan.")
    if chosen_languages:
        if isinstance(languages, BaseException):
            unread("languages", languages)
        else:
            known = {row.get("code2"): row for row in languages
                     if isinstance(row, dict)}
            for code in chosen_languages:
                row = known.get(code)
                if row is not None and row.get("enabled"):
                    continue
                label = (f"{row.get('name')} ({code})"
                         if row is not None and row.get("name") else code)
                out.append("A language a User chose is not enabled in "
                           f"Bazarr: {label}.")
    return out
