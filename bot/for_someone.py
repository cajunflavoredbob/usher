"""Request for someone, the messages around the Admin's submit.

The Admin files a Request as another Linked user (the picked User). Seerr's
webhook then names the picked User as requester, so without a mark the Admin
would get a "New request" DM about the Request they just made. `create_for`
marks the Request while it is filed; `is_admins_own` reads the mark.
The mark is in memory and lasts MARK_TTL_S, and it matches the Request by id,
so a later Request for the same title or User is never swallowed.

The picked User gets one DM (`notify_picked_user`) and no card of their own."""
from __future__ import annotations

import html
import logging
import time
from typing import Optional

logger = logging.getLogger("usher")

MARK_TTL_S = 600.0
_KEY = "for_someone_marks"


def _marks(bot_data) -> list:
    marks = bot_data.setdefault(_KEY, [])
    now = time.monotonic()
    marks[:] = [m for m in marks if now - m["t"] < MARK_TTL_S]
    return marks


async def create_for(bot_data, seerr, **kwargs):
    """`seerr.create_request(**kwargs)` for a Request for someone, marking
    the Request as the Admin's own. A webhook that arrives before the answer
    does is matched by media and requester; every later one by Request id."""
    mark = {"t": time.monotonic(), "id": None, "type": kwargs["media_type"],
            "tmdb": kwargs["tmdb_id"], "seerr_id": kwargs["user_id"]}
    _marks(bot_data).append(mark)
    try:
        created = await seerr.create_request(**kwargs)
    except BaseException:
        if mark in _marks(bot_data):
            bot_data[_KEY].remove(mark)
        raise
    if mark["id"] is None:
        mark["id"] = created.id
    return created


def is_admins_own(bot_data, request_id: Optional[int], media_type,
                  tmdb_id, requester_seerr_id: Optional[int]) -> bool:
    """True when the Request is one the Admin filed for someone."""
    if request_id is None:
        return False
    for mark in _marks(bot_data):
        if mark["id"] == request_id:
            return True
        if (mark["id"] is None
                and requester_seerr_id is not None
                and (mark["type"], mark["tmdb"], mark["seerr_id"])
                == (media_type, tmdb_id, requester_seerr_id)):
            mark["id"] = request_id
            return True
    return False


def picked_user_text(label: str, approved: bool) -> str:
    """The picked User's DM: plain User words, and no promise of approval
    for a Request still waiting."""
    head = f"📥 The Admin requested <b>{html.escape(label)}</b> for you."
    if approved:
        return f"{head} It's being grabbed. I'll DM you when it's available."
    return f"{head} It's waiting for approval. I'll DM you when it moves."


async def notify_picked_user(bot, bot_data, *, admin_id: int, target: dict,
                             label: str, approved: bool) -> bool:
    """DM the picked User once. Honours the Admin's "Request updates to
    requesters" switch, never goes to the Admin themself, and never raises
    (a User who never opened the bot, or blocked it, just gets nothing).
    True when the DM went out."""
    chat_id = target.get("telegram_id")
    if not chat_id or chat_id == admin_id:
        return False
    store = bot_data.get("settings_store")
    if store is not None and not store.settings.tg_notify_requester:
        return False
    try:
        await bot.send_message(chat_id=chat_id,
                               text=picked_user_text(label, approved),
                               parse_mode="HTML")
    except Exception as exc:
        logger.warning("Couldn't DM telegram_id=%s about the Admin's Request "
                       "for them: %s", chat_id, exc)
        return False
    return True
