"""The "Request remaining seasons" and "Pick seasons" buttons: shown on a
show's title page, and on its availability notice to a Linked user or the
Admin, when the season availability lookup finds at least one season a new
Request would stick for (Pick seasons only when two or more are left). Pick
seasons opens the season picker a title page's Request opens; the tap handlers
live in bot.request_flow (they share its confirm and error wording)."""
from __future__ import annotations

import logging

from telegram import InlineKeyboardButton

from bot.callback_prefixes import RQ_REMAINING, TITLE_REQUEST

logger = logging.getLogger("usher")


def remaining_button(tmdb_id: int) -> InlineKeyboardButton:
    return InlineKeyboardButton("➕ Request remaining seasons",
                                callback_data=f"{RQ_REMAINING}:{tmdb_id}")


async def requestable_seasons(seerr, tmdb_id: int) -> "list[int] | None":
    """Season numbers a new Request would stick for, sorted; None when the
    lookup failed (callers show no button rather than guess)."""
    try:
        seasons = await seerr.get_tv_season_availability(tmdb_id)
    except Exception:
        logger.debug("remaining-seasons lookup failed", exc_info=True)
        return None
    return sorted(s.season_number for s in seasons if s.requestable)


def pick_button(tmdb_id: int) -> InlineKeyboardButton:
    """Opens the season picker, through the same tap a title page's Request
    makes for a show."""
    return InlineKeyboardButton("☑️ Pick seasons",
                                callback_data=f"{TITLE_REQUEST}:tv:{tmdb_id}")


async def season_limit(bot_data: dict, viewer_id: int):
    """The viewer's series quota bucket when it has a limit, else None
    (unlimited, no Link, or the lookup failed: the submit stays the
    authority). The Admin's own bucket is read with the admin key."""
    try:
        is_admin = viewer_id == bot_data.get("admin_id")
        link = await bot_data["store"].get(viewer_id)
        if link is None or not link.seerr_id:
            return None
        token = None if is_admin else link.plex_token
        if not is_admin and not token:
            return None
        quota = await bot_data["seerr"].get_quota(link.seerr_id,
                                                  as_plex_token=token)
        bucket = quota.tv
        if not isinstance(bucket.limit, int) or bucket.limit <= 0:
            return None
        return bucket
    except Exception:
        logger.debug("season limit lookup failed", exc_info=True)
        return None


async def left_buttons(bot_data: dict, viewer_id: int, tmdb_id: int,
                       left: "list[int] | None") -> list:
    """The buttons for a show with `left` seasons to request, in order:
    Request remaining seasons unless the viewer's season limit is smaller than
    the seasons left (it could only fail), then Pick seasons when two or more
    are left."""
    if not left:
        return []
    bucket = await season_limit(bot_data, viewer_id) if len(left) > 1 else None
    out = []
    if bucket is None or bucket.limit >= len(left):
        out.append(remaining_button(tmdb_id))
    if len(left) > 1:
        out.append(pick_button(tmdb_id))
    return out
