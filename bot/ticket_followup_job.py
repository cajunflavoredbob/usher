"""The Ticket follow-up job.

An hourly job walks the open `ticket_followups` rows (one per Ticket Usher
filed). For a Ticket with no Auto-fix, one reminder goes at the Follow-up
delay and one at the Auto-close age (only one if the Ticket is already past
both), to whoever owes the next reply (`_followup_no_autofix`). When the Admin
commented last, that is the Reporter: a comment on the Ticket made as the
Admin, and a DM to the Reporter's own chat when the Reporter is linked, both
with the Admin's reminder text (`reporter_reminder_text`). Otherwise (the
Reporter or anyone else commented last, no one has replied since the report,
or the last commenter can't be told, or no Seerr account of the Admin's is
known) it is the Admin: a DM naming the title, Issue type, description and
age, with buttons for the Ticket detail and the Fix menu. Those Tickets are
never closed by the job. A Ticket found closed in Seerr is marked closed and
skipped; the Admin's own Tickets get no reminder.

A step's sent time is written before its message, so a failed send is not
retried every hour (the poller's "lose one notice rather than spam" policy).

A Ticket with an Auto-fix (`_followup_after_autofix`): once no Fix for it is
pending (its own or the bot's retry) and the Follow-up delay has passed since
filing, the Reporter is asked once "Is <title> working now?". A Reporter who
answered (any button) is never asked or closed on. With no answer by the
Auto-close age (and at least the gap between the two ages after the question)
the job closes the Ticket in Seerr as the Admin with a note and tells the
Reporter once. Both messages go to the Reporter's private chat, whatever chat
the Ticket was filed in. `followup_answer` handles the question's buttons."""
from __future__ import annotations

import html
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

import telegram.error
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from const import db_time, parse_db_time
from http_util import NotFoundAPIError
from seerr import ISSUE_STATUS_RESOLVED
from settings import reminder_text_or_default
from store import (AUTO_CLOSE_NOTE_PREFIX, FOLLOWUP_ADMIN_CLOSE, FOLLOWUP_ADMIN_DELAY, FOLLOWUP_ASKED,
                   FOLLOWUP_AUTO_CLOSED, TicketFollowup, UserStore)

from bot import reminder_marks
from bot.callback_prefixes import (FOLLOWUP_ANSWER, RESOLVE, TK_FIX, TK_OPEN,
                                   TK_REPLY)
from bot.hub import keyboard_callbacks
from bot.resolve_flow import close_as_reporter, reporter_identity
from bot.shared import (ISSUE_TYPES, end_action, mark_followup, record_btn,
                        reporter_close_button, truncate_message,
                        try_begin_action)
from bot.webhook_handlers import admin_seerr_ids, issue_party_ids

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


def _admin_reminder_text(row: TicketFollowup, issue, age: timedelta) -> str:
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


async def _claim_reminder(store: UserStore, row: TicketFollowup,
                          now: datetime, *, at_close_age: bool) -> bool:
    """Claim the step (and the delay step too at the close age, so a Ticket
    that is past both gets one reminder, not two). False when it was already
    claimed."""
    stamp = db_time(now)
    if at_close_age:
        await store.claim_ticket_followup_step(
            row.ticket_id, FOLLOWUP_ADMIN_DELAY, stamp)
        return await store.claim_ticket_followup_step(
            row.ticket_id, FOLLOWUP_ADMIN_CLOSE, stamp)
    return await store.claim_ticket_followup_step(
        row.ticket_id, FOLLOWUP_ADMIN_DELAY, stamp)


async def _remind_admin(app, row: TicketFollowup, issue, age: timedelta,
                        admin_id: int) -> None:
    """The Admin's reminder DM; the step is already claimed."""
    try:
        sent = await app.bot.send_message(
            chat_id=admin_id, text=_admin_reminder_text(row, issue, age),
            parse_mode="HTML", disable_web_page_preview=True,
            reply_markup=reminder_markup(row.ticket_id))
        record_btn(app, admin_id, sent)
    except Exception:
        logger.exception("ticket #%d reminder DM failed (not retried)",
                         row.ticket_id)


