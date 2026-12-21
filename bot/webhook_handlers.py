"""Handlers for Seerr webhook events: the ticket lifecycle (ISSUE_COMMENT,
ISSUE_RESOLVED, ISSUE_CREATED) and the request lifecycle (MEDIA_*)."""
from __future__ import annotations

import asyncio
import html
import logging
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application

from seerr import SeerrClient
from store import AUTO_CLOSE_NOTE_PREFIX, UserStore

from bot import for_someone, reminder_marks
from bot.auto_retry import (enqueue_failed_request, final_failure_texts,
                            is_admin_chat, wait_words)
from bot.callback_prefixes import TK_OPEN, TK_REPLY
from bot.follows import notice_markup
from bot.file_languages import ticket_languages_line
from bot.playback import playback_lines
from bot.request_admin import admin_request_kb, seerr_link
from bot.shared import (
    ISSUE_TYPE_LABELS,
    coerce_tmdb_id,
    extract_affected_se,
    followup_scope_label,
    format_media_title_line,
    format_scope_label,
    new_ticket_dm_kb,
    record_btn,
    reporter_close_button,
    truncate_message,
    watch_now_button,
)

logger = logging.getLogger("usher")

# The Admin's new-Ticket DM for an Audio Ticket links this, so the cause (the
# language custom formats) can be fixed and not only the file. The guide's
# address names Sonarr; its link text names neither service, as the Ticket may
# be a movie.
_TRASH_LANGUAGE_GUIDE = (
    "https://trash-guides.info/Sonarr/Tips/"
    "How-to-setup-language-custom-formats")


def issue_party_ids(issue) -> tuple[Optional[int], Optional[int]]:
    """(reporter_seerr_id, newest_commenter_seerr_id) of a fetched issue; each
    None when Seerr omits it."""
    reporter = getattr(issue, "created_by_id", None)
    commenter = getattr(issue, "last_comment_user_id", None)
    return (reporter if isinstance(reporter, int) else None,
            commenter if isinstance(commenter, int) else None)


async def _fetch_issue(app: Application, ticket_id: int):
    """The issue fetched with the admin key, or None when there is no client
    or the fetch fails."""
    seerr: Optional[SeerrClient] = app.bot_data.get("seerr")
    if seerr is None:
        return None
    try:
        return await seerr.get_issue(ticket_id)
    except Exception:
        logger.debug("Ticket #%d party lookup failed; falling back to "
                     "username match", ticket_id, exc_info=True)
        return None


async def _reporter_seerr_id(app: Application, ticket_id: int) -> Optional[int]:
    """The Reporter's Seerr user id for a Ticket.

    Display names in the webhook payload are user-editable in Seerr, so a
    custom name hides a DM and a spoofed one can route it to someone else.
    The id comes from fetching the issue with the admin key. None when the
    fetch fails or Seerr omits it; callers then fall back to the historical
    username match."""
    issue = await _fetch_issue(app, ticket_id)
    return None if issue is None else issue_party_ids(issue)[0]


def comment_writer(issue, text: str) -> tuple[bool, Optional[int]]:
    """(told, seerr_id) for the writer of the comment with this text.

    The webhook carries no comment id, so the writer is found by matching the
    text against the fetched comments (trimmed, line endings alike). told is
    False when the fetched comments carry no user ids at all: the caller then
    falls back to the username match. Otherwise seerr_id is the one user whose
    comments match, or None when no comment matches, a match has no id, or
    different users wrote the same text."""
    writers = getattr(issue, "comment_writers", None)
    if not isinstance(writers, list) or not any(
            w[0] is not None for w in writers):
        return False, None
    want = reminder_marks.same_text(text)
    ids = {uid for uid, msg in writers if reminder_marks.same_text(msg) == want}
    if len(ids) == 1 and None not in ids:
        return True, next(iter(ids))
    return True, None


