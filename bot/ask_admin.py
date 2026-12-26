"""Ask the Admin to try a different release, or to look at the subtitles.

A Reporter whose Auto-fix brought back the same file (or who said "No, add a
comment") taps one button; the Admin gets a DM built like the new-Ticket DM,
plus the release that came back and a Mark Failed button first. A Subtitles
Ticket, or one with a subtitle fix row (pending_subtitle_searches), gets
subtitle wording instead, with no release line and no Mark Failed button.
The ask is sent whatever the Ticket DM class switch says (the Reporter asked
for it), once per Ticket: the claim lives in the store, so it survives a
restart.
"""
from __future__ import annotations

import html
import logging
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from fix_result import ReleaseFingerprint
from seerr import has_4k_copy

from bot.callback_prefixes import ASK_ADMIN, TK_FIX_MARK_FAILED
from bot.hub import keyboard_callbacks
from bot.shared import (
    ISSUE_TYPE_SUBTITLES,
    end_action,
    format_scope_label,
    four_k_line,
    new_ticket_dm_kb,
    record_btn,
    truncate_message,
    try_begin_action,
    whole_specials,
)

logger = logging.getLogger("usher")

ALREADY_SENT = "Already sent to the Admin"


DEFAULT_ASK_LABEL = "🙋 Ask the Admin to try a different release"
# The label on a subtitle Ticket, where no release is involved.
SUBTITLE_ASK_LABEL = "🙋 Ask the Admin"


def ask_admin_button(ticket_id: int,
                     label: str = DEFAULT_ASK_LABEL) -> InlineKeyboardButton:
    return InlineKeyboardButton(label,
                                callback_data=f"{ASK_ADMIN}:{ticket_id}")


def mark_failed_button(ticket_id: int) -> InlineKeyboardButton:
    return InlineKeyboardButton("🚫 Mark Failed",
                                callback_data=f"{TK_FIX_MARK_FAILED}:{ticket_id}")


def release_description(fp: ReleaseFingerprint) -> str:
    """The release as one plain line: name, then group, quality and size."""
    parts = [p for p in (
        fp.group, fp.quality,
        f"{fp.size / 1024 ** 3:.2f} GB" if fp.size else None) if p]
    detail = f" ({', '.join(parts)})" if parts else ""
    return f"{fp.release_name or 'Unknown release name'}{detail}"


async def _release_that_came_back(ctx, ticket_id: int) -> Optional[ReleaseFingerprint]:
    """The file on disk now for the Ticket's latest Fix, read live; None when
    there is no Fix row, no client, or the read fails."""
    store = ctx.bot_data["store"]
    try:
        fix = await store.latest_autofix_for_ticket(ticket_id)
        if fix is None:
            return None
        radarr = ctx.bot_data.get("radarr")
        sonarr = ctx.bot_data.get("sonarr")
        if fix.media_type == "movie" and radarr and fix.radarr_movie_id:
            fp = await radarr.read_fingerprint(fix.radarr_movie_id)
        elif fix.media_type == "tv" and sonarr and fix.sonarr_episode_id:
            fp = await sonarr.read_fingerprint(fix.sonarr_episode_id)
        else:
            return None
    except Exception as exc:
        logger.warning("ask admin: couldn't read the release for #%d: %s", ticket_id, exc)
        return None
    return fp if fp.known else None


async def is_subtitle_ticket(ctx, ticket_id: int,
                             issue_type: Optional[int] = None) -> bool:
    """True for a subtitle Ticket: no release is involved, so the wording and
    the Mark Failed button do not apply. It is one when its Seerr issue type
    is Subtitles (pass issue_type when the issue is already fetched, else it is
    read here) or when a subtitle fix row is filed for it (the daily prune
    drops finished rows after 7 days, the issue type stays). A Subtitles
    Ticket with no subtitle service connected and an Auto-fix row is not one:
    that Fix replaced the file, so the release wording applies. An error
    reading the issue type is logged and the fix-row lookup decides; an error
    in that lookup gives False (the release wording) unless the issue type is
    already Subtitles. It never raises."""
    if issue_type is None:
        try:
            issue_type = (await ctx.bot_data["seerr"].get_issue(ticket_id)).issue_type
        except Exception as exc:
            logger.warning("ask admin: couldn't read the issue type for #%d: %s",
                           ticket_id, exc)
    store = ctx.bot_data["store"]
    try:
        if await store.latest_subtitle_search_for_ticket(ticket_id) is not None:
            return True
    except Exception as exc:
        logger.warning("ask admin: couldn't look up the subtitle fix for #%d: %s",
                       ticket_id, exc)
        return issue_type == ISSUE_TYPE_SUBTITLES
    if issue_type != ISSUE_TYPE_SUBTITLES:
        return False
    if ctx.bot_data.get("bazarr") is not None:
        return True
    # No subtitle service: a Subtitles Ticket's Auto-fix deleted the file and
    # searched again, so a Repeat is about the release, not the subtitles.
    try:
        return await store.latest_autofix_for_ticket(ticket_id) is None
    except Exception as exc:
        logger.warning("ask admin: couldn't look up the Fix for #%d: %s",
                       ticket_id, exc)
        return True


