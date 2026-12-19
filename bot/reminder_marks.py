"""Which Ticket comments are the follow-up job's own reminders.

The job posts a reminder to the Reporter as a comment on the Ticket made as
the Admin, and sends the Reporter its own DM. The comment makes Seerr call
Usher's comment webhook, which would DM the Reporter a second time. So the
job marks the Ticket before it posts, and the webhook skips the first
comment by the Admin on a marked Ticket, whatever its text says (the Admin
may have edited it). A mark that no webhook answers within MARK_SECONDS
(the post failed, or the webhook is off) is ignored, so it cannot swallow a
later comment. Marks live in memory: a restart between the post and its
webhook loses the mark, and the Reporter then gets the webhook's notice as
well as the DM.
"""
from __future__ import annotations

import time

MARK_SECONDS = 300
_KEY = "reminder_comment_marks"


def mark(bot_data: dict, ticket_id: int) -> None:
    """Say a reminder comment is about to be posted on this Ticket."""
    bot_data.setdefault(_KEY, {})[ticket_id] = time.monotonic() + MARK_SECONDS


def clear(bot_data: dict, ticket_id: int) -> None:
    """Take the mark back (the post failed)."""
    bot_data.get(_KEY, {}).pop(ticket_id, None)


def take(bot_data: dict, ticket_id: int) -> bool:
    """True once for a Ticket with a live mark, which it removes."""
    expires = bot_data.get(_KEY, {}).pop(ticket_id, None)
    return expires is not None and time.monotonic() <= expires