async def admin_seerr_ids(app: Application, admin_link) -> set[int]:
    """Seerr user ids that count as the admin: the linked admin account and
    the account the admin API key acts as (used for key-attributed actions)."""
    ids: set[int] = set()
    sid = getattr(admin_link, "seerr_id", None)
    if isinstance(sid, int):
        ids.add(sid)
    seerr: Optional[SeerrClient] = app.bot_data.get("seerr")
    if seerr is not None:
        try:
            key_id = await seerr.get_admin_user_id()
        except Exception:
            logger.debug("admin-id lookup failed (non-fatal)", exc_info=True)
            key_id = None
        if isinstance(key_id, int):
            ids.add(key_id)
    return ids


async def handle_seerr_comment(app: Application, payload: dict) -> None:
    """Process an ISSUE_COMMENT webhook and notify the other party in the
    conversation: the reporter when someone else comments, and the admin when
    the reporter (or a third party) comments. The writer is found by matching
    the comment's text against the Ticket's comments and is not notified about
    their own comment when the writer can be told. When the text can't tell,
    neither is treated as the writer, so the reporter and the admin are each
    notified, except that the admin gets no second notice when the admin is
    the reporter, and an unlinked reporter gets none. When the Ticket can't be
    fetched or has no user ids on its comments, the username match is used.
    The follow-up job's reminder comment (see bot.reminder_marks) and its
    no-reply note are not announced: the job sends its own message for each."""
    if not app.bot_data["settings_store"].settings.tg_notify_issues:
        return
    ticket = payload.get("issue") or {}
    comment = payload.get("comment") or {}
    media = payload.get("media") or {}

    try:
        ticket_id = int(ticket.get("issue_id"))
    except (TypeError, ValueError):
        logger.warning("Webhook comment: missing/invalid ticket_id; dropping")
        return

    reporter_username = (ticket.get("reportedBy_username") or "").strip()
    commenter_username = (comment.get("commentedBy_username") or "").strip()
    comment_text = (comment.get("comment_message") or "").strip()

    # The follow-up job's no-reply note: the Reporter gets its own closing
    # message, so this comment is not announced as well.
    if comment_text.startswith(AUTO_CLOSE_NOTE_PREFIX):
        try:
            record = await app.bot_data["store"].get_ticket_followup(ticket_id)
        except Exception:
            logger.exception("couldn't read ticket #%d's follow-up record", ticket_id)
            record = None
        if record is not None and record.auto_closed_at is not None:
            return

    # The follow-up job's reminder to the Reporter is its own comment, told
    # by its text before any Seerr lookup: the job sends its own message
    # for it, so it is not announced as well.
    if reminder_marks.use_up_live_mark(app.bot_data, ticket_id, comment_text):
        return
    # Who just posted this text through the bot, if anyone: no DM to them.
    own_actor = reminder_marks.take_own_action(
        app.bot_data, reminder_marks.COMMENT, ticket_id,
        text=comment_text)

    issue = await _fetch_issue(app, ticket_id)
    reporter_sid = issue_party_ids(issue)[0] if issue is not None else None
    if not reporter_username and reporter_sid is None:
        logger.info("Webhook comment on ticket #%d: no reporter username; dropping", ticket_id)
        return
    if not comment_text:
        logger.info("Webhook comment on ticket #%d: empty comment; dropping", ticket_id)
        return
    # The writer is the one whose comment has this text, not the newest
    # commenter. An unknown writer (told, but no id) is neither Admin nor
    # Reporter, so neither is skipped as the writer.
    writer_told, commenter_sid = (
        comment_writer(issue, comment_text) if issue is not None
        else (False, None))

    store: UserStore = app.bot_data["store"]
    admin_id = app.bot_data.get("admin_id")

    # Resolve the admin's Plex username so we can tell whether the admin wrote
    # this comment (and must therefore not be notified about it).
    admin_link = await store.get(admin_id) if admin_id else None
    admin_plex = (admin_link.plex_username if admin_link else "") or ""
    unknown_writer = writer_told and commenter_sid is None
    if unknown_writer:
        commenter_is_admin = False
    elif commenter_sid is not None:
        commenter_is_admin = commenter_sid in await admin_seerr_ids(app, admin_link)
    else:
        commenter_is_admin = bool(
            commenter_username and admin_plex
            and commenter_username.lower() == admin_plex.lower()
        )
    if unknown_writer:
        commenter_is_reporter = False
    elif commenter_sid is not None and reporter_sid is not None:
        commenter_is_reporter = commenter_sid == reporter_sid
    else:
        commenter_is_reporter = bool(
            commenter_username and reporter_username
            and commenter_username.lower() == reporter_username.lower()
        )

    seerr: Optional[SeerrClient] = app.bot_data.get("seerr")
    title_line = await format_media_title_line(seerr, media)
    # Comment payloads carry no affected season/episode; look it up rather
    # than letting absence render as "All seasons" on a per-episode ticket.
    scope_label = await followup_scope_label(
        seerr, payload, ticket_id, media.get("media_type"),
    )

    safe_comment = html.escape(comment_text)
    safe_commenter = html.escape(commenter_username or "Unknown")
    safe_title = html.escape(title_line) if title_line else ""

    lines = [f"💬 New comment on ticket #{ticket_id}"]
    if safe_title:
        lines.append(safe_title)
    if scope_label:
        lines.append(html.escape(scope_label))
    lines.append("")
    lines.append(f"<b>From:</b> {safe_commenter}")
    lines.append("")
    lines.append("<b>Comment:</b>")
    lines.append(f"<i>\"{safe_comment}\"</i>")
    text = truncate_message("\n".join(lines))

    # Always offer History (the full comment chain); add Reply while open.
    ticket_status = (ticket.get("issue_status") or "").upper()
    is_open = ticket_status == "OPEN"
    reply_button = InlineKeyboardButton(
        "💬 Reply", callback_data=f"{TK_REPLY}:{ticket_id}")
    history_button = InlineKeyboardButton(
        "📜 History", callback_data=f"{TK_OPEN}:{ticket_id}")
    reply_kb = InlineKeyboardMarkup(
        [[reply_button, history_button] if is_open else [history_button]])
    # The Reporter's own DM on an open Ticket also offers Close (the Admin
    # has theirs on the Ticket card).
    reporter_kb = (InlineKeyboardMarkup([[
        reply_button, reporter_close_button(ticket_id), history_button]])
        if is_open else reply_kb)

    async def _notify(chat_id: int, who: str) -> None:
        try:
            sent = await app.bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=(reporter_kb if who == "reporter" and chat_id != admin_id
                              else reply_kb),
            )
            record_btn(app, chat_id, sent)
            logger.info(
                "Notified %s telegram_id=%d of comment on ticket #%d from '%s'",
                who, chat_id, ticket_id, commenter_username,
            )
        except Exception:
            logger.exception(
                "Failed to DM %s telegram_id=%d about ticket #%d comment",
                who, chat_id, ticket_id,
            )

    # Notify the reporter unless they wrote the comment.
    reporter_tid = None
    if not commenter_is_reporter:
        if reporter_sid is not None:
            link = await store.find_by_seerr_id(reporter_sid)
        else:
            link = await store.find_by_plex_username(reporter_username)
        if link is None:
            logger.info(
                "Webhook comment on ticket #%d: reporter '%s' not linked; "
                "skipping reporter notify", ticket_id, reporter_username,
            )
        else:
            reporter_tid = link.telegram_id
            if own_actor != link.telegram_id:
                await _notify(link.telegram_id, "reporter")

    # Notify the admin unless they wrote the comment or are the reporter
    # (already notified just above).
    if (admin_id and not commenter_is_admin and admin_id != reporter_tid
            and own_actor != admin_id):
        await _notify(admin_id, "admin")


