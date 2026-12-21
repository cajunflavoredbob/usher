"""Post-autofix resolve follow-up conversation: ask if it fixed the Ticket's problem,
optionally add a comment, optionally close the ticket."""
from __future__ import annotations

import logging
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

from http_util import user_friendly_message
from seerr import ISSUE_STATUS_RESOLVED, PlexTokenInvalidError, SeerrClient

from bot.ask_admin import (DEFAULT_ASK_LABEL, SUBTITLE_ASK_LABEL,
                           ask_admin_button, is_subtitle_ticket)
from bot.callback_prefixes import RESOLVE
from bot.hub import ticket_end_markup
from bot.ticket_reporter import read_ticket_reporter
from bot.reminder_marks import COMMENT, RESOLVE, own_action
from bot.shared import (
    REPLACED_PROMPT_TEXT,
    DECRYPT_FAILED_MSG,
    reply_after_write,
    AWAIT_COMMENT,
    RELINK_RESUME_EXECUTORS,
    end_action,
    filed_by_link,
    mark_followup,
    record_btn,
    reporter_close_data,
    prompt_plex_relink,
    token_for,
    try_begin_action,
    user_in_conversation,
    timeout_is_live,
)
from const import RESOLVE_FLOW_TIMEOUT_S

logger = logging.getLogger("usher")

# The chat the "add a comment" prompt was sent in. user_data is per user
# while the conversation is per chat, so a newer prompt in another chat
# overwrites awaiting_comment_for; only that chat's text, /cancel or timeout
# may use or clear it.
_COMMENT_CHAT_KEY = "awaiting_comment_chat"
# The chats whose prompt a newer one in another chat took over. Kept apart
# from the marker, which the newer prompt clears when it ends: the older chat
# still gets REPLACED_PROMPT_TEXT then. A prompt sent in a chat takes it off.
_REPLACED_CHATS_KEY = "awaiting_comment_replaced"
# Set only when the Admin is adding a note to a Ticket they did not file, or
# when whose Ticket it is can't be told. Absent for a Reporter and for the
# Admin's own Ticket.
_NOTE_FOR_KEY = "awaiting_comment_note_for"
# The keyboard the tapped message carried, put back by /cancel.
_PROMPT_KB_KEY = "awaiting_comment_kb"
# The Ticket whose follow-up this prompt's tap marked answered (it was not
# before), so /cancel can take the mark back.
_MARKED_KEY = "awaiting_comment_marked"
# Shown on a prompt whose Reporter read ended after a newer prompt, /cancel or
# a timeout took its markers.
_PROMPT_CLOSED_TEXT = "That reply prompt is no longer open."


def _owns_comment_prompt(ctx, update) -> bool:
    """True when the comment prompt was sent in this update's chat (or the
    update names no chat, as a bare timeout may)."""
    chat = getattr(update, "effective_chat", None)
    return chat is None or ctx.user_data.get(_COMMENT_CHAT_KEY) == chat.id


def _clear_comment_prompt(ctx, update) -> None:
    """Drop the comment prompt's markers, unless a newer prompt in another
    chat owns them now."""
    if _owns_comment_prompt(ctx, update):
        ctx.user_data.pop("awaiting_comment_for", None)
        ctx.user_data.pop(_COMMENT_CHAT_KEY, None)
        ctx.user_data.pop(_NOTE_FOR_KEY, None)
        ctx.user_data.pop(_PROMPT_KB_KEY, None)
        ctx.user_data.pop(_MARKED_KEY, None)


