"""The Account Hub's "Subtitles" card: a Linked user chooses the languages
Usher is to fetch subtitles in (the fetch itself is bot/subtitle_fetch.py).

The languages offered are the ones enabled in the subtitle service (read on
each tap, never cached). When that read fails the card says so and lists only
the user's current picks, each still removable. Current picks are listed
first; more languages than fit go on further pages, and the first page grows
to hold every pick. The None button clears every pick."""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

import re

from bot.callback_prefixes import (SUBTITLE_CODE_PATTERN, SUBTITLE_NONE,
                                   SUBTITLE_PAGE, SUBTITLE_TOGGLE)
from bot.digest import is_linked
from bot.hub import back_button, hub_rows
from bot.shared import edit_or_send, record_btn
from bot.title_languages import default_language
from const import CALL_DEADLINE_S

logger = logging.getLogger("usher")

# Languages on one page of the card.
SUBTITLE_PAGE_SIZE = 8
# Most languages one User can hold: keeps the first page, which holds every
# pick, inside Telegram's limit on buttons per message.
MAX_SUBTITLE_LANGUAGES = 20
# The longest language name a button shows before it is cut.
SUBTITLE_LABEL_MAX = 30

_CODE = re.compile(SUBTITLE_CODE_PATTERN)

_EXPLAIN = ("I'll look for subtitles in these languages for what you "
            "request or subscribe to, on titles that are set up for "
            "subtitles.")
_EXPLAIN_FETCH_OFF = "Choose the subtitle languages you want."


async def _enabled_languages(bazarr) -> Optional[list[tuple[str, str]]]:
    """[(code2, name)] for every language the service has enabled, sorted by
    name; None when it is not set up, cannot be read, or does not answer
    within CALL_DEADLINE_S."""
    if bazarr is None:
        return None
    try:
        rows = await asyncio.wait_for(bazarr.get_languages(), CALL_DEADLINE_S)
    except Exception as exc:
        logger.info("Subtitle languages: could not read the list (%s)",
                    type(exc).__name__)
        return None
    out = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("enabled"):
            continue
        code = row.get("code2")
        if isinstance(code, str) and _CODE.fullmatch(code):
            out.append((code, str(row.get("name") or code)))
    return sorted(out, key=lambda item: item[1].lower())


def _pages(picks: list[str], enabled: Optional[list[tuple[str, str]]]
           ) -> list[list[tuple[str, str, bool, bool]]]:
    """Pages of (code, name, chosen, offered): picks first, in the order
    chosen, then the other enabled languages. The first page holds every
    pick, even when that is more than a page. `enabled` None (the list could
    not be read) offers nothing but the picks, none marked as gone."""
    names = dict(enabled or [])
    items = [(c, names.get(c, c), True, enabled is None or c in names)
             for c in picks]
    items += [(c, n, False, True) for c, n in (enabled or [])
              if c not in picks]
    first = max(SUBTITLE_PAGE_SIZE, len(picks))
    pages = [items[:first]]
    rest = items[first:]
    while rest:
        pages.append(rest[:SUBTITLE_PAGE_SIZE])
        rest = rest[SUBTITLE_PAGE_SIZE:]
    return pages


def _label(name: str, chosen: bool, offered: bool) -> str:
    text = (name if len(name) <= SUBTITLE_LABEL_MAX
            else name[:SUBTITLE_LABEL_MAX - 1] + "…")
    if chosen:
        text = f"✅ {text}" + ("" if offered else " (not offered now)")
    return text


