"""Ticket management: /tickets, the tk_* callback family, apply_fix, and the
reply ConversationHandler.

Public entry points:
  cmd_tickets          /tickets: sends the Tickets Hub (bot.tickets_hub)
  tickets_hub_list     the Hub's list button and a detail card's "⬅️ Tickets"
  tk_open, tk_back, tk_close_menu, tk_close_direct, tk_fix,
    tk_fix_redownload, tk_fix_mark_failed,
    tk_fix_subtitles, tk_fix_subtitle_language            callback handlers
  tk_reply_start, tk_close_with_comment_start, tk_reply_text  reply convo
  _ticket_conversation()                                      conversation
  run_arr_action(action="fix" | "mark_failed")               arr orchestrator
"""
from __future__ import annotations

import asyncio
import html
import logging
from dataclasses import dataclass
from urllib.parse import urlsplit
from enum import Enum
from typing import Final, Literal, Optional

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.error import TelegramError
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

from fix_kinds import KIND_MARK_FAILED, KIND_REDOWNLOAD
from fix_result import FixResult, search_again_text
from http_util import user_friendly_message
from radarr import RadarrClient
from seerr import (ISSUE_STATUS_RESOLVED, PlexTokenInvalidError, SeerrClient,
                   has_4k_copy)
from radarr import PREVIEW_UNKNOWN_MOVIE
from sonarr import PREVIEW_UNKNOWN, PREVIEW_UNKNOWN_SCOPE, SonarrClient
from store import UserStore

from bot.ask_admin import mark_failed_button
from bot.plex_wait import PlexTarget, read_plex_target
from bot.file_languages import ticket_languages_line
from bot.playback import playback_lines
from bot.callback_prefixes import (
    TICKETS_LIST,
    TK_BACK,
    TK_BACK_DM,
    TK_BACK_HUB,
    TK_BACK_LIST,
    TK_CLOSE,
    TK_CLOSE_DIRECT,
    TK_CLOSE_WITH_COMMENT,
    TK_FIX,
    TK_FIX_CONFIRM,
    TK_FIX_MARK_FAILED,
    TK_FIX_REDOWNLOAD,
    TK_FIX_SUB_LANG,
    TK_FIX_SUB_REPLACE,
    TK_FIX_SUB_SEARCH,
    TK_FIX_SUB_SYNC,
    TK_OPEN,
    TK_REPLY,
    TK_REPLY_RETRY,
)
from const import TICKET_BUTTONS_PER_ROW, TICKET_REPLY_TIMEOUT_S
from bot.hub import (back_button, came_from_hub, end_markup,
                     keyboard_callbacks, send_hub, ticket_end_markup,
                     try_again_button)
from bot.subtitle_fix import (CHOICE_NONE, CHOICE_SYNC, CHOICE_WRONG,
                              ADMIN_NOT_FOLLOWED_LINE, FIX_KIND_FOR_CHOICE,
                              PICKER_QUESTION, language_buttons,
                              language_options, language_refusal, run_fix,
                              started_text, watch_line)
from bot.tickets_hub import TICKETS_HUB, list_back_button
from bot.title_languages import default_language
from bot.reminder_marks import COMMENT, RESOLVE, own_action
from bot.shared import (
    filed_by_link,
    mark_followup,
    REPLACED_PROMPT_TEXT,
    REPLY_CHAT_KEY,
    REPLY_DRAFT_KEY,
    REPLY_MARKER_KEYS,
    REPLY_ORIGIN_KEY,
    truncate_message,
    reply_after_write,
    DECRYPT_FAILED_MSG,
    NOT_LINKED_MSG,
    AWAIT_TICKET_REPLY,
    RELINK_RESUME_EXECUTORS,
    ISSUE_TYPES,
    ISSUE_TYPE_SUBTITLES,
    edit_or_send,
    admin_view,
    format_age,
    zone_of,
    format_media_label,
    is_season_zero_scope,
    record_btn,
    require_seerr,
    ticket_detail_kb,
    whole_specials,
    token_for,
    end_action,
    flow_step_is_stale,
    force_end_flow_conversations,
    media_action_key,
    new_ticket_dm_kb,
    prompt_plex_relink,
    send_typing,
    try_begin_action,
    user_in_conversation,
    timeout_is_live,
)

logger = logging.getLogger("usher")

# Cap the reply thread rendered in a ticket detail view so a long-running
# conversation can't push the message past Telegram's ~4096-char limit.
MAX_THREAD_COMMENTS = 20


async def require_admin(
    q, ctx: ContextTypes.DEFAULT_TYPE, *, action_label: str,
) -> bool:
    """Gate an admin-only callback. Returns True if the caller is the admin;
    otherwise toasts 'Admin only.' and writes an `admin_callback_blocked`
    audit entry. Replaces silent no-op rejection so admins notice and
    non-admins know why nothing happened."""
    user = getattr(q, "from_user", None)
    user_id = getattr(user, "id", None)
    if user_id == ctx.bot_data.get("admin_id"):
        return True
    try:
        await q.answer("Admin only.", show_alert=False)
    except TelegramError as exc:
        logger.debug("callback answer failed", exc_info=exc)
    # Local import to avoid a top-level auth_util dep just for this entry.
    from auth_util import audit
    audit("admin_callback_blocked",
          user=str(user_id) if user_id is not None else "-",
          action=action_label)
    return False


# _truncate_message moved to shared.truncate_message in 0.15.0 (the
# /requests list needs the same cap).