async def _resolve_timeout(update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Conversation_timeout handler. Clears awaiting_comment_for so an
    abandoned 'add a comment' prompt can't swallow a later unrelated DM
    as a comment on a long-stale Ticket, and tells the user (the prompt
    solicited text, so silence would lose their later message). A
    conversation whose prompt a newer one in another chat took over ends
    quietly and leaves it."""
    if not timeout_is_live(ctx, update, "resolve"):
        return ConversationHandler.END
    if not _owns_comment_prompt(ctx, update):
        return ConversationHandler.END
    awaiting = ctx.user_data.get("awaiting_comment_for")
    _clear_comment_prompt(ctx, update)
    try:
        if (awaiting and update is not None
                and update.effective_chat is not None):
            await ctx.bot.send_message(
                chat_id=update.effective_chat.id,
                text="⏱️ Timed out waiting for your comment. Reopen the ticket "
                     "from /tickets to add one.",
            )
    except Exception as exc:
        logger.debug("resolve-timeout notice failed (non-fatal)", exc_info=exc)
    return ConversationHandler.END


async def _resolve_expect_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    await update.effective_message.reply_text(
        "I can only read text here: type your comment, or /cancel to stop.")
    return AWAIT_COMMENT


def _resolve_conversation() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(resolve_start, pattern=fr"^{RESOLVE}:")],
        states={
            AWAIT_COMMENT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, resolve_comment),
                MessageHandler(~filters.COMMAND, _resolve_expect_text),
            ],
            # TypeHandler, not MessageHandler(filters.ALL): PTB's message filters
            # reject callback-query updates, so a MessageHandler TIMEOUT
            # never fires when the flow was abandoned at a button step.
            ConversationHandler.TIMEOUT: [TypeHandler(Update, _resolve_timeout)],
        },
        fallbacks=[CommandHandler("cancel", resolve_cancel)],
        per_user=True,
        per_chat=True,
        allow_reentry=True,
        name="resolve",
        persistent=False,
        conversation_timeout=RESOLVE_FLOW_TIMEOUT_S,
    )


async def is_followup_reporter(ctx, ticket_id: int, user_id: int) -> bool:
    """True when `user_id` is the Reporter on the Ticket's follow-up record,
    the identity `followup_answer` checks. False with no record or on a read
    failure."""
    try:
        row = await ctx.bot_data["store"].get_ticket_followup(ticket_id)
    except Exception:
        logger.exception("couldn't read ticket #%d's follow-up record",
                         ticket_id)
        return False
    return row is not None and row.user_id == user_id


async def mark_followup_for(ctx, ticket_id: int, user_id: int) -> None:
    """Mark the follow-up record answered when `user_id` is its Reporter; an
    Admin's tap on the Reporter's Ticket leaves it alone."""
    if await is_followup_reporter(ctx, ticket_id, user_id):
        await mark_followup(ctx.bot_data, ticket_id)


async def reporter_identity(q, ctx, user_id: int):
    """(is_admin, token) for a Reporter acting on a Ticket, or None after
    telling them (on `q`'s message) why they cannot. Same identity gate as
    tickets.py: an unlinked (or decrypt-failed) non-admin must never fall
    through to the admin API key. For admin, token stays None on purpose
    (admin-key attribution)."""
    is_admin, token, decrypt_failed = await token_for(ctx, user_id)
    if not is_admin and decrypt_failed:
        await q.edit_message_text(DECRYPT_FAILED_MSG)
        return None
    if not is_admin and token is None:
        await q.edit_message_text("DM me /link first so I can act on tickets as you.")
        return None
    return is_admin, token


async def close_as_reporter(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                            ticket_id: int, token: Optional[str],
                            is_admin: bool = False,
                            retry: Optional[str] = None) -> None:
    """Close the Ticket on behalf of the Reporter who tapped "Yes, close it"
    (the completion message's button, or the follow-up's) and mark its
    follow-up record answered and closed. For an Admin (`is_admin`) the
    Ticket is read first: on a Ticket that is someone else's, or whose it
    is can't be told, the confirmation does not thank them. With `retry` (the
    Reporter's Close), a failed close offers Try again and the Ticket card."""
    q = update.callback_query
    # Double-tap guard + immediate working state, mirroring
    # tk_close_direct: with concurrent_updates a second tap raced the
    # first (the keyboard stayed live until the post-call edit) and
    # could re-resolve an already-resolved Ticket.
    if not try_begin_action(ctx, f"close:{ticket_id}"):
        # q was already answered by the caller; just drop the duplicate tap.
        return
    try:
        await q.edit_message_text(f"⏳ Closing ticket #{ticket_id}...")
        reporter = (await read_ticket_reporter(ctx, ticket_id)
                    if is_admin else None)
        as_fixer = reporter is not None and reporter.as_fixer
        seerr: SeerrClient = ctx.bot_data["seerr"]
        try:
            with own_action(ctx.bot_data, RESOLVE, ticket_id,
                            update.effective_user.id):
                await seerr.resolve_issue(ticket_id, as_plex_token=token)
        except PlexTokenInvalidError:
            await prompt_plex_relink(update, ctx, resume_kind="resolve_close",
                                     resume_payload={"ticket_id": ticket_id})
            return
        except Exception as exc:
            logger.exception("resolve_issue failed")
            await q.edit_message_text(
                f"Couldn't close ticket #{ticket_id}. {user_friendly_message(exc)}",
                reply_markup=(ticket_end_markup(ticket_id, retry)
                              if retry is not None else None))
            return
        await mark_followup_for(ctx, ticket_id, update.effective_user.id)
        await mark_followup(ctx.bot_data, ticket_id, closed=True)
        await q.edit_message_text(
            f"✅ Ticket #{ticket_id} closed." + ("" if as_fixer else " Thanks!"))
    finally:
        end_action(ctx, f"close:{ticket_id}")


async def tk_reporter_close(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """The Reporter's Close of their own Ticket: `tkrc:<id>` asks to confirm,
    `:yes` closes it, `:no` leaves it open. Every tap, the confirm's too,
    checks the tapper's own Link against the Ticket's creator, read now: the
    callback data names only the Ticket. The Admin has their own Close and is
    sent there. An already closed Ticket is told so and nothing is closed."""
    q = update.callback_query
    await q.answer()
    parts = q.data.split(":")
    try:
        ticket_id = int(parts[1])
    except (ValueError, IndexError):
        return
    step = parts[2] if len(parts) > 2 else None
    user_id = update.effective_user.id
    if user_id == ctx.bot_data.get("admin_id"):
        await q.edit_message_text(
            f"Close ticket #{ticket_id} with the Close button on the Ticket "
            "in /tickets.")
        return
    identity = await reporter_identity(q, ctx, user_id)
    if identity is None:
        return
    token = identity[1]
    link = await ctx.bot_data["store"].get(user_id)
    try:
        issue = await ctx.bot_data["seerr"].get_issue(ticket_id)
    except Exception as exc:
        logger.exception("couldn't read ticket #%d to close it", ticket_id)
        await q.edit_message_text(
            f"Couldn't check ticket #{ticket_id}. {user_friendly_message(exc)}",
            reply_markup=ticket_end_markup(ticket_id, q.data))
        return
    if not filed_by_link(link, issue):
        await q.edit_message_text(
            f"Only the person who filed ticket #{ticket_id} can close it here.")
        return
    if issue.status == ISSUE_STATUS_RESOLVED:
        await mark_followup(ctx.bot_data, ticket_id, closed=True)
        await q.edit_message_text(f"Ticket #{ticket_id} is already closed.",
                                  reply_markup=ticket_end_markup(ticket_id))
        return
    if step == "yes":
        await close_as_reporter(update, ctx, ticket_id, token,
                                retry=reporter_close_data(ticket_id, "yes"))
    elif step == "no":
        await q.edit_message_text(
            f"OK, ticket #{ticket_id} stays open.",
            reply_markup=ticket_end_markup(ticket_id))
    else:
        await q.edit_message_text(
            f"Close ticket #{ticket_id}?",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "✅ Yes, close it",
                    callback_data=reporter_close_data(ticket_id, "yes")),
                InlineKeyboardButton(
                    "↩️ Keep it open",
                    callback_data=reporter_close_data(ticket_id, "no")),
            ]]))


