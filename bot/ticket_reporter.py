"""Who the Reporter of a Ticket is, for the words an Admin is shown.

The completion DM, the add-a-note prompt and the confirmations talk to the
Admin as the Reporter ("Sorry it's still broken", "Thanks!") when the Admin
filed the Ticket, and as the person doing the fixing when someone else did.
The completion DM and the Reporter comment share one read of the Ticket; a
button tap and the subtitle DM each read it again.
"""
from __future__ import annotations

import html
import logging
from dataclasses import dataclass
from typing import NamedTuple, Optional


logger = logging.getLogger("usher")

# The name used whenever whose Ticket it is can't be told, and when Seerr
# gave no usable name.
NEUTRAL_REPORTER = "the Reporter"

OWN = "own"          # the Admin (or the key's account) filed the Ticket
OTHER = "other"      # someone else filed it
# The Ticket, the Reporter or the Admin's Seerr account can't be read.
UNKNOWN = "unknown"


@dataclass(frozen=True)
class TicketReporter:
    """`issue` is the Ticket as read (None when it could not be), `standing`
    is OWN, OTHER or UNKNOWN, `name` is what to call the Reporter."""
    issue: Optional[object]
    standing: str
    name: str

    @property
    def as_fixer(self) -> bool:
        """True when the Admin's words say the Admin is doing the fixing: the
        Ticket is someone else's, or whose it is can't be told."""
        return self.standing != OWN


def reporter_name(issue) -> str:
    """The Reporter's display name, or the neutral wording when Seerr gave
    none."""
    name = getattr(issue, "created_by", None)
    if isinstance(name, str) and name.strip() and name.strip() != "?":
        return name.strip()
    return NEUTRAL_REPORTER


async def read_ticket_reporter(ctx, ticket_id: int) -> TicketReporter:
    """Read the Ticket and say whose it is. Never raises: any failure gives
    UNKNOWN."""
    # Imported here: webhook_handlers reaches subtitle_fix, which imports this
    # module.
    from bot.webhook_handlers import admin_seerr_ids
    issue = None
    try:
        issue = await ctx.bot_data["seerr"].get_issue(ticket_id)
        reporter_id = getattr(issue, "created_by_id", None)
        admin_link = await ctx.bot_data["store"].get(ctx.bot_data["admin_id"])
        admin_ids = await admin_seerr_ids(ctx.application, admin_link)
    except Exception:
        logger.warning("couldn't tell whose Ticket #%s is", ticket_id,
                       exc_info=True)
        return TicketReporter(issue, UNKNOWN, NEUTRAL_REPORTER)
    if not isinstance(reporter_id, int) or not admin_ids:
        return TicketReporter(issue, UNKNOWN, NEUTRAL_REPORTER)
    if reporter_id in admin_ids:
        return TicketReporter(issue, OWN, reporter_name(issue))
    return TicketReporter(issue, OTHER, reporter_name(issue))


class CompletionWords(NamedTuple):
    """The question under a completion DM and its two button labels."""
    question: str
    yes_label: str
    no_label: str


def completion_words(reporter: Optional[TicketReporter]) -> CompletionWords:
    """The words of a completion DM. With a `reporter` whose `as_fixer` is
    True the Admin is asked as the person doing the fix; with None or any
    other `reporter` the Reporter's words are used."""
    if reporter is not None and reporter.as_fixer:
        return CompletionWords(
            f"Close the Ticket, or add a note for "
            f"<b>{html.escape(reporter.name)}</b>?",
            "✅ Close it", "💬 Add a note")
    return CompletionWords("Did this resolve the problem?",
                           "✅ Yes, close it", "💬 No, add a comment")
