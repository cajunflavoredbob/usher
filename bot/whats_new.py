"""What's new after an update: at startup the Admin gets one DM listing the
headlines of the releases since the version they last heard about, cut to fit
one message, then "Users will get:" and the exact text Users would get, with
Send to users and Don't send buttons (see the What's new entry in GLOSSARY.md).

Two marks live in the store's poller_marks table. The Admin mark is the
version the Admin was told about. It is written only after the DM went out,
so a blocked Admin, a Telegram error or a missing CHANGELOG.md leaves it as it
was and the next start tries again. The Users mark is the version Users were
last sent up to, or skipped up to. A new install and a downgrade set both
marks without a DM. A DM that finds no Users mark (an update from before this
feature) settles it once as a baseline, and writes
it before the DM goes out, so that a tap on the buttons can never be undone
by a later baseline write, and two unanswered updates in a row lose nothing.

Send to users creates the Broadcast job (kind WHATS_NEW_KIND) and sets the
Users mark in one store transaction, only if the mark is still what the
handler read; Don't send sets the mark the same way. Nothing in the startup
rule may stop startup.

The module also owns the What's new button on the /help message: it shows the
notes of the newest release, at or below the running version, that has notes
to show, read from CHANGELOG.md at /help time and again at the tap, and
touches neither mark."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from _version import __version__ as USHER_VERSION
from bot.admin_hub import ADMIN_HUB, refuse_outside_admin_dm
from bot.broadcast import HEADLINES_KEY, start_broadcast
from bot.callback_prefixes import WHATS_NEW_SEND, WHATS_NEW_SKIP, WHATS_NEW_VIEW
from bot.hub import end_markup
from bot.release_notes import (CHANGELOG_PATH, LEFT_OUT, TELEGRAM_LIMIT,
                               USERS_LABEL, _units, admin_dm, parse_changelog,
                               latest_user_notes, parse_version,
                               previous_release, user_text)
from bot.shared import edit_or_send, record_btn

logger = logging.getLogger("usher")

ADMIN_MARK = "whats_new_admin"
USERS_MARK = "whats_new_users"


def _buttons(version: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📤 Send to users",
                             callback_data=f"{WHATS_NEW_SEND}:{version}"),
        InlineKeyboardButton("🙅 Don't send",
                             callback_data=f"{WHATS_NEW_SKIP}:{version}"),
    ]])


async def _set_both_marks(store, current: str) -> None:
    """USERS_MARK first: if the second write fails, the Admin mark is still
    missing or old, so the next start sets both again (a new install: if still
    no linked user)."""
    await store.set_poller_mark(USERS_MARK, current)
    await store.set_poller_mark(ADMIN_MARK, current)


async def announce_whats_new(app, current: str,
                             changelog_path: Optional[Path] = None) -> None:
    """Run the startup rule for version `current`. Never raises."""
    try:
        await _announce(app, current, changelog_path or CHANGELOG_PATH)
    except Exception as exc:
        logger.warning("What's new check failed: %s", exc, exc_info=exc)


async def _announce(app, current: str, path: Path) -> None:
    cur = parse_version(current)
    if cur is None:
        logger.warning("What's new skipped: version %r is not x.y.z", current)
        return
    store = app.bot_data["store"]
    mark = await store.get_poller_mark(ADMIN_MARK)
    prev = parse_version(mark) if mark is not None else None
    if mark is not None and prev is None:
        logger.warning("What's new: stored version %r is unreadable; "
                       "treating it as no mark", mark)

    after: Optional[str]
    if prev is None:
        if not await store.list_linked_ids():
            # A new install: nothing to announce.
            await _set_both_marks(store, current)
            return
        after = None  # an upgrade from before this feature: current only
    elif prev == cur:
        return
    elif prev > cur:
        # A downgrade announces nothing.
        await _set_both_marks(store, current)
        return
    else:
        after = mark

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        logger.warning("What's new skipped: CHANGELOG.md is missing or "
                       "unreadable (%s)", exc)
        return
    releases = parse_changelog(text)
    if not any(r.version == current for r in releases):
        logger.warning("What's new skipped: CHANGELOG.md has no section "
                       "for %s", current)
        return
    if after is None:
        after = previous_release(releases, current)

    users_after = await store.get_poller_mark(USERS_MARK)
    if parse_version(users_after) is None:
        # No Users mark: settle it once, as the release just below the one
        # the Admin was first told about (the Admin mark when there is one),
        # and write it before the DM so a tap can never be undone by it.
        base = previous_release(releases, mark if prev is not None
                                else current)
        users_after = base or "0.0.0"
        await store.set_poller_mark(USERS_MARK, users_after)

    dm, users = admin_dm(releases, after, users_after, current)
    await app.bot.send_message(
        chat_id=app.bot_data["admin_id"], text=dm, parse_mode="HTML",
        reply_markup=_buttons(current) if users else None)
    await store.set_poller_mark(ADMIN_MARK, current)


def latest_notes_text() -> str:
    """The text the /help What's new button opens, read from CHANGELOG.md now;
    empty when the file is missing or unreadable or holds no For users notes
    for the running version or an older one where the first bullet fits
    USER_TEXT_LIMIT (with the closing line, when later bullets are cut)."""
    try:
        releases = parse_changelog(CHANGELOG_PATH.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        logger.warning("What's new button: CHANGELOG.md is unreadable (%s)",
                       exc)
        return ""
    return latest_user_notes(releases, USHER_VERSION)


def help_markup() -> Optional[InlineKeyboardMarkup]:
    """The one What's new button for the /help message, or None when there
    are no notes to open."""
    if not latest_notes_text():
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        "🆕 What's new", callback_data=WHATS_NEW_VIEW)]])


async def whats_new_view(update, ctx) -> None:
    """The /help What's new button, for anyone the gate lets through: send the
    latest notes as a new message, or answer with a short line and send
    nothing when there are none now."""
    q = update.callback_query
    text = latest_notes_text()
    if not text:
        await q.answer("There are no release notes to show right now.")
        return
    try:
        await q.answer()
    except Exception as exc:
        logger.warning("What's new button: the tap's answer failed: %s", exc,
                       exc_info=exc)
    await q.message.reply_text(text, parse_mode="HTML")


async def _checked_tap(update, ctx) -> Optional[tuple[str, Optional[str]]]:
    """The checks both buttons share. Returns (the tapped version, the Users
    mark as read), or None after answering a refusal that changed nothing:
    not the Admin's DM, a button with no version, a version the Users mark
    already covers ("Already handled."), or one that is not the running
    version (a later DM replaced it, or a downgrade)."""
    if await refuse_outside_admin_dm(update, ctx):
        return None
    q = update.callback_query
    version = (q.data or "").partition(":")[2]
    if parse_version(version) is None:
        await q.answer("That button is old.", show_alert=True)
        return None
    mark = await ctx.bot_data["store"].get_poller_mark(USERS_MARK)
    covered = parse_version(mark)
    if covered is not None and covered >= parse_version(version):
        await q.answer("Already handled.", show_alert=True)
        return None
    if version != USHER_VERSION:
        await q.answer("That message is old. Use the newest What's new.",
                       show_alert=True)
        return None
    return version, mark


# Room kept free in the edited DM for the report that later joins it.
_REPORT_ROOM = 200


def _kept_headlines(message, status: str, reserve: int = 0) -> str:
    """The headlines part of the tapped What's new DM (HTML), cut by whole
    lines so `status`, a blank line, the headlines and `reserve` units fit
    Telegram's limit; empty when the DM's text can't be read, or when not even
    its first line fits."""
    shown = getattr(message, "text_html", None)
    if not isinstance(shown, str):
        return ""
    lines = shown.partition(f"\n\n{USERS_LABEL}")[0].strip().split("\n")
    dropped = bool(lines) and lines[-1] == LEFT_OUT
    if dropped:
        lines.pop()
        while len(lines) > 1 and not lines[-1]:
            lines.pop()

    def build() -> str:
        return "\n".join(lines + ["", LEFT_OUT] if dropped else lines)

    room = TELEGRAM_LIMIT - _units(status) - 2 - reserve
    while len(lines) > 1 and _units(build()) > room:
        dropped = True
        lines.pop()
        # no blank line or group title left hanging at the end
        while len(lines) > 1 and (not lines[-1] or lines[-1].startswith("<b>")):
            lines.pop()
    return build() if _units(build()) <= room else ""


def _with_headlines(status: str, headlines: str) -> str:
    return f"{status}\n\n{headlines}" if headlines else status


async def whats_new_send(update, ctx) -> None:
    """Send to users: rebuild the User text for (Users mark, version], then
    create the job and set the Users mark in one transaction."""
    tapped = await _checked_tap(update, ctx)
    if tapped is None:
        return
    version, mark = tapped
    q = update.callback_query
    try:
        releases = parse_changelog(CHANGELOG_PATH.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        logger.warning("What's new send: CHANGELOG.md is unreadable (%s)", exc)
        await q.answer("I can't read the release notes. Nothing was sent.",
                       show_alert=True)
        return
    after = mark if parse_version(mark) else previous_release(releases,
                                                              version)
    text = user_text(releases, after, version)
    if not text:
        await q.answer("There is nothing for users to send.", show_alert=True)
        return
    store = ctx.bot_data["store"]
    admin_id = ctx.bot_data.get("admin_id")
    recipients = [t for t in await store.list_linked_ids() if t != admin_id]
    if not recipients:
        await q.answer("No Linked users to send to.", show_alert=True)
        return
    job = await store.create_whats_new_broadcast(
        USERS_MARK, mark, version, text, q.message.chat_id,
        q.message.message_id, recipients)
    if job is None:
        await q.answer("Already handled.", show_alert=True)
        return
    # The job and the mark are committed: whatever fails below, it must start.
    status = (f"🆕 Sending to {len(recipients)} Linked user"
              f"{'' if len(recipients) == 1 else 's'}…")
    headlines = _kept_headlines(q.message, status, _REPORT_ROOM)
    if headlines:
        # The report edits the DM again; it keeps the headlines too.
        ctx.application.bot_data.setdefault(HEADLINES_KEY, {})[job] = headlines
    try:
        await q.answer()
        await edit_or_send(q, _with_headlines(status, headlines),
                           parse_mode="HTML")
    except Exception as exc:
        logger.warning("What's new send: the tap's reply failed; sending "
                       "anyway: %s", exc, exc_info=exc)
    start_broadcast(ctx.application, job)


async def whats_new_skip(update, ctx) -> None:
    """Don't send: set the Users mark to the version, only if it is still
    what the handler read, and say the notes were not sent."""
    tapped = await _checked_tap(update, ctx)
    if tapped is None:
        return
    version, mark = tapped
    q = update.callback_query
    if not await ctx.bot_data["store"].compare_and_set_poller_mark(
            USERS_MARK, mark, version):
        await q.answer("Already handled.", show_alert=True)
        return
    try:
        await q.answer()
    except Exception as exc:
        logger.warning("What's new skip: the tap's answer failed: %s", exc,
                       exc_info=exc)
    status = f"🙅 Not sent. Users won't get the notes up to {version}."
    sent = await edit_or_send(
        q, _with_headlines(status, _kept_headlines(q.message, status)),
        parse_mode="HTML", reply_markup=end_markup(ADMIN_HUB))
    record_btn(ctx.application, update.effective_user.id, sent)
