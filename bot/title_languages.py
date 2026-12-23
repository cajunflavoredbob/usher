"""Subtitle languages on titles: on a Request or a Subscribe, Usher adds the
User's Subtitle languages plus the Admin's Always get languages to the title's
language profile in the subtitle service. It only ever adds.

A title's languages live in a language profile (a bundle of languages the
service works from). Adding means giving the title a profile that holds what
it had plus the new languages, with no cutoff and no either-or group that
lets the service stop before a new language (see plan_profile): an existing
profile that matches it, or a new one named "Usher: English + Spanish". The
service replaces its whole profile table when one is written (see
bazarr.set_language_profiles), so a new profile is written by reading every
profile fresh and sending them all back plus the new one, content kept (an
enhanced profile in the grouped form the save takes), under
bazarr.settings_write_lock(). The same lock is held across a title's
read of its current profile, the plan and the write of its new profile, so two
adds on one title cannot drop each other's languages. The fill of
titles with no profile (below) holds it for FILL_CHUNK titles at a time, not
across a whole pass.

What is asked is saved first (the title's lasting record, in
pending_title_languages) and then tried at once in the background, so a Request
or Subscribe never waits on it or fails because of it. The record is never
cleared once a language is added: every 6 hours a pass tries up to 100 saved
titles, least recently tried first, and adds any language a title's profile
lacks, so a movie
whose file was replaced (the service drops its profile) or that waited a long
time for its file gets its languages back or at last. A language the Admin
removed by hand in the service comes back when its title's turn comes in a
pass, because no record of removals is kept. A title the service does not know yet stays saved, and so
does a language the service has not enabled. Saved titles take turns: each pass
tries the least recently tried title first, and a language added later to a
title already tried keeps that title's place in the line, so a long list
cannot starve newer titles and a repeat request cannot cut the line. Nothing
ages out: the table holds at most PENDING_ROWS_MAX rows, and past that titles
go, each with all its rows, those a pass found applied before those still
waiting and the oldest first in each group (a repeat Request renews a title's
age), unless the title just added to holds more on its own. The same pass works through the titles that have no profile,
filling up to FILL_TITLES_MAX of each kind in a pass (a title that cannot be
filled does not count toward it), giving them the Always get languages
(nothing when Always get is empty). A User changing their languages later
touches none of this: titles already Requested or Subscribed keep what they
were given."""
from __future__ import annotations

import asyncio
import copy
import logging
import time
from dataclasses import dataclass
from typing import Any, NamedTuple, Optional

from bazarr import (profile_item_flag, searched_languages,
                    settings_write_lock)
from const import CALL_DEADLINE_S, PASS_DEADLINE_S
from http_util import APIError

logger = logging.getLogger("usher")

# Most rows the record holds; past it titles go (all their rows, applied
# ones before waiting ones, oldest first), unless the title just added to holds more on its own, with a log line.
PENDING_ROWS_MAX = 1000
# Most saved titles one pass tries, and most profile-less titles of each kind
# it fills.
PASS_TITLES_MAX = 100
FILL_TITLES_MAX = 200
# Titles read and given a profile under one hold of the settings write lock,
# so an add or an Admin change waits for at most FILL_CHUNK title reads plus one
# profile lookup, one possible profile write and one profile assignment, each
# bounded by CALL_DEADLINE_S.
FILL_CHUNK = 5
# Titles in a row whose languages could not be added (in the pending part of a
# pass; the fill of profile-less titles is not counted) that end that part.
FAILURES_MAX = 3


class ProfilesUnusable(Exception):
    """The service's profile list or the write's read-back was not in the
    shape Usher knows, so nothing was written (or the result is not trusted)."""


def default_language(bot_data) -> str:
    """The Admin's Default for users ("" for none, or when the settings are
    out of reach)."""
    try:
        value = bot_data["settings_store"].settings.bazarr_default_language
    except Exception:
        return ""
    return value if isinstance(value, str) else ""


def _signature(item: dict) -> tuple:
    """(language, forced, hi, audio_exclude, audio_only_include) of a profile
    item, the language lower case and each flag as bazarr.profile_item_flag
    reads it."""
    return (str(item.get("language", "")).lower(), *(
        profile_item_flag(item, k)
        for k in ("forced", "hi", "audio_exclude", "audio_only_include")))


