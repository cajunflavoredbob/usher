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

import contextlib
import time
from typing import NamedTuple, Optional

from http_util import APIError
from seerr import PlexTokenInvalidError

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


# Own-action marks: what a person just did through the bot (a close, or a
# comment told by its text), so the webhook that follows does not DM them
# about it. Same lifetime and text rule as the reminder marks above; a mark
# matches on kind, Ticket and text only.
RESOLVE = "resolve"
COMMENT = "comment"
_OWN_KEY = "own_action_marks"


class OwnMark(NamedTuple):
    expires: float
    kind: str
    ticket_id: int
    actor_id: int
    text: Optional[str]


def _live_own(bot_data: dict) -> list:
    marks = bot_data.setdefault(_OWN_KEY, [])
    now = time.monotonic()
    marks[:] = [m for m in marks if m.expires > now]
    return marks


def mark_own_action(bot_data: dict, kind: str, ticket_id: int, actor_id: int,
                    text: Optional[str] = None) -> OwnMark:
    """Say `actor_id` is about to close (RESOLVE) or comment (COMMENT) on a
    Ticket through the bot. Expired marks are dropped on the way."""
    marks = _live_own(bot_data)
    mark = OwnMark(time.monotonic() + MARK_SECONDS, kind, ticket_id, actor_id,
                   None if text is None else same_text(text))
    marks.append(mark)
    return mark


def take_own_action(bot_data: dict, kind: str, ticket_id: int,
                    text: Optional[str] = None) -> Optional[int]:
    """The actor of the first live mark for this kind, Ticket and text, which
    it removes; None when there is none."""
    want = None if text is None else same_text(text)
    marks = _live_own(bot_data)
    for m in marks:
        if (m.kind, m.ticket_id, m.text) == (kind, ticket_id, want):
            marks.remove(m)
            return m.actor_id
    return None


def certainly_not_done(exc: BaseException) -> bool:
    """True when the failed Seerr call surely changed nothing: the sign-in was
    refused before the call, or the answer was a 4xx refusal. A timeout, a
    dropped connection or a 5xx may have been saved."""
    if isinstance(exc, PlexTokenInvalidError):
        return True
    status = getattr(exc, "status_code", None)
    return (isinstance(exc, APIError) and status is not None
            and 400 <= status < 500)


@contextlib.contextmanager
def own_action(bot_data: dict, kind: str, ticket_id: int, actor_id: int,
               text: Optional[str] = None):
    """Mark the action around the Seerr call. A call that certainly did
    nothing takes its mark back, so a later action by someone else still
    DMs; any other failure keeps it."""
    mark = mark_own_action(bot_data, kind, ticket_id, actor_id, text=text)
    try:
        yield
    except Exception as exc:
        if certainly_not_done(exc):
            marks = bot_data.get(_OWN_KEY, [])
            if mark in marks:
                marks.remove(mark)
        raise
