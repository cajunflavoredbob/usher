"""/trending: text-forward discovery browsing (trending / popular /
upcoming), reusing the /request pick-list idiom. The Discover Hub's
"Trending" button (and an old Requests Hub one) opens the same list edited
into the Hub message, with a back row (trending_hub). A number on a list
opens the title's page like a number in /request search results does, but
without the remaining-limit line, and its Request opens the season picker
for a show or the confirm step for a movie. A list drawn before numbers
opened the page keeps its request-jump numbers and picture buttons working.

The rule for these lists: no other user's identifiable activity. The TMDB
lists show none; "Popular here this week" (only with Tautulli linked) shows
titles only, never who watched or how many plays. Browse state lives in
user_data (dv_* keys) with its own version counter so superseded browse
messages toast instead of acting on a newer browse."""
from __future__ import annotations

import asyncio
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from http_util import NotFoundAPIError, user_friendly_message
from seerr import MediaResult, SeerrClient
from tautulli import tmdb_id_from_metadata

from bot.callback_prefixes import (
    DV_CATEGORY,
    DV_GENRE,
    DV_GENRE_TYPE,
    DV_INFO,
    DV_PAGE,
    DISCOVER_TRENDING,
    MYSTATS,
)
from bot.digest import is_linked
from bot.discover_hub import DISCOVER_HUB
from bot.hub import back_button, end_markup, message_hub, reply_end
from bot.media_card import STATUS_NOTES, send_detail_card
from bot.requests_hub import REQUESTS_HUB
from bot.shared import (
    NOT_LINKED_MSG,
    keycap_label,
    edit_or_send,
    force_end_flow_conversations,
    record_btn,
    require_seerr,
    send_typing,
)
from const import (
    KB_BUTTONS_PER_ROW,
    REQUEST_RESULTS_PER_PAGE,
    REQUEST_SEARCH_FETCH_LIMIT,
)

logger = logging.getLogger("usher")

CATEGORY_LABELS = {
    "trending": "🔥 Trending",
    "movies": "🎬 Movies",
    "tv": "📺 Shows",
    "upmovies": "🗓 Soon (Movies)",
    "uptv": "🗓 Soon (Shows)",
    "genres": "🎭 Genres",
}

GENRES_CATEGORY = "genres"
GENRE_RESULT_CATEGORY = "genre"  # dv_cat while a genre's titles are shown
_GENRE_TYPE_LABELS = {"movie": "🎬 Movies", "tv": "📺 Shows"}

SIMILAR_CATEGORY = "similar"  # dv_cat while "more like this" titles are shown
SIMILAR_LABEL = "🔁 More like this"
NO_SIMILAR_MSG = "Nothing similar to this title turned up."

POPULAR_CATEGORY = "popular"
POPULAR_LABEL = "🏆 Popular here this week"
POPULAR_PER_STAT = 10

_STALE_BROWSE_TOAST = "That browse list is stale: open /discover again."
_POPULAR_GONE_TOAST = "Popular here isn't available now: open /discover again."


def browse_hub(message):
    """The Hub a browse message was opened from: Discover, or the Requests
    Hub for a list drawn by an older version, or None for a typed command."""
    return message_hub(message, (DISCOVER_HUB, REQUESTS_HUB))


async def _may_browse(ctx: ContextTypes.DEFAULT_TYPE, user_id: int) -> bool:
    """Trending is for the Admin and Linked users only."""
    return (user_id == ctx.bot_data.get("admin_id")
            or await is_linked(ctx, user_id))


async def _popular_allowed(ctx: ContextTypes.DEFAULT_TYPE,
                           user_id: int) -> bool:
    """Popular shows the server's watch activity: the Admin and Linked users
    only, and only with Tautulli linked."""
    return bool(ctx.bot_data.get("tautulli")
                and await _may_browse(ctx, user_id))


def _labels(ctx: ContextTypes.DEFAULT_TYPE) -> dict:
    """The categories on offer: Popular here this week only for a viewer
    `_popular_allowed` cleared (kept in user_data by the caller)."""
    if ctx.user_data.get("dv_popular_ok"):
        return {**CATEGORY_LABELS, POPULAR_CATEGORY: POPULAR_LABEL}
    return CATEGORY_LABELS


