"""The Subtitle fix: a Subtitles Ticket on one episode or a movie asks the
subtitle service for a missing subtitle instead of deleting the video.

This module holds what the report flow (bot/ticket_flow.py) calls and the
poller that finishes the fix.

Starting (`resolve_target`, `start_search`):
- The title is resolved to its Radarr movie or Sonarr episode, which must have
  a file. Radarr, Sonarr and the subtitle service are each called under a
  time limit (CALL_DEADLINE_S). resolve_target turns every failure into a
  SubtitleFixError, and start_search turns a failure of its own into a
  StartOutcome.
- The video's subtitles are read first. A language the file already has (a
  non-forced subtitle, separate or built in) is refused before anything is
  sent: this fix is for a missing subtitle, and wrong subtitles are another
  case. A title the service does not know, or that has no language profile,
  is refused too (the client guards the profile as well).
- One search for that language is then sent through the same client calls the
  Subtitle fetch uses (start_movie_search, start_episode_search). Whether the
  search landed is known only when the answer came back: a lost answer, a
  timeout or a 5xx may have landed (outcome MAYBE), so the caller keeps the
  daily-limit use and polls; a refusal or a read that failed before the send
  is a definite FAILED and the caller gives the use back.

Finishing (`poll_subtitle_searches`, every minute from the job queue):
- The row lives in pending_subtitle_searches, so a restart resumes the poll.
- A tick reads the video's subtitles. The search is done when the count of
  non-forced subtitles in the language is above the baseline (0: the fix is
  only started when the language is missing): the Progress card is edited, a
  comment is added to the Seerr Ticket and the Reporter is DMed "Did this
  resolve the problem?" with Ask the Admin (the Admin, as Reporter, gets no
  Ask button).
- A tick that finds the title gone from the subtitle service, or its file
  gone or replaced (the row keeps the file's name and size from the start),
  ends the search with a neutral message: the file changed, so the search
  was stopped. The use is given back.
- After SUBTITLE_FIX_TIMEOUT_MINUTES with nothing new, the search times out:
  the Reporter is told none was found, the daily-limit use is given back
  (the Admin's Fixes are never counted), and a comment goes on the Ticket.
  When the last read failed, the search waits one more tick
  (SUBTITLE_GRACE_S) and, if the read still fails, says the check could not
  be made instead of "none was found".
- A search is ended once (finish_subtitle_search is a compare-and-set), so a
  slow tick that overlaps the next one cannot notify twice. Before the
  deadline, a failed read, a client closed by a settings reload mid-call, or
  a missing client leaves the row for the next tick. Text a Reporter sees
  never names the services."""
from __future__ import annotations

import asyncio
import html
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

from bazarr import TitleNotSearchableError
from fix_kinds import OUTCOME_COMPLETE, OUTCOME_FAILED, OUTCOME_TIMEOUT
from http_util import APIError, user_friendly_message

from bot.ask_admin import ask_admin_button
from bot.callback_prefixes import RESOLVE
from bot.shared import record_btn
# The Subtitle fetch's time-limited call helpers and the "service did not
# answer" signal are reused so both jobs treat an outage the same way.
from bot.subtitle_fetch import CALL_DEADLINE_S, _BazarrDown, _bz, _other
from bot.subtitles import _enabled_languages

logger = logging.getLogger("usher")

SUBTITLE_POLL_INTERVAL_S = 60
SUBTITLE_FIX_TIMEOUT_MINUTES = 30
# After the deadline a search whose read failed waits this long for one more
# tick before it gives up.
SUBTITLE_GRACE_S = SUBTITLE_POLL_INTERVAL_S
ASK_LABEL = "🙋 Ask the Admin"

STARTED = "started"
MAYBE = "maybe"
FAILED = "failed"

# Rows polled by a tick that has not finished them yet (a tick slower than
# the interval must not run a row twice at once).
_inflight: set[int] = set()


