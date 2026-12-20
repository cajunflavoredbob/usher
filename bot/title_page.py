"""The title page's state rules: which buttons a title's page offers, from the
title's state and the viewer's. `title_buttons` is the one place that decides
them; `read_viewer` gathers the viewer's side. bot.media_card draws the page.

- Not requested (no status, unknown or deleted): Request.
- On its way (pending or processing): Subscribe. A movie the viewer
  Requested, with Request updates to requesters on, gets no Subscribe.
- Here (available or partly available), a show: Subscribe.
- Here, a movie: Watch now when there is a link, and Request in 4K when the
  viewer may request 4K and the 4K copy is not pending, processing or
  available.
- Not requestable (blocklisted): neither Request nor Subscribe.

A show on its way or here also gets Request remaining seasons when a season
is left to request. Unsubscribe replaces Subscribe, in every state, while the
viewer is subscribed."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from seerr import (
    MEDIA_STATUS_AVAILABLE,
    MEDIA_STATUS_BLOCKLISTED,
    MEDIA_STATUS_PARTIALLY_AVAILABLE,
    MEDIA_STATUS_PENDING,
    MEDIA_STATUS_PROCESSING,
    MediaResult,
    can_request_4k,
)

from bot.follows import subscribe_state
from bot.remaining import requestable_seasons
from bot.shared import token_for, watch_now_button

logger = logging.getLogger("usher")

# Title states.
NOT_REQUESTED = "not_requested"
ON_ITS_WAY = "on_its_way"
HERE = "here"
NOT_REQUESTABLE = "not_requestable"

# Buttons, in the order the page shows them.
WATCH_NOW = "watch_now"
REQUEST = "request"
REQUEST_4K = "request_4k"
SUBSCRIBE = "subscribe"
UNSUBSCRIBE = "unsubscribe"
REQUEST_REMAINING = "request_remaining"

# A 4K track in one of these needs no 4K Request.
_COVERED = (MEDIA_STATUS_PENDING, MEDIA_STATUS_PROCESSING,
            MEDIA_STATUS_AVAILABLE)

ARRIVAL_PROMISE = "📬 You requested this, so I'll DM you when it's available."


def title_state(r: MediaResult) -> str:
    """No status, unknown or deleted is NOT_REQUESTED; partly available counts
    as HERE."""
    status = r.status or 0
    if status == MEDIA_STATUS_BLOCKLISTED:
        return NOT_REQUESTABLE
    if status in (MEDIA_STATUS_PENDING, MEDIA_STATUS_PROCESSING):
        return ON_ITS_WAY
    if status in (MEDIA_STATUS_AVAILABLE, MEDIA_STATUS_PARTIALLY_AVAILABLE):
        return HERE
    return NOT_REQUESTED


@dataclass(frozen=True)
class Viewer:
    """The viewer's side of a title page. `seasons_left`: a show has a season
    a new Request would stick for. `watch_url`: the title's Plex link.
    `told_on_arrival`: the viewer's own Request of this movie will bring them
    a DM when it arrives."""
    subscribed: bool = False
    seasons_left: bool = False
    watch_url: Optional[str] = None
    may_request_4k: bool = False
    told_on_arrival: bool = False


def title_buttons(r: MediaResult, viewer: Viewer) -> tuple[str, ...]:
    """The page's main buttons, in order."""
    state = title_state(r)
    tv = r.media_type == "tv"
    out: list[str] = []
    offer_subscribe = False
    if state == NOT_REQUESTED:
        out.append(REQUEST)
    elif state == ON_ITS_WAY:
        offer_subscribe = tv or not viewer.told_on_arrival
    elif state == HERE:
        if tv:
            offer_subscribe = True
        else:
            if viewer.watch_url:
                out.append(WATCH_NOW)
            if viewer.may_request_4k and (r.status_4k or 0) not in _COVERED:
                out.append(REQUEST_4K)
    if viewer.subscribed:
        out.append(UNSUBSCRIBE)
    elif offer_subscribe:
        out.append(SUBSCRIBE)
    if tv and viewer.seasons_left and state in (ON_ITS_WAY, HERE):
        out.append(REQUEST_REMAINING)
    return tuple(out)


async def _may_request_4k(ctx, viewer_id: int) -> bool:
    is_admin, token, _ = await token_for(ctx, viewer_id)
    if not is_admin and not token:
        return False
    try:
        perms = await ctx.bot_data["seerr"].get_my_permissions(
            as_plex_token=token)
    except Exception:
        logger.debug("4K permission lookup failed", exc_info=True)
        return False
    return can_request_4k(perms, "movie")


async def _told_on_arrival(bot_data: dict, viewer_id: int,
                           tmdb_id: int) -> bool:
    """The viewer Requested this movie and the Admin has Request updates to
    requesters on. False when either lookup fails."""
    settings_store = bot_data.get("settings_store")
    if settings_store is not None and not settings_store.settings.tg_notify_requester:
        return False
    try:
        link = await bot_data["store"].get(viewer_id)
        if link is None or not link.seerr_id:
            return False
        ids = await bot_data["seerr"].get_requester_ids("movie", tmdb_id)
    except Exception:
        logger.warning("Own Request lookup failed (tmdb=%s)", tmdb_id,
                       exc_info=True)
        return False
    return link.seerr_id in ids


async def read_viewer(ctx, viewer_id: int, r: MediaResult) -> Viewer:
    """The viewer's side of `r`'s page, looking up only what its state needs.
    Only a Linked user or the Admin can get Request remaining seasons,
    Request in 4K and the promise line."""
    state = title_state(r)
    following = await subscribe_state(ctx.bot_data, viewer_id, r.media_type,
                                      r.tmdb_id)
    may_act = following is not None
    seerr = ctx.bot_data["seerr"]
    seasons_left = watch = may_4k = told = None
    if r.media_type == "tv":
        if may_act and state in (ON_ITS_WAY, HERE):
            seasons_left = await requestable_seasons(seerr, r.tmdb_id)
    elif state == HERE:
        button = await watch_now_button(seerr, "movie", r.tmdb_id)
        watch = button.url if button is not None else None
        if may_act:
            may_4k = await _may_request_4k(ctx, viewer_id)
    elif state == ON_ITS_WAY and may_act:
        told = await _told_on_arrival(ctx.bot_data, viewer_id, r.tmdb_id)
    return Viewer(subscribed=bool(following), seasons_left=bool(seasons_left),
                  watch_url=watch, may_request_4k=bool(may_4k),
                  told_on_arrival=bool(told))