async def _popular_results(client, seerr) -> list[MediaResult]:
    """The server's most watched movies then shows over 7 days. Each is
    matched to a TMDb id through its Plex guids and read from the request
    service, as every other list is, so its page has the poster, status and
    buttons of the same title opened from Trending. One with no TMDb guid, or
    that the service does not know, is left out; a read that fails is left out
    too, but when reads failed and no title could be read the failure is
    raised, so the list shows "Couldn't fetch the list" (with Try again when it
    is opened from a Hub). Only the rank is kept from Tautulli's rows: no user names, no `users_watched`, no play counts."""
    out: list[MediaResult] = []
    read_errors: list[Exception] = []
    for stat_id, media_type in (("popular_movies", "movie"),
                                ("popular_tv", "tv")):
        blocks = await client.get_home_stats(
            stat_id=stat_id, time_range=7, stats_count=POPULAR_PER_STAT)
        rows = []
        for b in blocks:
            if b.get("stat_id") == stat_id:
                rows = [r for r in (b.get("rows") or [])
                        if isinstance(r, dict) and r.get("title")]
                break
        rows = rows[:POPULAR_PER_STAT]

        async def tmdb_for(row) -> int:
            if row.get("rating_key") is None:
                return 0
            try:
                meta = await client.get_metadata(row["rating_key"])
            except Exception:
                logger.warning("Tautulli get_metadata failed", exc_info=True)
                return 0
            return tmdb_id_from_metadata(meta) or 0

        async def read(tmdb_id: int) -> "MediaResult | None":
            if not tmdb_id:
                return None
            try:
                return await seerr.get_media_result(media_type, tmdb_id)
            except NotFoundAPIError:
                return None
            except Exception as exc:
                logger.warning("Popular title read failed (tmdb=%s)", tmdb_id,
                               exc_info=True)
                read_errors.append(exc)
                return None

        ids = await asyncio.gather(*(tmdb_for(r) for r in rows))
        found = await asyncio.gather(*(read(i) for i in ids))
        out.extend(r for r in found if r is not None)
    if read_errors and not out:
        raise read_errors[0]
    return out


def _current_version(ctx: ContextTypes.DEFAULT_TYPE) -> int:
    return ctx.user_data.get("dv_version") or 0


def _result_line(index: int, r: MediaResult) -> str:
    type_emoji = "🎬" if r.media_type == "movie" else "📺"
    line = f"{index}. {type_emoji} {r.title}"
    if r.year:
        line += f" ({r.year})"
    note = STATUS_NOTES.get(r.status or 0)
    if note:
        line += f" - {note}"
    return line