def reporter_reminder_text(template: Optional[str], label: str, *,
                           for_html: bool) -> str:
    """The Admin's reminder text for the Reporter: the default when the
    template is empty, `{title}` replaced by the Ticket's title (`your Ticket`
    when the row has no label). Only that exact token is replaced, everywhere
    it appears, in one pass, so other braces stay as written and the title is
    never read as a placeholder. `for_html` escapes the whole result once, for
    an HTML Telegram DM; the Seerr comment takes it as is."""
    text = reminder_text_or_default(template)
    out = text.replace("{title}", _plain_title(label))
    return html.escape(out, quote=False) if for_html else out


async def _remind_reporter(app, store: UserStore, row: TicketFollowup,
                           template: str) -> None:
    """The Reporter's reminder; the step is already claimed. A comment on the
    Ticket as the Admin, marked first with its text so the comment webhook
    does not announce it (the mark stays when the post fails: a timed out post
    may still have been saved), then the DM to the Reporter's own chat (not
    for an unlinked Reporter). Each failure is logged and does not stop the
    other."""
    comment = reporter_reminder_text(template, row.label, for_html=False)
    reminder_marks.mark(app.bot_data, row.ticket_id, comment)
    try:
        await app.bot_data["seerr"].add_issue_comment(
            row.ticket_id, comment, as_plex_token=None)
    except Exception:
        logger.exception("ticket #%d reminder comment failed (not retried)",
                         row.ticket_id)
    try:
        if await store.get(row.user_id) is None:
            return
        sent = await app.bot.send_message(
            chat_id=row.user_id, parse_mode="HTML",
            disable_web_page_preview=True,
            text=truncate_message(reporter_reminder_text(
                template, row.label, for_html=True)),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "💬 Reply", callback_data=f"{TK_REPLY}:{row.ticket_id}"),
                reporter_close_button(row.ticket_id),
                InlineKeyboardButton(
                    "📜 History", callback_data=f"{TK_OPEN}:{row.ticket_id}"),
            ]]))
        record_btn(app, row.user_id, sent)
    except Exception:
        logger.exception("ticket #%d reminder DM failed (not retried)",
                         row.ticket_id)


async def _admin_commented_last(app, store: UserStore, issue,
                                admin_id: int) -> bool:
    """True when the Ticket's newest comment (the report counts) is by the
    Admin's Seerr account and the Ticket is someone else's. False for
    anything else, including when the last commenter or the Reporter can't be
    told, or no Seerr account of the Admin's is known (a linked account still
    counts when the key lookup fails): then the Admin is reminded and no
    comment is posted on a guess."""
    reporter, last = issue_party_ids(issue)
    if last is None or reporter is None:
        return False
    try:
        admin_ids = await admin_seerr_ids(app, await store.get(admin_id))
    except Exception:
        logger.warning("couldn't tell the Admin's Seerr accounts",
                       exc_info=True)
        return False
    return last in admin_ids and reporter not in admin_ids


def _asked_markup(ticket_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Yes, close it",
                             callback_data=f"{FOLLOWUP_ANSWER}:{ticket_id}:yes"),
        InlineKeyboardButton("🔧 Still broken",
                             callback_data=f"{FOLLOWUP_ANSWER}:{ticket_id}:no"),
    ]])


def _plain_title(label: str) -> str:
    return label or "your Ticket"


def _title(row: TicketFollowup) -> str:
    return html.escape(_plain_title(row.label))