class SubtitleFixError(Exception):
    """The fix cannot start; `message` says why in words a Reporter can see."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class SubtitleTarget:
    """The video a Subtitle fix works on: `item_kind` is "movie" (item_id the
    Radarr movie id) or "episode" (item_id the Sonarr episode id, series_id
    its series)."""
    item_kind: str
    item_id: int
    series_id: Optional[int] = None


@dataclass(frozen=True)
class StartOutcome:
    """How starting a search went: STARTED (queued), MAYBE (the send may
    have landed) or FAILED (nothing was queued). `baseline` is the count of
    non-forced subtitles in the language before the search (0 for a search
    that was sent: a language the file has is refused)."""
    status: str
    message: str = ""
    baseline: int = 0


def _count(subtitles: list, language: str) -> int:
    """How many non-forced subtitles in `language` the service lists."""
    low = language.lower()
    return sum(1 for s in subtitles
               if not s.forced and s.code2.lower() == low)


async def resolve_target(bot_data: dict, media: dict, season: Optional[int],
                         episode: Optional[int]) -> SubtitleTarget:
    """The Radarr movie or Sonarr episode behind a picked title, which must
    have a file. Raises SubtitleFixError with a Reporter-safe message."""
    try:
        if media.get("type") == "movie":
            radarr = bot_data.get("radarr")
            if radarr is None:
                raise SubtitleFixError(
                    "The download system isn't set up for movies.")
            movie = await _other(radarr.get_movie_by_tmdb(media["tmdb_id"]))
            if movie is None or not movie.has_file:
                raise SubtitleFixError(
                    "There's no file for this movie to add subtitles to.")
            return SubtitleTarget("movie", movie.id)
        sonarr = bot_data.get("sonarr")
        tvdb = media.get("tvdb_id")
        if media.get("type") != "tv" or sonarr is None or not tvdb \
                or not episode or season is None:
            raise SubtitleFixError("I couldn't work out which episode this is.")
        series = await _other(sonarr.get_series_by_tvdb(tvdb))
        if series is None:
            raise SubtitleFixError("This show isn't in the library.")
        episodes = await _other(sonarr.get_episodes(series.id, season))
        match = next((e for e in episodes if e.episode == episode), None)
        if match is None or not match.has_file:
            raise SubtitleFixError(
                "There's no file for this episode to add subtitles to.")
        return SubtitleTarget("episode", match.id, series.id)
    except SubtitleFixError:
        raise
    except Exception as exc:
        logger.warning("Subtitle fix: could not resolve the title (%s)",
                       type(exc).__name__, exc_info=True)
        raise SubtitleFixError(user_friendly_message(exc)) from exc


async def read_subtitles(bazarr, item_kind: str, item_id: int):
    """The subtitle service's row for a movie or episode (a TitleSubtitles),
    or None when it does not know the title. Time-limited; _BazarrDown when
    the service did not answer."""
    if item_kind == "movie":
        rows = await _bz(bazarr.get_movie_subtitles([item_id]))
    else:
        rows = await _bz(bazarr.get_episode_subtitles([item_id]))
    return rows[0] if rows else None


async def read_file_marker(bot_data: dict, item_kind: str,
                           item_id: int) -> Optional[str]:
    """"name|size" of the video's file now on disk, None when it has none.
    Time-limited. Raises when it cannot be read (no client, or any error)."""
    if item_kind == "movie":
        info = await _other(bot_data["radarr"].movie_new_file(item_id))
    else:
        _season, info = await _other(
            bot_data["sonarr"].episode_new_file(item_id))
    return None if info is None else f"{info[0]}|{info[1]}"


async def language_on_file(bot_data: dict, media: dict, season: Optional[int],
                           episode: Optional[int], language: str) -> bool:
    """True when the title's file already has a non-forced subtitle in
    `language`. False when that cannot be read: the search then checks again
    before it sends anything."""
    bazarr = bot_data.get("bazarr")
    if bazarr is None:
        return False
    try:
        target = await resolve_target(bot_data, media, season, episode)
        row = await read_subtitles(bazarr, target.item_kind, target.item_id)
    except Exception:
        logger.info("Subtitle fix: could not read the languages on the file",
                    exc_info=True)
        return False
    return row is not None and _count(row.subtitles, language) > 0


async def language_names(bazarr) -> Optional[dict[str, str]]:
    """{code2: name} for the languages the service has enabled; None when
    there is no client, the read fails, or it runs past the time limit."""
    try:
        enabled = await asyncio.wait_for(_enabled_languages(bazarr),
                                         CALL_DEADLINE_S)
    except Exception:
        return None
    return None if enabled is None else dict(enabled)


async def start_search(bot_data: dict, target: SubtitleTarget,
                       language: str,
                       language_name: Optional[str] = None) -> StartOutcome:
    """Send one search for `language` for the target. A failure comes back as
    a StartOutcome (see the module docstring for what FAILED and MAYBE
    mean); nothing is raised."""
    bazarr = bot_data.get("bazarr")
    if bazarr is None:
        return StartOutcome(FAILED, "Subtitles aren't set up right now.")
    try:
        row = await read_subtitles(bazarr, target.item_kind, target.item_id)
        baseline = _count(row.subtitles, language) if row is not None else 0
    except _BazarrDown:
        return StartOutcome(FAILED, _UNREACHABLE)
    except Exception as exc:
        logger.warning("Subtitle fix: could not read the subtitles (%s)",
                       type(exc).__name__, exc_info=True)
        return StartOutcome(FAILED, user_friendly_message(exc))
    if row is None:
        return StartOutcome(FAILED, _NOT_SET_UP)
    if baseline > 0:
        # The Ticket is already filed here (the early check could not read
        # the file), so there is no Report to Admin button to point at.
        return StartOutcome(
            FAILED, f"The file already has {language_name or language} "
            "subtitles, so no search was started. Your report stays open "
            "for the Admin.")
    try:
        if target.item_kind == "movie":
            if row.profile_id is None:
                return StartOutcome(FAILED, _NOT_SET_UP)
            call = bazarr.start_movie_search(target.item_id, language,
                                             row.profile_id)
        else:
            call = bazarr.start_episode_search(target.series_id,
                                               target.item_id, language)
        await _bz(call, write=True)
    except TitleNotSearchableError:
        return StartOutcome(FAILED, _NOT_SET_UP)
    except _BazarrDown as exc:
        if exc.maybe_sent:
            return StartOutcome(MAYBE, _UNCONFIRMED, baseline)
        return StartOutcome(FAILED, _UNREACHABLE)
    except APIError as exc:
        # The service answered and refused: nothing was queued.
        logger.warning("Subtitle fix: the search was refused (%s)",
                       type(exc).__name__, exc_info=True)
        return StartOutcome(FAILED, user_friendly_message(exc))
    except Exception:
        # Anything else (a client closed by a settings reload mid-send, an
        # unexpected error) leaves it unknown whether the send landed.
        logger.warning("Subtitle fix: the search send ended in an error; "
                       "treating it as maybe sent", exc_info=True)
        return StartOutcome(MAYBE, _UNCONFIRMED, baseline)
    return StartOutcome(STARTED, "", baseline)


def already_has_text(name: str) -> str:
    """What a Reporter reads when the file already has the language and no
    Ticket has been filed yet (Report to Admin is offered beside it)."""
    return (f"The file already has {name} subtitles. If they are wrong or out "
            "of sync, tap Report to Admin and the Admin will look at it.")


_UNREACHABLE = ("I couldn't reach the subtitle service just now, so nothing "
                "was started.")
_NOT_SET_UP = ("This title isn't set up for subtitle searches yet, so nothing "
               "was started.")
_UNCONFIRMED = ("I couldn't confirm the search started, so I'll keep "
                "checking for a while.")


def timeout_minutes_text() -> str:
    return f"{SUBTITLE_FIX_TIMEOUT_MINUTES} minutes"


# The poller

def _card_text(search, line: str) -> str:
    return (f"🔧 Subtitle fix for #{search.ticket_id}: "
            f"<b>{html.escape(search.label)}</b>\n{line}")


def _ticket_line(search) -> list[str]:
    return [f"Ticket: {html.escape(search.ticket_url)}"] if search.ticket_url \
        else []


async def _paint_card(ctx, search, line: str) -> None:
    """Edit the Progress card to its final line, keeping its keyboard.
    Non-fatal: the DM is the guaranteed message."""
    if not search.message_id:
        return
    try:
        markup = (InlineKeyboardMarkup.de_json(json.loads(search.reply_markup),
                                               ctx.bot)
                  if search.reply_markup else None)
        await ctx.bot.edit_message_text(
            chat_id=search.chat_id, message_id=search.message_id,
            text=_card_text(search, line), parse_mode="HTML",
            reply_markup=markup)
    except Exception as exc:
        logger.debug("subtitle fix card paint failed (non-fatal)",
                     exc_info=exc)


async def _comment(ctx, search, text: str) -> None:
    """Add a comment to the Seerr Ticket as the Reporter when they are still
    Linked, else as the Admin. Never raises."""
    seerr = ctx.bot_data.get("seerr")
    if seerr is None:
        return
    try:
        link = await ctx.bot_data["store"].get(search.user_id)
        token = link.plex_token if link is not None else None
        await seerr.add_issue_comment(search.ticket_id, text,
                                      as_plex_token=token)
    except Exception:
        logger.exception("couldn't add the subtitle note to ticket #%d",
                         search.ticket_id)


async def _send(ctx, search, lines: list[str],
                keyboard: list[list[InlineKeyboardButton]]) -> None:
    try:
        sent = await ctx.bot.send_message(
            chat_id=search.chat_id, text="\n".join(lines), parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(keyboard))
        record_btn(ctx.application, search.user_id, sent)
    except Exception as exc:
        logger.exception("subtitle fix DM failed for search %d", search.id,
                         exc_info=exc)


async def _finish_found(ctx, search) -> None:
    if not await ctx.bot_data["store"].finish_subtitle_search(
            search.id, OUTCOME_COMPLETE):
        return
    name = html.escape(search.language_name)
    await _paint_card(ctx, search, f"🎉 Found {name} subtitles.")
    await _comment(ctx, search, (
        f"Subtitle fix requested by reporter: {search.language_name} "
        "subtitles were found and added. The video was not touched."))
    keyboard = [[
        InlineKeyboardButton(
            "✅ Yes, close it", callback_data=f"{RESOLVE}:{search.ticket_id}:yes"),
        InlineKeyboardButton(
            "💬 No, add a comment",
            callback_data=f"{RESOLVE}:{search.ticket_id}:no")]]
    if search.user_id != ctx.bot_data.get("admin_id"):
        keyboard.append([ask_admin_button(search.ticket_id, ASK_LABEL)])
    await _send(ctx, search, [
        f"🎉 Subtitle fix complete: <b>{html.escape(search.label)}</b> now "
        f"has {name} subtitles.",
        *_ticket_line(search), "",
        "Did this resolve the problem?"], keyboard)


async def _finish_unfound(ctx, search, outcome: str, card: str, head: str,
                          note: str) -> None:
    """End a search that found nothing (timeout, or the file changed): the
    use is given back to a Reporter, the card, the Ticket and the Reporter's
    DM say `card`, `note` and `head`."""
    admin_id = ctx.bot_data.get("admin_id")
    refund = search.user_id != admin_id
    if not await ctx.bot_data["store"].finish_subtitle_search(
            search.id, outcome, refund=refund):
        return
    await _paint_card(ctx, search, card)
    await _comment(ctx, search, note)
    settings = ctx.bot_data["settings_store"].settings
    lines = [head]
    if refund and not getattr(settings, "daily_autofix_unlimited", False):
        lines.append("That use was given back, so it doesn't count against "
                     "your daily limit.")
    lines += [*_ticket_line(search), "",
              "Want to add a comment for the admin to follow up?"]
    keyboard = [[InlineKeyboardButton(
        "💬 Add a comment",
        callback_data=f"{RESOLVE}:{search.ticket_id}:no")]]
    if search.user_id != admin_id:
        keyboard.append([ask_admin_button(search.ticket_id, ASK_LABEL)])
    await _send(ctx, search, lines, keyboard)


async def _finish_timeout(ctx, search, checked: bool) -> None:
    """The deadline passed. `checked` is True when the last read worked; when
    it did not, the text says the check could not be made."""
    name = html.escape(search.language_name)
    window = timeout_minutes_text()
    label = html.escape(search.label)
    if checked:
        card = f"⏱️ No {name} subtitle was found after {window}."
        head = f"⏱️ No {name} subtitle was found for <b>{label}</b> after {window}."
        note = (f"Subtitle fix requested by reporter: no "
                f"{search.language_name} subtitle was found within {window}.")
    else:
        card = f"⏱️ Couldn't check for {name} subtitles in {window}."
        head = (f"⏱️ Couldn't check whether {name} subtitles turned up for "
                f"<b>{label}</b> in {window}.")
        note = (f"Subtitle fix requested by reporter: no "
                f"{search.language_name} subtitle was confirmed within "
                f"{window} (the check itself could not be made).")
    await _finish_unfound(ctx, search, OUTCOME_TIMEOUT, card, head, note)


async def _finish_file_changed(ctx, search) -> None:
    """The title's file is gone or was replaced: the baseline no longer
    describes it, so the search stops without a verdict."""
    label = html.escape(search.label)
    await _finish_unfound(
        ctx, search, OUTCOME_FAILED,
        "⏹️ The file changed, so the search was stopped.",
        f"⏹️ The file for <b>{label}</b> changed, so the search was stopped.",
        "Subtitle fix requested by reporter: the video's file changed, so "
        "the subtitle search was stopped.")


def _seconds_past_deadline(search) -> float:
    """Seconds since the row's deadline (negative before it). A deadline that
    cannot be read counts as long passed: it is the only time bound, and a
    row without one would be polled for ever."""
    try:
        deadline = datetime.fromisoformat(
            search.timeout_at.replace(" ", "T")).replace(tzinfo=timezone.utc)
    except Exception:
        logger.exception("timeout parse failed for subtitle search %d; "
                         "treating it as timed out", search.id)
        return float("inf")
    return (datetime.now(timezone.utc) - deadline).total_seconds()


async def _file_changed(ctx, search) -> bool:
    """True when the video's file is gone or is not the one the search
    started on. A check that cannot be made, or a row that never read the
    file, is not a change."""
    try:
        marker = await read_file_marker(ctx.bot_data, search.item_kind,
                                        search.item_id)
    except Exception:
        logger.debug("subtitle search %d: the file check failed", search.id,
                     exc_info=True)
        return False
    return marker is None or (bool(search.file_marker)
                              and marker != search.file_marker)


async def _tick_one(ctx, search) -> None:
    bazarr = ctx.bot_data.get("bazarr")
    row = None
    read_ok = False
    if bazarr is not None:
        try:
            row = await read_subtitles(bazarr, search.item_kind,
                                       search.item_id)
            read_ok = True
        except _BazarrDown:
            logger.debug("subtitle search %d: the check got no answer",
                         search.id)
        except Exception:
            # A client closed by a settings reload mid-call lands here too:
            # the next tick uses the new one.
            logger.warning("subtitle search %d: the check failed",
                           search.id, exc_info=True)
    if read_ok and (row is None or await _file_changed(ctx, search)):
        await _finish_file_changed(ctx, search)
        return
    if read_ok and _count(row.subtitles, search.language) > search.baseline:
        await _finish_found(ctx, search)
        return
    late = _seconds_past_deadline(search)
    if late >= 0 and (read_ok or late >= SUBTITLE_GRACE_S):
        await _finish_timeout(ctx, search, read_ok)


async def poll_subtitle_searches(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """One tick over the searches still pending. Never raises."""
    try:
        pending = await ctx.bot_data["store"].list_pending_subtitle_searches()
    except Exception:
        logger.exception("couldn't list the pending subtitle searches")
        return
    for search in pending:
        if search.id in _inflight:
            continue
        _inflight.add(search.id)
        try:
            await _tick_one(ctx, search)
        except Exception:
            logger.exception("subtitle search %d: the tick failed", search.id)
        finally:
            _inflight.discard(search.id)
