"""Admin Broadcast: the Admin types a message in the Admin Hub, sees a preview
and sends it to every Linked user except the Admin. See the Broadcast entry in
GLOSSARY.md.

The text goes out as plain text under a "From the Admin" header, so markup in
it arrives literally. The What's new message (bot.whats_new) runs the same job
with the stored kind WHATS_NEW_KIND: its text is HTML-escaped, so it goes out
as HTML under a "What's new" header, and its report says so (`_KINDS` holds
the three differences). The kind is read from the store, so a resume after a
restart keeps it.

Sending is a job (`run_broadcast`): it walks the broadcast's recipient rows
in the store, one message every BROADCAST_SEND_INTERVAL_S, and marks each as
sent or failed as it goes, so a restart resumes (`resume_broadcasts`) without
repeating anyone (a kill between one send and its mark can repeat that one
DM). A user who blocked the bot counts as failed. The preview message is
edited into the report, with the Admin Hub's back button."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.error import RetryAfter, TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, ConversationHandler, MessageHandler,
                          TypeHandler, filters)

from store import BROADCAST_KIND, WHATS_NEW_KIND, UserStore

from bot.admin_hub import ADMIN_HUB, refuse_outside_admin_dm
from bot.callback_prefixes import (BROADCAST_CANCEL, BROADCAST_SEND,
                                   BROADCAST_START)
from bot.hub import end_markup, set_hub_origin
from bot.shared import (BC_CONFIRM, BC_TEXT, edit_or_send,
                        force_end_flow_conversations, record_btn,
                        timeout_is_live)
from const import (BROADCAST_FLOW_TIMEOUT_S, BROADCAST_MAX_CHARS,
                   BROADCAST_SEND_INTERVAL_S)

logger = logging.getLogger("usher")

HEADER = "📣 From the Admin"
WHATS_NEW_HEADER = "🆕 What's new"
_TEXT_KEY = "bc_text"
_VER_KEY = "bc_ver"
_SENT_VER_KEY = "bc_sent_ver"  # the preview whose Send was taken
_SENDING_KEY = "bc_sending"  # a Send handler is running (typed /cancel check)
_BC_KEYS = (_TEXT_KEY,)  # the version counter is never cleared
_RETRY_AFTER_TRIES = 3
SENDING_NOTE = "The broadcast is sending and can't be cancelled."


@dataclass(frozen=True)
class _KindStyle:
    header: str                  # over the text each User gets
    parse_mode: Optional[str]    # None = plain text
    report_line: str             # the first line of the Admin's report


_KINDS = {
    BROADCAST_KIND: _KindStyle(HEADER, None, "📣 Broadcast done."),
    WHATS_NEW_KIND: _KindStyle(WHATS_NEW_HEADER, "HTML",
                               "🆕 What's new done."),
}


# bot_data key of the What's new headlines kept for a running job (job id ->
# HTML). Written by bot.whats_new at Send; read and dropped here.
HEADLINES_KEY = "whats_new_headlines"


def _style(kind: str) -> _KindStyle:
    return _KINDS.get(kind) or _KINDS[BROADCAST_KIND]


def broadcast_body(text: str, kind: str = BROADCAST_KIND) -> str:
    return f"{_style(kind).header}\n\n{text}"


def _preview_markup(version: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📤 Send",
                             callback_data=f"{BROADCAST_SEND}:{version}"),
        InlineKeyboardButton("🛑 Cancel",
                             callback_data=f"{BROADCAST_CANCEL}:{version}"),
    ]])


async def _is_stale(q, ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    """A Send or Cancel tap from an older preview than the newest draft:
    say so and change nothing. A tap with no version counts as old."""
    tapped = (q.data or "").rpartition(":")[2]
    if tapped == str(ctx.user_data.get(_VER_KEY)):
        return False
    await q.answer("That preview is old. Use the newest one.",
                   show_alert=True)
    return True


def _clear(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    for key in _BC_KEYS:
        ctx.user_data.pop(key, None)


def _broadcast_conversation() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[
            CallbackQueryHandler(broadcast_start,
                                 pattern=fr"^{BROADCAST_START}$"),
        ],
        states={
            BC_TEXT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND,
                               broadcast_text),
                MessageHandler(~filters.COMMAND, _expect_text),
            ],
            BC_CONFIRM: [
                CallbackQueryHandler(broadcast_send,
                                     pattern=fr"^{BROADCAST_SEND}:\d+$"),
                # Typing again replaces the draft.
                MessageHandler(filters.TEXT & ~filters.COMMAND,
                               broadcast_text),
            ],
            ConversationHandler.TIMEOUT: [TypeHandler(Update, _timeout)],
        },
        fallbacks=[
            CommandHandler("cancel", broadcast_cancel),
            CallbackQueryHandler(broadcast_cancel,
                                 pattern=fr"^{BROADCAST_CANCEL}:\d+$"),
        ],
        per_user=True,
        per_chat=True,
        allow_reentry=True,
        name="broadcast",
        persistent=False,
        conversation_timeout=BROADCAST_FLOW_TIMEOUT_S,
    )


async def broadcast_start(update: Update,
                          ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Admin Hub "Broadcast": edit the Hub message into the text prompt.
    Admin and DM only."""
    if await refuse_outside_admin_dm(update, ctx):
        return ConversationHandler.END
    q = update.callback_query
    await q.answer()
    force_end_flow_conversations(ctx, update)
    set_hub_origin(ctx, ADMIN_HUB)
    _clear(ctx)
    await edit_or_send(
        q, "📣 What should I tell every Linked user? Type the message "
           "(plain text), or /cancel.")
    return BC_TEXT