def _render(ctx: ContextTypes.DEFAULT_TYPE,
            hub=None) -> tuple[str, InlineKeyboardMarkup]:
    results: list = ctx.user_data["dv_results"]
    category: str = ctx.user_data["dv_cat"]
    version: int = _current_version(ctx)
    screen: int = ctx.user_data.get("dv_screen", 0)
    last_screen = (len(results) - 1) // REQUEST_RESULTS_PER_PAGE
    screen = max(0, min(screen, last_screen))
    start = screen * REQUEST_RESULTS_PER_PAGE
    chunk = results[start:start + REQUEST_RESULTS_PER_PAGE]

    if category == GENRE_RESULT_CATEGORY:
        title = ctx.user_data.get("dv_label") or CATEGORY_LABELS["genres"]
    elif category == SIMILAR_CATEGORY:
        title = SIMILAR_LABEL
    else:
        title = _labels(ctx).get(category, POPULAR_LABEL)
    lines = [f"{title} - tap a number to open its page:", ""]
    for offset, r in enumerate(chunk):
        lines.append(_result_line(start + offset + 1, r))

    rows: list[list[InlineKeyboardButton]] = []
    btn_row: list[InlineKeyboardButton] = []
    for offset, r in enumerate(chunk):
        n = start + offset
        btn_row.append(InlineKeyboardButton(
            keycap_label(n),
            callback_data=f"{DV_INFO}:{version}:{r.media_type}:{r.tmdb_id}"))
        if len(btn_row) == KB_BUTTONS_PER_ROW:
            rows.append(btn_row)
            btn_row = []
    if btn_row:
        rows.append(btn_row)
    if last_screen > 0:
        nav: list[InlineKeyboardButton] = []
        if screen > 0:
            nav.append(InlineKeyboardButton(
                f"⬅️ Page {screen}",
                callback_data=f"{DV_PAGE}:{version}:{screen - 1}"))
        if screen < last_screen:
            nav.append(InlineKeyboardButton(
                f"Page {screen + 2} ➡️",
                callback_data=f"{DV_PAGE}:{version}:{screen + 1}"))
        rows.append(nav)
    # Category switcher: every list is one tap away.
    cat_row = [InlineKeyboardButton(label, callback_data=f"{DV_CATEGORY}:{key}")
               for key, label in _labels(ctx).items() if key != category]
    rows.append(cat_row[:3])
    if cat_row[3:]:
        rows.append(cat_row[3:])
    if ctx.user_data.get("dv_stats_ok"):
        rows.append([InlineKeyboardButton("📊 My stats",
                                          callback_data=MYSTATS)])
    if hub:
        rows.append([back_button(hub)])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _load_and_render(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                           reply_method, category: str, *,
                           user_id: int, hub=None,
                           genre: tuple | None = None,
                           similar: tuple | None = None) -> None:
    """Fetch and render a browse list. `genre` is (media_type, genre_id,
    name) for a genre's titles, which show under their own title; `similar`
    is (media_type, tmdb_id) for the titles like one title."""
    seerr: SeerrClient = ctx.bot_data["seerr"]
    ctx.user_data["dv_popular_ok"] = await _popular_allowed(ctx, user_id)
    # /mystats needs the user's own Link, so the Admin without one gets no button.
    ctx.user_data["dv_stats_ok"] = bool(
        ctx.bot_data.get("tautulli") and await is_linked(ctx, user_id))
    if category == POPULAR_CATEGORY and not ctx.user_data["dv_popular_ok"]:
        category = "trending"
    try:
        if similar:
            results = await seerr.similar_titles(
                similar[0], similar[1], limit=REQUEST_SEARCH_FETCH_LIMIT)
        elif genre:
            results = await seerr.discover_genre(
                genre[0], genre[1], limit=REQUEST_SEARCH_FETCH_LIMIT)
        elif category == POPULAR_CATEGORY:
            results = await _popular_results(ctx.bot_data["tautulli"], seerr)
        else:
            results = await seerr.discover(category,
                                           limit=REQUEST_SEARCH_FETCH_LIMIT)
    except Exception as exc:
        logger.exception("discover fetch failed")
        text = f"Couldn't fetch the list. {user_friendly_message(exc)}"
        if genre:
            retry = f"{DV_GENRE}:{_current_version(ctx)}:{genre[0]}:{genre[1]}"
        else:
            retry = DISCOVER_TRENDING
        await reply_end(ctx, reply_method, text, hub, retry,
                        user_id=user_id)
        return
    if not results:
        text = (NO_SIMILAR_MSG if similar else
                "Nothing in that list right now. Try another category.")
        await reply_end(ctx, reply_method, text, hub, user_id=user_id)
        return
    ctx.user_data["dv_version"] = _current_version(ctx) + 1
    ctx.user_data["dv_results"] = results
    ctx.user_data["dv_cat"] = (SIMILAR_CATEGORY if similar
                               else GENRE_RESULT_CATEGORY if genre
                               else category)
    if genre:
        ctx.user_data["dv_label"] = (
            f"🎭 {genre[2]} ({_GENRE_TYPE_LABELS[genre[0]][2:]})")
    ctx.user_data["dv_screen"] = 0
    text, markup = _render(ctx, hub)
    sent = await reply_method(text, reply_markup=markup)
    record_btn(ctx.application, user_id, sent)


