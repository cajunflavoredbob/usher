"""The title page for a MediaResult: caption + poster + keyboard, with the
buttons bot.title_page picks for the title's state and the viewer's.

Shared by the /request search flow, the /trending browse and the Digest and
Coming soon details buttons, so the page looks identical everywhere. A page
opened from a /request search (FromSearch) adds that search's remaining-limit
line, and its Request buttons file inside that search's flow. Cards
are info-first messages sent alongside a pick list (never edits of it) and
are deliberately NOT recorded in the button-gate history; their Dismiss
callback is gate-exempt."""
from __future__ import annotations

import html
import logging
from dataclasses import dataclass, replace
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from seerr import (
    MEDIA_STATUS_AVAILABLE,
    MEDIA_STATUS_BLOCKLISTED,
    MEDIA_STATUS_PARTIALLY_AVAILABLE,
    MEDIA_STATUS_PENDING,
    MEDIA_STATUS_PROCESSING,
    MediaResult,
)

from bot.callback_prefixes import (
    DV_SIMILAR,
    RQ_INFO_DISMISS,
    TITLE_GO,
    TITLE_GO_4K,
    TITLE_REQUEST,
)
from bot.follows import subscribe_button
from bot.remaining import pick_button, remaining_button
from bot.title_page import (
    ARRIVAL_PROMISE,
    REQUEST,
    REQUEST_4K,
    PICK_SEASONS,
    REQUEST_REMAINING,
    UNSUBSCRIBE,
    WATCH_NOW,
    Viewer,
    read_viewer,
    title_buttons,
)
from bot.shared import record_card_owner, subscription_dms_off
from bot.watchlist import watchlist_allowed, watchlist_button
from const import DETAIL_OVERVIEW_MAX_CHARS

logger = logging.getLogger("usher")

TMDB_POSTER_BASE = "https://image.tmdb.org/t/p/w342"

# Availability annotations, shared wording with the pick lists.
STATUS_NOTES = {
    MEDIA_STATUS_PENDING: "⏳ requested",
    MEDIA_STATUS_PROCESSING: "⏳ downloading",
    MEDIA_STATUS_PARTIALLY_AVAILABLE: "🌗 partly available",
    MEDIA_STATUS_AVAILABLE: "✅ available",
    MEDIA_STATUS_BLOCKLISTED: "🚫 not requestable",
}


def build_card_caption(r: MediaResult, note: str = "") -> str:
    """HTML caption: title (year), facts line, truncated synopsis, then
    `note` (plain text) on its own line when given."""
    type_label = "Movie" if r.media_type == "movie" else "Series"
    header = f"<b>{html.escape(r.title)}</b>"
    if r.year:
        header += f" ({r.year})"
    facts = [type_label]
    if r.vote_average:
        facts.insert(0, f"★ {r.vote_average:.1f}")
    status_note = STATUS_NOTES.get(r.status or 0)
    if status_note:
        facts.append(status_note)
    lines = [header, " · ".join(facts)]
    overview = (r.overview or "").strip()
    if overview:
        if len(overview) > DETAIL_OVERVIEW_MAX_CHARS:
            cut = overview.rfind(" ", 0, DETAIL_OVERVIEW_MAX_CHARS)
            overview = overview[:cut if cut > 0 else DETAIL_OVERVIEW_MAX_CHARS] + "…"
        lines.append(f"<i>{html.escape(overview)}</i>")
    if note:
        lines.append(html.escape(note, quote=False))
    return "\n".join(lines)


@dataclass(frozen=True)
class FromSearch:
    """A page opened from a /request search. `version` is the search's;
    `for_name` the person a Request for someone files for; `quota_line` the
    remaining-limit line; `may_request_4k` the confirm step's 4K rule."""
    version: int
    for_name: Optional[str] = None
    quota_line: str = ""
    may_request_4k: bool = False


def _request_data(action: str, r: MediaResult,
                  search: Optional[FromSearch]) -> str:
    if search is None:
        return f"{TITLE_REQUEST}:{r.media_type}:{r.tmdb_id}"
    prefix = TITLE_GO_4K if action == REQUEST_4K else TITLE_GO
    return f"{prefix}:{search.version}:{r.media_type}:{r.tmdb_id}"


