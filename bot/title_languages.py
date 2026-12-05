"""Subtitle languages on titles: on a Request or a Subscribe, Usher adds the
User's Subtitle languages plus the Admin's Always get languages to the title's
language profile in the subtitle service. It only ever adds.

A title's languages live in a language profile (a bundle of languages the
service works from). Adding means giving the title a profile that holds what
it had plus the new languages: an existing profile with exactly those
languages (every item plain, same filters and cutoff as the title's current
profile), or a new one named "Usher: English + Spanish". The service replaces
its whole profile table when one is written (see bazarr.set_language_profiles),
so a new profile is written by reading every profile fresh, sending them all
back unchanged plus the new one, under bazarr.settings_write_lock().

What is asked is saved first (pending_title_languages) and then tried at once
in the background, so a Request or Subscribe never waits on it or fails
because of it. A title the service does not know yet stays saved; the
Subtitle fetch job's pass tries it again every run until the service lists the
title, then adds the languages once and forgets them. Rows older than
PENDING_MAX_AGE_S are dropped with a log line. The same pass gives every title
that has no profile the Always get languages (nothing when Always get is
empty). A User changing their languages later touches none of this: titles
already Requested or Subscribed keep what they were given."""
from __future__ import annotations

import asyncio
import copy
import logging
import time
from dataclasses import dataclass
from typing import Optional

from bazarr import settings_write_lock

from bot.subtitle_fetch import CALL_DEADLINE_S, PASS_DEADLINE_S

logger = logging.getLogger("usher")

# A pending title older than this is dropped: it was never listed by the
# service, so it is probably gone.
PENDING_MAX_AGE_S = 14 * 86400
# Most pending titles one pass tries, and most profile-less titles it fills.
PASS_TITLES_MAX = 100
FILL_TITLES_MAX = 200
# Titles per assignment call (the service handles each id one by one).
FILL_CHUNK = 50
# Failures in a row that end a pass.
FAILURES_MAX = 3
# "Any language" cutoff in the service's profiles.
ANY_CUTOFF = 65535


class ProfilesUnusable(Exception):
    """The service's profile list or the write's read-back was not in the
    shape Usher knows, so nothing was written (or the result is not trusted)."""


def _flag(value) -> str:
    return str(value if value is not None else "False").strip().lower()


def _signature(item: dict) -> tuple:
    """(language, forced, hi, audio_exclude, audio_only_include) of a profile
    item, the language lower case and each flag as lower case text."""
    return (str(item.get("language", "")).lower(), _flag(item.get("forced")),
            _flag(item.get("hi")), _flag(item.get("audio_exclude")),
            _flag(item.get("audio_only_include")))


def _plain(code: str) -> tuple:
    return (code.lower(), "false", "false", "false", "false")


@dataclass
class Plan:
    """`profile_id`: the profile the title should have (the one it has when
    nothing is to be added; None when it has none and nothing is to be
    added). `create`: a new profile to append to the list when none fits."""
    profile_id: Optional[int]
    create: Optional[dict] = None