async def cmd_tickets(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/tickets opens the Tickets Hub. It needs no gate: each button runs its
    own checks."""
    await send_hub(update, ctx, TICKETS_HUB)


async def tickets_hub_list(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """The Hub's list button ("My tickets" / "Open tickets") and a detail
    card's "⬅️ Tickets": edit the tapped message into the open-ticket list,
    which ends with "⬅️ Tickets" back to the Hub."""
    q = update.callback_query
    await q.answer()
    force_end_flow_conversations(ctx, update)
    back = end_markup(TICKETS_HUB)

    async def show(text, markup):
        sent = await edit_or_send(q, text, reply_markup=markup)
        record_btn(ctx.application, update.effective_user.id, sent)

    seerr = await require_seerr(update, ctx, reply_markup=back)
    if seerr is None:
        return
    await send_typing(update, ctx)  # list + title fetches can take seconds
    user_id = update.effective_user.id
    is_admin = admin_view(update, ctx)  # a group gets the User view
    store: UserStore = ctx.bot_data["store"]
    link = await store.get(user_id)

    # Eligibility check for non-admin users. decrypt_failed is
    # distinguished like every sibling gate: telling that user to "/link
    # first" is the wrong remedy (they need /unlink then /link).
    if not is_admin:
        if link and link.plex_token_decrypt_failed:
            await show(DECRYPT_FAILED_MSG, back)
            return
        if not link or not link.plex_token:
            await show(NOT_LINKED_MSG, back)
            return

    # Fetch tickets
    try:
        tickets, total = await seerr.list_issues(
            filter="open",
            as_plex_token=None if is_admin else link.plex_token,
            created_by=None if is_admin else link.seerr_id,
        )
    except PlexTokenInvalidError:
        await prompt_plex_relink(update, ctx, back=back_button(TICKETS_HUB))
        return
    except Exception as exc:
        logger.exception("list_issues failed")
        await show(f"Couldn't fetch tickets. {user_friendly_message(exc)}",
                   end_markup(TICKETS_HUB, TICKETS_LIST))
        return

    if not tickets:
        await show(
            ("No open tickets across all users. 🎉" if is_admin else "No open tickets! 🎉"),
            back)
        return

    # Resolve media titles in parallel
    title_tasks = [seerr.get_media_title(i.media_type, i.tmdb_id) for i in tickets]
    title_results = await asyncio.gather(*title_tasks, return_exceptions=True)

    # Honest truncation: the header used to claim "All open
    # tickets (25)" while tickets 26+ were silently invisible.
    scope = "All open tickets" if is_admin else "Your open tickets"
    if total > len(tickets):
        rest = "; manage the rest in Seerr" if is_admin else ""
        header = f"📋 {scope} (showing {len(tickets)} of {total}{rest}):"
    else:
        header = f"📋 {scope} ({len(tickets)}):"
    lines = [header, ""]
    for ticket, tr in zip(tickets, title_results):
        emoji, _ = ISSUE_TYPES.get(ticket.issue_type, ("❓", "Other"))
        if isinstance(tr, Exception):
            media_label = f"TMDb {ticket.tmdb_id}"
        else:
            title, year = tr
            media_label = format_media_label(
                title, year,
                season=ticket.problem_season if ticket.media_type == "tv" else None,
                episode=ticket.problem_episode,
                specials=await _recorded_specials(store, ticket),
            )
        age = format_age(ticket.created_at, zone_of(ctx.bot_data))
        line = f"#{ticket.id} {emoji} {media_label} - {age}"
        if is_admin and ticket.created_by:
            line += f" - {ticket.created_by}"
        lines.append(line)
    lines.append("")
    lines.append("Tap a ticket number below to manage it.")
    text = truncate_message("\n".join(lines), html=False)

    # Inline keyboard: one button per ticket (#N)
    button_rows: list[list[InlineKeyboardButton]] = []
    current: list[InlineKeyboardButton] = []
    for ticket in tickets:
        current.append(InlineKeyboardButton(f"#{ticket.id}", callback_data=f"{TK_OPEN}:{ticket.id}"))
        if len(current) == TICKET_BUTTONS_PER_ROW:
            button_rows.append(current)
            current = []
    if current:
        button_rows.append(current)
    button_rows.append([back_button(TICKETS_HUB)])
    await show(text, InlineKeyboardMarkup(button_rows))


async def _recorded_specials(store: UserStore, ticket) -> bool:
    """True for a season 0 Ticket with no episode that the store records as
    the Specials. The list has no report to read the mark from."""
    if not is_season_zero_scope(ticket.media_type, ticket.problem_season,
                                ticket.problem_episode):
        return False
    try:
        return await store.is_specials_ticket(ticket.id)
    except Exception:
        logger.warning("couldn't read #%d's Specials record", ticket.id,
                       exc_info=True)
        return False


def _opened_from_list(message) -> bool:
    """True when `message` belongs to a detail card opened from the list: the
    card or a Reply or Close result carries "⬅️ Tickets" (`TICKETS_LIST`),
    and a Close or Fix sub-menu, or a Fix that couldn't start or didn't run,
    carries a `TK_BACK_LIST` button."""
    return any(cb == TICKETS_LIST or cb.startswith(f"{TK_BACK_LIST}:")
               for cb in keyboard_callbacks(message))


def _opened_from_dm(message) -> bool:
    """True when `message` carries a "📜 History" button (`TK_OPEN`) or a
    `TK_BACK_DM` button, and is not opened from the list. Only the new-Ticket
    DM's card, its Close or Fix sub-menu, or a Fix that couldn't start or
    didn't run, reach it with a Fix or Close to act on."""
    if _opened_from_list(message):
        return False
    return any(cb.startswith(f"{TK_OPEN}:") or cb.startswith(f"{TK_BACK_DM}:")
               for cb in keyboard_callbacks(message))


def _opened_from_hub(message) -> bool:
    """True when `message` holds the Tickets Hub's back button or a
    `TK_BACK_HUB` button and is not a list or DM card: the Admin's new-Ticket
    confirmation made from the Tickets Hub, or a sub-menu or result of it."""
    if _opened_from_list(message) or _opened_from_dm(message):
        return False
    return (came_from_hub(message, TICKETS_HUB)
            or any(cb.startswith(f"{TK_BACK_HUB}:")
                   for cb in keyboard_callbacks(message)))


class Origin(Enum):
    """Where a Ticket card was opened from. The value is what a relink
    payload keeps."""
    NONE = ""      # a message with no Ticket buttons
    LIST = "list"  # the /tickets list
    DM = "dm"      # a new-Ticket or comment DM, History included
    HUB = "hub"    # the Admin's new-Ticket confirmation, Hub back row included
    CARD = "card"  # any other Ticket card, such as a plain /issue confirmation


# The Back callback prefix of each origin; NONE and CARD redraw the plain card.
_BACK_PREFIX: Final = {Origin.LIST: TK_BACK_LIST, Origin.DM: TK_BACK_DM,
                       Origin.HUB: TK_BACK_HUB, Origin.CARD: TK_BACK}
_ORIGIN_OF_PREFIX: Final = {v: k for k, v in _BACK_PREFIX.items()}
# Callback prefixes that mark a message as a Ticket card or one of its menus.
_TICKET_BUTTONS: Final = (TK_REPLY, TK_FIX, TK_CLOSE, TK_BACK)


def _back_prefix_for(origin: Origin) -> str:
    """The "⬅️ Ticket" / sub-menu Back callback prefix for `origin`."""
    return _BACK_PREFIX.get(origin, TK_BACK)


def _card_origin(message) -> Origin:
    """Where the Ticket card `message` was opened from (`Origin`)."""
    if _opened_from_list(message):
        return Origin.LIST
    if _opened_from_dm(message):
        return Origin.DM
    if _opened_from_hub(message):
        return Origin.HUB
    if any(cb.split(":", 1)[0] in _TICKET_BUTTONS
           for cb in keyboard_callbacks(message)):
        return Origin.CARD
    return Origin.NONE


def _result_markup(origin: Origin, ticket_id: int,
                   retry: Optional[str] = None) -> Optional[InlineKeyboardMarkup]:
    """Keyboard for a Reply or Close result. None when `origin` is NONE (a
    message with no Ticket buttons). From the list "⬅️ Tickets" back to the
    list; from any other card "⬅️ Ticket" (the card again, with the buttons it
    had). Try again (callback `retry`) goes before the back button when the
    step failed."""
    if origin is Origin.NONE:
        return None
    return ticket_end_markup(ticket_id, retry,
                             _ticket_back_button(ticket_id, origin,
                                                 to_list=True))


async def _edit_result(q, ctx, text: str,
                       markup: Optional[InlineKeyboardMarkup]):
    """Edit the tapped message into a result; a keyboard is recorded with the
    button gate."""
    sent = await edit_or_send(q, text, reply_markup=markup)
    if markup is not None:
        record_btn(ctx.application, q.from_user.id, sent)
    return sent


async def _reply_result(update, ctx, text: str,
                        markup: Optional[InlineKeyboardMarkup]) -> None:
    """Reply with a result; a keyboard is recorded with the button gate. A
    result often follows a comment already posted, so a failed send is
    logged (reply_after_write), never answered with "run it again"."""
    sent = await reply_after_write(update, text, reply_markup=markup)
    if markup is not None and sent is not None:
        record_btn(ctx.application, update.effective_user.id, sent)


def _with_hub_back(kb: Optional[InlineKeyboardMarkup]
                   ) -> InlineKeyboardMarkup:
    """Add the Tickets Hub's back row to a detail keyboard; a detail that
    failed to load (kb None) gets that row alone."""
    rows = [] if kb is None else [list(r) for r in kb.inline_keyboard]
    return InlineKeyboardMarkup(
        rows + [list(r) for r in end_markup(TICKETS_HUB).inline_keyboard])


def _with_list_back(kb: Optional[InlineKeyboardMarkup], ticket_id: int,
                    *, retry: bool) -> InlineKeyboardMarkup:
    """Add the "⬅️ Tickets" (back to the list) row to a detail keyboard. A
    detail that failed to load (kb None) gets Try again beside it when
    `retry` is set, else the back button alone."""
    if kb is None:
        row = [list_back_button()]
        if retry:
            row.insert(0, try_again_button(f"{TK_OPEN}:{ticket_id}"))
        return InlineKeyboardMarkup([row])
    return InlineKeyboardMarkup(
        [list(r) for r in kb.inline_keyboard] + [[list_back_button()]])


async def tk_open(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Tapped [#N] in the ticket list, or [📜 History] in a ticket DM. Shows
    the ticket's context (type, media, S/E, reporter, age) so the admin/user
    knows what they're acting on. From the list (the tapped message carries
    the Hub's back button, or the list-back button of a detail that failed to
    load) the detail replaces the tapped message and ends with "⬅️ Tickets"
    back to the list; from a DM it is a new message without that row."""
    q = update.callback_query
    await q.answer()
    try:
        ticket_id = int(q.data.split(":", 1)[1])
    except (ValueError, IndexError):
        logger.warning("Unparseable callback data: %r", q.data)
        return
    tg_id = update.effective_user.id
    is_admin, token, decrypt_failed = await token_for(ctx, tg_id, admin=admin_view(update, ctx))
    if not is_admin and decrypt_failed:
        await q.message.reply_text(
            DECRYPT_FAILED_MSG
        )
        return
    if not is_admin and token is None:
        await q.message.reply_text("DM me /link first so I can act on tickets as you.")
        return

    from_list = (came_from_hub(q.message, TICKETS_HUB)
                 or TICKETS_LIST in keyboard_callbacks(q.message))
    try:
        text, kb = await _build_ticket_detail(ctx, ticket_id, is_admin, token,
                                              tg_id)
    except PlexTokenInvalidError:
        if from_list:
            await prompt_plex_relink(update, ctx, back=list_back_button())
        else:
            # The sign-in prompt is a new message: the DM keeps its text and
            # buttons, and History opens once the person is signed in again.
            await prompt_plex_relink(
                update, ctx, resume_kind="ticket_open",
                resume_payload={"ticket_id": ticket_id}, reply=True)
        return
    if from_list:
        msg = await edit_or_send(
            q, text, parse_mode="HTML",
            reply_markup=_with_list_back(kb, ticket_id, retry=True))
        record_btn(ctx.application, tg_id, msg)
        return
    msg = await q.message.reply_text(
        text,
        parse_mode="HTML",
        reply_markup=kb,
    )
    record_btn(ctx.application, tg_id, msg)


async def _build_ticket_detail(
    ctx: ContextTypes.DEFAULT_TYPE,
    ticket_id: int,
    is_admin: bool,
    token: Optional[str],
    viewer_id: Optional[int] = None,
) -> tuple[str, Optional[InlineKeyboardMarkup]]:
    """Render the ticket detail message text + keyboard. Shared between tk_open
    (sending a new message) and tk_back (editing an existing one). Keyboard is
    None when the ticket couldn't be loaded (no actions over unknown state).
    A linked non-Admin viewer (`viewer_id`, with their `token`) who filed an
    open Ticket gets the Reporter's Close."""
    seerr: SeerrClient = ctx.bot_data["seerr"]
    media_label = ""
    type_emoji = "📝"
    type_name = "Issue"
    reporter = ""
    age = ""
    description = ""
    comments: list = []
    playback: list = []
    languages: list = []
    resolved = False
    own = False
    try:
        ticket = await seerr.get_issue(ticket_id, as_plex_token=None if is_admin else token)
        if not is_admin and token is not None and viewer_id is not None:
            try:
                own = filed_by_link(
                    await ctx.bot_data["store"].get(viewer_id), ticket)
            except Exception:
                logger.exception("couldn't read the Link of %s to decide on "
                                 "Close for #%d", viewer_id, ticket_id)
        if is_admin:  # a Reporter never sees their own playback details
            # Neither lookup raises, and both are time-limited.
            playback, languages = await asyncio.gather(
                playback_lines(ctx.bot_data, ticket),
                ticket_languages_line(ctx.bot_data, ticket))
        resolved = ticket.status == ISSUE_STATUS_RESOLVED
        type_emoji, type_name = ISSUE_TYPES.get(ticket.issue_type, ("❓", "Other"))
        reporter = ticket.created_by or ""
        age = format_age(ticket.created_at, zone_of(ctx.bot_data)) if ticket.created_at else ""
        description = (ticket.description or "").strip()
        comments = ticket.comments or []
        if ticket.media_type in ("movie", "tv") and ticket.tmdb_id:
            try:
                title, year = await seerr.get_media_title(ticket.media_type, ticket.tmdb_id)
                m_emoji = "🎬" if ticket.media_type == "movie" else "📺"
                bare = format_media_label(
                    title, year,
                    season=ticket.problem_season if ticket.media_type == "tv" else None,
                    episode=ticket.problem_episode,
                    specials=await whole_specials(
                        ctx.bot_data.get("store"), ticket) is True,
                )
                media_label = f"{m_emoji} {bare}"
            except Exception as exc:
                logger.exception("get_media_title failed for #%d", ticket_id, exc_info=exc)
    except PlexTokenInvalidError:
        raise  # callers show the re-link prompt; a degraded view can't help
    except Exception:
        # Honest failure state: the old path rendered a
        # healthy-looking detail with live Fix/Close buttons over data it
        # never loaded.
        logger.exception("get_issue failed for #%d", ticket_id)
        return (f"<b>Ticket #{ticket_id}</b>\n"
                "Couldn't load the ticket details right now. "
                "Try again in a moment.", None)
    lines = [f"<b>Ticket #{ticket_id}</b>"]
    if media_label:
        lines.append(html.escape(media_label))
    lines.append(f"<b>Issue type:</b> {type_emoji} {type_name}")
    lines.append(f"<b>Status:</b> {'Resolved' if resolved else 'Open'}")
    if reporter:
        lines.append(f"<b>Reported by:</b> {html.escape(reporter)}")
    if age:
        lines.append(f"<b>Age:</b> {age}")
    lines.extend(languages)
    lines.extend(playback)
    if description:
        lines.append("")
        lines.append("<b>Description:</b>")
        lines.append(f"<i>\"{html.escape(description)}\"</i>")
    if comments:
        lines.append("")
        shown = comments[-MAX_THREAD_COMMENTS:]
        if len(comments) > MAX_THREAD_COMMENTS:
            lines.append(f"<b>Replies</b> (last {MAX_THREAD_COMMENTS} of {len(comments)}):")
        else:
            lines.append("<b>Replies:</b>")
        for c in shown:
            age_c = format_age(c.created_at, zone_of(ctx.bot_data)) if c.created_at else ""
            head = f"<b>{html.escape(c.author or '?')}</b>"
            if age_c:
                head += f" · {age_c}"
            lines.append(f"{head}: <i>\"{html.escape(c.message)}\"</i>")
    return truncate_message("\n".join(lines)), ticket_detail_kb(
        ticket_id, is_admin, resolved, reporter_close=own)


def _dm_card_kb(kb: Optional[InlineKeyboardMarkup], ticket_id: int,
                view_admin: bool) -> InlineKeyboardMarkup:
    """A DM's card with its "📜 History" button back: the Admin's new-Ticket
    DM row, or a User's detail row with History at its end."""
    if kb is None:
        return InlineKeyboardMarkup(
            [[_ticket_back_button(ticket_id, Origin.DM)]])
    if view_admin:
        return new_ticket_dm_kb(ticket_id, _kb_is_resolved(kb))
    rows = [list(r) for r in kb.inline_keyboard]
    rows[0].append(InlineKeyboardButton(
        "📜 History", callback_data=f"{TK_OPEN}:{ticket_id}"))
    return InlineKeyboardMarkup(rows)


async def tk_back(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Back from a sub-menu -- edit the message back to the ticket detail view.
    `tkbl:<id>` (a sub-menu of a detail opened from the list) keeps the
    detail's "⬅️ Tickets" row; `tkbd:<id>` (a sub-menu of a new-Ticket DM)
    brings back the DM's buttons, History included; `tkbh:<id>` (the Admin's
    new-Ticket confirmation) brings back the Hub's back row when the card has
    buttons, and that row alone when the Ticket fails to load; `tkback:<id>`
    does none of these."""
    q = update.callback_query
    await q.answer()
    origin = _ORIGIN_OF_PREFIX.get(q.data.split(":", 1)[0], Origin.NONE)
    try:
        ticket_id = int(q.data.split(":", 1)[1])
    except (ValueError, IndexError):
        logger.warning("Unparseable callback data: %r", q.data)
        return
    tg_id = update.effective_user.id
    # The Admin keeps the API key here, even in a group; only the view differs.
    is_admin, token, decrypt_failed = await token_for(ctx, tg_id)
    view_admin = admin_view(update, ctx)
    # Same gate as tk_open: a non-admin without a usable token must not fall
    # through to _build_ticket_detail's admin-key fetch.
    if not is_admin and decrypt_failed:
        await q.message.reply_text(
            DECRYPT_FAILED_MSG
        )
        return
    if not is_admin and token is None:
        await q.message.reply_text("DM me /link first so I can act on tickets as you.")
        return
    try:
        text, kb = await _build_ticket_detail(ctx, ticket_id, view_admin, token,
                                              tg_id)
    except PlexTokenInvalidError:
        await prompt_plex_relink(
            update, ctx,
            back=list_back_button() if origin is Origin.LIST else None)
        return
    if origin is Origin.LIST:
        kb = _with_list_back(kb, ticket_id, retry=False)
    elif origin is Origin.DM:
        kb = _dm_card_kb(kb, ticket_id, view_admin)
    elif origin is Origin.HUB:
        kb = _with_hub_back(kb)
    try:
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
    except Exception:
        logger.exception("tk_back edit failed for #%d", ticket_id)
        return
    # The same message_id is the active one; refresh sent_at so the 6h timer resets.
    record_btn(ctx.application, tg_id, q.message)


async def tk_close_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin tapped [Close] -- show the with/without comment options."""
    q = update.callback_query
    if not await require_admin(q, ctx, action_label="tk_close_menu"):
        return
    await q.answer()
    try:
        ticket_id = int(q.data.split(":", 1)[1])
    except (ValueError, IndexError):
        logger.warning("Unparseable callback data: %r", q.data)
        return
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("💬 Comment", callback_data=f"{TK_CLOSE_WITH_COMMENT}:{ticket_id}"),
            InlineKeyboardButton("✓ No comment", callback_data=f"{TK_CLOSE_DIRECT}:{ticket_id}"),
        ],
        [InlineKeyboardButton("⬅️ Back", callback_data=f"{_back_prefix_for(_card_origin(q.message))}:{ticket_id}")],
    ])
    await q.edit_message_text(f"Close ticket #{ticket_id}?", reply_markup=kb)
    record_btn(ctx.application, update.effective_user.id, q.message)