def _plain_item(code: str, item_id: int) -> dict:
    return {"id": item_id, "language": code, "audio_exclude": "False",
            "audio_only_include": "False", "hi": "False", "forced": "False"}


def _flag_on(value) -> bool:
    """originalFormat as on or off: Bazarr's page stores 0 for off, and a
    missing value is off too."""
    return str(value).strip().lower() not in ("none", "0", "false", "", "null")


def _reuse_key(profile: dict) -> tuple:
    """What two profiles must share for one to stand in for the other: their
    items (as one list, or as groups with their operators), cutoff,
    originalFormat, mustContain and mustNotContain."""
    groups = profile.get("groups")
    if isinstance(groups, list):
        body = ("groups", sorted(
            (str(g.get("operator")), sorted(_signature(i) for i in g["items"]))
            for g in groups))
    else:
        body = ("items", sorted(_signature(i) for i in profile["items"]))
    return (body, profile.get("cutoff") or None,
            _flag_on(profile.get("originalFormat")),
            profile.get("mustContain") or [],
            profile.get("mustNotContain") or [])


def _check_shape(profiles: list) -> None:
    for p in profiles:
        if (not isinstance(p, dict) or not isinstance(p.get("profileId"), int)
                or isinstance(p.get("profileId"), bool)
                or not isinstance(p.get("items"), list)
                or any(not isinstance(i, dict) for i in p["items"])):
            raise ProfilesUnusable("a profile has an unknown shape")
        groups = p.get("groups")
        if groups is not None and (not isinstance(groups, list) or any(
                not isinstance(g, dict) or not isinstance(g.get("items"), list)
                or any(not isinstance(i, dict) for i in g["items"])
                for g in groups)):
            raise ProfilesUnusable("a profile has groups of an unknown shape")


@dataclass
class Plan:
    """`profile_id`: the profile the title should have (the one it has when
    nothing is to be added; None when it has none and nothing is to be
    added). `create`: a new profile to append to the list when none fits."""
    profile_id: Optional[int]
    create: Optional[dict] = None


def plan_profile(profiles: list[dict], current_id: Optional[int],
                 add_codes: list[str], names: dict[str, str],
                 groups_required: bool = False) -> Plan:
    """Decide the profile for a title that has `current_id` (None for none)
    and should gain `add_codes`. A language Bazarr already keeps looking for
    on the current profile (bazarr.searched_languages) is not new. The wanted
    profile keeps every item (and every group) of the current one, drops its
    cutoff so Bazarr cannot stop before a new language, and adds each new
    language Bazarr would still not look for as a plain item: in a new AND
    group for an enhanced profile. A title with no profile gets a profile in
    the enhanced form when any listed profile is enhanced, or when
    `groups_required` (the service's save takes enhanced profiles only and
    no listed profile shows the form). An existing
    profile is reused when its items (or groups and their operators),
    cutoff, originalFormat (0 and none alike), mustContain and
    mustNotContain equal the wanted one's. Otherwise the wanted profile is
    created (tag cleared), under the next free id. Raises ProfilesUnusable
    for a profile list in an unknown shape."""
    _check_shape(profiles)
    current = next((p for p in profiles if p["profileId"] == current_id), None)
    searched = searched_languages(current) if current else set()
    new: list[str] = []
    for code in add_codes:
        if code.lower() not in searched and code.lower() not in (
                c.lower() for c in new):
            new.append(code)
    if not new:
        return Plan(current["profileId"] if current else None)
    enhanced = (isinstance(current.get("groups"), list) if current
                else groups_required or any(
                    isinstance(p.get("groups"), list) for p in profiles))
    want = {"profileId": None, "name": "", "cutoff": None,
            "items": copy.deepcopy(current["items"]) if current else [],
            "mustContain": list((current or {}).get("mustContain") or []),
            "mustNotContain": list((current or {}).get("mustNotContain") or []),
            "originalFormat": current.get("originalFormat") if current else None,
            "tag": None}
    if enhanced:
        want["profileType"] = "enhanced"
        want["groups"] = copy.deepcopy(current["groups"]) if current else []
    missing = [c for c in new if c.lower() not in searched_languages(want)]
    next_item = max([i["id"] for i in want["items"]
                     if isinstance(i.get("id"), int)] or [0]) + 1
    added = [_plain_item(code, next_item + n) for n, code in enumerate(missing)]
    want["items"].extend(added)
    if enhanced and added:
        next_group = max([g["id"] for g in want["groups"]
                          if isinstance(g.get("id"), int)] or [0]) + 1
        want["groups"].append({"id": next_group, "operator": "AND",
                               "items": copy.deepcopy(added)})
    wanted_key = _reuse_key(want)
    for p in profiles:
        if p is not current and _reuse_key(p) == wanted_key:
            return Plan(p["profileId"])
    label = " + ".join(dict.fromkeys(
        names.get(str(i.get("language")), str(i.get("language")))
        for i in want["items"]))
    want["profileId"] = max([p["profileId"] for p in profiles] or [0]) + 1
    want["name"] = f"Usher: {label}"
    return Plan(want["profileId"], want)