async def _mark_answered_at_tap(ctx, ticket_id: int, user_id: int) -> bool:
    """Mark the follow-up answered for its Reporter; True when this call set
    the mark (it was not set before)."""
    try:
        row = await ctx.bot_data["store"].get_ticket_followup(ticket_id)
    except Exception:
        logger.exception("couldn't read ticket #%d's follow-up record",
                         ticket_id)
        return False
    if row is None or row.user_id != user_id or getattr(row, "answered", False):
        return False
    await mark_followup_for(ctx, ticket_id, user_id)
    return True


async def resolve_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    try:
        _, ticket_id_s, choice = q.data.split(":")
        ticket_id = int(ticket_id_s)
    except (ValueError, AttributeError):
        await q.edit_message_text(
            "Couldn't parse selection. Manage the ticket with /tickets.")
        return ConversationHandler.END
    if choice == "skip":
        user_id = update.effective_user.id
        # Touches nothing in Seerr, so the Reporter and the Admin need no
        # link; anyone else passes the same identity gate as the other taps
        # and does not mark the record answered.
        if (user_id != ctx.bot_data.get("admin_id")
                and not await is_followup_reporter(ctx, ticket_id, user_id)
                and await reporter_identity(q, ctx, user_id) is None):
            return ConversationHandler.END
        await mark_followup_for(ctx, ticket_id, user_id)
        await q.edit_message_text("OK, leaving the ticket open.")
        return ConversationHandler.END
    identity = await reporter_identity(q, ctx, update.effective_user.id)
    if identity is None:
        return ConversationHandler.END
    is_admin, token = identity
    # An Admin on a Ticket they did not file, or when whose Ticket it is
    # can't be told, is the fixer, not the Reporter. The Ticket is read at
    # the tap, so a button sent before an upgrade gets the same words.
    if choice == "yes":
        await close_as_reporter(update, ctx, ticket_id, token, is_admin)
        return ConversationHandler.END
    # "no" -> ask for comment. Refuse while another text-awaiting flow is
    # active: both conversations would await the next message
    # and the new-Ticket flow, registered first, would swallow this comment as
    # its description. Reply in a NEW message so the buttons stay usable.
    if user_in_conversation(ctx, update, "issue", "ticket_reply", "request", "invite",
                            "broadcast"):
        await q.message.reply_text(
            "You're in the middle of another flow (like /issue or /request). Finish or "
            "/cancel it first, then tap the button again."
        )
        return ConversationHandler.END
    # Copy differs by audience: telling the admin "admin will see it" reads
    # wrong when they ARE the admin.
    replaced = ctx.user_data.setdefault(_REPLACED_CHATS_KEY, set())
    previous = ctx.user_data.get(_COMMENT_CHAT_KEY)
    if previous is not None and previous != update.effective_chat.id:
        replaced.add(previous)
    replaced.discard(update.effective_chat.id)
    chat_id = update.effective_chat.id
    ctx.user_data["awaiting_comment_for"] = ticket_id
    ctx.user_data[_COMMENT_CHAT_KEY] = chat_id
    ctx.user_data.pop(_NOTE_FOR_KEY, None)
    # The buttons the prompt replaces, for /cancel to give back.
    ctx.user_data[_PROMPT_KB_KEY] = getattr(q.message, "reply_markup", None)
    # Still broken: mark the follow-up answered now (the Reporter's own tap
    # only). /cancel takes back a mark this tap made; a timeout keeps it.
    user_id = update.effective_user.id
    if await _mark_answered_at_tap(ctx, ticket_id, user_id):
        ctx.user_data[_MARKED_KEY] = ticket_id
    elif ctx.user_data.get(_MARKED_KEY) != ticket_id:
        ctx.user_data.pop(_MARKED_KEY, None)
    if not is_admin:
        await q.edit_message_text(
            "Sorry it's still broken. What's still wrong? "
            "(Send a brief message; admin will see it on the ticket.)"
        )
        return AWAIT_COMMENT
    # The Admin's words depend on whose Ticket it is. The markers are set
    # above, so a newer tap or /cancel during the read wins: the prompt is
    # painted only if the markers are still this tap's afterwards.
    await q.edit_message_text(f"⏳ Checking ticket #{ticket_id}...")
    reporter = await read_ticket_reporter(ctx, ticket_id)
    if (ctx.user_data.get("awaiting_comment_for") != ticket_id
            or ctx.user_data.get(_COMMENT_CHAT_KEY) != chat_id):
        await q.edit_message_text(_PROMPT_CLOSED_TEXT)
        # A newer prompt in this chat still awaits its text.
        return (AWAIT_COMMENT if ctx.user_data.get(_COMMENT_CHAT_KEY) == chat_id
                else ConversationHandler.END)
    if reporter.as_fixer:
        ctx.user_data[_NOTE_FOR_KEY] = True
        await q.edit_message_text(
            f"What should {reporter.name} see on Ticket #{ticket_id}? "
            "(Send a brief message; I'll add it as a comment.)"
        )
    else:
        await q.edit_message_text(
            "Sorry it's still broken. What's still wrong? "
            "(Send a brief message; I'll add it to the ticket.)"
        )
    return AWAIT_COMMENT