# The Fix menu's line when the Ticket could not be read, so its kind (and so
# which arr to name) is not known.
PREVIEW_UNKNOWN_FILE = "Couldn't check which file this is."
RADARR_NOT_CONFIGURED = "Radarr: not configured."
SONARR_NOT_CONFIGURED = "Sonarr: not configured."


def four_k_line(bot_data: dict, fix: "_FixContext") -> str:
    """Interim, until each server is known: for a title with a 4K copy, the
    Admin's line naming the server the Fix acts on (the panel's Radarr for a
    movie, Sonarr for a show) by its address's host. Empty for a title with
    no 4K copy, or when that server is not connected."""
    if not fix.has_4k_copy:
        return ""
    client = bot_data.get("radarr" if fix.media.get("type") == "movie"
                          else "sonarr")
    if client is None:
        return ""
    try:
        host = urlsplit(getattr(client, "base_url", "") or "").hostname
    except ValueError:
        host = None
    where = (f"{host}, the server set up on the panel" if host
             else "the server set up on the panel")
    return (f"⚠️ This title also has a 4K copy. This Fix acts on the copy "
            f"on {where}.")


def _arr_refusal(bot_data: dict, media: dict) -> str:
    """The empty string when the download system for the title's kind (Radarr
    for a movie, Sonarr for an episode) is connected, else the line that says
    it is not."""
    if media.get("type") == "movie" and bot_data.get("radarr") is None:
        return RADARR_NOT_CONFIGURED
    if media.get("type") == "tv" and bot_data.get("sonarr") is None:
        return SONARR_NOT_CONFIGURED
    return ""


