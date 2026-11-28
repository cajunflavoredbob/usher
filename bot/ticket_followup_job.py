"""The Ticket follow-up job.

An hourly job walks the open `ticket_followups` rows (one per Ticket Usher
filed). Today it covers a Ticket with no Auto-fix: the Admin gets one DM at
the Follow-up delay and one at the Auto-close age, naming the title, Issue
type, description and age, with buttons for the Ticket detail and the Fix
menu. Those Tickets are never closed by the job. A Ticket found closed in
Seerr is marked closed and skipped; the Admin's own Tickets get no reminder.

A step's sent time is written before its DM, so a failed send is not retried
every hour (the poller's "lose one notice rather than spam" policy).

Ticket 05 adds the Auto-fix branch (`_followup_after_autofix`, a no-op now):
rows with `autofix_ran` go there, so it adds a branch rather than rewriting
the walk. The row already holds what it needs: `pending_id`, `answered`,
`closed` and the `asked_at` / `auto_closed_at` step times."""
from __future__ import annotations

import html
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

from const import db_time, parse_db_time
from http_util import NotFoundAPIError
from seerr import ISSUE_STATUS_RESOLVED
from store import (FOLLOWUP_ADMIN_CLOSE, FOLLOWUP_ADMIN_DELAY, TicketFollowup,
                   UserStore)

from bot.callback_prefixes import TK_FIX, TK_OPEN
from bot.shared import ISSUE_TYPES, record_btn, truncate_message

logger = logging.getLogger("usher")

TICKET_FOLLOWUP_INTERVAL_S = 60 * 60
TICKET_FOLLOWUP_FIRST_DELAY_S = 120
_DESCRIPTION_MAX = 500


def _days_text(age: timedelta) -> str:
    days = max(int(age / timedelta(days=1)), 0)
    return f"{days} day{'s' if days != 1 else ''}"


def reminder_markup(ticket_id: int) -> InlineKeyboardMarkup:
    """Ticket detail and Fix menu: the existing buttons (TK_OPEN, TK_FIX)."""
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📜 Ticket", callback_data=f"{TK_OPEN}:{ticket_id}"),
        InlineKeyboardButton("🔧 Fix", callback_data=f"{TK_FIX}:{ticket_id}"),
    ]])


def _reminder_text(row: TicketFollowup, issue, age: timedelta) -> str:
    emoji, name = ISSUE_TYPES.get(issue.issue_type, ISSUE_TYPES[4])
    desc = (issue.description or "").strip() or "(no description)"
    if len(desc) > _DESCRIPTION_MAX:
        desc = desc[:_DESCRIPTION_MAX].rstrip() + "..."
    title = html.escape(row.label) if row.label else "(unknown title)"
    return truncate_message("\n".join([
        f"⏰ Ticket <b>#{row.ticket_id}</b> is still open "
        f"({_days_text(age)})",
        "",
        title,
        f"<b>Issue type:</b> {emoji} {name}",
        "",
        "<b>Description:</b>",
        f"<i>\"{html.escape(desc)}\"</i>",
    ]))


async def _remind_admin(app, store: UserStore, row: TicketFollowup,
                        issue, age: timedelta, admin_id: int,
                        now: datetime, *, at_close_age: bool) -> None:
    """Claim the step (and the delay step too at the close age, so a Ticket
    that is past both gets one reminder, not two), then send the DM."""
    stamp = db_time(now)
    if at_close_age:
        await store.claim_ticket_followup_step(
            row.ticket_id, FOLLOWUP_ADMIN_DELAY, stamp)
        claimed = await store.claim_ticket_followup_step(
            row.ticket_id, FOLLOWUP_ADMIN_CLOSE, stamp)
    else:
        claimed = await store.claim_ticket_followup_step(
            row.ticket_id, FOLLOWUP_ADMIN_DELAY, stamp)
    if not claimed:
        return
    try:
        sent = await app.bot.send_message(
            chat_id=admin_id, text=_reminder_text(row, issue, age),
            parse_mode="HTML", disable_web_page_preview=True,
            reply_markup=reminder_markup(row.ticket_id))
        record_btn(app, admin_id, sent)
    except Exception:
        logger.exception("ticket #%d reminder DM failed (not retried)",
                         row.ticket_id)


async def _followup_after_autofix(app, store: UserStore, row: TicketFollowup,
                                  now: datetime) -> None:
    """The Auto-fix branch: ticket 05 (Reporter asked after the fix ended,
    auto-close at the Auto-close age). Nothing yet."""
    return


async def _followup_no_autofix(app, store: UserStore, row: TicketFollowup,
                               now: datetime) -> None:
    settings = app.bot_data["settings_store"].settings
    admin_id = app.bot_data["admin_id"]
    if row.user_id == admin_id:
        return   # the Admin's own Ticket: no reminders
    age = now - parse_db_time(row.filed_at)
    at_close = age >= timedelta(days=settings.autoclose_days)
    at_delay = age >= timedelta(days=settings.followup_delay_days)
    if at_close:
        if row.admin_close_at is not None:
            return
    elif at_delay:
        if row.admin_delay_at is not None:
            return
    else:
        return
    seerr = app.bot_data.get("seerr")
    if seerr is None:
        return
    try:
        issue = await seerr.get_issue(row.ticket_id)
    except NotFoundAPIError:
        # Deleted in Seerr: nothing left to follow up.
        await store.mark_ticket_followup_closed(row.ticket_id)
        return
    except Exception:
        logger.exception("ticket #%d follow-up: couldn't read it from Seerr",
                         row.ticket_id)
        return
    if issue.status == ISSUE_STATUS_RESOLVED:
        await store.mark_ticket_followup_closed(row.ticket_id)
        return
    await _remind_admin(app, store, row, issue, age, admin_id, now,
                        at_close_age=at_close)


async def run_ticket_followups(app, now: Optional[datetime] = None) -> None:
    """One tick over the open rows. Nothing happens when follow-ups are off."""
    if not app.bot_data["settings_store"].settings.ticket_followups_enabled:
        return
    now = now or datetime.now(timezone.utc)
    store: UserStore = app.bot_data["store"]
    for row in await store.list_open_ticket_followups():
        try:
            if row.autofix_ran:
                await _followup_after_autofix(app, store, row, now)
            else:
                await _followup_no_autofix(app, store, row, now)
        except Exception:
            logger.exception("ticket #%d follow-up failed", row.ticket_id)


async def ticket_followup_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await run_ticket_followups(ctx.application)
    except Exception:
        logger.exception("Ticket follow-up job failed")