def _main_button(action: str, r: MediaResult, viewer: Viewer,
                 dms_off: bool,
                 search: Optional[FromSearch] = None) -> InlineKeyboardButton:
    if action == WATCH_NOW:
        return InlineKeyboardButton("▶️ Watch now", url=viewer.watch_url)
    if action in (REQUEST, REQUEST_4K):
        return InlineKeyboardButton(
            "📨 Request" if action == REQUEST else "✨ Request in 4K",
            callback_data=_request_data(action, r, search))
    if action == REQUEST_REMAINING:
        return remaining_button(r.tmdb_id)
    if action == PICK_SEASONS:
        return pick_button(r.tmdb_id)
    note = (" (DMs off on this server)"
            if dms_off and r.media_type == "movie" else "")
    return subscribe_button(r.media_type, r.tmdb_id, action == UNSUBSCRIBE,
                            label_note=note)


def card_keyboard(r: MediaResult, viewer: Viewer = Viewer(), *,
                  watchlist: bool = False,
                  dms_off: bool = False,
                  search: Optional[FromSearch] = None) -> InlineKeyboardMarkup:
    """The title page's buttons: the main ones `title_buttons` picks, one per
    row, then Plex watchlist when `watchlist` says the viewer has a Link, More
    like this and Dismiss. With `dms_off` (the Admin turned Subscription DMs
    off) a movie's Subscribe says so. A page for someone keeps only its
    Request buttons and Dismiss."""
    for_someone = search is not None and search.for_name is not None
    rows = [[_main_button(a, r, viewer, dms_off, search)]
            for a in title_buttons(r, viewer, for_someone=for_someone)]
    if for_someone:
        rows.append([InlineKeyboardButton(
            "🗑 Dismiss", callback_data=RQ_INFO_DISMISS)])
        return InlineKeyboardMarkup(rows)
    if watchlist:
        rows.append([watchlist_button(r.media_type, r.tmdb_id)])
    rows.append([InlineKeyboardButton(
        "🔁 More like this",
        callback_data=f"{DV_SIMILAR}:{r.media_type}:{r.tmdb_id}")])
    rows.append([InlineKeyboardButton("🗑 Dismiss", callback_data=RQ_INFO_DISMISS)])
    return InlineKeyboardMarkup(rows)


def _page_note(r: MediaResult, viewer: Viewer,
               search: Optional[FromSearch]) -> str:
    """The lines under the synopsis: whom a Request for someone is for, the
    arrival promise, and a search page's remaining-limit line when it offers
    a movie Request."""
    if search is None:
        return ARRIVAL_PROMISE if viewer.told_on_arrival else ""
    for_someone = search.for_name is not None
    lines = []
    if for_someone:
        lines.append(f"👥 Requesting for {search.for_name}.")
    elif viewer.told_on_arrival:
        lines.append(ARRIVAL_PROMISE)
    buttons = title_buttons(r, viewer, for_someone=for_someone)
    if (r.media_type == "movie" and search.quota_line
            and (REQUEST in buttons or REQUEST_4K in buttons)):
        lines.append(search.quota_line)
    return "\n".join(lines)


async def send_detail_card(ctx, chat_id: int, r: MediaResult,
                           owner_id: "int | None" = None, *,
                           search: Optional[FromSearch] = None) -> None:
    """Send the card as a photo when a poster exists, text otherwise (a dead
    poster URL degrades to the text card, never a dead tap). `owner_id` is
    the user the card is for: in a group the button gate only lets that user
    tap it (cards are not in the button history). `search` marks a page
    opened from a /request search."""
    viewer_id = owner_id if owner_id is not None else chat_id
    viewer = await read_viewer(ctx, viewer_id, r)
    if search is not None:
        viewer = replace(viewer, may_request_4k=search.may_request_4k)
    caption = build_card_caption(r, _page_note(r, viewer, search))
    watchlist = await watchlist_allowed(ctx.bot_data, viewer_id)
    kb = card_keyboard(r, viewer, watchlist=watchlist,
                       dms_off=subscription_dms_off(ctx.bot_data),
                       search=search)
    if r.poster_path:
        try:
            sent = await ctx.bot.send_photo(
                chat_id=chat_id,
                photo=f"{TMDB_POSTER_BASE}{r.poster_path}",
                caption=caption,
                parse_mode="HTML",
                reply_markup=kb,
            )
            record_card_owner(ctx.application, owner_id, sent)
            return
        except Exception:
            logger.debug("poster send failed; falling back to text card",
                         exc_info=True)
    sent = await ctx.bot.send_message(
        chat_id=chat_id,
        text=caption,
        parse_mode="HTML",
        reply_markup=kb,
        disable_web_page_preview=True,
    )
    record_card_owner(ctx.application, owner_id, sent)