async def _build_admin_dm(ctx, ticket_id: int, ticket,
                          subtitle: bool) -> tuple[str, InlineKeyboardMarkup]:
    seerr = ctx.bot_data["seerr"]
    title = ""
    try:
        name, year = await seerr.get_media_title(ticket.media_type, ticket.tmdb_id)
        emoji = "🎬" if ticket.media_type == "movie" else "📺"
        title = f"{emoji} {name}" + (f" ({year})" if year else "")
    except Exception as exc:
        logger.warning("ask admin: couldn't fetch the title for #%d: %s", ticket_id, exc)
    scope = format_scope_label(
        ticket.media_type, ticket.problem_season, ticket.problem_episode,
        specials=await whole_specials(ctx.bot_data["store"], ticket))
    lines = [
        f"🙋 Reporter asks for help with subtitles: ticket <b>#{ticket_id}</b>"
        if subtitle else
        f"🙋 Reporter asks for a different release: ticket <b>#{ticket_id}</b>",
        "",
        html.escape(title) if title else "(unknown media)",
    ]
    if scope:
        lines.append(html.escape(scope))
    lines += [
        "",
        f"<b>Reported by:</b> {html.escape(ticket.created_by or 'unknown')}",
        f"Ticket: {html.escape(f'{seerr.public_url}/issues/{ticket_id}')}",
    ]
    base = new_ticket_dm_kb(ticket_id)
    if subtitle:
        return truncate_message("\n".join(lines)), base
    fp = await _release_that_came_back(ctx, ticket_id)
    if fp is not None:
        lines += ["", f"<b>Release that came back:</b> {html.escape(release_description(fp))}"]
    lines += ["", "⚠️ 🚫 Mark Failed deletes the current file from disk "
                  "before searching for a replacement."]
    # Sent to the Admin's private chat, so the line names the host.
    four_k = four_k_line(ctx.bot_data, ticket.media_type,
                         has_4k_copy(getattr(ticket, "status_4k", None)))
    if four_k:
        lines.append(html.escape(four_k, quote=False))
    kb = InlineKeyboardMarkup([[mark_failed_button(ticket_id)],
                               *base.inline_keyboard])
    return truncate_message("\n".join(lines)), kb


async def ask_admin(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Reporter tapped the Ask the Admin button (a different release, or a
    look at the subtitles on a subtitle Ticket)."""
    q = update.callback_query
    try:
        ticket_id = int(q.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await q.answer()
        logger.warning("Unparseable callback data: %r", q.data)
        return
    # Only a tap on a message that really offers this button counts: the
    # button gate lets this callback through on old DMs, and a client can
    # send any callback data from any message.
    if f"{ASK_ADMIN}:{ticket_id}" not in keyboard_callbacks(q.message):
        await q.answer()
        return
    store = ctx.bot_data["store"]
    admin_id = ctx.bot_data.get("admin_id")
    key = f"ask:{ticket_id}"
    if not try_begin_action(ctx, key):
        await q.answer(ALREADY_SENT)
        return
    try:
        if not admin_id:
            await q.answer("There is no Admin to ask.", show_alert=True)
            return
        if not await store.claim_ticket_escalation(ticket_id):
            await q.answer(ALREADY_SENT)
            return
        # Answer BEFORE building the DM: the Seerr and Arr lookups behind it
        # can outlive the callback query, and a late answer raises. A failed
        # answer must not strand the claim with no DM sent.
        try:
            await q.answer()
        except TelegramError as exc:
            logger.debug("callback answer failed", exc_info=exc)
        try:
            ticket = await ctx.bot_data["seerr"].get_issue(ticket_id)
            subtitle = await is_subtitle_ticket(ctx, ticket_id, ticket.issue_type)
            text, kb = await _build_admin_dm(ctx, ticket_id, ticket, subtitle)
            sent = await ctx.bot.send_message(
                chat_id=admin_id, text=text, parse_mode="HTML",
                disable_web_page_preview=True, reply_markup=kb)
            record_btn(ctx.application, admin_id, sent)
        except Exception as exc:
            logger.exception("ask admin failed for #%d", ticket_id, exc_info=exc)
            await store.release_ticket_escalation(ticket_id)
            await q.message.reply_text(
                "⚠️ Couldn't reach the Admin. Try again in a moment.")
            return
        what = ("look at the subtitles" if subtitle
                else "try a different release")
        await q.message.reply_text(
            f"📨 Sent to the Admin. Ticket #{ticket_id}: they can {what}.")
    finally:
        end_action(ctx, key)