async def _ask_reporter(app, store: UserStore, row: TicketFollowup,
                        now: datetime) -> None:
    """The question goes to the Reporter's private chat, never the chat the
    Ticket was filed in. It is claimed before the send. A send that
    definitely did not go out (a flood wait, a dropped connection) gives the
    claim back, so the next run asks again. A refused send (the Reporter
    blocked the bot) is not retried and ends the follow-up for the Ticket, so
    it is never auto-closed for silence. A timed-out or unknown failure may
    or may not have arrived: it is not sent again, and the follow-up ends
    the same way. The Yes and Still broken buttons of a question that did
    arrive still work after that mark."""
    if not await store.claim_ticket_followup_step(
            row.ticket_id, FOLLOWUP_ASKED, db_time(now)):
        return
    try:
        sent = await app.bot.send_message(
            chat_id=row.user_id, parse_mode="HTML",
            text=truncate_message(
                f"Is <b>{_title(row)}</b> working now?\n"
                f"Ticket #{row.ticket_id}"),
            reply_markup=_asked_markup(row.ticket_id))
    except (telegram.error.Forbidden, telegram.error.BadRequest):
        logger.warning("ticket #%d follow-up question refused by Telegram; "
                       "not retried, not auto-closed", row.ticket_id,
                       exc_info=True)
        await mark_followup(app.bot_data, row.ticket_id)
        return
    except telegram.error.TimedOut:
        logger.warning("ticket #%d follow-up question not confirmed (it may "
                       "have gone out); not sent again, not auto-closed",
                       row.ticket_id)
        await mark_followup(app.bot_data, row.ticket_id)
        return
    except (telegram.error.RetryAfter, telegram.error.NetworkError):
        logger.warning("ticket #%d follow-up question not sent; will retry",
                       row.ticket_id, exc_info=True)
        await store.release_ticket_followup_step(row.ticket_id, FOLLOWUP_ASKED)
        return
    except Exception:
        logger.exception("ticket #%d follow-up question failed (not retried); "
                         "not auto-closed)", row.ticket_id)
        await mark_followup(app.bot_data, row.ticket_id)
        return
    record_btn(app, row.user_id, sent)


async def _auto_close(app, store: UserStore, row: TicketFollowup,
                      now: datetime, days: int) -> None:
    """Close the Ticket in Seerr as the Admin with a note, then tell the
    Reporter once. The step is claimed first (so the resolved webhook's own
    message to the Reporter is skipped) and given back when the close fails,
    so the next run tries again."""
    fresh = await store.get_ticket_followup(row.ticket_id)
    if fresh is None or fresh.answered or fresh.closed:
        return
    if not await store.claim_ticket_followup_step(
            row.ticket_id, FOLLOWUP_AUTO_CLOSED, db_time(now)):
        return
    seerr = app.bot_data["seerr"]
    try:
        try:
            await seerr.add_issue_comment(
                row.ticket_id,
                f"{AUTO_CLOSE_NOTE_PREFIX} from the reporter after {days} "
                f"days.", as_plex_token=None)
        except Exception:
            logger.exception("ticket #%d: couldn't add the no-reply note",
                             row.ticket_id)
        await seerr.resolve_issue(row.ticket_id, as_plex_token=None)
    except Exception:
        logger.exception("ticket #%d: auto-close failed; will retry",
                         row.ticket_id)
        await store.release_ticket_followup_step(
            row.ticket_id, FOLLOWUP_AUTO_CLOSED)
        return
    await store.mark_ticket_followup_closed(row.ticket_id)
    again = ("If it's still not working, open a new ticket from /tickets."
             if row.user_id == app.bot_data.get("admin_id")
             else "If it's still not working, report it again with /issue.")
    try:
        await app.bot.send_message(
            chat_id=row.user_id, parse_mode="HTML",
            text=truncate_message(
                f"🔒 I closed ticket #{row.ticket_id} ({_title(row)}) "
                f"because I didn't hear back after {days} days.\n{again}"))
    except Exception:
        logger.exception("ticket #%d: auto-close notice failed (not retried)",
                         row.ticket_id)


async def _followup_after_autofix(app, store: UserStore, row: TicketFollowup,
                                  now: datetime) -> None:
    """Ask the Reporter once the Auto-fix has ended and the Follow-up delay
    has passed; close the Ticket when they have not answered by the
    Auto-close age (and have had at least the gap between the two ages to
    answer the question)."""
    if row.answered or row.auto_closed_at is not None:
        return
    settings = app.bot_data["settings_store"].settings
    delay = timedelta(days=settings.followup_delay_days)
    close_age = timedelta(days=settings.autoclose_days)
    age = now - parse_db_time(row.filed_at)
    if age < delay:
        return
    closing = row.asked_at is not None
    if closing and not (age >= close_age and
                        now - parse_db_time(row.asked_at) >= close_age - delay):
        return
    # The Ticket's Auto-fix, or the bot's own retry after it, or its
    # subtitle search, still runs.
    if any(f.ticket_id == row.ticket_id
           for f in await store.list_pending_autofixes()):
        return
    if any(f.ticket_id == row.ticket_id
           for f in await store.list_pending_subtitle_searches()):
        return
    seerr = app.bot_data.get("seerr")
    if seerr is None:
        return
    try:
        issue = await seerr.get_issue(row.ticket_id)
    except NotFoundAPIError:
        await store.mark_ticket_followup_closed(row.ticket_id)
        return
    except Exception:
        logger.exception("ticket #%d follow-up: couldn't read it from Seerr",
                         row.ticket_id)
        return
    if issue.status == ISSUE_STATUS_RESOLVED:
        await store.mark_ticket_followup_closed(row.ticket_id)
        return
    if closing:
        await _auto_close(app, store, row, now, settings.autoclose_days)
    else:
        await _ask_reporter(app, store, row, now)