async def _call(coro):
    """Await one call to the service (or to Radarr, Sonarr or Seerr) within
    CALL_DEADLINE_S; raises TimeoutError past it."""
    return await asyncio.wait_for(coro, CALL_DEADLINE_S)


async def _ensure_profile(bazarr, current_id: Optional[int],
                          codes: list[str]
                          ) -> tuple[Optional[int], list[str]]:
    """(the profile id a title that has `current_id` should have after gaining
    `codes`, the codes the service has not enabled), creating the profile when
    none fits. Only languages the service has enabled are added, and the ones
    it has not are handed back so the caller keeps them for later. The profile
    id is `current_id` when there is nothing to add. The caller holds
    settings_write_lock(). The profile table is read and planned fresh, and
    after a write read back: the new profile must be there with the languages
    written; any other profile that vanished is logged. For a title with no
    profile, when no listed profile is enhanced, the service's version
    decides the form of the new one (bazarr.profiles_need_groups)."""
    rows = await _call(bazarr.get_languages())
    enabled = {r["code2"]: str(r.get("name") or r["code2"])
               for r in rows if isinstance(r, dict) and r.get("enabled")
               and isinstance(r.get("code2"), str)}
    wanted = [c for c in codes if c in enabled]
    skipped = [c for c in codes if c not in enabled]
    if not wanted:
        return current_id, skipped
    profiles = await _call(bazarr.get_language_profiles())
    groups_required = not any(
        isinstance(p, dict) and isinstance(p.get("groups"), list)
        for p in profiles) and await _call(bazarr.profiles_need_groups())
    plan = plan_profile(profiles, current_id, wanted, enabled,
                        groups_required)
    if plan.create is None:
        return plan.profile_id, skipped
    try:
        await _call(bazarr.set_language_profiles([*profiles, plan.create]))
    except APIError as exc:
        logger.warning("Subtitle profiles: the service refused the profile "
                       "save (HTTP %s): %s", exc.status_code or "none", exc)
        raise
    after = await _call(bazarr.get_language_profiles())
    by_id = {p.get("profileId"): p for p in after if isinstance(p, dict)}
    made = by_id.get(plan.create["profileId"])
    if made is None or {_signature(i) for i in made.get("items", [])
                        } != {_signature(i) for i in plan.create["items"]}:
        raise ProfilesUnusable("the new profile did not appear as written")
    gone = [p["profileId"] for p in profiles if p["profileId"] not in by_id]
    if gone:
        logger.error("Subtitle profiles: profile ids %s vanished while a "
                     "profile was added", gone)
    return plan.create["profileId"], skipped


DONE = "done"
SAME = "same"
WAIT = "wait"


class _Applied(NamedTuple):
    """`outcome`: DONE when the title's profile was changed to hold some of
    the codes, SAME when it already held them (nothing was written), WAIT when
    it could not be given any yet. `kept`: the codes the service has not
    enabled yet."""
    outcome: str
    kept: list[str]