async def tk_fix(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin tapped [Fix]. Opens the [Redownload] [Mark Failed] [Back] submenu.
    A Subtitles Ticket on one episode or a movie, with the subtitle service
    set up and the download system for that kind of title connected (the
    subtitle actions need it), also gets Search, Replace and Sync subtitles.
    A failed read of the target line leaves them in; a Ticket that can't be
    read at all gets none, as nothing says what kind of Ticket it is."""
    q = update.callback_query
    if not await require_admin(q, ctx, action_label="tk_fix"):
        return
    await q.answer()
    try:
        ticket_id = int(q.data.split(":", 1)[1])
    except (ValueError, IndexError):
        logger.warning("Unparseable callback data: %r", q.data)
        return
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 Redownload", callback_data=f"{TK_FIX_REDOWNLOAD}:{ticket_id}"),
            mark_failed_button(ticket_id),
        ],
        [InlineKeyboardButton("⬅️ Back", callback_data=f"{_back_prefix_for(_card_origin(q.message))}:{ticket_id}")],
    ])
    target = ""
    four_k = ""
    refusal = ""
    subtitle_actions = False
    whole = False
    seerr = ctx.bot_data.get("seerr")
    sonarr = ctx.bot_data.get("sonarr")
    if seerr is not None:
        # Edit BEFORE the network calls: the preview reads Seerr and Sonarr,
        # and the Fix choices stay off until the menu is drawn below.
        await q.edit_message_text(f"🔧 Fix #{ticket_id} - checking...")
        try:
            fix_ctx, err = await resolve_fix_context(
                seerr, ticket_id, action_name="Fix", preview=True,
                allow_whole=True, store=ctx.bot_data.get("store"))
            if fix_ctx is not None:
                # The subtitle actions stay per episode: a whole season or
                # show gets Redownload and Mark Failed only.
                subtitle_actions = (
                    fix_ctx.issue_type == ISSUE_TYPE_SUBTITLES
                    and not fix_ctx.whole
                    and ctx.bot_data.get("bazarr") is not None
                    and _arr_refusal(ctx.bot_data, fix_ctx.media) == "")
                whole = fix_ctx.whole
                target = await describe_fix_target(
                    fix_ctx.media, fix_ctx.run_season, fix_ctx.episode, sonarr,
                    allow_whole=True)
                # The line is the Ticket's own kind: a missing arr for that
                # kind says so, and the other kind's arr is never mentioned.
                target = _arr_refusal(ctx.bot_data, fix_ctx.media) or target
                four_k = four_k_line(ctx.bot_data, fix_ctx)
            elif err is not None and err.startswith(_FETCH_FAILED):
                target = PREVIEW_UNKNOWN_FILE
            elif err is not None:
                # A resolved Ticket, or an episode with no season: show the
                # refusal the Fix itself would give, with no Fix choices.
                refusal = err
        except Exception:
            logger.warning("couldn't preview the Fix target for #%d",
                           ticket_id, exc_info=True)
            target = PREVIEW_UNKNOWN_FILE
    if refusal:
        await q.edit_message_text(
            f"🔧 Fix #{ticket_id}\n{refusal}",
            reply_markup=InlineKeyboardMarkup(kb.inline_keyboard[-1:]))
        # Its Back is gated like the menu's: record it, or on an older Ticket
        # DM the Back is refused and the gate strips the keyboard.
        record_btn(ctx.application, update.effective_user.id, q.message)
        return
    if subtitle_actions:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(
                "🔎 Search subtitles",
                callback_data=f"{TK_FIX_SUB_SEARCH}:{ticket_id}"),
             InlineKeyboardButton(
                "♻️ Replace subtitles",
                callback_data=f"{TK_FIX_SUB_REPLACE}:{ticket_id}")],
            [InlineKeyboardButton(
                "⏱️ Sync subtitles",
                callback_data=f"{TK_FIX_SUB_SYNC}:{ticket_id}")],
            *kb.inline_keyboard])
        warning = ("Search, Replace and Sync subtitles leave the video alone.\n"
                   "⚠️ Only Redownload and Mark Failed delete the current "
                   "video file from disk before searching for a replacement.")
    elif whole:
        warning = ("⚠️ Both options try to delete every episode file in this scope "
                   "from disk before searching for replacements; a scope with "
                   "no file is only searched. You will be asked to confirm "
                   "first.")
    else:
        warning = ("⚠️ Both options delete the current file from disk before "
                   "searching for a replacement.")
    await q.edit_message_text(
        f"🔧 Fix #{ticket_id} - how?\n"
        + (f"{target}\n" if target else "")
        + (f"{four_k}\n" if four_k else "")
        + warning,
        reply_markup=kb,
    )
    record_btn(ctx.application, update.effective_user.id, q.message)


async def tk_fix_redownload(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Delete current file + trigger search."""
    await apply_fix(update, ctx, strategy="redownload")


async def tk_fix_mark_failed(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Mark the grab that produced the file as failed → Radarr/Sonarr blocklists + re-searches."""
    await apply_fix(update, ctx, strategy="mark_failed")


# The Admin's subtitle actions (a Subtitles Ticket, see tk_fix): each runs the
# Subtitle fix of bot/subtitle_fix.py that the Reporter's matching choice
# runs, with no daily limit, and leaves the video alone.
_SUBTITLE_CHOICE_FOR_PREFIX: Final = {
    TK_FIX_SUB_SEARCH: CHOICE_NONE,
    TK_FIX_SUB_REPLACE: CHOICE_WRONG,
    TK_FIX_SUB_SYNC: CHOICE_SYNC,
}
_SUBTITLE_ACTION_NAME: Final = {
    CHOICE_NONE: "Search subtitles",
    CHOICE_WRONG: "Replace subtitles",
    CHOICE_SYNC: "Sync subtitles",
}


async def _reporter_subtitle_languages(ctx, fix: "_FixContext") -> list[str]:
    """The Subtitle languages of the Ticket's Reporter (the Linked user behind
    its Seerr user id); empty when there is no such user or the read fails."""
    if fix.reporter_id is None:
        return []
    store: UserStore = ctx.bot_data["store"]
    try:
        link = await store.find_by_seerr_id(fix.reporter_id)
        if link is None:
            return []
        return await store.effective_subtitle_languages(
            link.telegram_id, default_language(ctx.bot_data))
    except Exception:
        logger.exception("couldn't read the Reporter's Subtitle languages")
        return []


async def _subtitle_fix_context(ctx, ticket_id: int, action_name: str
                                ) -> tuple[Optional["_FixContext"], str, bool]:
    """(fix, "", False) for a Ticket the subtitle actions apply to; else
    (None, why, retryable). Retryable is True when the Ticket could not be
    read. Checks what the Fix menu checks before it offers the actions: the
    Ticket is unresolved, is a Subtitles Ticket on one episode or a movie, the
    subtitle service is set up, and Radarr (a movie) or Sonarr (an episode) is
    connected."""
    fix, err = await resolve_fix_context(ctx.bot_data["seerr"], ticket_id,
                                         action_name=action_name)
    if err is not None:
        return None, err, err.startswith(_FETCH_FAILED)
    assert fix is not None
    if fix.issue_type != ISSUE_TYPE_SUBTITLES:
        return None, (f"#{ticket_id} isn't a Subtitles Ticket, so the "
                      "subtitle actions don't apply."), False
    if ctx.bot_data.get("bazarr") is None:
        return None, "Subtitles aren't set up right now.", False
    arr = _arr_refusal(ctx.bot_data, fix.media)
    if arr:
        return None, arr, False
    return fix, "", False


async def tk_fix_subtitles(update: Update,
                           ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin tapped Search, Replace or Sync subtitles. For Search and Sync,
    when the Reporter has one Subtitle language and the picker would list it,
    the fix starts at once; otherwise, and always for Replace, the Admin picks
    the language (the Reporter's languages first, then those on the file, then
    the service's enabled ones). With no
    language to list, the Admin reads that it couldn't load them, with Try
    again when the card was opened from the list."""
    q = update.callback_query
    if not await require_admin(q, ctx, action_label="tk_fix_subtitles"):
        return
    await q.answer()
    choice = _SUBTITLE_CHOICE_FOR_PREFIX.get(q.data.split(":", 1)[0])
    try:
        ticket_id = int(q.data.split(":", 1)[1])
    except (ValueError, IndexError):
        logger.warning("Unparseable callback data: %r", q.data)
        return
    if choice is None:
        return
    # Read before the first edit below strips the keyboard.
    origin = _card_origin(q.message)
    action_name = _SUBTITLE_ACTION_NAME[choice]
    await edit_or_send(q, f"⏳ Starting {action_name} for #{ticket_id}...")
    fix, why, retryable = await _subtitle_fix_context(ctx, ticket_id,
                                                      action_name)
    if fix is None:
        await _edit_result(q, ctx, why, _fix_end_markup(
            ticket_id, origin, q.data if retryable else None))
        return
    langs = await _reporter_subtitle_languages(ctx, fix)
    options = await language_options(ctx.bot_data, fix.media, fix.season,
                                     fix.episode, langs)
    # Replace deletes or blacklists a subtitle, so it always shows the picker
    # and the Admin sees which language it will run on.
    if (choice != CHOICE_WRONG and len(langs) == 1
            and langs[0] in [c for c, _name in options]):
        await _run_subtitle_action(update, ctx, q, fix, choice, langs[0],
                                   origin)
        return
    if not options:
        await _edit_result(
            q, ctx, f"I couldn't load the subtitle languages for #{ticket_id}.",
            _fix_end_markup(ticket_id, origin, q.data))
        return
    rows = language_buttons(
        options,
        lambda code: f"{TK_FIX_SUB_LANG}:{ticket_id}:{choice}:{code}")
    rows.append([_ticket_back_button(ticket_id, origin)])
    await _edit_result(
        q, ctx, f"🔧 {action_name} for #{ticket_id}\n"
        f"{PICKER_QUESTION[choice]}", InlineKeyboardMarkup(rows))


async def tk_fix_subtitle_language(update: Update,
                                   ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin tapped a language in the subtitle picker. Only a language the
    picker would list now counts: the fix starts for it."""
    q = update.callback_query
    if not await require_admin(q, ctx, action_label="tk_fix_subtitle_language"):
        return
    await q.answer()
    try:
        _prefix, raw_id, choice, code = q.data.split(":", 3)
        ticket_id = int(raw_id)
    except ValueError:
        logger.warning("Unparseable callback data: %r", q.data)
        return
    if choice not in _SUBTITLE_ACTION_NAME:
        return
    origin = _card_origin(q.message)
    action_name = _SUBTITLE_ACTION_NAME[choice]
    await edit_or_send(q, f"⏳ Starting {action_name} for #{ticket_id}...")
    fix, why, retryable = await _subtitle_fix_context(ctx, ticket_id,
                                                      action_name)
    if fix is None:
        await _edit_result(q, ctx, why, _fix_end_markup(
            ticket_id, origin, q.data if retryable else None))
        return
    langs = await _reporter_subtitle_languages(ctx, fix)
    options = await language_options(ctx.bot_data, fix.media, fix.season,
                                     fix.episode, langs)
    if code not in [c for c, _name in options]:
        await _edit_result(
            q, ctx, "That language isn't on the list for this title.",
            _fix_end_markup(ticket_id, origin))
        return
    await _run_subtitle_action(update, ctx, q, fix, choice, code, origin)


async def _run_subtitle_action(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                               q, fix: "_FixContext", choice: str, code: str,
                               origin: Origin) -> None:
    """Run one subtitle action for `code` on the Ticket's title, like
    apply_fix runs a Redownload: a refusal (the file already has the
    language, or has no separate subtitle to fix), a second fix on the title
    or a fix that didn't run leaves its reason on the tapped message with
    "⬅️ Ticket" (and Try again before it when a fix that didn't run was opened
    from the list); the Ticket card is restored before the fix is started,
    and a fix that doesn't start then replaces it with its reason; a started
    fix's result goes on a new Progress card that the poller edits when the
    fix has shown its result. A fix for the same title and language
    that is still pending is refused. The Admin has no daily limit, and the
    video is never deleted. A use logged for a fix that raised is given
    back."""
    ticket_id = fix.ticket_id
    action_name = _SUBTITLE_ACTION_NAME[choice]
    retry = q.data

    def end(retry_data: Optional[str] = None) -> InlineKeyboardMarkup:
        return _fix_end_markup(ticket_id, origin, retry_data)

    refusal = await language_refusal(ctx.bot_data, fix.media, fix.season,
                                     fix.episode, choice, code, admin=True)
    if refusal is not None:
        await _edit_result(q, ctx, refusal.text, end())
        return
    media_key = media_action_key(fix.media)
    if not try_begin_action(ctx, media_key):
        await _edit_result(
            q, ctx,
            f"⏳ Another fix for {fix.label or f'#{ticket_id}'} is already "
            "running. Wait for its result before retrying.", end())
        return
    try:
        card = _ProgressCard(ctx, q.message.chat_id)
        await card.show(f"⏳ {action_name} for #{ticket_id} - working...")
        await _restore_ticket_card(update, q, ctx, ticket_id, origin)
        store: UserStore = ctx.bot_data["store"]
        event_id: Optional[int] = None
        try:
            event_id = await store.log_autofix(
                update.effective_user.id, fix.media["type"],
                fix.media["tmdb_id"], season=fix.season, episode=fix.episode,
                kind=FIX_KIND_FOR_CHOICE[choice], limit=None)
            run = await run_fix(
                ctx.bot_data, store, user_id=update.effective_user.id,
                chat_id=q.message.chat_id, media=fix.media, season=fix.season,
                episode=fix.episode, language=code, label=fix.label,
                ticket_id=ticket_id,
                ticket_url=f"{ctx.bot_data['seerr'].public_url}/issues/"
                           f"{ticket_id}",
                choice=choice, event_id=event_id)
        except Exception as exc:
            logger.exception("admin subtitle fix failed for #%d", ticket_id)
            if event_id is not None:
                try:
                    await store.release_autofix(event_id)
                except Exception:
                    logger.exception("couldn't release the subtitle fix use")
            await card.delete()
            await _edit_result(
                q, ctx, f"⚠️ {action_name} for #{ticket_id} didn't run: "
                f"{user_friendly_message(exc)}", end(retry))
            return
        if not run.started:
            await card.delete()
            await _edit_result(
                q, ctx, f"⚠️ {action_name} for #{ticket_id} didn't run: "
                f"{run.message}", end(retry))
            return
        lines, _note = started_text(choice, run.outcome, run.name)
        lines.append(watch_line(choice) if run.pending_id is not None
                     else ADMIN_NOT_FOLLOWED_LINE)
        await card.show(f"🔧 {action_name} for #{ticket_id}.\n{fix.label}\n\n"
                        + "\n".join(lines))
        # The poller edits this card when the fix has shown its result. It
        # has no keyboard: the Ticket card keeps its buttons.
        if run.pending_id is not None and card.message_id is not None:
            try:
                await store.set_subtitle_search_message(
                    run.pending_id, card.message_id, reply_markup="")
            except Exception as exc:
                logger.exception("couldn't attach the subtitle fix card for "
                                 "#%d", ticket_id)
    finally:
        end_action(ctx, media_key)


@dataclass
class _FixContext:
    """Resolved context for an admin Fix / Mark Failed action.

    Carries everything apply_fix needs to dispatch + render: the ticket id
    (for messages + audit-log + poll-tracking row), the media dict the arr
    clients expect, the season/episode (for label + workflow), and the
    pre-built label for the success/failure DM."""
    ticket_id: int
    media: dict
    season: Optional[int]
    episode: Optional[int]
    label: str
    rating_key: Optional[str] = None   # the title's Plex rating key (Seerr)
    issue_type: Optional[int] = None   # the Ticket's Issue type (Seerr's number)
    reporter_id: Optional[int] = None  # the Reporter's Seerr user id
    specials: bool = False  # season 0, no episode: whole_specials answered True
    has_4k_copy: bool = False  # Seerr's status4k for the title (has_4k_copy)

    @property
    def whole(self) -> bool:
        """True for a whole season, the whole Specials or a whole show (a TV
        Ticket with no episode); only the Admin's Fix reaches one."""
        return self.media.get("type") == "tv" and not self.episode

    @property
    def scope_season(self) -> Optional[int]:
        """The season a whole-scope Fix covers: 0 for the Specials, None for a whole show."""
        if self.specials:
            return 0
        return self.season or None

    @property
    def run_season(self) -> Optional[int]:
        """The season the Fix hands the download system: scope_season for a
        whole scope, else the Ticket's season."""
        return self.scope_season if self.whole else self.season


# Start of the resolve_fix_context error that a retry can fix.
_FETCH_FAILED = "Couldn't fetch ticket"


async def resolve_fix_context(
    seerr: SeerrClient, ticket_id: int, *, action_name: str,
    preview: bool = False, allow_whole: bool = False,
    store: Optional[UserStore] = None,
) -> tuple[Optional[_FixContext], Optional[str]]:
    """Fetch the ticket + media title + tvdb_id and return a _FixContext.
    On any unrecoverable failure returns (None, user_facing_error_string).
    Best-effort lookups (title, tvdb_id) don't fail the whole flow.
    preview: the caller only needs the media to describe the target, so the
    title lookup (the label goes unused) is skipped for TV; a movie keeps it
    because its title is the line the preview shows.
    allow_whole: only the Admin's Fix menu, apply_fix and its confirm step
    pass it; a TV Ticket with no episode (a whole season, or a whole show)
    then resolves instead of being refused. Every other caller keeps the
    refusal. A whole-scope Ticket on season 0 is the Specials or a whole
    show: `store` (whole_specials) tells which, and one it can't tell, or
    with no `store`, is refused."""
    try:
        ticket = await seerr.get_issue(ticket_id)
    except Exception as exc:
        logger.exception("get_issue failed for #%d", ticket_id)
        return None, f"{_FETCH_FAILED} #{ticket_id}. {user_friendly_message(exc)}"

    if ticket.status == ISSUE_STATUS_RESOLVED:
        return None, f"Ticket #{ticket_id} is already resolved, so there is nothing to fix."

    media_type = ticket.media_type
    tmdb_id = ticket.tmdb_id
    season = ticket.problem_season
    episode = ticket.problem_episode

    # season may be None on garbage/fork payloads even when episode is set;
    # letting that through would query Sonarr with an empty seasonNumber
    # filter (= every episode in the series) ahead of a delete workflow.
    if media_type == "tv" and (season is None or not episode) and not (
            allow_whole and not episode):
        return None, (
            f"{action_name} only works on individual episodes or movies, not "
            f"whole seasons or shows. For #{ticket_id}, it has to be fixed by hand."
        )

    specials = False
    if is_season_zero_scope(media_type, season, episode):
        known = (await whole_specials(store, ticket)
                 if store is not None else None)
        if known is None:
            return None, (
                f"#{ticket_id} could be about the Specials or the whole show, "
                f"so {action_name} won't run on it. Fix it by hand.")
        specials = known

    media: dict = {"type": media_type, "tmdb_id": tmdb_id}
    label_title = ""
    label_year = ""
    # A preview of a TV Fix has no use for the title (the Sonarr episode is
    # its line), but a movie's line IS its title, so a movie reads it too.
    if not preview or media_type == "movie":
        try:
            label_title, label_year = await seerr.get_media_title(media_type, tmdb_id)
        except Exception as exc:
            logger.exception("get_media_title failed for #%d", ticket_id, exc_info=exc)
    if media_type == "movie" and label_title:
        # What describe_fix_target shows as "Movie: <Title> (<Year>)".
        media["title"] = label_title
        media["year"] = label_year
    if media_type == "tv":
        try:
            _seasons, tvdb_id = await seerr.get_tv_seasons(tmdb_id)
            media["tvdb_id"] = tvdb_id
        except Exception as exc:
            logger.exception("get_tv_seasons failed for #%d", ticket_id, exc_info=exc)

    label = format_media_label(
        label_title, label_year,
        season=season if media_type == "tv" else None,
        episode=episode, specials=specials,
    )
    return _FixContext(ticket_id=ticket_id, media=media, season=season,
                       episode=episode, label=label,
                       rating_key=getattr(ticket, "rating_key", None),
                       issue_type=getattr(ticket, "issue_type", None),
                       reporter_id=getattr(ticket, "created_by_id", None),
                       specials=specials,
                       has_4k_copy=has_4k_copy(
                           getattr(ticket, "status_4k", None))), None


async def _reporter_telegram_id(store: UserStore,
                                fix: "_FixContext") -> Optional[int]:
    """The Telegram id of the Linked user behind a Subtitles Ticket's Seerr
    reporter id, for the language check on the finished Fix (only a Subtitles
    Ticket needs the Reporter's Subtitle languages). None for any other
    Issue type, for no such user, or when the read fails."""
    if fix.issue_type != ISSUE_TYPE_SUBTITLES or fix.reporter_id is None:
        return None
    try:
        link = await store.find_by_seerr_id(fix.reporter_id)
    except Exception:
        logger.exception("couldn't look up the Reporter for the language check")
        return None
    return link.telegram_id if link else None


async def enqueue_fix_completion(
    store: UserStore, *, fix: _FixContext, result: FixResult,
    chat_id: int, user_id: int, ticket_url: str, action_name: str = "",
    event_id: Optional[int] = None, auto_blocklisted: bool = False,
    plex: Optional[PlexTarget] = None,
) -> int:
    """Build the pending_autofix row from result.poll_info; returns the row
    id so the caller can attach the Fix's Progress card to it. Raises on
    enqueue failure -- caller decides what to tell the user."""
    poll_info = result.poll_info or {}
    reporter = await _reporter_telegram_id(store, fix)
    kwargs: dict = {
        "chat_id": chat_id,
        "user_id": user_id,
        "media_type": fix.media["type"],
        "label": fix.label or f"#{fix.ticket_id}",
        "ticket_id": fix.ticket_id,
        "ticket_url": ticket_url,
        "action_name": action_name,
        "before_fingerprint": result.before,
        "event_id": event_id,
        "auto_blocklisted": auto_blocklisted,
        "issue_type": fix.issue_type or 0,
        "reporter_telegram_id": reporter,
        **(plex.as_kwargs() if plex else {}),
    }
    if fix.media["type"] == "movie":
        kwargs["radarr_movie_id"] = poll_info.get("movie_id")
    else:
        # poll_info carries series_id/episode_id plus episode_ids (every
        # episode the deleted file held, or every episode a whole-scope Fix
        # searched), stored in expected_episode_ids.
        kwargs["sonarr_series_id"] = poll_info.get("series_id")
        kwargs["sonarr_episode_id"] = poll_info.get("episode_id")
        kwargs["expected_episode_ids"] = poll_info.get("episode_ids")
        kwargs["seerr_tvdb_id"] = fix.media.get("tvdb_id")
        if fix.whole:
            # The run's season (0 for a whole show or the Specials): a
            # whole-scope row never gets the language check, which reads
            # only one episode.
            kwargs["sonarr_season"] = fix.scope_season or 0
    return await store.add_pending_autofix(**kwargs)


def _ticket_back_button(ticket_id: int, origin: Origin, *,
                        to_list: bool = False) -> InlineKeyboardButton:
    """"⬅️ Ticket": shows the Ticket again with its buttons (through
    `tk_back`), keeping the "⬅️ Tickets" row when it was opened from the list,
    the History row when it is a new-Ticket DM, and the Hub's back row when it
    is the Admin's new-Ticket confirmation. With `to_list`, a card opened from
    the list gets "⬅️ Tickets" (back to the list) instead."""
    if to_list and origin is Origin.LIST:
        return list_back_button()
    return InlineKeyboardButton(
        "⬅️ Ticket", callback_data=f"{_back_prefix_for(origin)}:{ticket_id}")


def _fix_end_markup(ticket_id: int, origin: Origin,
                    retry: Optional[str] = None) -> InlineKeyboardMarkup:
    """Keyboard for a Fix that couldn't start or didn't run: "⬅️ Ticket",
    with Try again (callback `retry`) before it when the card was opened from
    the list and the step failed."""
    return ticket_end_markup(
        ticket_id, retry if origin is Origin.LIST else None,
        _ticket_back_button(ticket_id, origin))


def _kb_is_resolved(kb: InlineKeyboardMarkup) -> bool:
    """True when a detail keyboard carries no Fix button (an Admin's resolved Ticket)."""
    return not any((b.callback_data or "").startswith(f"{TK_FIX}:")
                   for row in kb.inline_keyboard for b in row)


async def _restore_ticket_card(update, q, ctx, ticket_id: int,
                               origin: Origin) -> None:
    """Edit the Ticket card back into the Ticket with its buttons, the same
    view its Back shows (plus "⬅️ Tickets" when opened from the list, or
    "📜 History" when it is a new-Ticket DM). The Admin gets their own view
    for the chat: in a group the User view, with no playback lines."""
    try:
        text, kb = await _build_ticket_detail(
            ctx, ticket_id, admin_view(update, ctx), None)
    except Exception:
        logger.exception("couldn't rebuild ticket #%d after a fix started", ticket_id)
        text, kb = f"<b>Ticket #{ticket_id}</b>", None
    if origin is Origin.LIST:
        kb = _with_list_back(kb, ticket_id, retry=False)
    elif kb is None:
        kb = InlineKeyboardMarkup(
            [[_ticket_back_button(ticket_id, origin)]])
    elif origin is Origin.DM:
        kb = new_ticket_dm_kb(ticket_id, _kb_is_resolved(kb))
    elif origin is Origin.HUB:
        kb = _with_hub_back(kb)
    try:
        sent = await edit_or_send(q, text, parse_mode="HTML", reply_markup=kb)
    except Exception:
        logger.exception("couldn't restore ticket card #%d", ticket_id)
        return
    record_btn(ctx.application, q.from_user.id, sent)


class _ProgressCard:
    """The Fix's Progress card: a new message in the chat that shows the
    working state, then the result. If the first send fails, the next show()
    sends a new message, which becomes the card."""

    def __init__(self, ctx, chat_id: int):
        self._ctx = ctx
        self._chat_id = chat_id
        self.message_id: Optional[int] = None

    async def show(self, text: str, reply_markup=None,
                   user_id: Optional[int] = None) -> None:
        """Send or edit the card, the text cut to fit one message. A
        keyboard is recorded with the button gate for `user_id`."""
        bot = self._ctx.bot
        text = truncate_message(text, html=False)
        extra = {"reply_markup": reply_markup} if reply_markup else {}
        try:
            if self.message_id is None:
                sent = await bot.send_message(chat_id=self._chat_id, text=text,
                                              **extra)
                self.message_id = sent.message_id
            else:
                sent = await bot.edit_message_text(
                    chat_id=self._chat_id, message_id=self.message_id,
                    text=text, **extra)
        except Exception as exc:
            logger.exception("couldn't show the fix progress card", exc_info=exc)
            return
        if reply_markup and user_id is not None:
            record_btn(self._ctx.application, user_id, sent)

    async def delete(self) -> None:
        if self.message_id is None:
            return
        try:
            await self._ctx.bot.delete_message(chat_id=self._chat_id,
                                               message_id=self.message_id)
        except Exception as exc:
            logger.exception("couldn't delete the fix progress card", exc_info=exc)
        self.message_id = None


def _is_progress_card(message, ticket_id: int) -> bool:
    """True when `message`'s only button is the Progress card's Try again."""
    return keyboard_callbacks(message) == [f"{TK_FIX_REDOWNLOAD}:{ticket_id}"]


class _NewMessageQuery:
    """Stands in for a tapped query so that its edits go to a new message,
    sent on the first edit, and the tapped message keeps its text and
    buttons."""

    def __init__(self, q, bot):
        self._q = q
        self._bot = bot
        self._sent = None
        self.data = q.data
        self.from_user = q.from_user
        self.message = q.message

    async def answer(self, *args, **kwargs):
        return await self._q.answer(*args, **kwargs)

    async def edit_message_text(self, text: str, **kwargs):
        if self._sent is None:
            self._sent = await self._q.message.reply_text(text, **kwargs)
            self.message = self._sent
            return self._sent
        return await self._bot.edit_message_text(
            chat_id=self._sent.chat_id, message_id=self._sent.message_id,
            text=text, **kwargs)


_CONFIRM_LETTER: Final = {"redownload": "d", "mark_failed": "m"}
_STRATEGY_FOR_LETTER: Final = {v: k for k, v in _CONFIRM_LETTER.items()}


async def _confirm_whole_fix(q, ctx: ContextTypes.DEFAULT_TYPE,
                             fix: "_FixContext", strategy: str,
                             action_name: str, back: str,
                             confirmed_files: Optional[int] = None) -> bool:
    """The confirm step of a whole-season or whole-show Fix: reads how many
    episode files it would delete and shows the count with a confirm button
    (which carries that count) and Cancel (the Ticket card, as the Fix menu's
    Back goes). Nothing is deleted or searched here. A scope the download
    system can't read, or one with no file to delete and no missing episode
    (monitored, aired, no file), ends with the reason and a Ticket back
    button. `confirmed_files` is the count the Admin's tapped
    confirm button named: when the scope still holds that many files this
    shows nothing and returns True (go ahead); otherwise it shows the screen
    again with the count as it is now and returns False."""
    sonarr: Optional[SonarrClient] = ctx.bot_data.get("sonarr")
    ticket_id = fix.ticket_id
    ticket_back = InlineKeyboardMarkup([[InlineKeyboardButton(
        "⬅️ Ticket", callback_data=f"{back}:{ticket_id}")]])
    refusal = _arr_refusal(ctx.bot_data, fix.media)
    tvdb_id = fix.media.get("tvdb_id")
    if not refusal and not tvdb_id:
        refusal = "Couldn't find TVDb ID for this show."
    scope = None
    if not refusal:
        try:
            scope, err = await sonarr.read_scope(tvdb_id, fix.scope_season)
        except Exception as exc:
            logger.exception("couldn't read the scope for #%d", ticket_id)
            err = FixResult.failed(user_friendly_message(exc))
        if err is not None:
            refusal = err.message
    if refusal:
        await _edit_result(q, ctx, f"⚠️ {action_name} for #{ticket_id} didn't "
                           f"run: {refusal}", ticket_back)
        return False
    if confirmed_files is not None and scope.files == confirmed_files:
        return True
    if scope.search_only:
        will = f"This will search {scope.count_text}. Nothing is deleted."
        button = f"✅ Search {scope.count_text}"
    else:
        will = f"This will delete and re-search {scope.count_text}."
        button = f"✅ {action_name} {scope.count_text}"
    text = (f"⚠️ {action_name} for #{ticket_id}\n{fix.label}\n"
            f"{scope.line}\n\n{will}")
    four_k = four_k_line(ctx.bot_data, fix)
    if four_k:
        text += f"\n{four_k}"
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton(
            button,
            callback_data=(f"{TK_FIX_CONFIRM}:{ticket_id}:"
                           f"{_CONFIRM_LETTER[strategy]}:{scope.files}")),
        InlineKeyboardButton("❌ Cancel", callback_data=f"{back}:{ticket_id}"),
    ]])
    await _edit_result(q, ctx, text, kb)
    return False


