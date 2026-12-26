"""/issue (new Ticket) conversation: search, pick media, pick season/episode, pick type,
take description, optional auto-fix offer (on a Subtitles Ticket for one
episode or a movie, with Bazarr set up, the Subtitle fix choice and its
language picker instead), submit to Seerr. Entered by typed
/issue or by the Tickets Hub's "Report a problem" button; a report started from
the Hub ends with "⬅️ Tickets" (plus Try again on errors), except when a
revoked Plex token shows the relink prompt instead."""
from __future__ import annotations

import html
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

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

from fix_result import FixResult, search_again_text
from http_util import user_friendly_message
from radarr import RadarrClient
from seerr import (CreatedIssue, PlexTokenInvalidError, SeerrClient,
                   has_4k_copy, with_specials_mark)
from settings import SettingsStore
from sonarr import SonarrClient
from fix_kinds import (KIND_AUTO_FIX, KIND_MARK_FAILED, KIND_REDOWNLOAD,
                       KIND_SUBTITLE_REPLACE, KIND_SUBTITLE_SEARCH,
                       KIND_SUBTITLE_SYNC, OUTCOME_REPEAT, OUTCOME_TIMEOUT)
from store import UserStore

from bot.callback_prefixes import (
    TICKET_AUTOFIX_CONFIRM,
    TICKET_AUTOFIX_OFFER,
    TICKET_CANCEL,
    TICKET_EPISODE,
    TICKET_EPISODE_PAGE,
    TICKET_MEDIA,
    TICKET_RESEARCH_PARENT,
    TICKET_SEASON,
    TICKET_SUBFIX_LANG,
    TICKET_SUBFIX_OFFER,
    ISSUE_TYPE,
    RQ_FROM_ISSUE_MARK,
    RQ_FROM_TICKET,
    TICKETS_REPORT,
)
from bot.hub import (back_button, end_flow, end_markup, hub_origin,
                     reply_end, set_hub_origin)
from bot.tickets_hub import TICKETS_HUB
from bot.title_languages import default_language
from bot.shared import (
    DECRYPT_FAILED_MSG,
    keycap_label,
    ticket_detail_kb,
    AUTOFIX_ELIGIBLE_TYPES,
    CONFIRM_AUTOFIX,
    DESCRIPTION,
    ISSUE_KEYS,
    ISSUE_OWNER_KEY,
    ISSUE_TYPE_AUDIO,
    ISSUE_TYPE_SUBTITLES,
    ISSUE_TYPES,
    OFFER_AUTOFIX,
    PICK_EPISODE,
    PICK_MEDIA,
    PICK_SEASON,
    PICK_SUBTITLE_FIX,
    PICK_SUBTITLE_LANG,
    PICK_TYPE,
    TITLE,
    RELINK_RESUME_EXECUTORS,
    format_media_label,
    is_season_zero_scope,
    require_seerr,
    edit_or_send,
    end_action,
    begin_submit,
    end_submit,
    submit_in_flight,
    flow_step_is_stale,
    force_end_flow_conversations,
    owns_draft,
    claim_draft,
    claimed_hub,
    draft_identity,
    refuse_replaced_draft,
    reply_after_write,
    send_typing,
    media_action_key,
    prompt_plex_relink,
    record_btn,
    try_begin_action,
    user_in_conversation,
    timeout_is_live,
)
from bot.plex_wait import PlexTarget, read_plex_target
from bot.transcode_tip import transcode_tip
from bot.subtitle_fix import (CHOICE_NONE, CHOICE_SYNC, CHOICE_WRONG,
                              ADMIN_NOT_FOLLOWED_LINE, FIX_KIND_FOR_CHOICE,
                              NOT_FOLLOWED_LINE,
                              PICKER_QUESTION, Refusal, language_buttons,
                              language_options, language_refusal, run_fix,
                              started_text, watch_line)
from bot.tickets import FixAction, describe_fix_target, run_arr_action
from telegram.helpers import escape_markdown
from const import (
    AUTOFIX_TIMEOUT_HOURS,
    db_time,
    EPISODE_BUTTONS_PER_ROW,
    EPISODE_PICKER_PAGE_SIZE,
    TICKET_FLOW_TIMEOUT_S,
    KB_BUTTONS_PER_ROW,
    SEARCH_RESULT_LIMIT,
    SEASON_BUTTONS_PER_ROW,
    TYPE_BUTTONS_PER_ROW,
)

logger = logging.getLogger("usher")

# New Ticket conversation


def _fixes_today(n: int) -> str:
    """'1 auto-fix today' or '3 auto-fixes today': the daily limit, in words."""
    return f"{n} auto-fix today" if n == 1 else f"{n} auto-fixes today"


def _tickets_origin(ctx) -> Optional[str]:
    """The Tickets Hub when this report was started from it, else None.
    Another Hub's mark (left by a flow such as the relink) never counts."""
    return TICKETS_HUB if hub_origin(ctx) == TICKETS_HUB else None


def _current_version(ctx) -> int:
    return ctx.user_data.get("search_version") or 0


def _bump_version(ctx) -> int:
    version = _current_version(ctx) + 1
    ctx.user_data["search_version"] = version
    return version


def _split_cb(data: str) -> tuple[Optional[int], list[str]]:
    """Split "prefix:version[:arg...]" into (version, args). The version is
    None when the callback has none or it is not a number."""
    parts = (data or "").split(":")
    try:
        return int(parts[1]), parts[2:]
    except (ValueError, IndexError):
        return None, parts[2:]


async def _refuse_stale(update, ctx) -> None:
    """End message for a tap on a menu from an older report. The newer
    report's own state is left alone (the caller returns None)."""
    await end_flow(
        update, ctx, "Search context changed since this keyboard appeared.",
        _tickets_origin(ctx), TICKETS_REPORT,
        typed_text=("Search context changed (you started a new /issue search "
                    "since this keyboard appeared). /issue to pick again."))


async def _answer_tap(q) -> None:
    """Answer a tap, and go on when the answer fails: a late answer raises, and
    the work behind the tap must not be stranded by it."""
    try:
        await q.answer()
    except TelegramError as exc:
        logger.debug("callback answer failed", exc_info=exc)


async def _is_stale(update, ctx, version: Optional[int]) -> bool:
    if version is not None and version == _current_version(ctx):
        return False
    await _refuse_stale(update, ctx)
    return True


def _report_ended(ctx) -> bool:
    """True when the report's draft is gone (a /cancel or a timeout cleared it
    while a step awaited): the step stops without a word, the end already
    said what it had to. A cancel keeps the version, so only this tells."""
    return not ctx.user_data.get("media")


# A step in a chat whose report a newer /issue in another chat replaced.
REPLACED_TEXT = ("That report was replaced by one you started in another chat. "
                 "/issue to start again.")


def _replaced(update, ctx) -> bool:
    """True when the report draft belongs to another chat's /issue."""
    return not owns_draft(ctx, update, ISSUE_OWNER_KEY)


def _clear_issue_state(ctx, *, keep_resume: bool = False,
                       keep_submit: bool = False) -> None:
    # keep_submit leaves a running submit's marker, which is its own: it pops
    # it when it finishes. A new report or a cancel passes it, so a /cancel
    # in the chat whose report is still being filed says so.
    for key in ISSUE_KEYS:
        if not (keep_submit and key == "submitting_ticket"):
            ctx.user_data.pop(key, None)
    # A resume marker for this flow's own submit is stale once the flow ends;
    # markers other flows left (a Request, a Ticket reply) stay. A NEW report
    # keeps it (keep_resume), flagged superseded: when the re-link finishes,
    # the resume then only tells the user the earlier report was not sent
    # (whether or not the new report is still open), instead of the report
    # vanishing without a word or being submitted from the new draft. An
    # already superseded marker belongs to the earlier report, not to this
    # flow, so ending the newer report (cancel, timeout, finish) leaves it:
    # only the resume itself consumes it.
    marker = ctx.user_data.get("relink_resume")
    if isinstance(marker, dict) and marker.get("kind") == "submit_ticket":
        if (marker.get("payload") or {}).get("superseded"):
            return
        if not keep_resume:
            ctx.user_data.pop("relink_resume", None)
        else:
            marker["payload"] = {**(marker.get("payload") or {}),
                                 "superseded": True}