async def _reply_comment_added(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                               ticket_id: int, is_admin: bool,
                               as_fixer: bool = False) -> None:
    """The "Added your comment" confirmation. A non-Admin also gets "Ask the
    Admin to try a different release" ("Ask the Admin" on a subtitle
    Ticket); the Admin follows up on their own. An Admin adding a note to a
    Ticket that is someone else's, or whose it is can't be told
    (`as_fixer`), gets "Note added"."""
    followup = "" if is_admin else " Admin will follow up."
    label = None
    if not is_admin and await is_subtitle_ticket(ctx, ticket_id):
        label = SUBTITLE_ASK_LABEL
    # The comment is posted: a failed reply is logged, never "run it again".
    sent = await reply_after_write(
        update,
        (f"💬 Note added to ticket #{ticket_id}." if as_fixer else
         f"💬 Added your comment to ticket #{ticket_id}.{followup}"),
        reply_markup=(None if is_admin else
                      InlineKeyboardMarkup([[ask_admin_button(
                          ticket_id, label or DEFAULT_ASK_LABEL)]])),
    )
    if not is_admin and sent is not None:
        record_btn(ctx.application, update.effective_user.id, sent)


async def resolve_comment(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if not _owns_comment_prompt(ctx, update):
        # A newer prompt in another chat owns the marker, or did and has
        # ended: this chat's text is not a comment on anything. Say so
        # rather than drop it.
        replaced = ctx.user_data.get(_REPLACED_CHATS_KEY) or set()
        if (update.effective_chat.id in replaced
                or ctx.user_data.get(_COMMENT_CHAT_KEY) is not None):
            await update.effective_message.reply_text(REPLACED_PROMPT_TEXT)
        return ConversationHandler.END
    ticket_id = ctx.user_data.get("awaiting_comment_for")
    if not ticket_id:
        return ConversationHandler.END
    # Taken now: the post below is awaited, and a /cancel or a newer prompt
    # may clear the marker meanwhile.
    note_as_fixer = _NOTE_FOR_KEY in ctx.user_data
    comment = update.effective_message.text.strip()
    if not comment:
        await update.effective_message.reply_text("Empty message. Send a few words or /cancel.")
        return AWAIT_COMMENT
    seerr: SeerrClient = ctx.bot_data["seerr"]
    # Re-check identity at submit time: the link can vanish (/unlink, key
    # rotation) between the prompt and the reply, and the admin-key fallback
    # would misattribute the comment.
    is_admin, token, decrypt_failed = await token_for(ctx, update.effective_user.id)
    if not is_admin and (decrypt_failed or token is None):
        await update.effective_message.reply_text(
            "Your Plex link is gone or can't be decrypted. Run /link to reconnect, "
            "then add the comment from /tickets."
        )
        _clear_comment_prompt(ctx, update)
        return ConversationHandler.END
    try:
        with own_action(ctx.bot_data, COMMENT, ticket_id,
                        update.effective_user.id, text=comment):
            await seerr.add_issue_comment(ticket_id, comment, as_plex_token=token)
    except PlexTokenInvalidError:
        # Carry the typed comment so the resume posts what they already wrote.
        await prompt_plex_relink(update, ctx, resume_kind="resolve_comment",
                                 resume_payload={"ticket_id": ticket_id,
                                                 "comment": comment})
        _clear_comment_prompt(ctx, update)
        return ConversationHandler.END
    except Exception as exc:
        logger.exception("add_issue_comment failed")
        await update.effective_message.reply_text(f"Couldn't add comment. {user_friendly_message(exc)}")
        _clear_comment_prompt(ctx, update)
        return ConversationHandler.END
    await mark_followup_for(ctx, ticket_id, update.effective_user.id)
    await _reply_comment_added(update, ctx, ticket_id, is_admin,
                               is_admin and note_as_fixer)
    _clear_comment_prompt(ctx, update)
    return ConversationHandler.END


async def _resume_resolve_close(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                                payload: dict) -> None:
    """Relink-resume executor: close the Ticket the revoked token blocked.
    The fresh token comes from the just-stored link, never the payload."""
    ticket_id = payload["ticket_id"]
    is_admin, token, _ = await token_for(ctx, update.effective_user.id)
    if not is_admin and token is None:
        return  # can't happen right after a successful link; guard anyway
    seerr: SeerrClient = ctx.bot_data["seerr"]
    try:
        with own_action(ctx.bot_data, RESOLVE, ticket_id,
                        update.effective_user.id):
            await seerr.resolve_issue(ticket_id, as_plex_token=token)
    except Exception as exc:
        logger.exception("resumed resolve_issue failed for #%d", ticket_id)
        await update.effective_message.reply_text(
            f"Couldn't close ticket #{ticket_id}. {user_friendly_message(exc)}")
        return
    await mark_followup_for(ctx, ticket_id, update.effective_user.id)
    await mark_followup(ctx.bot_data, ticket_id, closed=True)
    await update.effective_message.reply_text(f"✅ Ticket #{ticket_id} closed. Thanks!")


async def _resume_resolve_comment(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                                  payload: dict) -> None:
    """Relink-resume executor: post the comment the user had already typed."""
    ticket_id = payload["ticket_id"]
    comment = payload["comment"]
    is_admin, token, _ = await token_for(ctx, update.effective_user.id)
    if not is_admin and token is None:
        return
    seerr: SeerrClient = ctx.bot_data["seerr"]
    try:
        with own_action(ctx.bot_data, COMMENT, ticket_id,
                        update.effective_user.id, text=comment):
            await seerr.add_issue_comment(ticket_id, comment, as_plex_token=token)
    except Exception as exc:
        logger.exception("resumed add_issue_comment failed for #%d", ticket_id)
        await update.effective_message.reply_text(
            f"Couldn't add comment. {user_friendly_message(exc)}")
        return
    await mark_followup_for(ctx, ticket_id, update.effective_user.id)
    await _reply_comment_added(update, ctx, ticket_id, is_admin)


RELINK_RESUME_EXECUTORS["resolve_close"] = _resume_resolve_close
RELINK_RESUME_EXECUTORS["resolve_comment"] = _resume_resolve_comment


async def resolve_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    # A prompt this chat owns gives its buttons back, so a mistaken "add a
    # comment" does not lose Yes, close it.
    owns = _owns_comment_prompt(ctx, update)
    keyboard = ctx.user_data.get(_PROMPT_KB_KEY) if owns else None
    marked = ctx.user_data.get(_MARKED_KEY) if owns else None
    _clear_comment_prompt(ctx, update)
    if marked is not None:
        try:
            await ctx.bot_data["store"].clear_ticket_followup_answered(marked)
        except Exception:
            logger.exception("couldn't take back ticket #%d's answered mark",
                             marked)
    sent = await update.effective_message.reply_text(
        "Cancelled.", reply_markup=keyboard)
    if keyboard is not None:
        record_btn(ctx.application, update.effective_user.id, sent)
    return ConversationHandler.END