async def tk_fix_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin tapped the confirm button of a whole-season or whole-show Fix:
    runs it, if the scope still holds the number of episode files the button
    named (else the confirm screen comes back with the new number). Only this
    confirm button runs Redownload or Mark Failed on such a Ticket."""
    q = update.callback_query
    if not await require_admin(q, ctx, action_label="tk_fix_confirm"):
        return
    try:
        _prefix, _ticket, letter, files = q.data.split(":")
        strategy = _STRATEGY_FOR_LETTER[letter]
        confirmed_files = int(files)
    except (ValueError, KeyError):
        await q.answer()
        logger.warning("Unparseable callback data: %r", q.data)
        return
    await apply_fix(update, ctx, strategy=strategy,
                    confirmed_files=confirmed_files)


async def apply_fix(update: Update, ctx: ContextTypes.DEFAULT_TYPE, *,
                    strategy: str,
                    confirmed_files: Optional[int] = None) -> None:
    """Shared admin-fix path. strategy is 'redownload' or 'mark_failed'.

    A whole-season or whole-show Ticket (no episode) first shows a confirm
    step with the count of episode files (see _confirm_whole_fix); only the
    confirm button, which calls this with the count it named as
    `confirmed_files`, runs the Fix, and only while the scope still holds
    that many files.

    Once the Fix starts (the ticket resolved and no other fix runs on the
    title), the Ticket card shows the Ticket again with its buttons and the
    working state, result and download progress go on a new Progress card.
    A Fix that can't start leaves its reason and "⬅️ Ticket" on the Ticket
    card; one that starts but whose Arr call didn't run does the same and
    deletes the Progress card. Try again on a Progress card leaves that card
    as it is: what the Ticket card would show goes in a new message."""
    q = update.callback_query
    # Admin check before the blank answer: a query takes one answer, so
    # answering first would swallow the "Admin only." toast.
    if not await require_admin(q, ctx, action_label=f"apply_fix:{strategy}"):
        return
    await q.answer()
    try:
        ticket_id = int(q.data.split(":")[1])
    except (ValueError, IndexError):
        logger.warning("Unparseable callback data: %r", q.data)
        return
    # Read before the first edit below strips the keyboard.
    origin = _card_origin(q.message)
    if origin is Origin.NONE and _is_progress_card(q.message, ticket_id):
        # The Progress card's Try again: its result stays, the rerun goes
        # in a new message.
        q = _NewMessageQuery(q, ctx.bot)
    # Try again always goes back through the Fix button itself (and, on a
    # whole season or show, its confirm step).
    retry = (f"{TK_FIX_REDOWNLOAD if strategy == 'redownload' else TK_FIX_MARK_FAILED}"
             f":{ticket_id}")
    seerr: SeerrClient = ctx.bot_data["seerr"]
    radarr: Optional[RadarrClient] = ctx.bot_data.get("radarr")
    sonarr: Optional[SonarrClient] = ctx.bot_data.get("sonarr")
    store: UserStore = ctx.bot_data["store"]
    action_name = "Redownload" if strategy == "redownload" else "Mark Failed"

    # Edit BEFORE any network call: strips the Fix choices so they can't be
    # tapped again while the Seerr calls run.
    await edit_or_send(q, f"⏳ Starting {action_name} for #{ticket_id}...")

    fix, err = await resolve_fix_context(seerr, ticket_id, action_name=action_name,
                                         allow_whole=True, store=store)
    if err is not None:
        fetch_failed = err.startswith(_FETCH_FAILED)
        await _edit_result(q, ctx, err, _fix_end_markup(
            ticket_id, origin, retry if fetch_failed else None))
        return
    assert fix is not None
    if fix.whole and not await _confirm_whole_fix(
            q, ctx, fix, strategy, action_name,
            _back_prefix_for(origin), confirmed_files):
        return

    # Per-media serialization: a second trigger for the same
    # title - a racing double-tap that beat the edit above, or a user autofix
    # running concurrently - must not race delete/blocklist/search.
    media_key = media_action_key(fix.media)
    if not try_begin_action(ctx, media_key):
        await _edit_result(q, ctx,
            f"⏳ Another fix for {fix.label or f'#{ticket_id}'} is already "
            "running. Wait for its result before retrying.",
            _fix_end_markup(ticket_id, origin),
        )
        return
    try:
        # The Fix has started: its progress goes on a new Progress card and
        # the Ticket card shows the Ticket again.
        card = _ProgressCard(ctx, q.message.chat_id)
        await card.show(f"⏳ {action_name} for #{ticket_id} - working...")
        await _restore_ticket_card(update, q, ctx, ticket_id, origin)

        # Read before the Fix deletes anything, so the folder is known. A
        # whole season or show waits for Plex too: one scan of its folder,
        # or of the whole Library when no folder is known (no scan, but still a
        # wait, when the Library itself can't be read).
        plex_target = await read_plex_target(
            ctx.bot_data.get("plex_server"), rating_key=fix.rating_key,
            media_type=fix.media["type"], season=fix.season,
            episode=fix.episode, whole=fix.whole)
        action: FixAction = "fix" if strategy == "redownload" else "mark_failed"
        result = await run_arr_action(
            fix.media, fix.run_season, fix.episode, radarr, sonarr,
            action=action, allow_whole=True,
        )

        if result.status == "failed":
            await card.delete()
            await _edit_result(
                q, ctx, f"⚠️ {action_name} for #{ticket_id} didn't run: {result.message}",
                _fix_end_markup(ticket_id, origin, retry))
            return

        # ok or partial: always log the autofix event (mirrors _submit_ticket,
        # which logs even when no search ran); enqueue the completion poller
        # iff search ran.
        event_id = await store.log_autofix(
            update.effective_user.id, fix.media["type"], fix.media["tmdb_id"],
            season=fix.season, episode=fix.episode,
            kind=(KIND_REDOWNLOAD if strategy == "redownload"
                  else KIND_MARK_FAILED))
        pending_id = None
        if result.should_poll:
            try:
                pending_id = await enqueue_fix_completion(
                    store, fix=fix, result=result,
                    chat_id=q.message.chat_id,
                    user_id=update.effective_user.id,
                    ticket_url=f"{seerr.public_url}/issues/{ticket_id}",
                    action_name=action_name, event_id=event_id,
                    plex=plex_target,
                )
            except Exception:
                logger.exception("failed to enqueue pending autofix for #%d", ticket_id)
                prefix = "🔧" if result.ok else "⚠️"
                await card.show(
                    f"{prefix} {action_name} for #{ticket_id}.\n{fix.label}\n\n"
                    f"{result.message}\n\nCouldn't set up the message for "
                    "when the download finishes.")
                return

        prefix = "🔧" if result.ok else "⚠️"
        tail = "\n\n🔔 I'll DM when the new file finishes downloading." if result.should_poll else ""
        markup = None
        if result.search_failed:
            # Redownload, where a one-file Mark Failed would blocklist the
            # same release again.
            how = ("tap Try again to run Redownload again: it deletes any "
                   "file still left and, once one is deleted, searches those "
                   "episodes and every missing one; when none is left, it "
                   "searches every missing one"
                   if fix.whole else "tap Try again")
            tail = f"\n\n{search_again_text(how)}"
            markup = InlineKeyboardMarkup([[try_again_button(
                f"{TK_FIX_REDOWNLOAD}:{ticket_id}")]])
        await card.show(
            f"{prefix} {action_name} for #{ticket_id}.\n{fix.label}\n\n{result.message}{tail}",
            reply_markup=markup, user_id=update.effective_user.id)
        # The poller paints download progress onto the Progress card. It has
        # no keyboard: the Ticket card keeps its buttons, and its "⬅️ Tickets"
        # row when it was opened from the list.
        if pending_id and card.message_id is not None:
            try:
                await store.set_autofix_message(pending_id, card.message_id,
                                                reply_markup="")
            except Exception as exc:
                logger.exception("couldn't attach autofix card for #%d", ticket_id, exc_info=exc)
        return
    finally:
        end_action(ctx, media_key)


async def tk_close_direct(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin tapped [Without comment]. Resolve immediately."""
    q = update.callback_query
    if not await require_admin(q, ctx, action_label="tk_close_direct"):
        return
    await q.answer()
    try:
        ticket_id = int(q.data.split(":", 1)[1])
    except (ValueError, IndexError):
        logger.warning("Unparseable callback data: %r", q.data)
        return
    origin = _card_origin(q.message)
    seerr: SeerrClient = ctx.bot_data["seerr"]
    # Double-tap guard: strip the submenu before the network
    # call, and drop a racing second tap that got in before the edit (it
    # would resolve an already-resolved ticket and show a contradictory
    # "Closed" + "Couldn't close" pair on screen).
    close_key = f"close:{ticket_id}"
    if not try_begin_action(ctx, close_key):
        return
    try:
        await edit_or_send(q, f"⏳ Closing #{ticket_id}...")
        try:
            with own_action(ctx.bot_data, RESOLVE, ticket_id,
                            update.effective_user.id):
                await seerr.resolve_issue(ticket_id, as_plex_token=None)
        except Exception as exc:
            logger.exception("resolve_issue failed for #%d", ticket_id)
            await _edit_result(
                q, ctx, f"Couldn't close #{ticket_id}. {user_friendly_message(exc)}",
                _result_markup(origin, ticket_id, q.data))
            return
        await mark_followup(ctx.bot_data, ticket_id, closed=True)
        await _edit_result(q, ctx, f"✅ Closed ticket #{ticket_id}.",
                           _result_markup(origin, ticket_id))
    finally:
        end_action(ctx, close_key)


