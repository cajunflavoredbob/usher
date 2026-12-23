"""The title page's state rules: which buttons a title's page offers, from the
title's state and the viewer's. `title_buttons` is the one place that decides
them; `read_viewer` gathers the viewer's side. bot.media_card draws the page.

- Not requested (no status, unknown or deleted): Request, and for a movie
  Request in 4K when the viewer may request 4K and the 4K copy is not
  pending, processing or available.
- On its way (pending or processing): Subscribe. A movie the viewer
  holds a standard (not 4K) Request of, with Request updates to requesters
  on, gets no Subscribe. A movie also gets Request in 4K when the viewer
  may request 4K and the 4K copy is not pending, processing or available.
- Here (available or partly available), a show: Subscribe.
- Here, a movie: Watch now when there is a link, and Request in 4K when the
  viewer may request 4K and the 4K copy is not pending, processing or
  available.
- Not requestable (blocklisted): neither Request nor Subscribe.

A show on its way or here also gets Request remaining seasons when a season
is left to request, except for a viewer whose season limit is smaller than the
seasons left (it could only fail), and Pick seasons, which opens the season
picker with the seasons left, when two or more are left. Unsubscribe replaces
Subscribe, in every state, while the viewer is subscribed.

For someone (the Admin's Request for someone) the page keeps only its Request
buttons: Request remaining seasons becomes Request, a movie on its way or here
keeps only Request in 4K, and there is no Subscribe, Unsubscribe or Watch
now."""
from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import Optional

from seerr import (
    COVERED_STATUSES,
    MEDIA_STATUS_AVAILABLE,
    MEDIA_STATUS_BLOCKLISTED,
    MEDIA_STATUS_PARTIALLY_AVAILABLE,
    MEDIA_STATUS_PENDING,
    MEDIA_STATUS_PROCESSING,
    MediaResult,
    can_request_4k,
    four_k_not_ruled_out,
)

from bot.follows import subscribe_state
from bot.remaining import (
    limit_fits, requestable_seasons, season_limit, several_left)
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
PICK_SEASONS = "pick_seasons"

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
    a new Request would stick for; `several_left`: two or more; `remaining_fits`:
    the viewer's season limit, if any, is not smaller than the seasons left.
    `watch_url`: the title's Plex link.
    `told_on_arrival`: the viewer's own standard (not 4K) Request of this movie will bring them
    a DM when it arrives."""
    subscribed: bool = False
    seasons_left: bool = False
    several_left: bool = False
    remaining_fits: bool = True
    watch_url: Optional[str] = None
    may_request_4k: bool = False
    told_on_arrival: bool = False


def title_buttons(r: MediaResult, viewer: Viewer, *,
                  for_someone: bool = False) -> tuple[str, ...]:
    """The page's main buttons, in order."""
    state = title_state(r)
    tv = r.media_type == "tv"
    may_4k = (not tv and viewer.may_request_4k
              and (r.status_4k or 0) not in COVERED_STATUSES)
    if for_someone:
        if state == NOT_REQUESTED or (
                tv and viewer.seasons_left and state in (ON_ITS_WAY, HERE)):
            return (REQUEST, REQUEST_4K) if may_4k else (REQUEST,)
        return (REQUEST_4K,) if may_4k and state in (ON_ITS_WAY, HERE) else ()
    out: list[str] = []
    offer_subscribe = False
    if state == NOT_REQUESTED:
        out.append(REQUEST)
        if may_4k:
            out.append(REQUEST_4K)
    elif state == ON_ITS_WAY:
        if may_4k:
            out.append(REQUEST_4K)
        offer_subscribe = tv or not viewer.told_on_arrival
    elif state == HERE:
        if tv:
            offer_subscribe = True
        else:
            if viewer.watch_url:
                out.append(WATCH_NOW)
            if may_4k:
                out.append(REQUEST_4K)
    if viewer.subscribed:
        out.append(UNSUBSCRIBE)
    elif offer_subscribe:
        out.append(SUBSCRIBE)
    if tv and viewer.seasons_left and state in (ON_ITS_WAY, HERE):
        if viewer.remaining_fits:
            out.append(REQUEST_REMAINING)
        if viewer.several_left:
            out.append(PICK_SEASONS)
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
    if not can_request_4k(perms, "movie"):
        return False
    return await four_k_not_ruled_out(ctx.bot_data["seerr"], "movie")


async def _told_on_arrival(bot_data: dict, viewer_id: int,
                           tmdb_id: int) -> bool:
    """The viewer holds a standard (not 4K) Request of this movie and the
    Admin has Request updates to requesters on. False when either lookup fails."""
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
    Only a Linked user or the Admin can get Request in 4K; the promise line
    also needs the viewer's own Link with a Seerr id."""
    state = title_state(r)
    following = await subscribe_state(ctx.bot_data, viewer_id, r.media_type,
                                      r.tmdb_id)
    viewer = Viewer(subscribed=bool(following))
    may_act = following is not None
    seerr = ctx.bot_data["seerr"]
    if r.media_type == "tv":
        if state in (ON_ITS_WAY, HERE):
            left = await requestable_seasons(seerr, r.tmdb_id)
            viewer = replace(viewer, seasons_left=bool(left))
            if several_left(left):
                bucket = await season_limit(ctx.bot_data, viewer_id)
                viewer = replace(
                    viewer, several_left=True,
                    remaining_fits=limit_fits(bucket, len(left)))
    elif state == HERE:
        button = await watch_now_button(seerr, "movie", r.tmdb_id)
        if button is not None:
            viewer = replace(viewer, watch_url=button.url)
        if may_act:
            viewer = replace(viewer, may_request_4k=await _may_request_4k(
                ctx, viewer_id))
    elif state == ON_ITS_WAY and may_act:
        viewer = replace(viewer, told_on_arrival=await _told_on_arrival(
            ctx.bot_data, viewer_id, r.tmdb_id))
        viewer = replace(viewer, may_request_4k=await _may_request_4k(
            ctx, viewer_id))
    return viewer
