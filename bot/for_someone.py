"""Request for someone, the messages around the Admin's submit.

The Admin files a Request as another Linked user (the picked User). Seerr's
webhook then names the picked User as requester, so without a mark the Admin
would get a "New request" DM about the Request they just made. `create_for`
marks the Request while it is filed; `claim_if_admins_own` finds the mark and,
on the first webhook that fits, also sets the mark's id.
Once the id is set (by the first fitting webhook or the create answer), the
mark matches by id, so a later Request for the same title or User is not
swallowed. A webhook that arrives before
the answer is matched by media, seasons, 4K and requester. The mark is in
memory and lasts MARK_TTL_S.

The picked User gets one DM (`notify_picked_user`) and no card of their own."""
from __future__ import annotations

import html
import logging
import time
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger("usher")

MARK_TTL_S = 600.0
_KEY = "for_someone_marks"


@dataclass
class _Mark:
    t: float
    media_type: str
    tmdb_id: int
    seerr_id: int                       # the picked User's Seerr id
    is4k: bool
    seasons: Optional[frozenset]        # None: a movie, or "all" seasons
    id: Optional[int] = None            # the Request id, once known

    def fits(self, req) -> bool:
        """`req`: the webhook's Request (a RequestListItem)."""
        if (self.media_type, self.tmdb_id, self.seerr_id, self.is4k) != (
                req.media_type, req.tmdb_id, req.requested_by_id,
                bool(req.is4k)):
            return False
        if self.seasons is None:
            return True
        return bool(req.seasons) and set(req.seasons) <= self.seasons


def _marks(bot_data) -> list:
    marks = bot_data.setdefault(_KEY, [])
    now = time.monotonic()
    marks[:] = [m for m in marks if now - m.t < MARK_TTL_S]
    return marks


async def create_for(bot_data, seerr, **kwargs):
    """`seerr.create_request(**kwargs)` for a Request for someone, marking
    the Request as the Admin's own. A webhook that arrives before the answer
    does is matched by media, seasons, 4K and requester; every later one by
    Request id."""
    seasons = kwargs.get("seasons")
    mark = _Mark(
        t=time.monotonic(), media_type=kwargs["media_type"],
        tmdb_id=kwargs["tmdb_id"], seerr_id=kwargs["user_id"],
        is4k=bool(kwargs.get("is4k")),
        seasons=(frozenset(seasons) if isinstance(seasons, (list, tuple, set))
                 else None))
    _marks(bot_data).append(mark)
    try:
        created = await seerr.create_request(**kwargs)
    except BaseException:
        if mark in _marks(bot_data):
            bot_data[_KEY].remove(mark)
        raise
    if mark.id is None:
        mark.id = created.id
    return created


def claim_if_admins_own(bot_data, request_id: Optional[int], req) -> bool:
    """True when the Request is one the Admin filed for someone. A mark
    whose id is still unset is claimed (its id set) by the first Request that
    fits it. `req` is the webhook's Request as Seerr has it, or None when it
    could not be fetched: then only a mark with that id matches."""
    if request_id is None:
        return False
    for mark in _marks(bot_data):
        if mark.id == request_id:
            return True
        if mark.id is None and req is not None and mark.fits(req):
            mark.id = request_id
            return True
    return False


def picked_user_text(label: str, approved: bool) -> str:
    """The picked User's DM: plain User words, and no promise of approval
    for a Request still waiting."""
    head = f"📥 The Admin requested <b>{html.escape(label)}</b> for you."
    if approved:
        return f"{head} It's being grabbed. I'll DM you when it's available."
    return f"{head} It's waiting for approval. I'll DM you when it moves."


async def send_requester_dm(bot, bot_data, chat_id: int, text: str) -> bool:
    """A DM to a Requester, only when "Request updates to requesters" is on
    (a missing settings store counts as on). Never raises: a User who never
    opened the bot, or blocked it, just gets nothing. True when it went out."""
    store = bot_data.get("settings_store")
    if store is not None and not store.settings.tg_notify_requester:
        return False
    try:
        await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
    except Exception as exc:
        logger.warning("Couldn't DM telegram_id=%s about a Request for them: "
                       "%s", chat_id, exc)
        return False
    return True


async def notify_picked_user(bot, bot_data, *, admin_id: int, target: dict,
                             label: str, approved: bool) -> bool:
    """DM the picked User once, never the Admin themself."""
    chat_id = target.get("telegram_id")
    if not chat_id or chat_id == admin_id:
        return False
    return await send_requester_dm(bot, bot_data, chat_id,
                                   picked_user_text(label, approved))