# Ticket reply conversation

async def tk_reply_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Entry point for `tkr:<id>` -- reply only (no close)."""
    q = update.callback_query
    await q.answer()
    try:
        ticket_id = int(q.data.split(":", 1)[1])
    except (ValueError, IndexError):
        logger.warning("Unparseable callback data: %r", q.data)
        return ConversationHandler.END
    # Double-tap guard: two concurrent taps would each send a prompt and
    # set the conversation state twice. The slot covers only this start
    # handler (checks, button strip, prompt), not the whole conversation.
    # Reply and Close-with-comment share this key on purpose, so a tap on
    # the sibling button cannot overwrite tk_close_after mid-start.
    start_key = f"tkstart:{ticket_id}"
    if not try_begin_action(ctx, start_key):
        return ConversationHandler.END
    try:
        is_admin, token, decrypt_failed = await token_for(ctx, update.effective_user.id)
        if not is_admin and decrypt_failed:
            await q.message.reply_text(
                DECRYPT_FAILED_MSG
            )
            return ConversationHandler.END
        if not is_admin and token is None:
            await q.message.reply_text("DM me /link first so I can post comments as you.")
            return ConversationHandler.END
        # Same text-capture guard as the resolve comment prompt:
        # an active /issue conversation would swallow the reply as its next input.
        if user_in_conversation(ctx, update, "issue", "resolve", "request", "invite",
                                "broadcast"):
            await q.message.reply_text(
                "You're in the middle of another flow (like /issue or /request). Finish or "
                "/cancel it first, then tap Reply again."
            )
            return ConversationHandler.END
        if flow_step_is_stale(ctx):
            return ConversationHandler.END  # a newer command ended this flow
        _take_reply_prompt(ctx, update.effective_chat.id)
        ctx.user_data["tk_reply_id"] = ticket_id
        ctx.user_data["tk_close_after"] = False
        ctx.user_data[REPLY_CHAT_KEY] = update.effective_chat.id
        _set_reply_origin(ctx, _card_origin(q.message))
        # Strip the inline buttons but keep the original ticket-announcement text,
        # then prompt for the reply text in a separate message.
        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except Exception as exc:
            logger.debug("Couldn't clear buttons on ticket #%d message: %s", ticket_id, exc)
        await q.message.reply_text(
            f"Send the reply text for ticket #{ticket_id} (or /cancel)."
        )
        return AWAIT_TICKET_REPLY
    finally:
        end_action(ctx, start_key)


async def tk_close_with_comment_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Entry point for `tkcc:<id>` -- post comment then close (admin only)."""
    q = update.callback_query
    if not await require_admin(q, ctx, action_label="tk_close_with_comment_start"):
        return ConversationHandler.END
    await q.answer()
    try:
        ticket_id = int(q.data.split(":", 1)[1])
    except (ValueError, IndexError):
        logger.warning("Unparseable callback data: %r", q.data)
        return ConversationHandler.END
    # Double-tap guard: two concurrent taps would each send a prompt and
    # set the conversation state twice. The slot covers only this start
    # handler (checks, button strip, prompt), not the whole conversation.
    # Reply and Close-with-comment share this key on purpose, so a tap on
    # the sibling button cannot overwrite tk_close_after mid-start.
    start_key = f"tkstart:{ticket_id}"
    if not try_begin_action(ctx, start_key):
        return ConversationHandler.END
    try:
        # Same text-capture guard as tk_reply_start.
        if user_in_conversation(ctx, update, "issue", "resolve", "request", "invite",
                                "broadcast"):
            await q.message.reply_text(
                "You're in the middle of another flow (like /issue or /request). Finish or "
                "/cancel it first, then tap the button again."
            )
            return ConversationHandler.END
        if flow_step_is_stale(ctx):
            return ConversationHandler.END  # a newer command ended this flow
        _take_reply_prompt(ctx, update.effective_chat.id)
        ctx.user_data["tk_reply_id"] = ticket_id
        ctx.user_data["tk_close_after"] = True
        ctx.user_data[REPLY_CHAT_KEY] = update.effective_chat.id
        _set_reply_origin(ctx, _card_origin(q.message))
        # Strip the inline buttons but keep the original ticket-announcement text,
        # then prompt for the closing comment in a separate message.
        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except Exception as exc:
            logger.debug("Couldn't clear buttons on ticket #%d message: %s", ticket_id, exc)
        await q.message.reply_text(
            f"Send the closing comment for ticket #{ticket_id} (or /cancel)."
        )
        return AWAIT_TICKET_REPLY
    finally:
        end_action(ctx, start_key)


