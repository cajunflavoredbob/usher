"""Which Ticket comments are the follow-up job's own reminders.

The job posts a reminder to the Reporter as a comment on the Ticket made as
the Admin, and sends the Reporter its own DM. The comment makes Seerr call
Usher's comment webhook, which would DM the Reporter a second time. So the
job marks the Ticket with the text it is about to post, and the webhook skips
the first comment on that Ticket whose text is the same (both trimmed, line
endings alike), whoever Seerr says wrote it. Any other comment on the Ticket
is announced as usual and leaves the mark. A mark that no webhook answers
within MARK_SECONDS (the post failed, or the webhook is off) is ignored, and
until then only that same text can use it. The job never takes a mark back,
as a post that timed out may still have been saved. Marks live in memory: a
restart between the post and its webhook loses the mark, and the Reporter
then gets the webhook's notice as well as the DM.
"""
from __future__ import annotations

import time

MARK_SECONDS = 300
_KEY = "reminder_comment_marks"


def same_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def mark(bot_data: dict, ticket_id: int, text: str) -> None:
    """Say a reminder comment with this text is about to be posted on this
    Ticket."""
    bot_data.setdefault(_KEY, {})[ticket_id] = (
        time.monotonic() + MARK_SECONDS, same_text(text))


def use_up_live_mark(bot_data: dict, ticket_id: int, text: str) -> bool:
    """True once for a comment whose text is the Ticket's live mark, which it
    removes. A comment with other text, or a mark that has run out, leaves
    things as they were (an expired mark is dropped)."""
    marks = bot_data.get(_KEY, {})
    held = marks.get(ticket_id)
    if held is None:
        return False
    expires, marked = held
    if time.monotonic() > expires:
        del marks[ticket_id]
        return False
    if same_text(text) != marked:
        return False
    del marks[ticket_id]
    return True