def plan_profile(profiles: list[dict], current_id: Optional[int],
                 add_codes: list[str], names: dict[str, str]) -> Plan:
    """Decide the profile for a title that has `current_id` (None for none)
    and should gain `add_codes`. Languages the current profile already holds
    as plain items are not new. The wanted profile keeps every item of the
    current one (forced and other flagged items included) and adds the new
    languages as plain items; an existing profile with exactly those items,
    the current profile's must-contain filters, original-format setting and
    cutoff, and an unrestricted cutoff, is reused. Otherwise a profile is
    created from a copy of the current one (tag cleared), under the next free
    id. Raises ProfilesUnusable for a profile list in an unknown shape."""
    for p in profiles:
        if (not isinstance(p, dict) or not isinstance(p.get("profileId"), int)
                or isinstance(p.get("profileId"), bool)
                or not isinstance(p.get("items"), list)
                or any(not isinstance(i, dict) for i in p["items"])):
            raise ProfilesUnusable("a profile has an unknown shape")
    current = next((p for p in profiles if p["profileId"] == current_id), None)
    base = [copy.deepcopy(i) for i in current["items"]] if current else []
    have = {_signature(i) for i in base}
    new: list[str] = []
    for code in add_codes:
        if _plain(code) not in have and code.lower() not in (
                c.lower() for c in new):
            new.append(code)
    if not new:
        return Plan(current["profileId"] if current else None)
    required = have | {_plain(c) for c in new}
    shape = ((current.get("cutoff"), current.get("originalFormat"),
              current.get("mustContain") or [],
              current.get("mustNotContain") or [])
             if current else (None, None, [], []))
    reusable_cutoff = shape[0] in (None, ANY_CUTOFF)
    if reusable_cutoff:
        for p in profiles:
            if p["profileId"] == (current or {}).get("profileId"):
                continue
            if ({_signature(i) for i in p["items"]} == required
                    and len(p["items"]) == len(required)
                    and (p.get("cutoff"), p.get("originalFormat"),
                         p.get("mustContain") or [],
                         p.get("mustNotContain") or []) == shape):
                return Plan(p["profileId"])
    next_item = max([i["id"] for i in base
                     if isinstance(i.get("id"), int)] or [0]) + 1
    for offset, code in enumerate(new):
        base.append({"id": next_item + offset, "language": code,
                     "audio_exclude": "False", "audio_only_include": "False",
                     "hi": "False", "forced": "False"})
    label = " + ".join(dict.fromkeys(
        names.get(str(i.get("language")), str(i.get("language")))
        for i in base))
    create = {"profileId": max([p["profileId"] for p in profiles] or [0]) + 1,
              "name": f"Usher: {label}",
              "cutoff": shape[0], "items": base,
              "mustContain": list(shape[2]),
              "mustNotContain": list(shape[3]),
              "originalFormat": shape[1], "tag": None}
    return Plan(create["profileId"], create)


async def _call(coro):
    return await asyncio.wait_for(coro, CALL_DEADLINE_S)


async def _ensure_profile(bazarr, current_id: Optional[int],
                          codes: list[str]) -> Optional[int]:
    """The profile id a title that has `current_id` should have after gaining
    `codes`, creating the profile when none fits. Only languages the service
    has enabled are added. Returns `current_id` when there is nothing to add.
    The profile table is read, planned and written inside the write lock, and
    read back afterwards: the new profile must be there with the languages
    written, and every other profile must still be there."""
    async with settings_write_lock():
        rows = await _call(bazarr.get_languages())
        enabled = {r["code2"]: str(r.get("name") or r["code2"])
                   for r in rows if isinstance(r, dict) and r.get("enabled")
                   and isinstance(r.get("code2"), str)}
        wanted = [c for c in codes if c in enabled]
        if not wanted:
            return current_id
        profiles = await _call(bazarr.get_language_profiles())
        plan = plan_profile(profiles, current_id, wanted, enabled)
        if plan.create is None:
            return plan.profile_id
        await _call(bazarr.set_language_profiles([*profiles, plan.create]))
        after = await _call(bazarr.get_language_profiles())
        by_id = {p.get("profileId"): p for p in after if isinstance(p, dict)}
        made = by_id.get(plan.create["profileId"])
        if made is None or {_signature(i) for i in made.get("items", [])
                            } != {_signature(i)
                                  for i in plan.create["items"]}:
            raise ProfilesUnusable("the new profile did not appear as written")
        gone = [p["profileId"] for p in profiles
                if p["profileId"] not in by_id]
        if gone:
            logger.error("Subtitle profiles: profile ids %s vanished while a "
                         "profile was added", gone)
        return plan.create["profileId"]


DONE = "done"
WAIT = "wait"


async def _apply(bd: dict, media_type: str, tmdb_id: int, codes: list[str],
                 tvdb_hint: int = 0) -> str:
    """Add `codes` to one title. DONE when the title now has them (or there
    was nothing to add), WAIT when the service does not list the title yet
    (or Radarr, Sonarr or the request system cannot say which title it is).
    Raises on a failure of the service."""
    bazarr = bd["bazarr"]
    if media_type == "movie":
        radarr = bd.get("radarr")
        if radarr is None:
            return WAIT
        movie = await _call(radarr.get_movie_by_tmdb(tmdb_id))
        if movie is None:
            return WAIT
        known, current = await _call(bazarr.get_movie_profile(movie.id))
        item_id = movie.id
    else:
        sonarr, seerr = bd.get("sonarr"), bd.get("seerr")
        if sonarr is None:
            return WAIT
        tvdb = tvdb_hint
        if not tvdb and seerr is not None:
            tvdb = (await _call(seerr.get_tv_seasons(tmdb_id)))[1]
        if not tvdb:
            return WAIT
        series = await _call(sonarr.get_series_by_tvdb(tvdb))
        if series is None:
            return WAIT
        known, current = await _call(bazarr.get_series_profile(series.id))
        item_id = series.id
    if not known:
        return WAIT
    target = await _ensure_profile(bazarr, current, codes)
    if target is None or target == current:
        return DONE
    if media_type == "movie":
        await _call(bazarr.set_movie_profile([item_id], [target]))
    else:
        await _call(bazarr.set_series_profile([item_id], [target]))
    return DONE


