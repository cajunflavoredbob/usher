"""Whose Ticket an Admin is acting on, for the words the Admin is shown.

The completion DM, the add-a-note prompt and the confirmations talk to the
Admin as the Reporter ("Sorry it's still broken", "Thanks!") when the Admin
filed the Ticket, and as the person doing the fixing when someone else did.
One read of the Ticket decides it, here, so the DM, the prompt and the
Reporter comment all agree.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional


logger = logging.getLogger("usher")

# The name used when the Reporter's own name cannot be read.
NEUTRAL_REPORTER = "the Reporter"

OWN = "own"          # the Admin (or the key's account) filed the Ticket
OTHER = "other"      # someone else filed it
UNKNOWN = "unknown"  # the Reporter or the Admin's Seerr account can't be told


@dataclass(frozen=True)
class TicketOwner:
    """`issue` is the Ticket as read (None when it could not be), `standing`
    is OWN, OTHER or UNKNOWN, `name` is what to call the Reporter."""
    issue: Optional[object]
    standing: str
    name: str

    @property
    def as_fixer(self) -> bool:
        """True when the Admin's words say the Admin is doing the fixing: the
        Ticket is someone else's, or its Reporter can't be read."""
        return self.standing != OWN


def reporter_name(issue) -> str:
    """The Reporter's display name, or the neutral wording when Seerr gave
    none."""
    name = getattr(issue, "created_by", None)
    if isinstance(name, str) and name.strip() and name.strip() != "?":
        return name.strip()
    return NEUTRAL_REPORTER


async def read_ticket_owner(ctx, ticket_id: int, issue=None) -> TicketOwner:
    """Read the Ticket (unless `issue` is already in hand) and say whose it
    is. Never raises: any failure gives UNKNOWN."""
    # Imported here: webhook_handlers reaches subtitle_fix, which imports this
    # module.
    from bot.webhook_handlers import admin_seerr_ids
    try:
        if issue is None:
            issue = await ctx.bot_data["seerr"].get_issue(ticket_id)
        reporter_id = getattr(issue, "created_by_id", None)
        admin_link = await ctx.bot_data["store"].get(ctx.bot_data["admin_id"])
        admin_ids = await admin_seerr_ids(ctx.application, admin_link)
    except Exception:
        logger.warning("couldn't tell whose Ticket #%s is", ticket_id,
                       exc_info=True)
        return TicketOwner(issue, UNKNOWN, NEUTRAL_REPORTER)
    if not isinstance(reporter_id, int) or not admin_ids:
        return TicketOwner(issue, UNKNOWN, NEUTRAL_REPORTER)
    if reporter_id in admin_ids:
        return TicketOwner(issue, OWN, reporter_name(issue))
    return TicketOwner(issue, OTHER, reporter_name(issue))