# REPLY_CHAT_KEY (bot.shared) holds the chat a Reply or Close with comment was
# started in. user_data is per user while the conversation is per chat, so a
# newer start in another chat overwrites the markers; only that chat's text,
# /cancel or timeout may use or clear them.
# The chats whose prompt a newer start in another chat took over. Kept apart
# from the markers, which the newer prompt clears when it ends: the older chat
# still gets REPLACED_PROMPT_TEXT then. A start in a chat takes it off.
_REPLACED_CHATS_KEY: Final = "tk_reply_replaced"


def _set_reply_origin(ctx, origin: Origin) -> None:
    """Remember where the Ticket card a Reply or Close with comment started
    from was opened: its results end with the matching back button."""
    ctx.user_data[REPLY_ORIGIN_KEY] = origin.value


def _reply_origin(ctx) -> Origin:
    """The origin `_set_reply_origin` kept (NONE when none)."""
    return Origin(ctx.user_data.get(REPLY_ORIGIN_KEY) or "")


def _take_reply_prompt(ctx, chat_id: int) -> None:
    """A Reply or Close with comment starts in `chat_id`: a prompt still
    open in another chat is replaced, and this chat's is no longer."""
    replaced = ctx.user_data.setdefault(_REPLACED_CHATS_KEY, set())
    previous = ctx.user_data.get(REPLY_CHAT_KEY)
    if previous is not None and previous != chat_id:
        replaced.add(previous)
    replaced.discard(chat_id)


def _owns_reply_state(ctx, update) -> bool:
    """True when the reply markers were set in this update's chat (or the
    update names no chat, as a bare timeout may)."""
    chat = getattr(update, "effective_chat", None)
    return chat is None or ctx.user_data.get(REPLY_CHAT_KEY) == chat.id


def _clear_reply_state(ctx, update) -> None:
    """Drop the reply markers, unless a newer start in another chat owns
    them now."""
    if not _owns_reply_state(ctx, update):
        return
    for key in REPLY_MARKER_KEYS:
        ctx.user_data.pop(key, None)


def _reply_retry(ctx, ticket_id: int) -> str:
    """Try again for a reply that never posted: start the same reply again."""
    prefix = (TK_CLOSE_WITH_COMMENT if ctx.user_data.get("tk_close_after")
              else TK_REPLY)
    return f"{prefix}:{ticket_id}"


async def tk_reply_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Receive the reply text, post it, optionally close."""
    if not _owns_reply_state(ctx, update):
        # A newer Reply or Close with comment in another chat owns the
        # markers, or did and has ended: this chat's text is not a reply to
        # anything. Say so rather than drop it.
        replaced = ctx.user_data.get(_REPLACED_CHATS_KEY) or set()
        if (update.effective_chat.id in replaced
                or ctx.user_data.get(REPLY_CHAT_KEY) is not None):
            await update.effective_message.reply_text(REPLACED_PROMPT_TEXT)
        return ConversationHandler.END
    ticket_id = ctx.user_data.get("tk_reply_id")
    close_after = bool(ctx.user_data.get("tk_close_after"))
    if not ticket_id:
        return ConversationHandler.END
    text = (update.effective_message.text or "").strip()
    if not text:
        await update.effective_message.reply_text("Empty message. Send a few words or /cancel.")
        return AWAIT_TICKET_REPLY
    return await _post_reply(update, ctx, ticket_id, text, close_after,
                             _reply_origin(ctx))


async def _post_reply(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                      ticket_id: int, text: str, close_after: bool,
                      origin: Origin, *, from_retry: bool = False) -> int:
    """Post `text` as the Ticket's comment (and close it when `close_after`),
    then end the reply. A failed post keeps the text for Try again unless the
    card came from the list. A post from Try again (`from_retry`) leaves any
    reply prompt open on another Ticket as it is: it neither reads nor clears
    the prompt's markers."""
    def clear() -> None:
        if not from_retry:
            _clear_reply_state(ctx, update)

    is_admin, token, decrypt_failed = await token_for(ctx, update.effective_user.id)
    if not is_admin and decrypt_failed:
        await _reply_result(update, ctx, DECRYPT_FAILED_MSG,
                            _result_markup(origin, ticket_id))
        return ConversationHandler.END
    if not is_admin and token is None:
        await _reply_result(update, ctx,
                            "Your /link is gone or incomplete. /link to re-link.",
                            _result_markup(origin, ticket_id))
        clear()
        return ConversationHandler.END
    seerr: SeerrClient = ctx.bot_data["seerr"]
    try:
        with own_action(ctx.bot_data, COMMENT, ticket_id,
                        update.effective_user.id, text=text):
            await seerr.add_issue_comment(ticket_id, text, as_plex_token=token)
    except PlexTokenInvalidError:
        # Carry the typed reply for the post-relink resume. close_after isn't
        # carried: close-with-comment is admin-only, and the admin (admin-key
        # attribution) can never hit this gate.
        await prompt_plex_relink(update, ctx, resume_kind="ticket_reply",
                                 resume_payload={"ticket_id": ticket_id,
                                                 "text": text,
                                                 "origin": origin.value},
                                 back=_relink_back(origin, ticket_id))
        clear()
        return ConversationHandler.END
    except Exception as exc:
        logger.exception("add_issue_comment failed for #%d", ticket_id)
        await _reply_result(
            update, ctx,
            f"Couldn't post comment on #{ticket_id}. {user_friendly_message(exc)}",
            _result_markup(origin, ticket_id, _post_retry(
                ctx, origin, ticket_id, text, close_after)))
        clear()
        return ConversationHandler.END
    # If the user started a new reply flow for a different ticket during the
    # add_issue_comment await, our comment still landed on the right ticket
    # (we bound ticket_id at entry) but we mustn't apply the close-after side
    # effect to whatever flow they're now on.
    _drop_draft(ctx, ticket_id)
    moved_chat = not from_retry and not _owns_reply_state(ctx, update)
    if moved_chat or (not from_retry
                      and ctx.user_data.get("tk_reply_id") != ticket_id):
        # No marker left at all means a force-end cleared them, not that a
        # newer prompt took over: do not claim one is active.
        newer_active = ctx.user_data.get("tk_reply_id") is not None
        note = ""
        if close_after:
            note += " The Ticket was left open."
        if newer_active:
            note += " (You've started a new reply since then. That one's still active.)"
        await reply_after_write(update, f"💬 Reply posted on #{ticket_id}.{note}")
        # Return None, not END, when the shared (chat,user) conversation now
        # belongs to a NEW reply flow here: ending it would kill the flow the
        # user just started and silently swallow their next message. A new
        # reply in another chat lives under that chat's key, and with no new
        # reply there is nothing to keep, so those end.
        return (None if newer_active and not moved_chat
                else ConversationHandler.END)
    if close_after:
        try:
            with own_action(ctx.bot_data, RESOLVE, ticket_id,
                            update.effective_user.id):
                await seerr.resolve_issue(ticket_id, as_plex_token=None)
        except Exception as exc:
            logger.exception("resolve_issue failed for #%d", ticket_id)
            await _reply_result(
                update, ctx,
                f"💬 Comment posted on #{ticket_id}, but couldn't close. {user_friendly_message(exc)}",
                _result_markup(origin, ticket_id,
                               f"{TK_CLOSE_DIRECT}:{ticket_id}"))
            clear()
            return ConversationHandler.END
        await mark_followup(ctx.bot_data, ticket_id, closed=True)
        await _reply_result(update, ctx,
                            f"💬 Replied and ✅ closed ticket #{ticket_id}.",
                            _result_markup(origin, ticket_id))
    else:
        await _reply_result(update, ctx, f"💬 Replied to ticket #{ticket_id}.",
                            _result_markup(origin, ticket_id))
    clear()
    return ConversationHandler.END