async def _apply(bd: dict[str, Any], media_type: str, tmdb_id: int, codes: list[str],
                 tvdb_hint: int = 0) -> _Applied:
    """Add `codes` to one title. WAIT when the service does not list the title
    yet (or Radarr, Sonarr or the request system cannot say which title it is),
    or when none of the codes is enabled there yet. The title's profile is
    read, planned and written inside settings_write_lock(), so two adds on one
    title cannot overwrite each other. Raises on a failure of the service."""
    bazarr = bd["bazarr"]
    if media_type == "movie":
        radarr = bd.get("radarr")
        if radarr is None:
            return _Applied(WAIT, [])
        movie = await _call(radarr.get_movie_by_tmdb(tmdb_id))
        if movie is None:
            return _Applied(WAIT, [])
        get_profile, set_profile, item_id = (
            bazarr.get_movie_profile, bazarr.set_movie_profile, movie.id)
    else:
        sonarr, seerr = bd.get("sonarr"), bd.get("seerr")
        if sonarr is None:
            return _Applied(WAIT, [])
        tvdb = tvdb_hint
        if not tvdb and seerr is not None:
            tvdb = (await _call(seerr.get_tv_seasons(tmdb_id)))[1]
        if not tvdb:
            return _Applied(WAIT, [])
        series = await _call(sonarr.get_series_by_tvdb(tvdb))
        if series is None:
            return _Applied(WAIT, [])
        get_profile, set_profile, item_id = (
            bazarr.get_series_profile, bazarr.set_series_profile, series.id)
    async with settings_write_lock():
        known, current = await _call(get_profile(item_id))
        if not known:
            return _Applied(WAIT, [])
        target, kept = await _ensure_profile(bazarr, current, codes)
        changed = target is not None and target != current
        if changed:
            await _call(set_profile([item_id], [target]))
    if kept:
        logger.info("Subtitle languages: %s are not enabled in the service "
                    "yet; keeping them for later (%s tmdb=%s)",
                    ", ".join(kept), media_type, tmdb_id)
    if len(kept) == len(codes):
        return _Applied(WAIT, kept)
    return _Applied(DONE if changed else SAME, kept)


async def _try_title(bd: dict[str, Any], media_type: str, tmdb_id: int,
                     tvdb_hint: int = 0,
                     saved: Optional[dict] = None) -> Optional[str]:
    """Try the languages saved for one title now: add any its profile lacks.
    The saved languages stay saved. `saved` is the list a pass already read
    (the table is read here when it is not given). The title is marked applied
    when its profile holds all the languages (DONE or SAME, none kept back
    for a service that has not enabled it), and not applied otherwise; the
    row limit drops applied titles first."""
    store = bd["store"]
    if saved is None:
        saved = await store.list_title_languages()
    codes = sorted(saved.get((media_type, tmdb_id), set()))
    if not codes:
        return None
    applied = await _apply(bd, media_type, tmdb_id, codes, tvdb_hint)
    await store.mark_title_languages_applied(
        media_type, tmdb_id,
        applied.outcome in (DONE, SAME) and not applied.kept)
    return applied.outcome


async def add_languages_for(bd: dict[str, Any], media_type: str, tmdb_id: int,
                            telegram_id: Optional[int], tvdb_id: int = 0,
                            now: Optional[float] = None) -> None:
    """Save the languages a Request or Subscribe adds to a title, then try
    them: the Always get languages, plus the Subtitle languages of
    `telegram_id` (the User who Requested or Subscribed, or the User a Request
    was made for; None adds the Always get languages only). Never raises: a
    failure is logged and the saved languages wait for the pass."""
    try:
        if bd.get("bazarr") is None:
            return
        settings = bd["settings_store"].settings
        store = bd["store"]
        codes = list(settings.bazarr_always_get)
        if telegram_id is not None:
            for code in await store.effective_subtitle_languages(
                    telegram_id, settings.bazarr_default_language):
                if code not in codes:
                    codes.append(code)
        if not codes:
            return
        dropped = await store.add_title_languages(
            media_type, tmdb_id, codes, int(time.time() if now is None
                                            else now), PENDING_ROWS_MAX)
        if dropped:
            logger.warning("Subtitle languages: %d of the oldest saved titles "
                           "were dropped to stay within %d rows",
                           dropped, PENDING_ROWS_MAX)
        await _try_title(bd, media_type, tmdb_id, tvdb_id)
    except Exception:
        logger.warning("Subtitle languages: could not add them to a title "
                       "now (%s tmdb=%s); the next pass tries again",
                       media_type, tmdb_id, exc_info=True)


def schedule_title_languages(bd, media_type: str, tmdb_id: int,
                             telegram_id: Optional[int],
                             tvdb_id: int = 0) -> None:
    """Start add_languages_for in the background and return at once. Does
    nothing without a subtitle service, and never raises."""
    try:
        if bd.get("bazarr") is None:
            return
        tasks = bd.setdefault("title_language_tasks", set())
        task = asyncio.get_running_loop().create_task(add_languages_for(
            bd, media_type, tmdb_id, telegram_id, tvdb_id))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
    except Exception:
        logger.warning("Subtitle languages: could not start adding them",
                       exc_info=True)