async def handle_seerr_resolved(app: Application, payload: dict) -> None:
    """Process an ISSUE_RESOLVED webhook and DM the reporter (and the admin
    unless admin IS the reporter)."""
    ticket = payload.get("issue") or {}
    media = payload.get("media") or {}

    try:
        ticket_id = int(ticket.get("issue_id"))
    except (TypeError, ValueError):
        if app.bot_data["settings_store"].settings.tg_notify_issues:
            logger.warning("Webhook resolved: missing/invalid ticket_id; dropping")
        return
    # Who just closed it through the bot, if anyone: no DM to them.
    own_actor = reminder_marks.take_own_action(
        app.bot_data, reminder_marks.RESOLVE, ticket_id)
    # Whatever the DM setting, a closed Ticket gets no follow-up. A Ticket
    # the follow-up job closed for want of a reply already told the Reporter.
    auto_closed = False
    try:
        store = app.bot_data["store"]
        await store.mark_ticket_followup_closed(ticket_id)
        record = await store.get_ticket_followup(ticket_id)
        auto_closed = record is not None and record.auto_closed_at is not None
    except Exception:
        logger.exception("couldn't mark ticket #%d's follow-up closed", ticket_id)
    if not app.bot_data["settings_store"].settings.tg_notify_issues:
        return

    reporter_username = (ticket.get("reportedBy_username") or "").strip()
    reporter_sid = await _reporter_seerr_id(app, ticket_id)
    if not reporter_username and reporter_sid is None:
        logger.info("Webhook resolved on ticket #%d: no reporter username; dropping", ticket_id)
        return

    store: UserStore = app.bot_data["store"]
    if reporter_sid is not None:
        link = await store.find_by_seerr_id(reporter_sid)
    else:
        link = await store.find_by_plex_username(reporter_username)
    if link is None:
        logger.info(
            "Webhook resolved on ticket #%d: reporter '%s' not linked in Usher",
            ticket_id, reporter_username,
        )

    seerr: Optional[SeerrClient] = app.bot_data.get("seerr")
    title_line = await format_media_title_line(seerr, media)
    # Same as the comment path: resolved payloads don't carry the scope.
    scope_label = await followup_scope_label(
        seerr, payload, ticket_id, media.get("media_type"),
    )

    safe_title = html.escape(title_line) if title_line else ""
    safe_scope = html.escape(scope_label) if scope_label else ""
    safe_reporter = html.escape(reporter_username)
    admin_id = app.bot_data.get("admin_id")

    # DM the reporter (if they're linked)
    if (link is not None and not auto_closed
            and own_actor != link.telegram_id):
        reporter_lines = [f"✅ Your ticket #{ticket_id} was resolved."]
        if safe_title:
            reporter_lines.append(safe_title)
        if safe_scope:
            reporter_lines.append(safe_scope)
        try:
            await app.bot.send_message(
                chat_id=link.telegram_id,
                text="\n".join(reporter_lines),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            logger.info("Notified telegram_id=%d of resolved ticket #%d",
                        link.telegram_id, ticket_id)
        except Exception:
            logger.exception(
                "Failed to DM telegram_id=%d about resolved ticket #%d",
                link.telegram_id, ticket_id,
            )

    # Also DM the admin (unless admin IS the reporter)
    if (admin_id and (link is None or link.telegram_id != admin_id)
            and own_actor != admin_id):
        admin_lines = [f"✅ Ticket #{ticket_id} resolved"]
        if safe_title:
            admin_lines.append(safe_title)
        if safe_scope:
            admin_lines.append(safe_scope)
        admin_lines.append(f"<b>Reported by:</b> {safe_reporter}")
        try:
            await app.bot.send_message(
                chat_id=admin_id,
                text="\n".join(admin_lines),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            logger.info("Notified admin of resolved ticket #%d (reported by '%s')",
                        ticket_id, reporter_username)
        except Exception as exc:
            logger.exception("Failed to DM admin about resolved ticket #%d", ticket_id, exc_info=exc)


async def handle_seerr_reopened(app: Application, payload: dict) -> None:
    """Process an ISSUE_REOPENED webhook: the Ticket's follow-up record is
    open again. Nobody is told."""
    ticket = payload.get("issue") or {}
    try:
        ticket_id = int(ticket.get("issue_id"))
    except (TypeError, ValueError):
        logger.warning("Webhook reopened: missing/invalid ticket_id; dropping")
        return
    await app.bot_data["store"].reopen_ticket_followup(ticket_id)


async def handle_seerr_reported(app: Application, payload: dict) -> None:
    """Process an ISSUE_CREATED/ISSUE_REPORTED webhook and DM the admin
    (unless admin filed the ticket themselves)."""
    if not app.bot_data["settings_store"].settings.tg_notify_issues:
        return
    ticket = payload.get("issue") or {}
    media = payload.get("media") or {}
    description = (payload.get("message") or "").strip()

    try:
        ticket_id = int(ticket.get("issue_id"))
    except (TypeError, ValueError):
        logger.warning("Webhook reported: missing/invalid ticket_id; dropping")
        return

    reporter_username = (ticket.get("reportedBy_username") or "").strip()
    reporter_sid = await _reporter_seerr_id(app, ticket_id)
    if not reporter_username and reporter_sid is None:
        logger.info("Webhook reported on ticket #%d: no reporter username; dropping", ticket_id)
        return

    admin_id = app.bot_data.get("admin_id")
    if not admin_id:
        return

    # Skip if admin filed it themselves -- they already saw the /issue confirmation
    store: UserStore = app.bot_data["store"]
    admin_link = await store.get(admin_id)
    if reporter_sid is not None:
        admin_filed = reporter_sid in await admin_seerr_ids(app, admin_link)
    else:
        admin_filed = bool(
            admin_link and admin_link.plex_username and reporter_username
            and admin_link.plex_username.lower() == reporter_username.lower())
    if admin_filed:
        logger.info("ISSUE_REPORTED #%d filed by admin themselves; not DMing", ticket_id)
        return

    seerr: Optional[SeerrClient] = app.bot_data.get("seerr")
    title_line = await format_media_title_line(seerr, media)
    season, episode = extract_affected_se(payload)
    scope_label = format_scope_label(media.get("media_type"), season, episode)

    issue_type_str = (ticket.get("issue_type") or "OTHER").upper()
    type_emoji, type_label = ISSUE_TYPE_LABELS.get(issue_type_str, ("❓", "Other"))

    safe_reporter = html.escape(reporter_username)
    safe_desc = html.escape(description) if description else "(no description)"
    safe_title = html.escape(title_line) if title_line else "(unknown media)"

    lines = [
        f"🆕 New ticket <b>#{ticket_id}</b>",
        "",
        safe_title,
    ]
    if scope_label:
        lines.append(html.escape(scope_label))
    lines += [
        "",
        f"<b>Issue type:</b> {type_emoji} {type_label}",
        f"<b>Reported by:</b> {safe_reporter}",
        "<b>Status:</b> Open",
    ]
    # Admin-only: the file's languages (Radarr, Sonarr, the subtitle service)
    # and how the Reporter last played this title (Tautulli).
    if seerr is not None and any(
            app.bot_data.get(k) is not None
            for k in ("tautulli", "radarr", "sonarr")):
        try:
            issue = await seerr.get_issue(ticket_id)
        except Exception:
            logger.debug("Ticket #%d playback lookup: get_issue failed",
                         ticket_id, exc_info=True)
        else:
            # Neither lookup raises, and both are time-limited.
            playback, languages = await asyncio.gather(
                playback_lines(app.bot_data, issue),
                ticket_languages_line(app.bot_data, issue))
            lines += languages + playback
    if issue_type_str == "AUDIO":
        lines.append(f'<a href="{_TRASH_LANGUAGE_GUIDE}">TRaSH guide: '
                     f'language custom formats</a>')
    lines += [
        "",
        "<b>Description:</b>",
        f"<i>\"{safe_desc}\"</i>",
    ]

    kb = new_ticket_dm_kb(ticket_id)

    try:
        sent = await app.bot.send_message(
            chat_id=admin_id,
            text=truncate_message("\n".join(lines)),
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=kb,
        )
        record_btn(app, admin_id, sent)
        logger.info("Notified admin of new ticket #%d from '%s'", ticket_id, reporter_username)
    except Exception as exc:
        logger.exception("Failed to DM admin about new ticket #%d", ticket_id, exc_info=exc)


# Request lifecycle (MEDIA_*)

# Who hears about each request event. The requester is DMed only for state
# changes they didn't witness in the /request flow itself: an auto-approval
# fires seconds after the flow already said "Approved", so it stays
# admin-only, while approve/decline/available/failed arrive minutes-to-days
# later and deserve a DM. MEDIA_PENDING is the admin's action item.
_MEDIA_EVENTS = {
    #                (requester_line,                              admin_line)
    "MEDIA_PENDING": (None, "📥 New request, waiting for approval"),
    "MEDIA_APPROVED": ("✅ Your request was approved. It's being grabbed.", None),
    "MEDIA_AUTO_APPROVED": (None, "📥 New request (auto-approved)"),
    "MEDIA_DECLINED": ("🚫 Your request was declined.", None),
    "MEDIA_AVAILABLE": ("🎉 Your request is available in Plex!", None),
    "MEDIA_FAILED": ("⚠️ Your request failed to download. The admin has been notified.",
                     "⚠️ Request FAILED: check Radarr/Sonarr"),
    # Watchlist auto-requests: log-only for now (the user opted into
    # watchlist syncing in Seerr; a DM per synced item would be noise).
    "MEDIA_AUTO_REQUESTED": (None, None),
}

# The dispatch set in webhook.py and the handler table here are maintained
# in two files; fail LOUDLY at import if they ever drift apart.
from webhook import MEDIA_NOTIFICATION_TYPES as _DISPATCHED_MEDIA_TYPES  # noqa: E402

assert set(_MEDIA_EVENTS) == set(_DISPATCHED_MEDIA_TYPES), (
    "webhook.MEDIA_NOTIFICATION_TYPES and webhook_handlers._MEDIA_EVENTS "
    "have drifted apart")


def _requested_seasons_note(payload: dict) -> str:
    """"Requested Seasons" from the webhook's extra array, or ""."""
    for item in payload.get("extra") or []:
        # isinstance guard (same as extract_affected_se): a garbage extra
        # entry must degrade to no note, not kill both DMs.
        if not isinstance(item, dict):
            continue
        if item.get("name") == "Requested Seasons":
            value = str(item.get("value") or "").strip()
            if value:
                return f"Seasons: {value}"
    return ""


async def _resolve_requester(app: Application, request_block: dict,
                             fallback_username: str):
    """Resolve the webhook's requester to (link, requester_seerr_id, request),
    where `request` is the fetched Request or None when it could not be.

    Primary path: fetch the request by id (admin key) and join on the
    numeric Seerr user id -- display names are user-editable in Seerr, so
    the username in the payload can be spoofed or simply customized, which
    mis-routes or suppresses DMs. Fallback when the fetch fails or the
    payload has no request id: the historical username match."""
    store: UserStore = app.bot_data["store"]
    seerr: Optional[SeerrClient] = app.bot_data.get("seerr")
    request_id = None
    try:
        request_id = int(request_block.get("request_id"))
    except (TypeError, ValueError):
        pass
    if seerr is not None and request_id is not None:
        try:
            req = await seerr.get_request(request_id)
            if req.requested_by_id is not None:
                link = await store.find_by_seerr_id(req.requested_by_id)
                return link, req.requested_by_id, req
        except Exception:
            logger.debug("requester resolution via request id failed; "
                         "falling back to username match", exc_info=True)
    if fallback_username:
        return await store.find_by_plex_username(fallback_username), None, None
    return None, None, None


async def handle_seerr_media(app: Application, payload: dict) -> None:
    """Process a request-lifecycle webhook (MEDIA_*) and DM the requester
    and/or the admin per _MEDIA_EVENTS."""
    nt = (payload.get("notification_type") or "").upper()
    lines_for = _MEDIA_EVENTS.get(nt)
    if lines_for is None:
        logger.info("Webhook media event %s: unknown type; dropping", nt)
        return
    requester_line, admin_line = lines_for
    if requester_line is None and admin_line is None:
        # Table-silent event (MEDIA_AUTO_REQUESTED): nothing downstream
        # consumes it either.
        logger.info("Webhook media event %s: deliberately not notified", nt)
        return
    # DM-class toggles null the MESSAGE templates only. The tail of this
    # handler (card updates, subscription fan-out) runs regardless: one
    # silenced DM class must never disable the other, still-enabled ones.
    cfg = app.bot_data["settings_store"].settings
    if not cfg.tg_notify_requester:
        requester_line = None
    if admin_line is not None:
        if nt == "MEDIA_FAILED":
            if not cfg.tg_notify_admin_failed:
                admin_line = None
        elif not cfg.tg_notify_admin_requests:
            admin_line = None
    # "The admin has been notified" must not survive with the alarm off.
    if (requester_line and nt == "MEDIA_FAILED"
            and not cfg.tg_notify_admin_failed):
        requester_line = "⚠️ Your request failed to download."

    media = payload.get("media") or {}
    request = payload.get("request") or {}
    # Scan-triggered MEDIA_AVAILABLE events can carry a null request block;
    # the notifyuser_* fields then identify the target user (present when
    # the payload template includes them).
    requester_username = (request.get("requestedBy_username")
                          or payload.get("notifyuser_username") or "").strip()

    try:
        request_id: Optional[int] = int(request.get("request_id"))
    except (TypeError, ValueError):
        request_id = None

    link, requester_seerr_id, fetched_request = await _resolve_requester(
        app, request, requester_username)
    if link is None and (requester_username or requester_seerr_id):
        logger.info("Webhook media event %s: requester '%s' not linked in Usher",
                    nt, requester_username or requester_seerr_id)

    seerr: Optional[SeerrClient] = app.bot_data.get("seerr")
    title_line = await format_media_title_line(seerr, media)
    seasons_note = _requested_seasons_note(payload)
    # Fall back to Seerr's own subject when the TMDb lookup fails, so the DM
    # never says just "Your request was approved" with no title at all.
    if not title_line:
        title_line = str(payload.get("subject") or "").strip()

    admin_id = app.bot_data.get("admin_id")
    requester_is_admin = link is not None and link.telegram_id == admin_id
    if not requester_is_admin and requester_seerr_id is not None and seerr is not None:
        # The admin can request WITHOUT a link (admin-key attribution);
        # those requests carry the API key's own Seerr user id. Without this
        # check the admin would be DMed "New request" about their own
        # requests.
        try:
            requester_is_admin = (requester_seerr_id
                                  == await seerr.get_admin_user_id())
        except Exception as exc:
            logger.debug("admin-id comparison failed (non-fatal)", exc_info=exc)

    # "The admin has been notified" is a lie when the requester IS the
    # admin (the admin FYI below is suppressed as self-noise); drop the
    # clause for them.
    if requester_line and requester_is_admin and nt == "MEDIA_FAILED":
        requester_line = "⚠️ Your request failed to download."

    async def _dm(chat_id: int, first_line: str, *, with_requester: bool,
                  reply_markup=None) -> None:
        parts = [first_line]
        if title_line:
            parts.append(html.escape(title_line))
        if seasons_note:
            parts.append(html.escape(seasons_note))
        if with_requester and requester_username:
            parts.append(f"<b>Requested by:</b> {html.escape(requester_username)}")
        try:
            sent = await app.bot.send_message(
                chat_id=chat_id,
                text="\n".join(parts),
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=reply_markup,
            )
            if reply_markup is not None:
                record_btn(app, chat_id, sent)
            logger.info("Notified telegram_id=%d of %s", chat_id, nt)
        except Exception as exc:
            logger.exception("Failed to DM telegram_id=%d about %s", chat_id, nt, exc_info=exc)

    # The unlinked admin (admin-key attribution) has no link but is a
    # fully supported requester; their lifecycle DMs go to the admin chat.
    # Without this, MEDIA_FAILED on an admin request notified NOBODY (the
    # requester line had no link and the admin FYI is self-suppressed).
    requester_chat_id = None
    if link is not None:
        requester_chat_id = link.telegram_id
    elif requester_is_admin and admin_id:
        requester_chat_id = admin_id
    requester_dmed = False
    if nt == "MEDIA_FAILED":
        # Queue the automatic retry first so both DMs can say when it comes.
        queued = await enqueue_failed_request(
            app, request_id, coerce_tmdb_id(media.get("tmdbId")),
            media.get("media_type"), requester_chat_id, requester_seerr_id)
        if queued is not None and queued.final:
            # The tries are used up: say it here and name no next try. The
            # texts and switches are shared with the job's give-up.
            requester_line, admin_line = final_failure_texts(
                cfg, admin_is_requester=is_admin_chat(
                    admin_id, requester_chat_id),
                requester_head="⚠️ Your request failed to download.",
                admin_head=_MEDIA_EVENTS["MEDIA_FAILED"][1])
            if is_admin_chat(admin_id, requester_chat_id):
                # The one Admin message goes out as the Requester DM, with
                # Retry (the Admin DM below is skipped for them).
                requester_line, admin_line = admin_line, None
        elif queued is not None:
            when = wait_words(queued.wait_s)
            if requester_line:
                requester_line += f" Usher will try again {when}."
            if admin_line:
                admin_line += f"\nAuto-retry is on: next try {when}."
    if requester_line and requester_chat_id:
        # The Admin's own failed Request: the admin DM below is skipped for
        # them, so their requester DM carries Retry and Open in Seerr.
        own_failed_kb = None
        if requester_is_admin and nt == "MEDIA_FAILED":
            own_failed_kb = admin_request_kb(
                nt, request_id, seerr_link(cfg.seerr_public_url, media))
        available_kb = None
        if nt == "MEDIA_AVAILABLE":
            m_type = media.get("media_type")
            m_tmdb = coerce_tmdb_id(media.get("tmdbId")) or 0
            available_kb = await notice_markup(
                app.bot_data, m_type, m_tmdb, requester_chat_id,
                await watch_now_button(seerr, m_type, m_tmdb))
        await _dm(requester_chat_id, requester_line, with_requester=False,
                  reply_markup=own_failed_kb or available_kb)
        requester_dmed = True

    # The admin line is skipped when the admin is the requester: their own
    # request coming back as "New request" is noise.
    # The Admin's own Request for someone: they just saw its confirmation.
    own_for_someone = (nt in ("MEDIA_PENDING", "MEDIA_AUTO_APPROVED")
                       and for_someone.claim_if_admins_own(
                           app.bot_data, request_id, fetched_request))
    if admin_line and admin_id and not requester_is_admin and not own_for_someone:
        # Approve/Decline (pending) or Retry (failed), plus Open in Seerr;
        # see bot.request_admin.
        await _dm(admin_id, admin_line, with_requester=True,
                  reply_markup=admin_request_kb(
                      nt, request_id,
                      seerr_link(cfg.seerr_public_url, media)))
    if nt == "MEDIA_FAILED" and queued is not None and queued.final:
        # Handled now, as the switches allow; the job ends the row without a word.
        try:
            await app.bot_data["store"].mark_failed_retry_told(request_id)
        except Exception:
            logger.exception("Couldn't mark Request #%s told", request_id)

    # Update any Progress cards tracking this media (approved -> grabbing,
    # terminal events paint the final line and close the Progress card).
    tmdb_for_card = coerce_tmdb_id(media.get("tmdbId"))
    type_for_card = media.get("media_type")
    if tmdb_for_card is not None and type_for_card in ("movie", "tv"):
        from bot.progress_card import apply_webhook_event
        try:
            await apply_webhook_event(
                app, nt, type_for_card, tmdb_for_card,
                requester_id=requester_chat_id,
                # Known only when Seerr itself named the requester: a missed
                # username fallback says nothing about who asked.
                requester_known=link is not None or requester_seerr_id is not None)
        except Exception as exc:
            logger.exception("progress card update failed for %s", nt, exc_info=exc)

    # Subscriptions: one-shot fan-out to subscribers, minus whoever
    # this event already DMed as the requester.
    if nt == "MEDIA_AVAILABLE":
        tmdb_id = coerce_tmdb_id(media.get("tmdbId"))
        m_type = media.get("media_type")
        if tmdb_id is not None and m_type in ("movie", "tv"):
            from bot.subscriptions import fan_out_availability
            # Exclude the requester only when the requester DM actually
            # went out: with that class silenced, their subscription row is
            # their only notification and must still deliver.
            already = {requester_chat_id} if requester_dmed else set()
            await fan_out_availability(app, m_type, tmdb_id, title_line,
                                       already_notified=already)