def _relink_back(origin: Origin, ticket_id: int):
    """The back button a relink prompt of a reply carries, or None."""
    if origin is Origin.NONE:
        return None
    return _ticket_back_button(ticket_id, origin, to_list=True)


def _post_retry(ctx, origin: Origin, ticket_id: int, text: str,
                close_after: bool) -> str:
    """Try again for a reply whose post failed. Unless the card came from the
    list, the typed text is kept and posted as it was; from the list the
    reply starts again."""
    if origin is Origin.LIST:
        return _reply_retry(ctx, ticket_id)
    ctx.user_data[REPLY_DRAFT_KEY] = {"ticket_id": ticket_id, "text": text,
                                      "close_after": close_after}
    return f"{TK_REPLY_RETRY}:{ticket_id}"


def _drop_draft(ctx, ticket_id: int) -> None:
    """A reply posted on the Ticket: the text kept for an older Try again on
    it is stale."""
    draft = ctx.user_data.get(REPLY_DRAFT_KEY)
    if draft and draft.get("ticket_id") == ticket_id:
        ctx.user_data.pop(REPLY_DRAFT_KEY, None)


async def tk_reply_retry(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Try again on a failed reply (`tkrd:<id>`): post the text already typed,
    as the same Reply or Close with comment, without touching a reply prompt
    open on another Ticket. A second tap while it posts does nothing. Text
    that is no longer kept (after a restart, or already posted) says so and
    ends with "⬅️ Ticket"."""
    q = update.callback_query
    await q.answer()
    try:
        ticket_id = int(q.data.split(":", 1)[1])
    except (ValueError, IndexError):
        logger.warning("Unparseable callback data: %r", q.data)
        return
    retry_key = f"{TK_REPLY_RETRY}:{ticket_id}"
    if not try_begin_action(ctx, retry_key):
        return
    try:
        origin = _card_origin(q.message)
        draft = ctx.user_data.get(REPLY_DRAFT_KEY)
        if not draft or draft.get("ticket_id") != ticket_id:
            await _edit_result(
                q, ctx, "That reply is gone. Tap Reply on the Ticket to write "
                "it again.", _result_markup(origin, ticket_id))
            return
        await edit_or_send(q, f"⏳ Posting your reply on #{ticket_id}...")
        await _post_reply(update, ctx, ticket_id, draft["text"],
                          draft["close_after"], origin, from_retry=True)
    finally:
        end_action(ctx, retry_key)


async def _resume_ticket_reply(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                               payload: dict) -> None:
    """Relink-resume executor: post the ticket reply the revoked token
    blocked, with the text the user had already typed."""
    ticket_id = payload["ticket_id"]
    text = payload["text"]
    origin = Origin(payload.get("origin") or "")
    is_admin, token, _ = await token_for(ctx, update.effective_user.id)
    if not is_admin and token is None:
        return  # can't happen right after a successful link; guard anyway
    seerr: SeerrClient = ctx.bot_data["seerr"]
    try:
        with own_action(ctx.bot_data, COMMENT, ticket_id,
                        update.effective_user.id, text=text):
            await seerr.add_issue_comment(ticket_id, text, as_plex_token=token)
    except Exception as exc:
        logger.exception("resumed add_issue_comment failed for #%d", ticket_id)
        await _reply_result(
            update, ctx,
            f"Couldn't post comment on #{ticket_id}. {user_friendly_message(exc)}",
            _result_markup(origin, ticket_id))
        return
    _drop_draft(ctx, ticket_id)
    await _reply_result(update, ctx, f"💬 Replied to ticket #{ticket_id}.",
                        _result_markup(origin, ticket_id))


RELINK_RESUME_EXECUTORS["ticket_reply"] = _resume_ticket_reply


async def _resume_ticket_open(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                              payload: dict) -> None:
    """Relink-resume executor: open the History the revoked token blocked, as
    a new message like a tap on History."""
    ticket_id = payload["ticket_id"]
    tg_id = update.effective_user.id
    is_admin, token, _ = await token_for(ctx, tg_id,
                                         admin=admin_view(update, ctx))
    if not is_admin and token is None:
        return  # can't happen right after a successful link; guard anyway
    try:
        text, kb = await _build_ticket_detail(ctx, ticket_id, is_admin, token,
                                              tg_id)
    except PlexTokenInvalidError:
        await update.effective_message.reply_text(
            f"Couldn't open #{ticket_id}. Tap History on the ticket again.")
        return
    sent = await update.effective_message.reply_text(
        text, parse_mode="HTML", reply_markup=kb)
    record_btn(ctx.application, tg_id, sent)


RELINK_RESUME_EXECUTORS["ticket_open"] = _resume_ticket_open


async def tk_reply_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    ticket_id = ctx.user_data.get("tk_reply_id")
    markup = (_result_markup(_reply_origin(ctx), ticket_id)
              if ticket_id is not None and _owns_reply_state(ctx, update)
              else None)
    _clear_reply_state(ctx, update)
    await _reply_result(update, ctx, "Cancelled.", markup)
    return ConversationHandler.END


async def tk_reply_timeout(update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Conversation_timeout handler. Clear ticket-reply state so an abandoned
    conversation doesn't leak user_data for the life of the process, and tell
    the user (the flow explicitly solicited text, so silence loses their
    later reply with no explanation). A conversation whose markers a newer
    start in another chat took over ends quietly and leaves them."""
    if not timeout_is_live(ctx, update, "ticket_reply"):
        return ConversationHandler.END
    if not _owns_reply_state(ctx, update):
        return ConversationHandler.END
    ticket_id = ctx.user_data.get("tk_reply_id")
    markup = (None if ticket_id is None else _result_markup(
        _reply_origin(ctx), ticket_id, _reply_retry(ctx, ticket_id)))
    button = ("Close, Comment" if ctx.user_data.get("tk_close_after")
              else "Reply")
    _clear_reply_state(ctx, update)
    try:
        if update is not None and update.effective_chat is not None:
            sent = await ctx.bot.send_message(
                chat_id=update.effective_chat.id,
                text="⏱️ Timed out waiting for your reply. Tap "
                     f"{button} on the ticket again from /tickets.",
                reply_markup=markup,
            )
            if markup is not None and update.effective_user is not None:
                record_btn(ctx.application, update.effective_user.id, sent)
    except Exception as exc:
        logger.debug("tk-reply-timeout notice failed (non-fatal)", exc_info=exc)
    return ConversationHandler.END


async def _tk_reply_expect_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    await update.effective_message.reply_text(
        "I can only read text here: type your reply, or /cancel to stop.")
    return AWAIT_TICKET_REPLY


def _ticket_conversation() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[
            CallbackQueryHandler(tk_reply_start, pattern=fr"^{TK_REPLY}:\d+$"),
            CallbackQueryHandler(tk_close_with_comment_start, pattern=fr"^{TK_CLOSE_WITH_COMMENT}:\d+$"),
        ],
        states={
            AWAIT_TICKET_REPLY: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, tk_reply_text),
                MessageHandler(~filters.COMMAND, _tk_reply_expect_text),
            ],
            # TypeHandler, not MessageHandler(filters.ALL): message filters
            # reject callback-query updates, so the timeout never fired when
            # the flow's last update was a button tap.
            ConversationHandler.TIMEOUT: [
                TypeHandler(Update, tk_reply_timeout),
            ],
        },
        fallbacks=[CommandHandler("cancel", tk_reply_cancel)],
        name="ticket_reply",
        persistent=False,
        allow_reentry=True,
        conversation_timeout=TICKET_REPLY_TIMEOUT_S,  # idle clears tk_reply_id / tk_close_after
    )

FixAction = Literal["fix", "mark_failed"]


async def run_arr_action(
    media: dict,
    season: Optional[int],
    episode: Optional[int],
    radarr: Optional[RadarrClient],
    sonarr: Optional[SonarrClient],
    *,
    action: FixAction,
    allow_whole: bool = False,
) -> FixResult:
    """Run the configured Arr action against the media. `action="fix"` is the
    plain delete+search (Auto-fix); `action="mark_failed"` adds the blocklist
    step (Mark Failed). Returns FixResult (see fix_result.py for the
    ok/partial/failed status semantics and should_poll heuristic).
    A TV title with no episode (a whole season or show) is refused unless
    `allow_whole` is set; only apply_fix, the Admin's Fix, passes it, after
    its confirm step, with `season` as the scope (_FixContext.scope_season:
    None for a whole show, 0 for the Specials)."""
    op_label = "Auto-fix" if action == "fix" else "Mark Failed"
    try:
        if media["type"] == "movie":
            if not radarr:
                return FixResult.failed("The download system isn't set up for movies.")
            if action == "fix":
                return await radarr.auto_fix(media["tmdb_id"])
            return await radarr.mark_failed(media["tmdb_id"])
        if media["type"] == "tv":
            if not sonarr:
                return FixResult.failed("The download system isn't set up for shows.")
            if not episode and not allow_whole:
                # A whole season or show is refused unless the Admin's Fix
                # passes allow_whole.
                return FixResult.failed(
                    f"{op_label} only works on individual episodes, not whole seasons."
                )
            tvdb_id = media.get("tvdb_id")
            if not tvdb_id:
                return FixResult.failed("Couldn't find TVDb ID for this show.")
            if not episode:
                # The caller's scope as it is: 0 is the Specials.
                if action == "fix":
                    return await sonarr.auto_fix_scope(tvdb_id, season)
                return await sonarr.mark_failed_scope(tvdb_id, season)
            if action == "fix":
                return await sonarr.auto_fix_episode(tvdb_id, season, episode)
            return await sonarr.mark_failed_episode(tvdb_id, season, episode)
    except Exception as exc:
        logger.exception("%s failed", op_label)
        return FixResult.failed(user_friendly_message(exc))
    return FixResult.failed("Unknown media type.")


async def describe_fix_target(
    media: dict, season: Optional[int], episode: Optional[int],
    sonarr: Optional[SonarrClient], *, allow_whole: bool = False,
) -> str:
    """The file a Fix is about to delete, shown first so a wrong pick is
    visible. A movie: "Movie: <Title> (<Year>)" from the picked title
    ("couldn't check which movie this is" when the media carries no title). A TV episode: "Episode: " and the Sonarr episode (and
    any other episodes its file holds) the typed number resolves to; '' for
    whole seasons or when Sonarr is missing, "couldn't check" when the TVDb
    id is missing. With `allow_whole` (the Admin's Fix menu), a whole season
    or show gives the count of its episode files instead, such as "Season 2:
    10 episode files", with `season` as the scope (None for a whole show,
    0 for the Specials). Never raises."""
    if (allow_whole and media.get("type") == "tv" and not episode
            and sonarr is not None):
        if not media.get("tvdb_id"):
            return PREVIEW_UNKNOWN_SCOPE
        return await sonarr.describe_scope(media["tvdb_id"], season)
    if media.get("type") == "movie":
        title = media.get("title")
        if not title:
            return PREVIEW_UNKNOWN_MOVIE
        year = media.get("year")
        return f"Movie: {title} ({year})" if year else f"Movie: {title}"
    if (media.get("type") != "tv" or sonarr is None or not episode
            or season is None):
        return ""
    if not media.get("tvdb_id"):
        return PREVIEW_UNKNOWN
    try:
        return await sonarr.describe_episode(media["tvdb_id"], season, episode)
    except Exception:
        logger.warning("couldn't preview the Sonarr episode", exc_info=True)
        return PREVIEW_UNKNOWN