async def _ticket_timeout(update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Conversation_timeout handler. Clears every user_data key the new-Ticket
    flow can populate so an abandoned conversation doesn't leak state for
    the life of the process (a stale research_parent otherwise resurfaces
    as a wrong search suggestion in the next /issue). A report that a newer
    /issue in another chat replaced ends quietly and leaves that draft."""
    if not timeout_is_live(ctx, update, "issue"):
        return ConversationHandler.END
    if _replaced(update, ctx):
        return ConversationHandler.END
    hub = _tickets_origin(ctx)
    _clear_issue_state(ctx)
    # Without a notice, text typed after the timeout hits a bot that forgot
    # the conversation and answers nothing at all.
    try:
        if update is not None and update.effective_chat is not None:
            if hub is None:
                await ctx.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text="⏱️ The /issue flow timed out. Start again with /issue.",
                )
            else:
                sent = await ctx.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text="⏱️ The report timed out.",
                    reply_markup=end_markup(hub, TICKETS_REPORT),
                )
                record_btn(ctx.application, update.effective_user.id, sent)
    except Exception as exc:
        logger.debug("new-Ticket timeout notice failed (non-fatal)", exc_info=exc)
    return ConversationHandler.END


async def _ticket_expect_text_title(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Non-text (photo/sticker/voice) sent where a title is expected. Without
    this the message vanished with no response at all."""
    await update.effective_message.reply_text(
        "I can only read text here: type the title, or /cancel to stop.")
    return TITLE


async def _ticket_expect_text_description(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Non-text sent where the description is expected (screenshots are the
    common case)."""
    await update.effective_message.reply_text(
        "I can only read text here: describe the problem in words "
        "(screenshots can't go on a ticket), or /cancel to stop.")
    return DESCRIPTION


def _new_ticket_conversation() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[
            CommandHandler("issue", ticket_start),
            CallbackQueryHandler(ticket_hub_report, pattern=fr"^{TICKETS_REPORT}$"),
        ],
        states={
            TITLE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, ticket_title),
                MessageHandler(~filters.COMMAND, _ticket_expect_text_title),
            ],
            PICK_MEDIA: [
                CallbackQueryHandler(ticket_pick_media, pattern=fr"^{TICKET_MEDIA}:"),
                CallbackQueryHandler(ticket_research_parent, pattern=fr"^{TICKET_RESEARCH_PARENT}:"),
            ],
            PICK_SEASON: [CallbackQueryHandler(ticket_pick_season, pattern=fr"^{TICKET_SEASON}:")],
            PICK_EPISODE: [
                CallbackQueryHandler(ticket_episode_page, pattern=fr"^{TICKET_EPISODE_PAGE}:"),
                CallbackQueryHandler(ticket_pick_episode, pattern=fr"^{TICKET_EPISODE}:"),
            ],
            PICK_TYPE: [CallbackQueryHandler(ticket_pick_type, pattern=fr"^{ISSUE_TYPE}:")],
            DESCRIPTION: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, ticket_description),
                MessageHandler(~filters.COMMAND, _ticket_expect_text_description),
            ],
            OFFER_AUTOFIX: [CallbackQueryHandler(ticket_offer_autofix, pattern=fr"^{TICKET_AUTOFIX_OFFER}:")],
            CONFIRM_AUTOFIX: [CallbackQueryHandler(ticket_confirm_autofix, pattern=fr"^{TICKET_AUTOFIX_CONFIRM}:")],
            PICK_SUBTITLE_FIX: [CallbackQueryHandler(
                ticket_subtitle_fix_offer, pattern=fr"^{TICKET_SUBFIX_OFFER}:")],
            PICK_SUBTITLE_LANG: [
                CallbackQueryHandler(ticket_subtitle_language,
                                     pattern=fr"^{TICKET_SUBFIX_LANG}:"),
                # Report to Admin on the picker is the offer's own button.
                CallbackQueryHandler(ticket_subtitle_fix_offer,
                                     pattern=fr"^{TICKET_SUBFIX_OFFER}:"),
            ],
            # TypeHandler, not MessageHandler(filters.ALL): PTB's message filters
            # reject callback-query updates, so a MessageHandler TIMEOUT
            # never fires when the flow was abandoned at a button step.
            ConversationHandler.TIMEOUT: [TypeHandler(Update, _ticket_timeout)],
        },
        fallbacks=[
            CommandHandler("cancel", ticket_cancel),
            CallbackQueryHandler(ticket_cancel, pattern=fr"^{TICKET_CANCEL}:"),
        ],
        per_user=True,
        per_chat=True,
        allow_reentry=True,
        name="issue",
        persistent=False,
        conversation_timeout=TICKET_FLOW_TIMEOUT_S,
    )


async def ticket_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    # A typed /issue is never a Hub flow, even if a Hub left its mark behind.
    _clear_issue_state(ctx, keep_resume=True, keep_submit=True)
    claim_draft(ctx, update, ISSUE_OWNER_KEY)
    set_hub_origin(ctx, None)
    # A restart makes every button of the earlier report stale, even before
    # this one runs a search.
    _bump_version(ctx)
    if await require_seerr(update, ctx) is None:
        return ConversationHandler.END
    # Full link gate at flow ENTRY: the old check only tested
    # for a Link, so a decrypt-failed or token-less one sailed
    # through the whole flow and died at submit with a misleading "lost
    # conversation state", discarding the typed description.
    store: UserStore = ctx.bot_data["store"]
    link = await store.get(update.effective_user.id)
    if link is None or (not link.plex_token
                        and not link.plex_token_decrypt_failed):
        await update.effective_message.reply_text(
            "DM me /link first so reports are filed as you. It's a quick "
            "Plex sign-in - no username needed."
        )
        return ConversationHandler.END
    if link.plex_token_decrypt_failed:
        await update.effective_message.reply_text(
            DECRYPT_FAILED_MSG
        )
        return ConversationHandler.END
    await update.effective_message.reply_text(
        "What movie or show is the issue with? (Reply with the title.)"
    )
    return TITLE


async def ticket_hub_report(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Tickets Hub "Report a problem": the /issue title prompt, edited into
    the tapped Hub message. Same gate as typed /issue; its refusals carry the
    back button."""
    q = update.callback_query
    await q.answer()
    force_end_flow_conversations(ctx, update)
    _clear_issue_state(ctx, keep_resume=True, keep_submit=True)
    claim_draft(ctx, update, ISSUE_OWNER_KEY, hub=TICKETS_HUB)
    set_hub_origin(ctx, TICKETS_HUB)
    _bump_version(ctx)
    if await require_seerr(update, ctx,
                           reply_markup=end_markup(TICKETS_HUB)) is None:
        return ConversationHandler.END
    store: UserStore = ctx.bot_data["store"]
    link = await store.get(update.effective_user.id)
    if link is None or (not link.plex_token
                        and not link.plex_token_decrypt_failed):
        await end_flow(update, ctx,
                       "DM me /link first so reports are filed as you. It's a quick "
                       "Plex sign-in - no username needed.", TICKETS_HUB)
        return ConversationHandler.END
    if link.plex_token_decrypt_failed:
        await end_flow(update, ctx, DECRYPT_FAILED_MSG, TICKETS_HUB)
        return ConversationHandler.END
    await edit_or_send(q, "What movie or show is the issue with? (Reply with the title.)")
    return TITLE


def _derive_parent_name(query: str) -> Optional[str]:
    """If query contains a title separator (' - ', ' — ', ' | ', ': '),
    return the part before the first one. Used to suggest a parent-show
    search when a movie title query returned no library matches."""
    for sep in [" - ", " — ", " | ", ": "]:
        if sep in query:
            parent = query.split(sep, 1)[0].strip()
            if len(parent) >= 3 and parent.lower() != query.strip().lower():
                return parent
    return None


async def _show_search_results(
    reply_method,
    ctx: ContextTypes.DEFAULT_TYPE,
    query: str,
    *,
    user_id: int,
) -> int:
    """Run a Seerr search for `query`, render the results as a list of
    title-buttons, and append a parent-show re-search button if no result
    is in Seerr's library. `reply_method` is an awaitable accepting
    (text, reply_markup=...) -- usually `message.reply_text` for new
    messages or `query.edit_message_text` for edits. `user_id` is needed
    to record the menu in the button gate's history. A search failure in a
    report started from the Tickets Hub carries Try again and the back
    button. A search that a newer search or report overtook while it ran,
    or whose draft was cleared meanwhile (a /cancel or a timeout), ends
    quietly (returns None) and leaves the newer one alone.

    The search's version is taken before the search runs and carried in
    callback_data, so a tap on an older list can't pull the wrong tmdb_id
    from a newer search_results dict."""
    seerr: SeerrClient = ctx.bot_data["seerr"]
    version = _bump_version(ctx)
    draft = draft_identity(ctx, ISSUE_OWNER_KEY)

    def stale() -> bool:
        return (_current_version(ctx) != version
                or draft_identity(ctx, ISSUE_OWNER_KEY) != draft)

    try:
        results = await seerr.search(query, limit=SEARCH_RESULT_LIMIT)
    except Exception as exc:
        if stale():
            return None
        logger.exception("search failed")
        text = f"Search failed. {user_friendly_message(exc)}"
        hub = _tickets_origin(ctx)
        await reply_end(ctx, reply_method, text, hub, TICKETS_REPORT,
                        user_id=user_id)
        return ConversationHandler.END
    if stale():
        return None
    if not results:
        await reply_method(
            f'No matches for "{query}". TMDB search is strict about '
            "spelling: try fewer words or a corrected title, or /cancel.")
        return TITLE

    # Build the message: numbered list with full titles, since Telegram can't
    # show long titles in inline buttons reliably (no line-wrap on most clients).
    lines = ["Pick which one:", ""]
    for i, r in enumerate(results, start=1):
        type_emoji = "🎬" if r.media_type == "movie" else "📺"
        line = f"{i}. {type_emoji} {r.title}"
        if r.year:
            line += f" ({r.year})"
        lines.append(line)

    # Build the keyboard: keycap-emoji buttons (1️⃣ 2️⃣ …), 3 per row max.
    # Three per row keeps each button wide enough to tap comfortably while
    # also keeping the keyboard compact (5 results → 3+2 grid).
    rows: list[list[InlineKeyboardButton]] = []
    btn_row: list[InlineKeyboardButton] = []
    for i, r in enumerate(results):
        btn_row.append(InlineKeyboardButton(
            keycap_label(i), callback_data=f"{TICKET_MEDIA}:{version}:{r.media_type}:{r.tmdb_id}",
        ))
        if len(btn_row) == KB_BUTTONS_PER_ROW:
            rows.append(btn_row)
            btn_row = []
    last_partial_row = btn_row  # may be empty or have 1-2 buttons

    # Parent-show re-search hint when nothing matched the library and the
    # query has an obvious separator. Kept on its own full-width row since
    # its label is much longer than a keycap.
    parent = None
    if all(r.seerr_media_id is None for r in results):
        parent = _derive_parent_name(query)
        if parent:
            ctx.user_data["research_parent"] = parent

    cancel_btn = InlineKeyboardButton(
        "🛑 Cancel", callback_data=f"{TICKET_CANCEL}:{version}")
    if parent:
        # Flush the last partial row, then parent on its own row, then Cancel.
        if last_partial_row:
            rows.append(last_partial_row)
        rows.append([InlineKeyboardButton(
            f'🔍 Search "{parent}" instead',
            callback_data=f"{TICKET_RESEARCH_PARENT}:{version}",
        )])
        rows.append([cancel_btn])
    else:
        # No parent button -- append Cancel to the last partial row if there's
        # room, else give it its own row.
        if last_partial_row and len(last_partial_row) < KB_BUTTONS_PER_ROW:
            last_partial_row.append(cancel_btn)
            rows.append(last_partial_row)
        else:
            if last_partial_row:
                rows.append(last_partial_row)
            rows.append([cancel_btn])

    ctx.user_data["search_results"] = {
        "version": version,
        "by_key": {(r.media_type, r.tmdb_id): r for r in results},
    }
    # Record the menu with the button gate, or it rejects every tap as stale
    # for any user who already has recorded button messages (e.g. ticket DMs).
    sent = await reply_method("\n".join(lines), reply_markup=InlineKeyboardMarkup(rows))
    record_btn(ctx.application, user_id, sent)
    return PICK_MEDIA


async def ticket_title(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if _replaced(update, ctx):
        return await refuse_replaced_draft(update, REPLACED_TEXT, ctx,
                                           ISSUE_OWNER_KEY)
    query = update.effective_message.text.strip()
    await send_typing(update, ctx)  # search can take seconds on a big library
    return await _show_search_results(
        update.effective_message.reply_text, ctx, query,
        user_id=update.effective_user.id,
    )


async def ticket_research_parent(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Re-run the search with the parent show name derived from the prior query."""
    q = update.callback_query
    await q.answer()
    version, _ = _split_cb(q.data)
    if await _is_stale(update, ctx, version):
        return None
    parent = ctx.user_data.get("research_parent")
    if not parent:
        await end_flow(update, ctx, "Lost search context.", _tickets_origin(ctx), TICKETS_REPORT,
                       typed_text="Lost search context. /issue to start over.")
        return ConversationHandler.END
    return await _show_search_results(
        q.edit_message_text, ctx, parent,
        user_id=update.effective_user.id,
    )


async def ticket_pick_media(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    try:
        _, version_s, media_type, tmdb_id_s = q.data.split(":")
        version = int(version_s)
        tmdb_id = int(tmdb_id_s)
    except (ValueError, AttributeError):
        await end_flow(update, ctx, "Couldn't parse selection.", _tickets_origin(ctx), TICKETS_REPORT,
                       typed_text="Couldn't parse selection. /issue to start over.")
        return ConversationHandler.END
    # Verify the embedded search version matches the current one. If the user
    # kicked off a new /issue search since this keyboard was built (allow_reentry
    # makes that easy), the in-flight pick mustn't resolve against the new
    # search_results dict.
    current = ctx.user_data.get("search_results") or {}
    if current.get("version") != version:
        # Refuse like every other step: the newer report stays live.
        await _refuse_stale(update, ctx)
        return None
    selected = (current.get("by_key") or {}).get((media_type, tmdb_id))
    if selected is None or selected.seerr_media_id is None:
        # The draft no longer names an earlier tapped show, so that show's
        # late season lookup is stale.
        ctx.user_data.pop("media", None)
        parent = ctx.user_data.get("research_parent")
        text = "That title isn't in the library yet (no Plex match / no prior request)."
        rows: list[list[InlineKeyboardButton]] = []
        if parent:
            text += (
                "\n\nIf this might be a special or movie of an existing show, "
                "try searching for the show:"
            )
            rows.append([InlineKeyboardButton(
                f'🔍 Search "{parent}" instead',
                callback_data=f"{TICKET_RESEARCH_PARENT}:{version}",
            )])
        # Not in the library is exactly what /request exists for: offer the
        # jump. The tap enters the request conversation (its entry point
        # force-ends this one). While the parent re-search keeps this
        # conversation open, the title travels via rq_jump_media so the
        # request flow doesn't re-fetch what we already know; when this
        # message ends the conversation no stash is left behind, because it
        # would make a later /trending tap on this title skip the
        # availability check, and the jump looks the title up instead.
        if selected is not None and parent:
            ctx.user_data["rq_jump_media"] = {
                "tmdb_id": tmdb_id,
                "title": selected.title,
                "year": selected.year,
            }
        if selected is not None:
            rows.append([InlineKeyboardButton(
                "📥 Request it instead",
                callback_data=(f"{RQ_FROM_TICKET}:{media_type}:{tmdb_id}"
                               f":{RQ_FROM_ISSUE_MARK}"),
            )])
        hub = _tickets_origin(ctx)
        if hub is None:
            text += "\n\nOr /issue to start over."
        else:
            rows.append([back_button(hub)])
        sent = await edit_or_send(
            q, text,
            reply_markup=InlineKeyboardMarkup(rows) if rows else None,
        )
        if rows:
            # Keep the re-search / request buttons live in the gate's history.
            record_btn(ctx.application, update.effective_user.id, sent)
        # END unless the parent re-search (which needs this conversation's
        # state) is offered. The "Request it instead" button is a request-
        # conversation ENTRY POINT, so it works after END too; staying
        # parked here just to host it produced a spurious "/issue timed
        # out" notice ten minutes after a terminal message.
        return PICK_MEDIA if parent else ConversationHandler.END
    ctx.user_data["media"] = {
        "type": media_type,
        "tmdb_id": tmdb_id,
        "seerr_media_id": selected.seerr_media_id,
        "title": selected.title,
        "year": selected.year,
        "status_4k": selected.status_4k,
    }
    if media_type == "tv":
        return await _show_season_picker(update, ctx)
    # A movie has no season or episode; none may carry over from a show.
    ctx.user_data["season"] = None
    ctx.user_data["episode"] = None
    return await _show_type_picker(update, ctx)


def _lookup_is_stale(ctx, media: dict, version: int) -> bool:
    """True when the report moved on while a Seerr lookup for `media` ran:
    another title was tapped on the list (the draft's media replaced, or
    dropped for a title not in the library), the draft was cleared (a /cancel
    or a timeout), or a newer search or report started (a new version)."""
    return (ctx.user_data.get("media") is not media
            or _current_version(ctx) != version)


async def _show_season_picker(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Look up the picked show's seasons and TVDb id, then show the season
    picker. A lookup the report moved on from (see _lookup_is_stale) changes
    nothing and ends quietly (returns None), failed or not."""
    q = update.callback_query
    seerr: SeerrClient = ctx.bot_data["seerr"]
    media = ctx.user_data["media"]
    version = _current_version(ctx)
    try:
        seasons, tvdb_id = await seerr.get_tv_seasons(media["tmdb_id"])
    except Exception as exc:
        if _lookup_is_stale(ctx, media, version):
            return None
        logger.exception("get_tv_seasons failed")
        await end_flow(update, ctx, f"Couldn't fetch seasons. {user_friendly_message(exc)}",
                       _tickets_origin(ctx), TICKETS_REPORT)
        return ConversationHandler.END
    if _lookup_is_stale(ctx, media, version):
        return None
    if not seasons:
        await end_flow(update, ctx, "No seasons found for this show.", _tickets_origin(ctx))
        return ConversationHandler.END
    media["tvdb_id"] = tvdb_id
    ctx.user_data["seasons"] = {s.season_number: s for s in seasons}
    rows = []
    row = []
    for s in seasons:
        # Season 0 is the Specials bucket; "S0" reads like a glitch.
        btn_label = "Specials" if s.season_number == 0 else f"S{s.season_number}"
        row.append(InlineKeyboardButton(btn_label, callback_data=f"{TICKET_SEASON}:{_current_version(ctx)}:{s.season_number}"))
        if len(row) == SEASON_BUTTONS_PER_ROW:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(
        "🛑 Cancel", callback_data=f"{TICKET_CANCEL}:{_current_version(ctx)}")])
    label = ctx.user_data["media"]["title"]
    if ctx.user_data["media"]["year"]:
        label += f" ({ctx.user_data['media']['year']})"
    # Re-record each flow step's edit so the menu stays in the newest slot of
    # the gate's history (a webhook DM burst mid-flow could otherwise evict it).
    # HTML + escape, never Markdown: a title like M*A*S*H or [REC] makes
    # Telegram reject the edit ("can't parse entities") and wipes the flow.
    sent = await q.edit_message_text(
        f"Selected: <b>{html.escape(label)}</b>\n\nWhich season?",
        reply_markup=InlineKeyboardMarkup(rows),
        parse_mode="HTML",
    )
    record_btn(ctx.application, update.effective_user.id, sent)
    return PICK_SEASON


async def ticket_pick_season(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    version, args = _split_cb(q.data)
    if await _is_stale(update, ctx, version):
        return None
    try:
        season = int(args[0])
    except (ValueError, IndexError):
        await end_flow(update, ctx, "Couldn't parse season.", _tickets_origin(ctx), TICKETS_REPORT,
                       typed_text="Couldn't parse season. /issue to start over.")
        return ConversationHandler.END
    ctx.user_data["season"] = season
    season_obj = ctx.user_data["seasons"].get(season)
    ep_count = season_obj.episode_count if season_obj else 0
    if ep_count <= 0:
        # No episode list available (announced season, or Seerr/Sonarr didn't
        # report a count): a picker would show only "Whole season" + Cancel,
        # so skip straight to the whole-season selection.
        ctx.user_data["episode"] = None
        return await _show_type_picker(update, ctx)
    return await _show_episode_page(update, ctx, season, ep_count, page=0)


def _episode_page_keyboard(season: int, ep_count: int, page: int,
                           version: int) -> InlineKeyboardMarkup:
    """One page of episode buttons. Paginated: Telegram rejects reply markup
    past 100 buttons, and long-running seasons (anime, soaps) can top that,
    which used to kill the flow and strand a dead season keyboard."""
    last_page = max(0, (ep_count - 1) // EPISODE_PICKER_PAGE_SIZE)
    page = max(0, min(page, last_page))
    start = page * EPISODE_PICKER_PAGE_SIZE + 1
    end = min(ep_count, start + EPISODE_PICKER_PAGE_SIZE - 1)
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for ep in range(start, end + 1):
        row.append(InlineKeyboardButton(f"E{ep}", callback_data=f"{TICKET_EPISODE}:{version}:{ep}"))
        if len(row) == EPISODE_BUTTONS_PER_ROW:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if last_page > 0:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton(
                "⬅️ Earlier",
                callback_data=f"{TICKET_EPISODE_PAGE}:{version}:{page - 1}"))
        if page < last_page:
            nav.append(InlineKeyboardButton(
                "➡️ Later",
                callback_data=f"{TICKET_EPISODE_PAGE}:{version}:{page + 1}"))
        rows.append(nav)
    rows.append([InlineKeyboardButton("📦 Whole season", callback_data=f"{TICKET_EPISODE}:{version}:0")])
    rows.append([InlineKeyboardButton(
        "🛑 Cancel", callback_data=f"{TICKET_CANCEL}:{version}")])
    return InlineKeyboardMarkup(rows)


async def _show_episode_page(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                             season: int, ep_count: int, page: int) -> int:
    q = update.callback_query
    season_label = "Specials" if season == 0 else f"Season {season}"
    sent = await q.edit_message_text(
        f"{season_label} - which episode?",
        reply_markup=_episode_page_keyboard(
            season, ep_count, page, _current_version(ctx)),
    )
    record_btn(ctx.application, update.effective_user.id, sent)
    return PICK_EPISODE


async def ticket_episode_page(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    version, args = _split_cb(q.data)
    if await _is_stale(update, ctx, version):
        return None
    try:
        page = int(args[0])
    except (ValueError, IndexError):
        await end_flow(update, ctx, "Couldn't parse selection.", _tickets_origin(ctx), TICKETS_REPORT,
                       typed_text="Couldn't parse selection. /issue to start over.")
        return ConversationHandler.END
    season = ctx.user_data.get("season")
    if season is None:
        # State evaporated (error-handler cleanup, restart) between pages.
        await end_flow(update, ctx, "That selection expired.", _tickets_origin(ctx), TICKETS_REPORT,
                       typed_text="That selection expired. /issue to start over.")
        return ConversationHandler.END
    season_obj = (ctx.user_data.get("seasons") or {}).get(season)
    ep_count = season_obj.episode_count if season_obj else 0
    return await _show_episode_page(update, ctx, season, ep_count, page)


async def ticket_pick_episode(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    version, args = _split_cb(q.data)
    if await _is_stale(update, ctx, version):
        return None
    try:
        ep = int(args[0])
    except (ValueError, IndexError):
        await end_flow(update, ctx, "Couldn't parse episode.", _tickets_origin(ctx), TICKETS_REPORT,
                       typed_text="Couldn't parse episode. /issue to start over.")
        return ConversationHandler.END
    # A stale or forged callback can carry a number the season doesn't have;
    # ep=0 is the whole-season button.
    season_obj = (ctx.user_data.get("seasons") or {}).get(ctx.user_data.get("season"))
    ep_count = season_obj.episode_count if season_obj else 0
    if ep < 0 or (ep_count > 0 and ep > ep_count):
        await end_flow(update, ctx, "That episode isn't in this season.", _tickets_origin(ctx), TICKETS_REPORT,
                       typed_text="That episode isn't in this season. /issue to start over.")
        return ConversationHandler.END
    # ep=0 means whole season
    ctx.user_data["episode"] = ep if ep > 0 else None
    return await _show_type_picker(update, ctx)


async def _show_type_picker(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    type_buttons = [
        InlineKeyboardButton(f"{e} {n}", callback_data=f"{ISSUE_TYPE}:{_current_version(ctx)}:{i}")
        for i, (e, n) in ISSUE_TYPES.items()
    ]
    rows = [type_buttons[i:i + TYPE_BUTTONS_PER_ROW]
            for i in range(0, len(type_buttons), TYPE_BUTTONS_PER_ROW)]
    rows.append([InlineKeyboardButton(
        "🛑 Cancel", callback_data=f"{TICKET_CANCEL}:{_current_version(ctx)}")])
    media = ctx.user_data["media"]
    label = media["title"]
    if media.get("year"):
        label += f" ({media['year']})"
    if media["type"] == "tv":
        season = ctx.user_data.get("season")
        ep = ctx.user_data.get("episode")
        season_label = "Specials" if season == 0 else f"S{int(season or 0):02d}"
        if ep is None:
            label += f" - {season_label} (whole season)"
        else:
            # Zero-padded like format_media_label so the same selection
            # doesn't change format between consecutive screens.
            label += f" - S{int(season or 0):02d}E{int(ep):02d}"
    # HTML + escape for the same reason as the season screen: raw titles
    # break Markdown entity parsing and kill the flow mid-edit.
    sent = await q.edit_message_text(
        f"Selected: <b>{html.escape(label)}</b>\n\nWhat kind of issue?",
        reply_markup=InlineKeyboardMarkup(rows),
        parse_mode="HTML",
    )
    record_btn(ctx.application, update.effective_user.id, sent)
    return PICK_TYPE


async def ticket_pick_type(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if _replaced(update, ctx):
        return await refuse_replaced_draft(update, REPLACED_TEXT, ctx,
                                           ISSUE_OWNER_KEY)
    q = update.callback_query
    await q.answer()
    version, args = _split_cb(q.data)
    if await _is_stale(update, ctx, version):
        return None
    try:
        issue_type = int(args[0])
    except (ValueError, IndexError):
        await end_flow(update, ctx, "Couldn't parse selection.", _tickets_origin(ctx), TICKETS_REPORT,
                       typed_text="Couldn't parse selection. /issue to start over.")
        return ConversationHandler.END
    if issue_type not in ISSUE_TYPES:
        await end_flow(update, ctx, "Unknown issue type.", _tickets_origin(ctx), TICKETS_REPORT,
                       typed_text="Unknown issue type. /issue to start over.")
        return ConversationHandler.END
    ctx.user_data["issue_type"] = issue_type
    emoji, name = ISSUE_TYPES[issue_type]
    await q.edit_message_text(
        f"Type: {emoji} *{name}*\n\nNow briefly describe what's wrong:",
        parse_mode="Markdown",
    )
    return DESCRIPTION


async def _reporter_tip(ctx, tg_id: int, media: dict,
                        season: Optional[int], episode: Optional[int],
                        recent) -> str:
    """The transcode tip plus a blank line, or "" when there is no tip. The
    offer is for one episode or a movie. A play from before `recent` (the
    newest Auto-fix, Redownload or Mark failed in the last 30 days, by
    anyone, on that movie or episode) gives no tip. Never raises."""
    try:
        link = await ctx.bot_data["store"].get(tg_id)
    except Exception:
        logger.warning("couldn't read the Link for the transcode tip",
                       exc_info=True)
        return ""
    tip = await transcode_tip(
        ctx.bot_data, link=link,
        media=media, season=season, episode=episode,
        fix_age_seconds=recent.age_seconds if recent else None)
    return f"{tip}\n\n" if tip else ""


async def ticket_description(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if _replaced(update, ctx):
        # The draft is another chat's report: its title must not get this
        # text, and an Auto-fix must not delete its file.
        return await refuse_replaced_draft(update, REPLACED_TEXT, ctx,
                                           ISSUE_OWNER_KEY)
    description = update.effective_message.text.strip()
    if not description:
        await update.effective_message.reply_text(
            "Description can't be empty. Send a short message, or /cancel."
        )
        return DESCRIPTION
    ctx.user_data["description"] = description
    # Decide whether to offer auto-fix
    issue_type = ctx.user_data.get("issue_type")
    # Snapshot the allowlist at handler entry so a mid-handler settings
    # reload can't shift the eligibility check to a stale set between this
    # read and the await on store.count_autofix_24h below.
    allowlist_snapshot: frozenset[int] = frozenset(ctx.bot_data.get("allowlist") or ())
    allow_all = bool(ctx.bot_data.get("autofix_allow_all"))
    store: UserStore = ctx.bot_data["store"]
    tg_id = update.effective_user.id
    media = ctx.user_data.get("media", {})
    episode = ctx.user_data.get("episode")
    # Whole-season TV picks are not auto-fixable; only individual episodes or
    # movies are. (The bot offers one episode or a whole season, with no
    # all-seasons button; a whole-show Ticket is made in Seerr's own UI.)
    is_whole_season = media.get("type") == "tv" and not episode
    is_admin = tg_id == ctx.bot_data.get("admin_id")
    eligible = (
        issue_type in AUTOFIX_ELIGIBLE_TYPES
        # The Admin has no Reporter offer: they fix from the Fix menu.
        and not is_admin
        and (allow_all or tg_id in allowlist_snapshot)
        and _has_arr_for_media(ctx)
        and not is_whole_season
    )
    if not eligible:
        return await _submit_ticket(update, ctx, autofix=False)
    if has_4k_copy(media.get("status_4k")):
        # Interim, until each server is known: an Auto-fix acts on the one
        # set up on the panel, which may not hold the copy the Reporter
        # watched. The reply names no copy: a Reporter may not see 4K.
        await update.effective_message.reply_text(FOUR_K_TO_ADMIN_TEXT)
        return await _submit_ticket(update, ctx, autofix=False)
    settings_store: SettingsStore = ctx.bot_data["settings_store"]
    s = settings_store.settings
    if s.daily_autofix_unlimited:
        remaining_msg = ""
    else:
        daily_limit = s.daily_autofix_limit
        used = await store.count_autofix_24h(tg_id)
        if used >= daily_limit:
            await update.effective_message.reply_text(
                f"(You've used your {_fixes_today(daily_limit)}; "
                f"submitting the Ticket without auto-fix.)"
            )
            return await _submit_ticket(update, ctx, autofix=False)
        remaining_msg = f"\n(Auto-fixes remaining today: {daily_limit - used})"
    # The offer a Subtitles Ticket gets with the subtitle service set up is
    # the subtitle choice (_offer_subtitle_fix); every other offer is the
    # delete-and-search one.
    subtitle_offer = (issue_type == ISSUE_TYPE_SUBTITLES
                      and ctx.bot_data.get("bazarr") is not None)
    # The tip is hidden only by a Fix that replaced the video file, so a
    # subtitle Fix newer than that does not count for it. The delete-and-search
    # offer's warning is about that same Fix; the subtitle choice's warning is
    # about the newest subtitle Fix, so an Auto-fix does not show above it and
    # a subtitle Fix does not hide an older Auto-fix from a video Ticket.
    video_fix_for_tip = None
    recent = None
    if media.get("type") in ("movie", "tv") and "tmdb_id" in media:
        is_tv = media["type"] == "tv"
        fix_season = ctx.user_data.get("season") if is_tv else None
        fix_episode = episode if is_tv else None
        video_fix_for_tip = await store.recent_fix_event(
            media["type"], media["tmdb_id"], fix_season, fix_episode,
            kinds=_VIDEO_KINDS)
        recent = video_fix_for_tip
        if subtitle_offer:
            recent = await store.recent_fix_event(
                media["type"], media["tmdb_id"], fix_season, fix_episode,
                kinds=_SUBTITLE_KINDS)
    # The offer's buttons carry the version of the draft that started the
    # lookup, never a newer one.
    version = _current_version(ctx)
    tip = await _reporter_tip(ctx, tg_id, media,
                              ctx.user_data.get("season"), episode,
                              video_fix_for_tip)
    if _replaced(update, ctx):
        # Another chat's /issue took the draft while the tip was looked up.
        return await refuse_replaced_draft(update, REPLACED_TEXT, ctx,
                                           ISSUE_OWNER_KEY)
    if _current_version(ctx) != version:
        # A newer report in this chat replaced this one meanwhile.
        return None
    if subtitle_offer:
        return await _offer_subtitle_fix(update, ctx, recent, remaining_msg,
                                         tip, version)
    skips_release = _auto_fix_skips_release(issue_type)
    report_btn = InlineKeyboardButton(
        "📨 Report to Admin",
        callback_data=f"{TICKET_AUTOFIX_OFFER}:{version}:no")
    if recent:
        rows = [[
            report_btn,
            InlineKeyboardButton(
                "Try auto-fix anyway",
                callback_data=f"{TICKET_AUTOFIX_OFFER}:{version}:yes"),
        ]]
        question = (
            f"{tip}{_retry_warning(recent, skips_release=skips_release)}\n\n"
            f"Try auto-fix anyway? This will {_auto_fix_effect(skips_release)}."
        )
    else:
        rows = [[
            InlineKeyboardButton(
                "✅ Try auto-fix",
                callback_data=f"{TICKET_AUTOFIX_OFFER}:{version}:yes"),
            report_btn,
        ]]
        question = f"{tip}Try to auto-fix? This will {_auto_fix_effect(skips_release)}."
    sent = await update.effective_message.reply_text(
        f"{question}{remaining_msg}",
        reply_markup=InlineKeyboardMarkup(rows),
    )
    record_btn(ctx.application, update.effective_user.id, sent)
    return OFFER_AUTOFIX


# A Reporter's reply when the title has a 4K copy (see ticket_description).
FOUR_K_TO_ADMIN_TEXT = ("(The admin will look at this one: submitting the "
                        "Ticket without auto-fix.)")

_FIX_KIND_NAMES = {KIND_AUTO_FIX: "An Auto-fix",
                   KIND_REDOWNLOAD: "A Redownload",
                   KIND_MARK_FAILED: "A Mark Failed",
                   KIND_SUBTITLE_SEARCH: "A subtitle search",
                   KIND_SUBTITLE_REPLACE: "A subtitle replacement",
                   KIND_SUBTITLE_SYNC: "A subtitle sync"}
_SUBTITLE_KINDS = (KIND_SUBTITLE_SEARCH, KIND_SUBTITLE_REPLACE,
                   KIND_SUBTITLE_SYNC)
_VIDEO_KINDS = (KIND_AUTO_FIX, KIND_REDOWNLOAD, KIND_MARK_FAILED)


def _fix_age_text(seconds: int) -> str:
    if seconds < 3600:
        return "less than an hour ago"
    if seconds < 86400:
        hours = seconds // 3600
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    days = seconds // 86400
    return f"{days} day{'s' if days != 1 else ''} ago"


def _auto_fix_skips_release(issue_type) -> bool:
    """An Audio Ticket's Auto-fix is a Mark failed: it blocklists the current
    release when its grab can be identified, so that wrong-language release is
    not grabbed again. When its grab can't be found, nothing is blocklisted and
    the file is still deleted and searched again. If Radarr or Sonarr can't be
    read or the blocklist call fails, the Auto-fix fails, nothing is deleted
    and the use is given back."""
    return issue_type == ISSUE_TYPE_AUDIO


def _auto_fix_action(issue_type) -> FixAction:
    return "mark_failed" if _auto_fix_skips_release(issue_type) else "fix"


def _auto_fix_effect(skips_release: bool, *, confirming: bool = False) -> str:
    """What an Auto-fix does, as the offer ("delete the file ... a new
    search") and the confirmation ("delete the current file ... a new
    download", in Markdown) say it, with one wording for the Audio skip."""
    delete = "*delete the current file* from disk" if confirming else "delete the file"
    new = "download" if confirming else "search"
    skip = ", skip this release if it can be identified" if skips_release else ""
    return f"{delete}{skip} and trigger a new {new}"


def _retry_warning(event, *, skips_release: bool = False) -> str:
    kind = _FIX_KIND_NAMES.get(event.kind, "A Fix")
    if event.kind in _SUBTITLE_KINDS:
        # It left the video alone, so "the same file" would be wrong.
        text = f"⚠️ {kind} ran on this title {_fix_age_text(event.age_seconds)}."
        if event.outcome == OUTCOME_TIMEOUT:
            text += {KIND_SUBTITLE_SEARCH: " It found no subtitle.",
                     KIND_SUBTITLE_REPLACE: " It found no new subtitle.",
                     KIND_SUBTITLE_SYNC: " It could not be confirmed."
                     }[event.kind]
        return text
    text = (f"⚠️ {kind} ran on this title {_fix_age_text(event.age_seconds)}, "
            f"and another Auto-fix may grab the same file.")
    if event.outcome == OUTCOME_REPEAT:
        text += " It came back as a repeat."
    if skips_release:
        # The earlier Fix may or may not have blocklisted anything (an Audio
        # Mark failed and a plain Auto-fix are logged alike), so the warning
        # stays and this Auto-fix's own try is added.
        text += " This one will try to skip the release now on disk."
    return text


def _has_arr_for_media(ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    media = ctx.user_data.get("media", {})
    if media.get("type") == "movie":
        return ctx.bot_data.get("radarr") is not None
    if media.get("type") == "tv":
        return ctx.bot_data.get("sonarr") is not None and media.get("tvdb_id") is not None
    return False


async def ticket_offer_autofix(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if _replaced(update, ctx):
        return await refuse_replaced_draft(update, REPLACED_TEXT, ctx,
                                           ISSUE_OWNER_KEY)
    q = update.callback_query
    version, args = _split_cb(q.data)
    # Before the first await, so a submit's marker is set before the tap is
    # answered (_submit_ticket answers it once the marker is held).
    if version is None or version != _current_version(ctx):
        await q.answer()
        await _is_stale(update, ctx, version)
        return None
    choice = args[0] if args else ""
    if choice == "no":
        return await _submit_ticket(
            update, ctx, autofix=False, answer_tap=True,
            before_edit="Got it. Submitting your report without auto-fix.")
    await q.answer()
    rows = [[
        InlineKeyboardButton("⚠️ Yes, delete & re-search", callback_data=f"{TICKET_AUTOFIX_CONFIRM}:{version}:yes"),
        InlineKeyboardButton("No, report to Admin", callback_data=f"{TICKET_AUTOFIX_CONFIRM}:{version}:no"),
    ]]
    # Edit BEFORE the Sonarr read: strips the Yes/No choices while it runs.
    await q.edit_message_text("Checking which file this will delete...")
    media = ctx.user_data.get("media") or {}
    season, episode = ctx.user_data.get("season"), ctx.user_data.get("episode")
    target = await describe_fix_target(
        media, season, episode, ctx.bot_data.get("sonarr"))
    lines = []
    if media.get("type") == "tv":
        # The Sonarr line names the episode only, or nothing it can't check.
        lines.append("Show: " + format_media_label(
            media.get("title") or "", media.get("year") or "",
            season=season, episode=episode))
    if target:
        lines.append(target)
    target_text = (escape_markdown("\n".join(lines)) + "\n\n") if lines else ""
    effect = _auto_fix_effect(
        _auto_fix_skips_release(ctx.user_data.get("issue_type")),
        confirming=True)
    sent = await q.edit_message_text(
        f"{target_text}⚠️ This will {effect}. Confirm?",
        reply_markup=InlineKeyboardMarkup(rows),
        parse_mode="Markdown",
    )
    record_btn(ctx.application, update.effective_user.id, sent)
    return CONFIRM_AUTOFIX


async def ticket_confirm_autofix(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if _replaced(update, ctx):
        return await refuse_replaced_draft(update, REPLACED_TEXT, ctx,
                                           ISSUE_OWNER_KEY)
    q = update.callback_query
    version, args = _split_cb(q.data)
    if version is None or version != _current_version(ctx):
        await q.answer()
        await _is_stale(update, ctx, version)
        return None
    choice = args[0] if args else ""
    if choice == "no":
        return await _submit_ticket(
            update, ctx, autofix=False, answer_tap=True,
            before_edit="Skipping auto-fix. Submitting your report.")
    return await _submit_ticket(
        update, ctx, autofix=True, answer_tap=True,
        before_edit="Submitting your report and triggering auto-fix...")


# The Subtitle fix choice (a Subtitles Ticket on one episode or a movie, with
# the subtitle service set up): what is wrong, then the language, then the
# report is filed and the search starts (see bot/subtitle_fix.py).

# What the "submitting" message says, by choice.
_SUBMIT_TEXT = {
    CHOICE_NONE: "Submitting your report and starting the subtitle search...",
    CHOICE_WRONG: "Submitting your report and replacing the subtitles...",
    CHOICE_SYNC: "Submitting your report and syncing the subtitles..."}


async def _offer_subtitle_fix(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                              recent, remaining_msg: str, tip: str,
                              version: int) -> int:
    """The choice that replaces the delete-and-search offer on a Subtitles
    Ticket: No subtitles, Wrong subtitles, Out of sync, Report to Admin. A Fix
    that ran on the title recently is named above the question, and the
    transcode tip (when there is one) starts the message. `version` is the
    draft's version from before the tip lookup."""

    def btn(text: str, choice: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(
            text, callback_data=f"{TICKET_SUBFIX_OFFER}:{version}:{choice}")

    rows = [[btn("🔎 No subtitles", CHOICE_NONE)],
            [btn("Wrong subtitles", CHOICE_WRONG),
             btn("Out of sync", CHOICE_SYNC)],
            [btn("📨 Report to Admin", "no")]]
    warning = f"{_retry_warning(recent)}\n\n" if recent else ""
    sent = await update.effective_message.reply_text(
        f"{tip}{warning}What's wrong with the subtitles? I'll fix it without "
        f"touching the video.{remaining_msg}",
        reply_markup=InlineKeyboardMarkup(rows))
    record_btn(ctx.application, update.effective_user.id, sent)
    return PICK_SUBTITLE_FIX


async def ticket_subtitle_fix_offer(update: Update,
                                    ctx: ContextTypes.DEFAULT_TYPE):
    """A tap on the Subtitle fix choice. No subtitles, Wrong subtitles and Out
    of sync all continue with the language (the User's only one, else a
    picker); Report to Admin files the report with no fix."""
    if _replaced(update, ctx):
        return await refuse_replaced_draft(update, REPLACED_TEXT, ctx,
                                           ISSUE_OWNER_KEY)
    q = update.callback_query
    version, args = _split_cb(q.data)
    if version is None or version != _current_version(ctx):
        await q.answer()
        await _is_stale(update, ctx, version)
        return None
    choice = args[0] if args else ""
    if choice == "no":
        return await _submit_ticket(
            update, ctx, autofix=False, answer_tap=True,
            before_edit="Got it. Submitting your report without a fix.")
    if choice not in FIX_KIND_FOR_CHOICE:
        await q.answer()
        return None
    # No submit marker is held while the reads below run: a /cancel typed
    # then must still cancel the report (the marker is taken by the submit).
    await _answer_tap(q)
    ctx.user_data["subtitle_choice"] = choice
    store: UserStore = ctx.bot_data["store"]
    try:
        langs = await store.effective_subtitle_languages(
            update.effective_user.id, default_language(ctx.bot_data))
    except Exception:
        logger.exception("couldn't read the Subtitle languages")
        langs = []
    # The read above can outlive a newer report: check again.
    if _replaced(update, ctx):
        return await refuse_replaced_draft(update, REPLACED_TEXT, ctx,
                                           ISSUE_OWNER_KEY)
    if version != _current_version(ctx):
        await _is_stale(update, ctx, version)
        return None
    if _report_ended(ctx):
        return None
    if len(langs) == 1:
        # Edit BEFORE the Radarr, Sonarr and subtitle service reads:
        # strips the choice buttons while they run.
        await q.edit_message_text("Checking the subtitles...")
        refusal = await language_refusal(
            ctx.bot_data, ctx.user_data.get("media") or {},
            ctx.user_data.get("season"), ctx.user_data.get("episode"),
            choice, langs[0])
        # Those reads can outlive a newer report, or a /cancel: check again.
        if _replaced(update, ctx):
            return await refuse_replaced_draft(update, REPLACED_TEXT, ctx,
                                               ISSUE_OWNER_KEY)
        if version != _current_version(ctx):
            await _is_stale(update, ctx, version)
            return None
        if _report_ended(ctx):
            return None
        if refusal is not None:
            return await _refuse_language(update, ctx, version, refusal,
                                          PICK_SUBTITLE_FIX)
        ctx.user_data["subtitle_lang"] = langs[0]
        return await _submit_ticket(update, ctx, autofix=True,
                                    before_edit=_SUBMIT_TEXT[choice])
    await q.edit_message_text("Looking up the subtitle languages...")
    options = await language_options(
        ctx.bot_data, ctx.user_data.get("media") or {},
        ctx.user_data.get("season"), ctx.user_data.get("episode"), langs)
    if _replaced(update, ctx):
        return await refuse_replaced_draft(update, REPLACED_TEXT, ctx,
                                           ISSUE_OWNER_KEY)
    if version != _current_version(ctx):
        await _is_stale(update, ctx, version)
        return None
    if not options:
        return await _submit_ticket(
            update, ctx, autofix=False,
            before_edit="I couldn't load the subtitle languages, so I'm "
                        "sending your report to the Admin without a fix.")
    ctx.user_data["subtitle_offered"] = [code for code, _ in options]
    rows = language_buttons(
        options, lambda code: f"{TICKET_SUBFIX_LANG}:{version}:{code}")
    rows.append([InlineKeyboardButton(
        "📨 Report to Admin",
        callback_data=f"{TICKET_SUBFIX_OFFER}:{version}:no")])
    sent = await q.edit_message_text(
        PICKER_QUESTION[choice], reply_markup=InlineKeyboardMarkup(rows))
    record_btn(ctx.application, update.effective_user.id, sent)
    return PICK_SUBTITLE_LANG


async def _refuse_language(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                           version: int, refusal: Refusal, state: int) -> int:
    """Tell the Reporter why the language cannot be fixed and offer Report to
    Admin (and No subtitles, or Wrong subtitles and Out of sync, when they
    apply): no report is filed, nothing starts, no use is spent."""
    if _replaced(update, ctx):
        return await refuse_replaced_draft(update, REPLACED_TEXT, ctx,
                                           ISSUE_OWNER_KEY)
    if version != _current_version(ctx):
        await _is_stale(update, ctx, version)
        return None
    rows = []
    if refusal.offer_missing:
        rows.append([InlineKeyboardButton(
            "🔎 No subtitles",
            callback_data=f"{TICKET_SUBFIX_OFFER}:{version}:{CHOICE_NONE}")])
    if refusal.offer_fixes:
        rows.append([
            InlineKeyboardButton(
                "Wrong subtitles",
                callback_data=f"{TICKET_SUBFIX_OFFER}:{version}:{CHOICE_WRONG}"),
            InlineKeyboardButton(
                "Out of sync",
                callback_data=f"{TICKET_SUBFIX_OFFER}:{version}:{CHOICE_SYNC}")])
    rows.append([InlineKeyboardButton(
        "📨 Report to Admin",
        callback_data=f"{TICKET_SUBFIX_OFFER}:{version}:no")])
    sent = await update.callback_query.edit_message_text(
        refusal.text, reply_markup=InlineKeyboardMarkup(rows))
    record_btn(ctx.application, update.effective_user.id, sent)
    return state


async def ticket_subtitle_language(update: Update,
                                   ctx: ContextTypes.DEFAULT_TYPE):
    """A tap on a language in the picker: only a language the picker offered
    counts. The report is filed and the search for it starts."""
    if _replaced(update, ctx):
        return await refuse_replaced_draft(update, REPLACED_TEXT, ctx,
                                           ISSUE_OWNER_KEY)
    q = update.callback_query
    version, args = _split_cb(q.data)
    if version is None or version != _current_version(ctx):
        await q.answer()
        await _is_stale(update, ctx, version)
        return None
    code = args[0] if args else ""
    if code not in (ctx.user_data.get("subtitle_offered") or ()):
        await q.answer()
        return None
    choice = ctx.user_data.get("subtitle_choice")
    if choice not in FIX_KIND_FOR_CHOICE:
        choice = CHOICE_NONE
    # No submit marker is held during the check: a /cancel typed then must
    # still cancel the report (the marker is taken by the submit).
    await _answer_tap(q)
    # Edit BEFORE the Radarr, Sonarr and subtitle service reads: strips
    # the language buttons while they run.
    await q.edit_message_text("Checking the subtitles...")
    refusal = await language_refusal(
        ctx.bot_data, ctx.user_data.get("media") or {},
        ctx.user_data.get("season"), ctx.user_data.get("episode"),
        choice, code)
    # Those reads can outlive a newer report, or a /cancel: check again.
    if _replaced(update, ctx):
        return await refuse_replaced_draft(update, REPLACED_TEXT, ctx,
                                           ISSUE_OWNER_KEY)
    if version != _current_version(ctx):
        await _is_stale(update, ctx, version)
        return None
    if _report_ended(ctx):
        return None
    if refusal is not None:
        return await _refuse_language(update, ctx, version, refusal,
                                      PICK_SUBTITLE_LANG)
    ctx.user_data["subtitle_lang"] = code
    return await _submit_ticket(update, ctx, autofix=True,
                                before_edit=_SUBMIT_TEXT[choice])


_FIX_NOTE_RAN = (
    "Auto-fix requested by reporter: a fresh download was started automatically. "
    "This can take a while to finish and reappear in Plex.")
_FIX_NOTE_SKIPPED = "Auto-fix requested by reporter but skipped: "
_FIX_NOTE_FAILED = "Auto-fix requested by reporter but it failed"
_FIX_NOTE_NO_SEARCH = ("Auto-fix requested by reporter: it ran, but Usher could "
                       "not confirm that a fresh download was started")


def _draft_snapshot(ctx) -> dict:
    """Every draft value a submit files, read at once. A newer /issue (here
    or in another chat) rewrites these keys while the submit awaits."""
    return {
        "media": dict(ctx.user_data.get("media") or {}),
        "issue_type": ctx.user_data.get("issue_type"),
        "description": ctx.user_data.get("description", ""),
        "season": ctx.user_data.get("season"),
        "episode": ctx.user_data.get("episode"),
        "hub": _tickets_origin(ctx),
        "subtitle_lang": ctx.user_data.get("subtitle_lang"),
        "subtitle_choice": ctx.user_data.get("subtitle_choice"),
    }


async def _submit_ticket(
    update: Update,
    ctx: ContextTypes.DEFAULT_TYPE,
    *,
    autofix: bool,
    before_edit: Optional[str] = None,
    resumed: bool = False,
    answer_tap: bool = False,
) -> int:
    """Double-tap guard around the real submit: with
    concurrent_updates(True), a second confirm tap runs in parallel and
    would file a duplicate Seerr Ticket. user_data is shared across the
    user's updates and there is no await between check and set. before_edit
    is the text the confirm message is edited to once the submit is claimed.
    `resumed` is the relink resume, which runs in the private chat and has
    already checked that the draft is the one its marker was written for, so
    the draft's owner chat (maybe a group) is not this chat's to check.
    `answer_tap` answers the tapped button once the marker is held (or the tap
    is found to be a second one): answering first would let a Cancel arrive
    before the marker."""
    if not resumed and _replaced(update, ctx):
        return await refuse_replaced_draft(update, REPLACED_TEXT, ctx,
                                           ISSUE_OWNER_KEY)
    # The marker holds the identity of this report's draft (owner chat plus
    # a per-draft id), not the user's flow generation, which a command in
    # another chat bumps between two taps: it blocks only this report's
    # double tap, and a /issue started while this one is still submitting has
    # a draft of its own and is not blocked.
    marker = begin_submit(ctx, "submitting_ticket", ISSUE_OWNER_KEY)
    if marker is None:
        if answer_tap:
            await _answer_tap(update.callback_query)
        return ConversationHandler.END
    # Read before the first await: see _draft_snapshot.
    snap = _draft_snapshot(ctx)
    try:
        if answer_tap:
            await _answer_tap(update.callback_query)
        if before_edit is not None:
            # Edited only now the marker is set: a Cancel button tapped while
            # this edit is in flight must find the submit already running.
            await update.callback_query.edit_message_text(before_edit)
        return await _submit_ticket_inner(update, ctx, autofix=autofix,
                                          draft=marker[0], snap=snap)
    finally:
        # Only our own marker: a newer report's submit may have replaced it.
        end_submit(ctx, "submitting_ticket", marker)


async def _read_plex_target_for(ctx, ticket_id: int, media_type: str,
                                season: Optional[int],
                                episode: Optional[int]) -> PlexTarget:
    """Where Plex keeps the title of a just-filed Ticket (its rating key comes
    from Seerr's copy of the Ticket). With no Plex connection this is the
    non-waiting target and Seerr is not asked. Never raises."""
    plex = ctx.bot_data.get("plex_server")
    if plex is None:
        return PlexTarget()
    rating_key = None
    try:
        rating_key = (await ctx.bot_data["seerr"].get_issue(ticket_id)).rating_key
    except Exception:
        logger.warning("couldn't read the Plex rating key for ticket #%d",
                       ticket_id, exc_info=True)
    return await read_plex_target(plex, rating_key=rating_key,
                                  media_type=media_type, season=season,
                                  episode=episode)


_SUB_NOTE_SKIPPED = "Subtitle fix requested by reporter but skipped: "
_SUB_NOTE_FAILED = "Subtitle fix requested by reporter but it did not start"


@dataclass
class _SubtitleFixRun:
    """What the Subtitle fix step did, for the submit's reply, the note on
    the Seerr Ticket and the poller row (None when no search is being
    watched)."""
    lines: list[str]
    note: str
    pending_id: Optional[int] = None


async def _run_subtitle_fix(ctx, update: Update, created: CreatedIssue,
                            media: dict, season: Optional[int],
                            episode: Optional[int], language: str,
                            label: str, quota: Optional[int],
                            choice: str = CHOICE_NONE) -> _SubtitleFixRun:
    """The Subtitle fix of a just-filed Ticket: the per-title lock, a daily
    use reserved in the same write as the count (`quota`, None when the
    Reporter is not limited), and the fix started via run_fix.
    `choice` says which fix: No subtitles (a search), Wrong subtitles (a
    replace) or Out of sync (a sync). A Fix that did not start gives the use
    back. One that may have started (its answer was lost) keeps the use and is
    watched like one that did when its poll row can be saved. A fix for the
    same title and language while another is pending is refused and spends no
    use. Never raises."""
    store: UserStore = ctx.bot_data["store"]
    user_id = update.effective_user.id
    media_key = media_action_key(media)
    if not try_begin_action(ctx, media_key):
        return _SubtitleFixRun(
            ["⚠️ Subtitle fix skipped: another fix for this title is already "
             "running."],
            _SUB_NOTE_SKIPPED + "another fix for this title was already "
                                "running.")
    event_id: Optional[int] = None
    try:
        try:
            event_id = await store.log_autofix(
                user_id, media["type"], media["tmdb_id"], season=season,
                episode=episode, kind=FIX_KIND_FOR_CHOICE[choice], limit=quota)
        except Exception as exc:
            logger.exception("subtitle fix: couldn't log the Fix")
            msg = user_friendly_message(exc)
            return _SubtitleFixRun(
                [f"⚠️ Subtitle fix didn't run: {msg}"],
                f"{_SUB_NOTE_FAILED}: {msg}")
        if event_id is None:
            return _SubtitleFixRun(
                [f"⚠️ Subtitle fix skipped: you've used your "
                 f"{_fixes_today(quota)}."],
                _SUB_NOTE_SKIPPED + "the reporter's daily Auto-fix limit was "
                                    "reached.")
        run = await run_fix(
            ctx.bot_data, store, user_id=user_id,
            chat_id=update.effective_chat.id, media=media, season=season,
            episode=episode, language=language, label=label,
            ticket_id=created.id, ticket_url=created.url, choice=choice,
            event_id=event_id)
        if not run.started:
            return _SubtitleFixRun(
                [f"⚠️ Subtitle fix didn't run: {run.message}"],
                f"{_SUB_NOTE_FAILED}: {run.message}")
        lines, note = started_text(choice, run.outcome, run.name)
        lines.append(watch_line(choice) if run.pending_id is not None
                     else ADMIN_NOT_FOLLOWED_LINE
                     if user_id == ctx.bot_data.get("admin_id")
                     else NOT_FOLLOWED_LINE)
        return _SubtitleFixRun(lines, note, run.pending_id)
    finally:
        end_action(ctx, media_key)


async def _submit_ticket_inner(
    update: Update,
    ctx: ContextTypes.DEFAULT_TYPE,
    *,
    autofix: bool,
    draft: Optional[tuple] = None,
    snap: Optional[dict] = None,
) -> int:
    """`draft` is the identity (draft_identity) of the report being filed,
    taken when the submit was claimed, and `snap` its _draft_snapshot taken
    then; the current ones when not given."""
    if draft is None:
        draft = draft_identity(ctx, ISSUE_OWNER_KEY)
    if snap is None:
        snap = _draft_snapshot(ctx)
    await send_typing(update, ctx)  # Seerr create + optional Arr calls are slow
    store: UserStore = ctx.bot_data["store"]
    seerr: SeerrClient = ctx.bot_data["seerr"]
    radarr: Optional[RadarrClient] = ctx.bot_data.get("radarr")
    sonarr: Optional[SonarrClient] = ctx.bot_data.get("sonarr")

    media = snap["media"]
    issue_type = snap["issue_type"]
    description = snap["description"]
    season = snap["season"]
    episode = snap["episode"]

    hub = snap["hub"]
    link = await store.get(update.effective_user.id)
    if not (link and link.plex_token and issue_type and media):
        await end_flow(
            update, ctx, "Lost conversation state or your Plex link is incomplete.",
            hub, TICKETS_REPORT, edit=False,
            typed_text=("Lost conversation state or your /link is incomplete. "
                        "/link then /issue to start over."))
        return ConversationHandler.END

    whole_specials_report = is_season_zero_scope(media["type"], season, episode)
    # A season 0 Ticket with no episode is the Specials or a whole show: the
    # mark in the Ticket's own record keeps a whole-Specials Ticket the
    # Specials for the Admin's Fix, whatever happens to the local writes below.
    full_message = (with_specials_mark(description) if whole_specials_report
                    else description)

    # 1. Create the Ticket in Seerr first
    try:
        created: CreatedIssue = await seerr.create_issue(
            issue_type=issue_type,
            message=full_message,
            seerr_media_id=media["seerr_media_id"],
            media_type=media["type"],
            problem_season=season if media["type"] == "tv" else None,
            problem_episode=episode if media["type"] == "tv" else None,
            as_plex_token=link.plex_token,
        )
    except PlexTokenInvalidError:
        # The draft (media, type, description) stays in user_data; the
        # resume carries the autofix choice and the draft's id, so it files
        # this draft and no other.
        await prompt_plex_relink(update, ctx, resume_kind="submit_ticket",
                                 resume_payload={"autofix": autofix,
                                                 "draft": draft[1]},
                                 back=back_button(hub) if hub else None)
        return ConversationHandler.END
    except Exception as exc:
        logger.exception("create_issue failed")
        await end_flow(update, ctx, f"Couldn't submit the ticket. {user_friendly_message(exc)}",
                       hub, TICKETS_REPORT, edit=False)
        return ConversationHandler.END

    # The store's own record of a Specials Ticket, one Specials episode
    # included. The Ticket exists, so a failed write is only logged.
    if media["type"] == "tv" and season == 0:
        try:
            await store.add_specials_ticket(created.id)
        except Exception:
            logger.exception("couldn't record ticket #%d as Specials", created.id)

    emoji, name = ISSUE_TYPES[issue_type]
    label = format_media_label(
        media["title"], media.get("year") or "",
        season=season if media["type"] == "tv" else None,
        episode=episode, specials=whole_specials_report,
    )
    # Add the "(whole season)" hint after the canonical label.
    if media["type"] == "tv" and season and not episode:
        label += " (whole season)"

    # What the Auto-fix did, for the note added to the Seerr Ticket once known.
    fix_note: Optional[str] = None
    # The poller row this submit enqueued. A local, not user_data: a newer
    # report's draft clear, or another submit running meanwhile, must not
    # take or replace it before its Progress card is attached below.
    pending_id: Optional[int] = None
    plex_target = PlexTarget()

    lines = [
        f"✅ Reported as ticket #{created.id}",
        f"  {emoji} {name} - {label}",
    ]

    # 2. If auto-fix requested, run it. Serialized per title:
    # an admin fix and a user auto-fix racing on the same media must not
    # interleave delete/blocklist/search.
    quota: Optional[int] = None
    # The Admin never runs a Reporter Auto-fix (a resumed draft included).
    is_admin_reporter = update.effective_user.id == ctx.bot_data.get("admin_id")
    if autofix and is_admin_reporter:
        autofix = False
    if autofix:
        # Re-check eligibility at execution time: the offer-time checks can be
        # raced by the same user confirming concurrently in two chats
        # (conversations are per-chat), and a settings change can remove the
        # user from the Auto-fix allowlist while a confirm is pending. The
        # delete+search below is destructive. The daily quota is reserved
        # atomically just before the action runs (see log_autofix below).
        tg_id = update.effective_user.id
        s_cfg = ctx.bot_data["settings_store"].settings
        if not (ctx.bot_data.get("autofix_allow_all")
                or tg_id in (ctx.bot_data.get("allowlist") or ())):
            autofix = False
            lines.append("⚠️ Auto-fix skipped: it's no longer turned on for you.")
            fix_note = (_FIX_NOTE_SKIPPED
                        + "the reporter is no longer allowed to use Auto-fix.")
        elif not s_cfg.daily_autofix_unlimited:
            quota = s_cfg.daily_autofix_limit
            used = await store.count_autofix_24h(tg_id)
            if used >= quota:
                autofix = False
                lines.append(
                    f"⚠️ Auto-fix skipped: you've used your "
                    f"{_fixes_today(quota)}."
                )
                fix_note = (_FIX_NOTE_SKIPPED
                            + "the reporter's daily Auto-fix limit was reached.")
    # A Subtitle fix runs here and leaves the Auto-fix path below alone: the
    # video is never deleted. The checks above (allowlist, daily limit) are
    # the same ones, and may already have turned `autofix` off.
    subtitle_lang = snap.get("subtitle_lang")
    subtitle_pending_id: Optional[int] = None
    if autofix and subtitle_lang and issue_type == ISSUE_TYPE_SUBTITLES:
        sub = await _run_subtitle_fix(
            ctx, update, created, media, season, episode, subtitle_lang,
            label, quota, snap.get("subtitle_choice") or CHOICE_NONE)
        lines.extend(sub.lines)
        fix_note = sub.note
        subtitle_pending_id = sub.pending_id
        autofix = False
    if autofix:
        media_key = media_action_key(media)
        if not try_begin_action(ctx, media_key):
            lines.append("⚠️ Auto-fix skipped: another fix for this title is already running.")
            fix_note = (_FIX_NOTE_SKIPPED
                        + "another fix for this title was already running.")
        else:
            # The use is reserved before the action runs, in the same write as
            # the daily count, so overlapping submits cannot all pass a count
            # taken before any of them logged. A Fix that did not run gives it
            # back.
            event_id: Optional[int] = None
            limit_hit = False
            try:
                try:
                    event_id = await store.log_autofix(
                        update.effective_user.id,
                        media["type"],
                        media["tmdb_id"],
                        season=season,
                        episode=episode,
                        limit=quota,
                    )
                    if event_id is None:
                        limit_hit = True
                        result = None
                    else:
                        plex_target = await _read_plex_target_for(
                            ctx, created.id, media["type"], season, episode)
                        result = await run_arr_action(
                            media, season, episode, radarr, sonarr,
                            action=_auto_fix_action(issue_type))
                except Exception as exc:
                    logger.exception("auto-fix raised")
                    result = FixResult.failed(user_friendly_message(exc))
                if limit_hit:
                    lines.append(
                        f"⚠️ Auto-fix skipped: you've used your "
                        f"{_fixes_today(quota)}."
                    )
                    fix_note = (_FIX_NOTE_SKIPPED
                                + "the reporter's daily Auto-fix limit was reached.")
                elif result.status == "failed":
                    if event_id is not None:
                        try:
                            await store.release_autofix(event_id)
                        except Exception:
                            logger.exception("couldn't release the Auto-fix use")
                    lines.append(f"⚠️ Auto-fix didn't run: {result.message}")
                    fix_note = f"{_FIX_NOTE_FAILED}: {result.message}"
                else:
                    # A fresh download only started when the search step ran.
                    if not result.should_poll:
                        fix_note = f"{_FIX_NOTE_NO_SEARCH}: {result.message}"
                    elif _auto_fix_skips_release(issue_type):
                        # Whether the release was blocklisted is in the message.
                        fix_note = f"{_FIX_NOTE_RAN} {result.message}"
                    else:
                        fix_note = _FIX_NOTE_RAN
                    # ok or partial: always log the autofix event; only enqueue the
                    # completion poller when search actually ran.
                    if result.should_poll:
                        try:
                            poll_info = result.poll_info or {}
                            kwargs = {
                                "chat_id": update.effective_chat.id,
                                "user_id": update.effective_user.id,
                                "media_type": media["type"],
                                "label": label,
                                "ticket_id": created.id,
                                "ticket_url": created.url,
                                "before_fingerprint": result.before,
                                "event_id": event_id,
                                "issue_type": issue_type,
                                "reporter_telegram_id": update.effective_user.id,
                                **plex_target.as_kwargs(),
                            }
                            if media["type"] == "movie":
                                kwargs["radarr_movie_id"] = poll_info.get("movie_id")
                            else:
                                # poll_info carries series_id/episode_id plus episode_ids
                                # (every episode the deleted file held), kept in
                                # expected_episode_ids.
                                kwargs["sonarr_series_id"] = poll_info.get("series_id")
                                kwargs["sonarr_episode_id"] = poll_info.get("episode_id")
                                kwargs["expected_episode_ids"] = poll_info.get("episode_ids")
                                kwargs["seerr_tvdb_id"] = media.get("tvdb_id")
                            pending_id = await store.add_pending_autofix(**kwargs)
                            prefix = "🔧" if result.ok else "⚠️"
                            lines.append(f"{prefix} Auto-fix: {result.message}")
                            lines.append(
                                "🔔 I'll DM you when the new file finishes "
                                f"downloading (or after {AUTOFIX_TIMEOUT_HOURS}h timeout).")
                        except Exception:
                            logger.exception("failed to enqueue pending autofix")
                            prefix = "🔧" if result.ok else "⚠️"
                            lines.append(f"{prefix} Auto-fix: {result.message}")
                            lines.append("(Couldn't enqueue completion notification.)")
                    else:
                        # No search step ran, so there's nothing to poll for.
                        lines.append(f"⚠️ Auto-fix: {result.message}")
                        if result.search_failed:
                            lines.append(search_again_text(
                                "the admin can do it from the Ticket"))
            finally:
                end_action(ctx, media_key)

    if fix_note:
        # The Ticket already exists; a failed note must not lose the reply.
        try:
            await seerr.add_issue_comment(created.id, fix_note,
                                          as_plex_token=link.plex_token)
        except Exception:
            logger.exception("couldn't add the Auto-fix note to ticket #%d", created.id)

    # The follow-up record: the Ticket exists, so this never blocks the reply.
    try:
        await store.add_ticket_followup(
            ticket_id=created.id,
            user_id=update.effective_user.id,
            chat_id=update.effective_chat.id,
            label=label,
            filed_at=db_time(datetime.now(timezone.utc)),
            autofix_ran=(pending_id is not None
                         or subtitle_pending_id is not None),
            pending_id=pending_id)
    except Exception:
        logger.exception("couldn't record the follow-up for ticket #%d",
                         created.id)

    if is_admin_reporter:
        # The Admin fixes from the Fix menu: the Ticket's own row, Fix included.
        lines.append("\nTap Fix to fix it, or use /tickets.")
        rows = list(ticket_detail_kb(created.id, True).inline_keyboard)
        if hub is not None:
            rows.extend(end_markup(hub).inline_keyboard)
        markup = InlineKeyboardMarkup(rows)
    else:
        lines.append("\nUse /tickets to manage it.")
        markup = None if hub is None else end_markup(hub)
    # The Ticket exists now: a failed reply is logged, never "run it again".
    sent = await reply_after_write(update, "\n".join(lines), reply_markup=markup)
    if markup is not None and sent is not None:
        record_btn(ctx.application, update.effective_user.id, sent)
    # If a poller row was enqueued this submit, attach the confirmation
    # message so the poll ticks can turn it into a Progress card.
    if pending_id and getattr(sent, "message_id", None):
        try:
            await store.set_autofix_message(
                pending_id, sent.message_id,
                reply_markup=markup.to_json() if markup is not None else "")
        except Exception as exc:
            logger.exception("couldn't attach autofix card message", exc_info=exc)
    if subtitle_pending_id and getattr(sent, "message_id", None):
        try:
            await store.set_subtitle_search_message(
                subtitle_pending_id, sent.message_id,
                reply_markup=markup.to_json() if markup is not None else "")
        except Exception as exc:
            logger.exception("couldn't attach the subtitle fix card message",
                             exc_info=exc)
    # A force-end while this submit ran already cleared its draft, and a newer
    # report (here or in another chat) may own the keys now: leave them alone.
    if (not flow_step_is_stale(ctx)
            and draft_identity(ctx, ISSUE_OWNER_KEY) == draft):
        _clear_issue_state(ctx)
    return ConversationHandler.END


async def _resume_submit_ticket(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                                payload: dict) -> None:
    """Relink-resume executor: re-run the submit that was gated by a revoked
    token. The draft is still in user_data (the gate didn't clear it), and
    _submit_ticket's own guard handles the case where it got clobbered."""
    # A new /issue or Report a problem since the interrupted submit marked the
    # marker superseded: the draft in user_data is now that report's (or gone),
    # so submitting would file a partial report or say the link is incomplete.
    # One honest line instead, whether or not the new report is still open.
    if payload.get("superseded"):
        await update.effective_message.reply_text(
            "You started a new /issue since then, so I didn't send the "
            "earlier report. /issue to report it again."
        )
        return
    if user_in_conversation(ctx, update, "issue"):
        await update.effective_message.reply_text(
            "You've started a new /issue since then, so I didn't auto-submit "
            "the interrupted report. Finish the current one instead."
        )
        return
    draft = payload.get("draft")
    if draft is None:
        # A marker written before the payload named its draft.
        await _submit_ticket(update, ctx, autofix=bool(payload.get("autofix")))
        return
    if draft != draft_identity(ctx, ISSUE_OWNER_KEY)[1]:
        await update.effective_message.reply_text(
            "I didn't send the earlier report: it was replaced or ended since "
            "then. /issue to report it again.")
        return
    # The draft is the one the marker was written for. The resume runs in the
    # private chat, so a report started in a group is filed from here too.
    await _submit_ticket(update, ctx, autofix=bool(payload.get("autofix")),
                         resumed=True)


RELINK_RESUME_EXECUTORS["submit_ticket"] = _resume_submit_ticket


async def ticket_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> Optional[int]:
    q = update.callback_query
    if q:
        # A Cancel on a superseded message must not end the newer report. A
        # bare /cancel (no button) carries no version and always cancels.
        version, _ = _split_cb(q.data)
        if version is not None and version != _current_version(ctx):
            await q.answer()
            await _refuse_stale(update, ctx)
            return None
    replaced = _replaced(update, ctx)
    if submit_in_flight(ctx, "submitting_ticket", ISSUE_OWNER_KEY, update):
        # A Cancel while the report is being filed: it completes, so do not
        # say it was cancelled (also in a chat whose draft another chat's
        # /issue took over meanwhile: its own submit still files).
        text = "Already sending. The report can't be cancelled now."
        if q is not None:
            await q.answer(text, show_alert=True)
        else:
            await update.effective_message.reply_text(text)
        # END, not None: None would make PTB arm a fresh timeout that the
        # submit's own END never removes, and it would fire after the send.
        return ConversationHandler.END
    if q:
        await q.answer("Cancelled")
    if replaced:
        # The draft is another chat's report now: end only this chat's flow,
        # with this chat's own Hub (hub_origin is the newer report's).
        await end_flow(update, ctx, "Cancelled.",
                       claimed_hub(ctx, update, ISSUE_OWNER_KEY),
                       typed_text="Cancelled. /issue to start over.")
        return ConversationHandler.END
    await end_flow(update, ctx, "Cancelled.", _tickets_origin(ctx),
                   typed_text="Cancelled. /issue to start over.")
    _clear_issue_state(ctx, keep_submit=True)
    return ConversationHandler.END