async def _expect_text(update: Update,
                       ctx: ContextTypes.DEFAULT_TYPE) -> int:
    await update.effective_message.reply_text(
        "I can only send text: type the message, or /cancel.")
    return BC_TEXT


async def broadcast_text(update: Update,
                         ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """The typed text: show the preview with Send and Cancel."""
    if await refuse_outside_admin_dm(update, ctx):
        return ConversationHandler.END
    text = update.effective_message.text.strip()
    if not text:
        return await _expect_text(update, ctx)
    if len(text) > BROADCAST_MAX_CHARS:
        await update.effective_message.reply_text(
            f"That is {len(text)} characters; the limit is "
            f"{BROADCAST_MAX_CHARS}. Shorten it and send it again, or "
            "/cancel.")
        return BC_TEXT
    store: UserStore = ctx.bot_data["store"]
    admin_id = ctx.bot_data.get("admin_id")
    count = len([t for t in await store.list_linked_ids() if t != admin_id])
    ctx.user_data[_TEXT_KEY] = text
    version = ctx.user_data.get(_VER_KEY, 0) + 1
    ctx.user_data[_VER_KEY] = version
    sent = await update.effective_message.reply_text(
        f"Preview. This goes to {count} Linked user"
        f"{'' if count == 1 else 's'} (not you):\n\n{broadcast_body(text)}",
        reply_markup=_preview_markup(version))
    record_btn(ctx.application, update.effective_user.id, sent)
    return BC_CONFIRM


async def broadcast_cancel(update: Update,
                           ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancel on the preview, or typed /cancel at any step before Send:
    nothing is sent. Once this preview's Send was taken the broadcast goes
    out: a Cancel tap is refused ("Already sending.") and a typed /cancel
    while the Send is being taken is answered with SENDING_NOTE. A typed
    /cancel after the Send returned (its conversation has ended) is answered
    by broadcast_cancel_late."""
    q = update.callback_query
    if q is not None:
        if await refuse_outside_admin_dm(update, ctx):
            return ConversationHandler.END
        if await _is_stale(q, ctx):
            return BC_CONFIRM
        if ctx.user_data.get(_SENT_VER_KEY) == ctx.user_data.get(_VER_KEY):
            # This preview's Send was already taken (updates run
            # concurrently): the job sends, so leave the Sending note.
            await q.answer("Already sending.")
            return ConversationHandler.END
        await q.answer()
    elif ctx.user_data.get(_SENDING_KEY):
        # A typed /cancel while Send is being taken: the job is about to
        # send, so say that rather than "nothing was sent".
        await update.effective_message.reply_text(SENDING_NOTE)
        return ConversationHandler.END
    _clear(ctx)
    markup = end_markup(ADMIN_HUB)
    if q is not None:
        sent = await edit_or_send(q, "Cancelled. Nothing was sent.",
                                  reply_markup=markup)
    else:
        sent = await update.effective_message.reply_text(
            "Cancelled. Nothing was sent.", reply_markup=markup)
    record_btn(ctx.application, update.effective_user.id, sent)
    return ConversationHandler.END


async def broadcast_cancel_late(update: Update,
                                ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """A typed /cancel that no conversation took, from the Admin while a
    broadcast is still sending (the Send tap already ended its conversation).
    Registered after every conversation, so it never sees a /cancel one of
    them handles. Says the job can't be cancelled, in the Admin's DM only (a
    group would show the broadcast to everyone there); otherwise stays
    silent."""
    user = update.effective_user
    chat = update.effective_chat
    if (user is None or user.id != ctx.bot_data.get("admin_id")
            or not ctx.bot_data.get("broadcasts_running")
            or chat is None or chat.type != ChatType.PRIVATE):
        return
    await update.effective_message.reply_text(SENDING_NOTE)


async def _timeout(update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if not timeout_is_live(ctx, update, "broadcast"):
        return ConversationHandler.END
    _clear(ctx)
    try:
        if update is not None and update.effective_chat is not None:
            sent = await ctx.bot.send_message(
                chat_id=update.effective_chat.id,
                text="⏱️ The broadcast timed out. Nothing was sent.",
                reply_markup=end_markup(ADMIN_HUB, BROADCAST_START))
            record_btn(ctx.application, update.effective_user.id, sent)
    except Exception as exc:
        logger.debug("broadcast-timeout notice failed (non-fatal)",
                     exc_info=exc)
    return ConversationHandler.END


async def broadcast_send(update: Update,
                         ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Send tap: store the broadcast and its recipients, start the job and
    turn the preview into a "Sending" note the job's report later replaces."""
    if await refuse_outside_admin_dm(update, ctx):
        return ConversationHandler.END
    q = update.callback_query
    if await _is_stale(q, ctx):
        return BC_CONFIRM
    await q.answer()
    text = ctx.user_data.pop(_TEXT_KEY, None)
    if text:
        # Taken before the first await below, and cleared when the handler
        # ends, so a typed /cancel in between is told it is sending.
        ctx.user_data[_SENDING_KEY] = True
        try:
            return await _send_taken(update, ctx, q, text)
        finally:
            ctx.user_data.pop(_SENDING_KEY, None)
    return await _send_taken(update, ctx, q, text)


async def _send_taken(update: Update, ctx: ContextTypes.DEFAULT_TYPE, q,
                      text) -> int:
    markup = end_markup(ADMIN_HUB)
    if text:
        ctx.user_data[_SENT_VER_KEY] = ctx.user_data.get(_VER_KEY)
    elif ctx.user_data.get(_SENT_VER_KEY) == ctx.user_data.get(_VER_KEY):
        # A second tap on a preview that is already sending: leave the
        # Sending note as it is.
        return ConversationHandler.END
    if not text:
        sent = await edit_or_send(q, "That broadcast has ended. Start again "
                                     "from the Admin Hub.", reply_markup=markup)
        record_btn(ctx.application, update.effective_user.id, sent)
        return ConversationHandler.END
    store: UserStore = ctx.bot_data["store"]
    admin_id = ctx.bot_data.get("admin_id")
    recipients = [t for t in await store.list_linked_ids() if t != admin_id]
    if not recipients:
        sent = await edit_or_send(q, "No Linked users to send to.",
                                  reply_markup=markup)
        record_btn(ctx.application, update.effective_user.id, sent)
        return ConversationHandler.END
    shown = await edit_or_send(
        q, f"📣 Sending to {len(recipients)} Linked user"
           f"{'' if len(recipients) == 1 else 's'}…")
    # The report edits this message: take its id from what the edit (or its
    # fallback reply) returned.
    message_id = getattr(shown, "message_id", None)
    if message_id is None and q.message is not None:
        message_id = q.message.message_id
    broadcast_id = await store.create_broadcast(
        text, update.effective_chat.id, message_id, recipients)
    start_broadcast(ctx.application, broadcast_id)
    return ConversationHandler.END


def start_broadcast(app: Application, broadcast_id: int) -> None:
    """Run the job in the background. The task is kept in bot_data so it is
    not garbage collected and shutdown can cancel it."""
    tasks: set = app.bot_data.setdefault("broadcast_tasks", set())
    task = asyncio.ensure_future(run_broadcast(app, broadcast_id))
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def resume_broadcasts(app: Application) -> None:
    """At startup: restart every broadcast that was still sending. Recipients
    already marked sent or failed are skipped."""
    store: UserStore = app.bot_data["store"]
    try:
        ids = await store.unfinished_broadcast_ids()
    except Exception:
        logger.exception("couldn't list unfinished broadcasts")
        return
    for broadcast_id in ids:
        logger.info("Resuming broadcast %d", broadcast_id)
        start_broadcast(app, broadcast_id)


async def cancel_broadcast_tasks(app: Application) -> None:
    tasks = list(app.bot_data.get("broadcast_tasks") or ())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def _send_one(bot, chat_id: int, body: str,
                    parse_mode: Optional[str] = None) -> bool:
    """One DM, plain text unless `parse_mode` is given. True when it was
    delivered; False for any Telegram refusal (a user who blocked the bot is
    Forbidden). A flood-control wait is honoured and retried."""
    extra = {"parse_mode": parse_mode} if parse_mode else {}
    for _ in range(_RETRY_AFTER_TRIES):
        try:
            await bot.send_message(chat_id=chat_id, text=body, **extra)
            return True
        except RetryAfter as exc:
            await asyncio.sleep(exc.retry_after)
        except TelegramError as exc:
            logger.info("broadcast DM to %d failed: %s", chat_id, exc)
            return False
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("broadcast DM to %d failed", chat_id)
            return False
    return False


async def run_broadcast(app: Application, broadcast_id: int) -> None:
    """Send to every pending recipient, spaced BROADCAST_SEND_INTERVAL_S
    apart, marking each as it goes; then report. One run per broadcast."""
    running: set = app.bot_data.setdefault("broadcasts_running", set())
    if broadcast_id in running:
        return
    running.add(broadcast_id)
    try:
        store: UserStore = app.bot_data["store"]
        broadcast = await store.get_broadcast(broadcast_id)
        if broadcast is None or broadcast.status != "sending":
            return
        body = broadcast_body(broadcast.text, broadcast.kind)
        parse_mode = _style(broadcast.kind).parse_mode
        while True:
            batch = await store.pending_broadcast_recipients(broadcast_id)
            if not batch:
                break
            for telegram_id in batch:
                ok = await _send_one(app.bot, telegram_id, body, parse_mode)
                await store.mark_broadcast_recipient(
                    broadcast_id, telegram_id, "sent" if ok else "failed")
                await asyncio.sleep(BROADCAST_SEND_INTERVAL_S)
        await _report(app, broadcast)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("broadcast %d stopped on an error", broadcast_id)
    finally:
        running.discard(broadcast_id)
        app.bot_data.get(HEADLINES_KEY, {}).pop(broadcast_id, None)


def report_text(sent: int, failed: int, kind: str = BROADCAST_KIND) -> str:
    lines = [_style(kind).report_line, f"Sent: {sent}", f"Couldn't reach: {failed}"]
    if failed:
        lines.append("(They may have blocked the bot.)")
    return "\n".join(lines)


async def _report(app: Application, broadcast) -> None:
    """Edit the preview into the counts (plus a What's new job's kept
    headlines) with the Admin Hub's back button; send a new message when it
    can't be edited, has no message id, or is a What's new job without kept
    headlines."""
    store: UserStore = app.bot_data["store"]
    if not await store.finish_broadcast(broadcast.id):
        return
    counts = await store.broadcast_counts(broadcast.id)
    text = report_text(counts["sent"], counts["failed"], broadcast.kind)
    # A What's new job keeps the headlines it was sent with under the report.
    headlines = app.bot_data.get(HEADLINES_KEY, {}).pop(broadcast.id, "")
    kwargs = {}
    if headlines:
        text = f"{text}\n\n{headlines}"
        kwargs["parse_mode"] = "HTML"
    markup = end_markup(ADMIN_HUB)
    sent: Optional[object] = None
    try:
        # A What's new job that lost its headlines (the bot restarted while
        # it sent) leaves the DM as it is and reports in a new message.
        keeps_dm = headlines or broadcast.kind != WHATS_NEW_KIND
        if broadcast.message_id is not None and keeps_dm:
            sent = await app.bot.edit_message_text(
                chat_id=broadcast.chat_id, message_id=broadcast.message_id,
                text=text, reply_markup=markup, **kwargs)
    except TelegramError as exc:
        logger.info("couldn't edit the broadcast preview: %s", exc)
    try:
        if sent is None:
            sent = await app.bot.send_message(
                chat_id=broadcast.chat_id, text=text, reply_markup=markup,
                **kwargs)
        record_btn(app, broadcast.chat_id, sent)
    except TelegramError as exc:
        logger.warning("couldn't send the broadcast report: %s", exc)
