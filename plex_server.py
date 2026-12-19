"""Async client for the Plex Media Server's own API (not plex.tv: see plex.py).

The server answers JSON when asked (`Accept: application/json`) and takes the
token in the `X-Plex-Token` header. Only what the Fix poller needs is here: an
item read by rating key, a show's or season's children, the Library list, and
a scan request limited to a Library section and, optionally, one folder.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional

import httpx

from http_util import PermanentAPIError, execute, json_or_raise

logger = logging.getLogger("usher." + __name__)

_SERVICE = "Plex"


@dataclass
class PlexItem:
    """One item as the server lists it. `section_id` is the Library section
    the item sits in (None when the server did not say) and `files` are the
    full file paths of its media parts, as the server sees them. A show also
    lists the folders it lives in (`locations`)."""
    rating_key: str
    title: str
    type: str
    section_id: Optional[str]
    files: list[str] = field(default_factory=list)
    parts: list[tuple[str, Optional[int]]] = field(default_factory=list)
                                  # (file path, size in bytes or None) per part
    index: Optional[int] = None   # a season's or episode's number in its parent
    locations: list[str] = field(default_factory=list)
                                  # a show's own folders, as the server sees them


def _container(body: dict) -> dict:
    mc = body.get("MediaContainer")
    return mc if isinstance(mc, dict) else {}


def _parse_item(row: dict, default_section: Optional[str]) -> PlexItem:
    section = row.get("librarySectionID")
    if section in (None, ""):
        section = default_section
    files = []
    parts: list[tuple[str, Optional[int]]] = []
    for media in row.get("Media") or []:
        for part in (media.get("Part") or []) if isinstance(media, dict) else []:
            f = part.get("file") if isinstance(part, dict) else None
            if isinstance(f, str) and f:
                files.append(f)
                size = part.get("size")
                parts.append((f, size if isinstance(size, int)
                              and not isinstance(size, bool) and size > 0
                              else None))
    locations = [loc["path"] for loc in (row.get("Location") or [])
                 if isinstance(loc, dict) and isinstance(loc.get("path"), str)
                 and loc["path"]]
    return PlexItem(
        rating_key=str(row.get("ratingKey", "")),
        title=str(row.get("title", "")),
        type=str(row.get("type", "")),
        section_id=str(section) if section not in (None, "") else None,
        files=files, parts=parts,
        index=row["index"] if isinstance(row.get("index"), int) else None,
        locations=locations)


def _items(body: dict) -> list[PlexItem]:
    mc = _container(body)
    default = mc.get("librarySectionID")
    default = str(default) if default not in (None, "") else None
    return [_parse_item(r, default) for r in (mc.get("Metadata") or [])
            if isinstance(r, dict) and r.get("ratingKey") not in (None, "")]


class PlexServerClient:
    """Thin wrapper over the Plex Media Server API."""

    def __init__(self, base_url: str, token: str, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=self.base_url, timeout=timeout,
            headers={"Accept": "application/json", "X-Plex-Token": token})

    async def close(self) -> None:
        await self._client.aclose()

    async def _get(self, path: str, *, what: str, retries: int = 3, **params):
        r = await execute(self._client, "GET", path, service=_SERVICE,
                          retries=retries, params=params or None)
        return json_or_raise(r, service=_SERVICE, what=what)

    async def get_server_name(self, retries: int = 3) -> str:
        """The server's friendly name (the root answer needs a valid token,
        so a rejected token raises here)."""
        body = await self._get("/", what="Plex server info", retries=retries)
        if not isinstance(body.get("MediaContainer"), dict):
            raise PermanentAPIError(
                "the address answered, but not like a Plex server",
                service=_SERVICE)
        return str(_container(body).get("friendlyName") or "")

    async def get_libraries(self, retries: int = 3) -> list[dict]:
        """The Library sections: rows with `key` (the section id), `title`
        and `type`."""
        body = await self._get("/library/sections", what="Plex Libraries",
                               retries=retries)
        return [d for d in (_container(body).get("Directory") or [])
                if isinstance(d, dict)]

    async def get_item(self, rating_key) -> Optional[PlexItem]:
        """One item by rating key, with its Library section id and the file
        paths of its media parts; None when the server has no such item. A
        show or season has no files of its own: list its children."""
        try:
            body = await self._get(f"/library/metadata/{rating_key}",
                                   what="Plex item")
        except PermanentAPIError as exc:
            if exc.status_code == 404:
                return None
            raise
        items = _items(body)
        return items[0] if items else None

    async def get_children(self, rating_key) -> list[PlexItem]:
        """The children of a show (its seasons) or of a season (its
        episodes), each with its section id and file paths."""
        body = await self._get(f"/library/metadata/{rating_key}/children",
                               what="Plex children")
        return _items(body)

    async def scan(self, section_id, path: Optional[str] = None) -> None:
        """Ask the server to scan a Library section, or only the folder
        `path` (a path as the server sees it) inside it. The request only
        starts the scan; the server answers at once and the new file shows up
        later."""
        # The answer has no body, so it is not parsed.
        await execute(self._client, "GET",
                      f"/library/sections/{section_id}/refresh",
                      service=_SERVICE, retries=1,
                      params={"path": path} if path else None)