async def followup_answer(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """The Reporter's tap on "Is it working now?": Yes closes the Ticket the
    way the completion message's Yes does; Still broken tells the Admin (not
    when the Reporter is the Admin) and offers the add-a-comment step."""
    q = update.callback_query
    try:
        _, ticket_id_s, choice = q.data.split(":")
        ticket_id = int(ticket_id_s)
    except (ValueError, AttributeError):
        await q.answer()
        return
    # Only a tap on a message that really offers this button counts: the
    # button gate lets this prefix through on old messages.
    if (choice not in ("yes", "no")
            or q.data not in keyboard_callbacks(q.message)):
        await q.answer()
        return
    store: UserStore = ctx.bot_data["store"]
    row = await store.get_ticket_followup(ticket_id)
    if row is None or row.user_id != update.effective_user.id:
        await q.answer()
        return
    await q.answer()
    if choice == "yes":
        identity = await reporter_identity(q, ctx, row.user_id)
        if identity is not None:
            await close_as_reporter(update, ctx, ticket_id, identity[1])
        return
    key = f"followup:{ticket_id}"
    if not try_begin_action(ctx, key):
        return
    try:
        await mark_followup(ctx.bot_data, ticket_id)
        admin_id = ctx.bot_data.get("admin_id")
        is_admin = row.user_id == admin_id
        if not is_admin and admin_id:
            await _tell_admin_still_broken(ctx, row, admin_id)
        edited = await q.edit_message_text(
            "Sorry it's still broken. Want to add a "
            + ("note to the ticket?" if is_admin
               else "comment for the admin to follow up?"),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "💬 Add a comment",
                    callback_data=f"{RESOLVE}:{ticket_id}:no"),
                InlineKeyboardButton(
                    "🙅 No, leave it",
                    callback_data=f"{RESOLVE}:{ticket_id}:skip"),
            ]]))
        record_btn(ctx.application, row.user_id, edited)
    finally:
        end_action(ctx, key)


async def _tell_admin_still_broken(ctx, row: TicketFollowup,
                                   admin_id: int) -> None:
    """The Admin's DM: the Ticket line, its description, and the buttons for
    the Ticket detail and the Fix menu. A failure is logged; the Reporter
    still gets the comment offer."""
    try:
        issue = await ctx.bot_data["seerr"].get_issue(row.ticket_id)
        emoji, name = ISSUE_TYPES.get(issue.issue_type, ISSUE_TYPES[4])
        desc = (issue.description or "").strip() or "(no description)"
        if len(desc) > _DESCRIPTION_MAX:
            desc = desc[:_DESCRIPTION_MAX].rstrip() + "..."
        sent = await ctx.bot.send_message(
            chat_id=admin_id, parse_mode="HTML",
            disable_web_page_preview=True,
            text=truncate_message("\n".join([
                f"🔧 Still broken: ticket <b>#{row.ticket_id}</b>",
                "",
                html.escape(row.label) if row.label else "(unknown title)",
                f"<b>Issue type:</b> {emoji} {name}",
                "",
                "<b>Description:</b>",
                f"<i>\"{html.escape(desc)}\"</i>",
            ])),
            reply_markup=reminder_markup(row.ticket_id))
        record_btn(ctx.application, admin_id, sent)
    except Exception:
        logger.exception("ticket #%d: couldn't tell the Admin it is still "
                         "broken", row.ticket_id)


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
    if not await _claim_reminder(store, row, now, at_close_age=at_close):
        return
    if await _admin_commented_last(app, store, issue, admin_id):
        await _remind_reporter(app, store, row,
                               settings.followup_reminder_text)
    else:
        await _remind_admin(app, row, issue, age, admin_id)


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
