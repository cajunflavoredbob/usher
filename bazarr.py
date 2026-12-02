"""Async Bazarr API client (the reads the connection Test needs).

Bazarr takes its key in the `X-API-KEY` header and answers under `/api`. Its
list endpoints wrap rows as `{"data": [...]}`; the languages and language
profiles lists are bare arrays. Every shape here was read from Bazarr's source
(commit bfe4593), not from a live Bazarr; see docs/agents/DECISIONS.md.

This client only reads. It never writes Bazarr's settings.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

import httpx

from http_util import PermanentAPIError, execute, json_or_raise

logger = logging.getLogger("usher." + __name__)

_SERVICE = "Bazarr"

# Series and movie lists are read a page at a time, capped so a pathological
# answer cannot spin forever (200 x 500 = 100,000 titles).
_PAGE_SIZE = 500
_MAX_PAGES = 200


class BazarrClient:
    def __init__(self, base_url: str, api_key: str, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=f"{self.base_url}/api",
            headers={"X-API-KEY": api_key, "Accept": "application/json"},
            timeout=timeout,
        )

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
        profileId, a name and its `items` (one per language)."""
        return await self._get("/system/languages/profiles",
                               "language profiles", expect=list)

    async def get_languages(self) -> list[dict]:
        """GET /system/languages (a bare list): name, code2, code3 and
        `enabled` for every language Bazarr knows."""
        return await self._get("/system/languages", "languages", expect=list)

    async def get_providers(self) -> list[dict]:
        """GET /providers: one row for each provider switched on in Bazarr,
        with `status` ("Good" unless throttled, then the reason) and `retry`
        (a phrase like "in 3 hours", "-" when none)."""
        body = await self._get("/providers", "providers")
        return _rows(body, "providers")

    async def count_titles_without_profile(self, kind: str) -> tuple[int, int]:
        """(titles with no language profile, titles in all) for "series" or
        "movies". Pages through the list and counts a null profileId itself,
        so it does not depend on a filter an older Bazarr may not have."""
        if kind not in ("series", "movies"):
            raise ValueError(kind)
        without = total = 0
        previous = None
        for page in range(_MAX_PAGES):
            body = await self._get(
                f"/{kind}", f"{kind} list",
                params={"start": page * _PAGE_SIZE, "length": _PAGE_SIZE})
            rows = _rows(body, f"{kind} list")
            if rows and rows == previous:
                break  # the server ignored start/length: same page again
            previous = rows
            total += len(rows)
            without += sum(1 for row in rows
                           if isinstance(row, dict)
                           and row.get("profileId") is None)
            if len(rows) < _PAGE_SIZE:
                break
        return without, total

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


async def collect_warnings(client: BazarrClient,
                           chosen_languages: Optional[list[str]] = None
                           ) -> list[str]:
    """What Bazarr is missing, as short sentences for the Test's detail line.
    `chosen_languages` are the code2s Users chose; when there are any, the
    languages list is read too and each one Bazarr has not enabled is a
    warning.
    Every read is its own try: a read that fails adds a warning saying so,
    and never turns a Test that reached Bazarr into a FAIL. The reads run
    together so a slow one does not add up."""
    results = await asyncio.gather(
        client.get_health(), client.get_language_profiles(),
        client.get_providers(), client.count_titles_without_profile("series"),
        client.count_titles_without_profile("movies"),
        client.get_plex_refresh(),
        client.get_languages() if chosen_languages else _no_read(),
        return_exceptions=True)
    health, profiles, providers, series, movies, plex, languages = results
    out: list[str] = []

    def unread(label: str, exc: BaseException) -> None:
        logger.info("Bazarr Test: could not read %s (%s)", label,
                    type(exc).__name__)
        out.append(f"Could not read Bazarr's {label}.")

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