async def _card(store, bazarr, telegram_id: int, page: int,
                default: str = "", fetching: bool = True
                ) -> tuple[str, InlineKeyboardMarkup]:
    if bazarr is None:
        return ("💬 <b>Subtitles</b>\n\nSubtitles aren't available on this "
                "server.", InlineKeyboardMarkup([[back_button("account")]]))
    picks = await store.effective_subtitle_languages(telegram_id, default)
    enabled = await _enabled_languages(bazarr)
    lines = ["💬 <b>Subtitles</b>", "",
             _EXPLAIN if fetching else _EXPLAIN_FETCH_OFF]
    if enabled is None:
        lines += ["", "I couldn't load the list of languages just now, so "
                  "only your current picks are shown. Tap one to remove it."
                  if picks else
                  "I couldn't load the list of languages just now. Try "
                  "again soon."]
        pages = _pages(picks, None)
    elif not enabled and not picks:
        lines += ["", "No subtitle languages are available yet."]
        pages = [[]]
    else:
        pages = _pages(picks, enabled)
    page = min(max(page, 0), len(pages) - 1)
    if len(pages) > 1:
        lines += ["", f"Page {page + 1} of {len(pages)}."]
    if any(not offered for _, _, _, offered in pages[page]) and enabled is not None:
        lines += ["", "A pick marked (not offered now) is no longer "
                  "available; tap it to remove it."]
    buttons = [InlineKeyboardButton(
        _label(name, chosen, offered),
        callback_data=f"{SUBTITLE_TOGGLE}:{code}")
        for code, name, chosen, offered in pages[page]]
    rows = hub_rows(buttons)
    if picks:
        rows.append([InlineKeyboardButton("🚫 None",
                                          callback_data=SUBTITLE_NONE)])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(
            "⬅️ Prev", callback_data=f"{SUBTITLE_PAGE}:{page - 1}"))
    if page < len(pages) - 1:
        nav.append(InlineKeyboardButton(
            "Next ➡️", callback_data=f"{SUBTITLE_PAGE}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([back_button("account")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _fetching(bot_data) -> bool:
    """Whether the Admin's fetch switch is on; False when the settings can't
    be read, so the card promises no fetches."""
    store = bot_data.get("settings_store")
    if store is None:
        return False
    try:
        return bool(store.settings.bazarr_fetch_subtitles)
    except Exception as exc:
        logger.info("Subtitle fetch switch: could not read the settings (%s)",
                    type(exc).__name__)
        return False


async def _show(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                page: int = 0) -> None:
    q = update.callback_query
    uid = update.effective_user.id
    if not await is_linked(ctx, uid):
        sent = await edit_or_send(
            q, "Link your Plex account first.",
            reply_markup=InlineKeyboardMarkup([[back_button("account")]]))
        record_btn(ctx.application, uid, sent)
        return
    text, markup = await _card(ctx.bot_data["store"], ctx.bot_data.get("bazarr"),
                               uid, page, default_language(ctx.bot_data),
                               _fetching(ctx.bot_data))
    sent = await edit_or_send(q, text, reply_markup=markup, parse_mode="HTML")
    record_btn(ctx.application, uid, sent)


async def account_subtitles(update: Update,
                            ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Account Hub "Subtitles" tap: open the card on its first page."""
    await update.callback_query.answer()
    await _show(update, ctx)


async def subtitles_page(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """A Prev or Next tap: show that page."""
    q = update.callback_query
    await q.answer()
    try:
        page = int(q.data.split(":", 1)[1])
    except (IndexError, ValueError):
        page = 0
    await _show(update, ctx, page)


async def subtitle_none(update: Update,
                        ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """The None button: clear every pick and mark the card touched, so the
    Admin's default no longer applies, then redraw the first page. A user who
    is no longer Linked changes nothing."""
    q = update.callback_query
    uid = update.effective_user.id
    if await is_linked(ctx, uid):
        await ctx.bot_data["store"].clear_subtitle_choice(uid)
    await q.answer()
    await _show(update, ctx)


async def subtitle_toggle(update: Update,
                          ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """A language tap: drop it when chosen (a Linked user can always do
    this), else add it (only a language the service currently has enabled,
    and only up to MAX_SUBTITLE_LANGUAGES), then redraw the first page. A
    first language tap makes the Admin's default the User's own picks
    before the change applies (see UserStore.begin_subtitle_choice). An
    add refused because the cap is reached, the language list can't be
    read, or the language isn't enabled answers the tap with a short note.
    A user who is no longer Linked changes nothing."""
    q = update.callback_query
    uid = update.effective_user.id
    code = q.data.split(":", 1)[1]
    note = ""
    if await is_linked(ctx, uid):
        store = ctx.bot_data["store"]
        default = default_language(ctx.bot_data)
        # Tapping a language ends the Admin's default for this user: the
        # default becomes their own pick first, so a tap changes it.
        await store.begin_subtitle_choice(uid, default)
        picks = await store.effective_subtitle_languages(uid, default)
        bazarr = ctx.bot_data.get("bazarr")
        if code in picks:
            await store.remove_subtitle_language(uid, code)
        elif bazarr is not None:
            enabled = await _enabled_languages(bazarr)
            if len(picks) >= MAX_SUBTITLE_LANGUAGES:
                note = (f"You can choose up to {MAX_SUBTITLE_LANGUAGES} "
                        "languages.")
            elif enabled is None:
                note = ("I couldn't load the languages just now. Try again "
                        "soon.")
            elif code not in dict(enabled):
                note = "That language isn't available now."
            else:
                await store.add_subtitle_language(uid, code)
    await q.answer(note)
    await _show(update, ctx)