async def _try_title(bd: dict, media_type: str, tmdb_id: int,
                     tvdb_hint: int = 0) -> Optional[str]:
    """Try the languages saved for one title now. On DONE, exactly the
    languages tried are forgotten (a language saved meanwhile stays)."""
    store = bd["store"]
    codes = sorted((await store.list_title_languages()).get(
        (media_type, tmdb_id), set()))
    if not codes:
        return None
    outcome = await _apply(bd, media_type, tmdb_id, codes, tvdb_hint)
    if outcome == DONE:
        await store.clear_title_languages(media_type, tmdb_id, codes)
    return outcome


async def add_languages_for(bd: dict, media_type: str, tmdb_id: int,
                            telegram_id: Optional[int], tvdb_id: int = 0,
                            now: Optional[float] = None) -> None:
    """Save the languages a Request or Subscribe by `telegram_id` (None for
    none, such as a Request for someone) adds to a title, then try them. Never
    raises: a failure is logged and the saved languages wait for the pass."""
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
        await store.add_title_languages(
            media_type, tmdb_id, codes, int(time.time() if now is None
                                            else now))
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
    dropped: int = 0
    filled: int = 0
    failed: int = 0


async def _fill(bd: dict, bazarr, always: list[str],
                result: PassResult) -> None:
    """Give titles with no profile the Always get languages (at most
    FILL_TITLES_MAX of each kind in a pass)."""
    series = (await _call(bazarr.list_titles_without_profile("series"))
              )[:FILL_TITLES_MAX]
    movies = (await _call(bazarr.list_titles_without_profile("movies"))
              )[:FILL_TITLES_MAX]
    if not series and not movies:
        return
    target = await _ensure_profile(bazarr, None, always)
    if target is None:
        return
    for ids, setter in ((series, bazarr.set_series_profile),
                        (movies, bazarr.set_movie_profile)):
        for i in range(0, len(ids), FILL_CHUNK):
            chunk = ids[i:i + FILL_CHUNK]
            await _call(setter(chunk, [target] * len(chunk)))
            result.filled += len(chunk)


async def run_title_language_pass(app, now: Optional[float] = None
                                  ) -> PassResult:
    """One pass: drop saved languages that are too old, try the others, then
    give the titles that have no profile the Always get languages. Never
    raises for a failure of the services."""
    bd = app.bot_data
    result = PassResult()
    bazarr = bd.get("bazarr")
    if bazarr is None:
        return result
    store = bd["store"]
    now = time.time() if now is None else now
    try:
        async with asyncio.timeout(PASS_DEADLINE_S):
            result.dropped = await store.drop_old_title_languages(
                int(now - PENDING_MAX_AGE_S))
            if result.dropped:
                logger.info("Subtitle languages: dropped %d saved languages "
                            "older than %d days; the service never listed "
                            "their titles", result.dropped,
                            PENDING_MAX_AGE_S // 86400)
            failures = 0
            pending = await store.list_title_languages()
            for (media_type, tmdb_id) in list(pending)[:PASS_TITLES_MAX]:
                if bd.get("bazarr") is not bazarr:
                    return result
                try:
                    outcome = await _try_title(bd, media_type, tmdb_id)
                except Exception:
                    failures += 1
                    result.failed += 1
                    logger.warning("Subtitle languages: a title could not be "
                                   "given its languages (%s tmdb=%s)",
                                   media_type, tmdb_id, exc_info=True)
                    if failures >= FAILURES_MAX:
                        logger.warning("Subtitle languages: %d titles in a "
                                       "row failed; ending this pass",
                                       failures)
                        return result
                    continue
                failures = 0
                if outcome == DONE:
                    result.done += 1
                elif outcome == WAIT:
                    result.waiting += 1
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
    logger.info("Subtitle languages: %d titles done, %d waiting for the "
                "service, %d filled, %d failed", result.done, result.waiting,
                result.filled, result.failed)
    return result