@dataclass
class PassResult:
    done: int = 0
    waiting: int = 0
    filled: int = 0
    failed: int = 0


async def _fill(bd: dict[str, Any], bazarr, always: list[str],
                result: PassResult) -> None:
    """Give titles with no profile the Always get languages (at most
    FILL_TITLES_MAX of each kind in a pass; a title that turns out not to need
    one, because it gained a profile since the list was read or is no longer
    known, is passed over and does not count). The settings write lock is held
    for FILL_CHUNK titles at a time: their profiles are read again, the
    profile for Always get is found or made, and the bare ones are given it.
    Between batches the lock is free, and the pass ends if the subtitle
    service's connection was replaced."""
    series = await _call(bazarr.list_titles_without_profile("series"))
    movies = await _call(bazarr.list_titles_without_profile("movies"))
    for ids, get_profile, set_profile in (
            (series, bazarr.get_series_profile, bazarr.set_series_profile),
            (movies, bazarr.get_movie_profile, bazarr.set_movie_profile)):
        filled = 0
        for i in range(0, len(ids), FILL_CHUNK):
            if filled >= FILL_TITLES_MAX:
                break
            if bd.get("bazarr") is not bazarr:
                return
            async with settings_write_lock():
                bare = []
                for item_id in ids[i:i + FILL_CHUNK]:
                    if filled + len(bare) >= FILL_TITLES_MAX:
                        break
                    known, current = await _call(get_profile(item_id))
                    if known and current is None:
                        bare.append(item_id)
                if not bare:
                    continue
                target, _ = await _ensure_profile(bazarr, None, always)
                if target is None:
                    return
                await _call(set_profile(bare, [target] * len(bare)))
                filled += len(bare)
                result.filled += len(bare)


async def _try_pending(bd: dict[str, Any], bazarr, now: float,
                       result: PassResult) -> bool:
    """The pending part of a pass: try up to PASS_TITLES_MAX saved titles,
    least recently tried title first, each marked tried before it is tried so
    a title that keeps failing goes to the back of the line. FAILURES_MAX
    failures in a row end this part only. False when the subtitle service's
    connection was replaced meanwhile (the whole pass then ends)."""
    store = bd["store"]
    failures = 0
    pending = await store.list_title_languages()
    for (media_type, tmdb_id) in list(pending)[:PASS_TITLES_MAX]:
        if bd.get("bazarr") is not bazarr:
            return False
        await store.mark_title_languages_tried(media_type, tmdb_id, int(now))
        try:
            outcome = await _try_title(bd, media_type, tmdb_id,
                                       saved=pending)
        except Exception:
            failures += 1
            result.failed += 1
            logger.warning("Subtitle languages: a title could not be given "
                           "its languages (%s tmdb=%s)", media_type, tmdb_id,
                           exc_info=True)
            if failures >= FAILURES_MAX:
                logger.warning("Subtitle languages: %d titles in a row "
                               "failed; ending the saved titles for this "
                               "pass", failures)
                return True
            continue
        failures = 0
        if outcome == DONE:
            result.done += 1
        elif outcome == WAIT:
            result.waiting += 1
    return True


async def run_title_language_pass(app, now: Optional[float] = None
                                  ) -> PassResult:
    """One pass: try the saved titles in turn, then give the titles that have
    no profile the Always get languages. Never raises for a failure of the
    services."""
    bd = app.bot_data
    result = PassResult()
    bazarr = bd.get("bazarr")
    if bazarr is None:
        return result
    store = bd["store"]
    now = time.time() if now is None else now
    try:
        async with asyncio.timeout(PASS_DEADLINE_S):
            if not await _try_pending(bd, bazarr, now, result):
                return result
            always = list(bd["settings_store"].settings.bazarr_always_get)
            if always and bd.get("bazarr") is bazarr:
                try:
                    await _fill(bd, bazarr, always, result)
                except Exception:
                    result.failed += 1
                    logger.warning("Subtitle languages: could not fill the "
                                   "titles that have no profile",
                                   exc_info=True)
    except TimeoutError:
        logger.warning("Subtitle languages: the pass ran past %d minutes; "
                       "ending it", PASS_DEADLINE_S // 60)
    logger.info("Subtitle languages: %d titles changed, %d waiting, %d filled, "
                "%d failed", result.done, result.waiting, result.filled,
                result.failed)
    return result