async def trending_hub(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Discover Hub "Trending" button (also an old Requests Hub one): the
    mixed trending list, edited into the tapped Hub message."""
    q = update.callback_query
    await q.answer()
    force_end_flow_conversations(ctx, update)
    if not await _may_browse(ctx, update.effective_user.id):
        sent = await edit_or_send(q, NOT_LINKED_MSG,
                                  reply_markup=end_markup(DISCOVER_HUB))
        record_btn(ctx.application, update.effective_user.id, sent)
        return
    if await require_seerr(update, ctx,
                           reply_markup=end_markup(DISCOVER_HUB)) is None:
        return
    await send_typing(update, ctx)

    async def edit_into_hub(text, **kwargs):
        return await edit_or_send(q, text, **kwargs)

    await _load_and_render(update, ctx, edit_into_hub, "trending",
                           user_id=update.effective_user.id, hub=DISCOVER_HUB)


async def cmd_trending(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/trending [movies|tv|upcoming]: defaults to the mixed trending list."""
    if not await _may_browse(ctx, update.effective_user.id):
        await update.effective_message.reply_text(NOT_LINKED_MSG)
        return
    if await require_seerr(update, ctx) is None:
        return
    await send_typing(update, ctx)
    arg = (ctx.args[0].lower() if getattr(ctx, "args", None) else "")
    category = {"movies": "movies", "tv": "tv", "shows": "tv",
                "upcoming": "upmovies"}.get(arg, "trending")
    await _load_and_render(update, ctx, update.effective_message.reply_text,
                           category, user_id=update.effective_user.id)


async def dv_category(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not await _may_browse(ctx, update.effective_user.id):
        await q.answer(NOT_LINKED_MSG, show_alert=True)
        return
    try:
        category = q.data.split(":")[1]
    except IndexError:
        await q.answer()
        return
    ctx.user_data["dv_popular_ok"] = await _popular_allowed(
        ctx, update.effective_user.id)
    if category not in _labels(ctx):
        if category == POPULAR_CATEGORY:
            await q.answer(_POPULAR_GONE_TOAST, show_alert=True)
        else:
            await q.answer()
        return
    await q.answer()
    hub = browse_hub(q.message)
    if category == GENRES_CATEGORY:
        # Not a list: opens the movie-or-show picker. Entering bumps the
        # version so older browse messages go stale.
        ctx.user_data["dv_version"] = _current_version(ctx) + 1
        text, markup = _genre_type_screen(ctx, hub)
        sent = await q.edit_message_text(text, reply_markup=markup)
        record_btn(ctx.application, update.effective_user.id, sent)
        return
    await send_typing(update, ctx)
    await _load_and_render(update, ctx, q.edit_message_text, category,
                           user_id=update.effective_user.id, hub=hub)


def _genre_type_screen(ctx: ContextTypes.DEFAULT_TYPE,
                       hub) -> tuple[str, InlineKeyboardMarkup]:
    version = _current_version(ctx)
    rows = [[InlineKeyboardButton(
        label, callback_data=f"{DV_GENRE_TYPE}:{version}:{mt}")
        for mt, label in _GENRE_TYPE_LABELS.items()],
        [InlineKeyboardButton(CATEGORY_LABELS["trending"],
                              callback_data=f"{DV_CATEGORY}:trending")]]
    if hub:
        rows.append([back_button(hub)])
    return "🎭 Genres - movies or shows?", InlineKeyboardMarkup(rows)


async def dv_genre_type(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """dvg:<version>:<media_type>: list Seerr's genres for that type."""
    q = update.callback_query
    user_id = update.effective_user.id
    if not await _may_browse(ctx, user_id):
        await q.answer(NOT_LINKED_MSG, show_alert=True)
        return
    try:
        _, version_s, media_type = q.data.split(":")
        version = int(version_s)
    except (ValueError, IndexError):
        await q.answer()
        return
    if media_type not in _GENRE_TYPE_LABELS:
        await q.answer()
        return
    if version != _current_version(ctx):
        await q.answer(_STALE_BROWSE_TOAST, show_alert=True)
        return
    await q.answer()
    hub = browse_hub(q.message)
    await send_typing(update, ctx)
    seerr: SeerrClient = ctx.bot_data["seerr"]
    try:
        genres = await seerr.genres(media_type)
    except Exception as exc:
        logger.exception("genre list fetch failed")
        await reply_end(
            ctx, q.edit_message_text,
            f"Couldn't fetch the genres. {user_friendly_message(exc)}", hub,
            f"{DV_GENRE_TYPE}:{version}:{media_type}", user_id=user_id)
        return
    if not genres:
        await reply_end(ctx, q.edit_message_text,
                        "No genres to pick from right now.", hub,
                        user_id=user_id)
        return
    ctx.user_data["dv_genres"] = {media_type: dict(genres)}
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for genre_id, name in genres:
        row.append(InlineKeyboardButton(
            name, callback_data=f"{DV_GENRE}:{version}:{media_type}:{genre_id}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(
        CATEGORY_LABELS["genres"], callback_data=f"{DV_CATEGORY}:genres")])
    if hub:
        rows.append([back_button(hub)])
    text = f"🎭 {_GENRE_TYPE_LABELS[media_type][2:]} - pick a genre:"
    sent = await q.edit_message_text(
        text, reply_markup=InlineKeyboardMarkup(rows))
    record_btn(ctx.application, user_id, sent)


async def dv_genre(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """dvr:<version>:<media_type>:<genre_id>: a genre's titles as a list."""
    q = update.callback_query
    user_id = update.effective_user.id
    if not await _may_browse(ctx, user_id):
        await q.answer(NOT_LINKED_MSG, show_alert=True)
        return
    try:
        _, version_s, media_type, genre_s = q.data.split(":")
        version = int(version_s)
        genre_id = int(genre_s)
    except (ValueError, IndexError):
        await q.answer()
        return
    if media_type not in _GENRE_TYPE_LABELS:
        await q.answer()
        return
    names = (ctx.user_data.get("dv_genres") or {}).get(media_type) or {}
    if version != _current_version(ctx) or genre_id not in names:
        await q.answer(_STALE_BROWSE_TOAST, show_alert=True)
        return
    await q.answer()
    await send_typing(update, ctx)
    hub = browse_hub(q.message)
    await _load_and_render(update, ctx, q.edit_message_text, GENRES_CATEGORY,
                           user_id=user_id, hub=hub,
                           genre=(media_type, genre_id, names[genre_id]))


async def dv_page(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not await _may_browse(ctx, update.effective_user.id):
        await q.answer(NOT_LINKED_MSG, show_alert=True)
        return
    try:
        _, version_s, screen_s = q.data.split(":")
        version = int(version_s)
        screen = int(screen_s)
    except (ValueError, IndexError):
        await q.answer()
        return
    if version != _current_version(ctx) or not ctx.user_data.get("dv_results"):
        await q.answer(_STALE_BROWSE_TOAST, show_alert=True)
        return
    await q.answer()
    ctx.user_data["dv_screen"] = screen
    hub = browse_hub(q.message)
    text, markup = _render(ctx, hub)
    sent = await q.edit_message_text(text, reply_markup=markup)
    record_btn(ctx.application, update.effective_user.id, sent)


async def dv_info(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not await _may_browse(ctx, update.effective_user.id):
        await q.answer(NOT_LINKED_MSG, show_alert=True)
        return
    try:
        _, version_s, media_type, tmdb_id_s = q.data.split(":")
        version = int(version_s)
        tmdb_id = int(tmdb_id_s)
    except (ValueError, IndexError):
        await q.answer()
        return
    if version != _current_version(ctx):
        await q.answer(_STALE_BROWSE_TOAST, show_alert=True)
        return
    r = next((x for x in ctx.user_data.get("dv_results") or []
              if x.media_type == media_type and x.tmdb_id == tmdb_id), None)
    if r is None:
        await q.answer()
        return
    await q.answer()
    await send_detail_card(ctx, update.effective_chat.id, r,
                           update.effective_user.id)


async def dv_similar(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """dvs:<media_type>:<tmdb_id>: the titles like a detail card's title,
    sent as a new list under the card (a card is a photo, so it can't be
    edited into one)."""
    q = update.callback_query
    user_id = update.effective_user.id
    if not await _may_browse(ctx, user_id):
        await q.answer(NOT_LINKED_MSG, show_alert=True)
        return
    try:
        _, media_type, tmdb_id_s = q.data.split(":")
        tmdb_id = int(tmdb_id_s)
    except (ValueError, IndexError):
        await q.answer()
        return
    if media_type not in _GENRE_TYPE_LABELS:
        await q.answer()
        return
    await q.answer()
    if await require_seerr(update, ctx) is None:
        return
    await send_typing(update, ctx)
    await _load_and_render(update, ctx, q.message.reply_text, SIMILAR_CATEGORY,
                           user_id=user_id, similar=(media_type, tmdb_id))
