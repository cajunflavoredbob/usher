"""Pending auto-fix completion poller and notification helpers.

DM conventions (matching bot.webhook_handlers): parse_mode="HTML" with
html.escape on every interpolated field -- media titles routinely contain
Markdown metacharacters (M*A*S*H) that would kill the send under legacy
Markdown. Every keyboard-bearing send must be passed to record_btn or the
global button gate rejects its taps (see bot.shared.record_btn).
"""
from __future__ import annotations

import asyncio
import contextlib
import html
import json
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

from fix_kinds import (KIND_MARK_FAILED, OUTCOME_COMPLETE, OUTCOME_FAILED,
                       OUTCOME_TIMEOUT)
from fix_result import ReleaseFingerprint, compare_fingerprints
import http_util
from http_util import NotFoundAPIError, TransientAPIError
from radarr import RadarrClient
from seerr import ISSUE_STATUS_RESOLVED
from sonarr import SonarrClient
from store import UserStore

from bot.ask_admin import (DEFAULT_ASK_LABEL, SUBTITLE_ASK_LABEL,
                           ask_admin_button, is_subtitle_ticket,
                           mark_failed_button, release_description)
from bot.callback_prefixes import RESOLVE
from bot.file_languages import language_gap
from bot.plex_wait import forget as forget_plex_search
from bot.plex_wait import plex_lists_new_files, read_plex_target
from bot.progress_card import (PLEX_WAIT_LINE, maybe_bump_priority,
                               prune_set_floor,
                               refresh_arr_downloads, resolve_progress_line,
                               resolve_set_progress_line)
from bot.stuck_downloads import card_state
from bot.title_languages import default_language
from bot.shared import (ISSUE_TYPE_SUBTITLES, end_action, media_action_key,
                        send_result_by_dm, try_begin_action)
from bot.ticket_reporter import (OTHER, OWN, TicketReporter, completion_words,
                                 read_ticket_reporter)
from bot.tickets import (enqueue_fix_completion, resolve_fix_context,
                         run_arr_action)
from const import AUTOFIX_TIMEOUT_HOURS

logger = logging.getLogger("usher")

# Module-level set of fix IDs currently being processed by a tick. If a single
# tick's await chain stretches past the next poll mark (slow Sonarr/Radarr), the
# next tick sees the ID still in-flight and skips it -- otherwise we'd
# double-notify on a fix that completes mid-tick.
_inflight: set[int] = set()

# A completed Fix's follow-up (Blocklist on repeat, then the completion DM)
# runs in its own task, since Mark Failed can wait minutes on a slow delete.
# The tick waits for it up to FOLLOWUP_INLINE_S, then moves on to the other
# Fixes and leaves it running.
FOLLOWUP_INLINE_S = 2.0
_followups: set[asyncio.Task] = set()


# How long a stop of the bot waits for running follow-ups: one delete's wait
# plus one lost blocklist answer's.
FOLLOWUP_STOP_WAIT_S = http_util.DELETE_WAIT_S + http_util.BLOCKLIST_WAIT_S
# One title's follow-ups run its Mark Failed in turn: media_action_key ->
# [lock, follow-ups holding or waiting for it].
_title_turns: dict[str, list] = {}


async def wait_for_followups() -> None:
    """Return once every follow-up started so far has ended."""
    while _followups:
        await asyncio.wait(set(_followups))


async def finish_followups(limit_s: Optional[float] = None) -> None:
    """Wait up to `limit_s` (FOLLOWUP_STOP_WAIT_S) for running follow-ups,
    then cancel the ones still running."""
    limit_s = FOLLOWUP_STOP_WAIT_S if limit_s is None else limit_s
    try:
        await asyncio.wait_for(wait_for_followups(), limit_s)
    except asyncio.TimeoutError:
        left = set(_followups)
        logger.warning("stop: %d Fix follow-up(s) still running after %.0fs; "
                       "cancelling them", len(left), limit_s)
        for task in left:
            task.cancel()
        await asyncio.gather(*left, return_exceptions=True)


@contextlib.asynccontextmanager
async def _title_turn(key: str):
    """Hold `key`'s turn: one title's follow-ups pass here one at a time."""
    entry = _title_turns.setdefault(key, [asyncio.Lock(), 0])
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if not entry[1]:
            del _title_turns[key]


def _end_followup(task: asyncio.Task) -> None:
    _followups.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.error("a Fix's completion follow-up failed",
                     exc_info=task.exception())


async def poll_pending_autofixes(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Check on each pending auto-fix; notify when complete or timed out."""
    store: UserStore = ctx.bot_data["store"]
    pending = await store.list_pending_autofixes()
    # A Fix that ended without a final paint leaves no floor behind.
    prune_set_floor({f.id for f in pending})
    if not pending:
        return
    logger.debug("Polling %d pending auto-fixes", len(pending))
    await refresh_arr_downloads(
        ctx,
        movies=any(f.media_type == "movie" for f in pending),
        tv=any(f.media_type == "tv" for f in pending))

    for fix in pending:
        if fix.id in _inflight:
            logger.debug("poll: fix %d still in-flight from prior tick; skipping", fix.id)
            continue
        _inflight.add(fix.id)
        try:
            # Re-fetch the arr clients each iteration so a settings reload
            # mid-tick picks up the new clients on the very next fix.
            radarr: Optional[RadarrClient] = ctx.bot_data.get("radarr")
            sonarr: Optional[SonarrClient] = ctx.bot_data.get("sonarr")

            # Check timeout first. Status is marked BEFORE notifying: a failed
            # status write must not re-send the same DM every tick, so we
            # prefer losing one notification over spamming (same policy as
            # the webhook dedupe).
            timed_out = False
            try:
                timeout_at = datetime.fromisoformat(fix.timeout_at.replace(" ", "T")).replace(tzinfo=timezone.utc)
                timed_out = datetime.now(timezone.utc) >= timeout_at
            except Exception:
                # The timestamp is the ONLY time bound on a fix. Leaving
                # timed_out False on a corrupt value re-polled the row every
                # tick forever; treat it as timed out so it
                # exits the poll set through the normal marked path.
                logger.exception(
                    "timeout parse failed for fix %d; treating as timed out", fix.id)
                timed_out = True
            if timed_out:
                try:
                    await store.mark_autofix_status(fix.id, OUTCOME_TIMEOUT)
                except Exception:
                    logger.exception("couldn't mark fix %d timed out; retrying next tick", fix.id)
                    continue
                forget_plex_search(fix.id)
                missing = ("" if _awaiting_plex(fix)
                           else await _missing_episodes(fix, sonarr))
                await _paint_progress(
                    ctx, store, fix,
                    final=(f"⏱️ Timed out after {AUTOFIX_TIMEOUT_HOURS}h, "
                           + ("downloaded, but Plex hasn't added it yet."
                              if _awaiting_plex(fix)
                              else f"still missing {missing}." if missing
                              else "no new file imported.")))
                await _notify_timeout(ctx, fix, missing)
                continue

            # Poll for completion (dispatch lives on PendingAutofix.is_complete)
            try:
                before = list(fix.expected_episode_ids)
                try:
                    done, extra = await fix.is_complete(radarr, sonarr)
                finally:
                    if fix.expected_episode_ids != before:
                        # A vanished sibling was dropped in memory: keep it
                        # dropped across a restart.
                        await store.set_autofix_expected_episodes(
                            fix.id, fix.expected_episode_ids)
                waiting_on_plex = False
                plex = ctx.bot_data.get("plex_server")
                if done and fix.plex_wait and plex is not None:
                    # The download system has the file; the Fix is complete
                    # only once Plex lists it.
                    done = await _wait_for_plex(
                        ctx, store, fix, plex, radarr, sonarr)
                    waiting_on_plex = not done
                if done:
                    await store.mark_autofix_status(fix.id, OUTCOME_COMPLETE)
                    forget_plex_search(fix.id)
                    repeat = _combine(
                        await _detect_repeat(fix, radarr, sonarr),
                        await _detect_language_gap(ctx, store, fix))
                    refunded = False
                    if repeat is not None:
                        # The Admin's own Fixes are never refunded (they
                        # are not counted against a limit). The DM only
                        # claims a refund that was actually recorded.
                        # The bot's own Mark Failed (blocklist-on-repeat)
                        # is not the Reporter's use either.
                        refunded = await _record_repeat(
                            store, fix,
                            refund=(fix.user_id != ctx.bot_data.get("admin_id")
                                    and not fix.auto_blocklisted))
                        await _paint_progress(
                            ctx, store, fix,
                            final=f"🔁 {_repeat_sentence(repeat)}")
                    else:
                        await _paint_progress(ctx, store, fix,
                                              final="🎉 Replacement downloaded.")
                    task = asyncio.create_task(_finish_complete(
                        ctx, store, fix, extra, repeat, refunded))
                    _followups.add(task)
                    task.add_done_callback(_end_followup)
                    await asyncio.wait({task}, timeout=FOLLOWUP_INLINE_S)
                elif not waiting_on_plex:
                    await _paint_progress(ctx, store, fix)
            except NotFoundAPIError:
                # Media was deleted from Sonarr/Radarr between enqueue and poll.
                logger.info("poll: media removed for fix %d; marking failed", fix.id)
                await store.mark_autofix_status(fix.id, OUTCOME_FAILED)
                forget_plex_search(fix.id)
                await _notify_media_gone(ctx, fix)
            except TransientAPIError as exc:
                logger.debug("poll: transient error for fix %d; will retry next tick: %s", fix.id, exc)
            except Exception as exc:
                logger.exception("poll failed for fix %d", fix.id, exc_info=exc)
        finally:
            _inflight.discard(fix.id)


async def _finish_complete(ctx, store: UserStore, fix, extra: str,
                           repeat: Optional[Repeat], refunded: bool) -> None:
    """After a Fix completed: Blocklist on repeat when it applies, then the
    completion DM and the Reporter comment."""
    run = (await _blocklist_on_repeat(ctx, store, fix, repeat)
           if repeat is not None else NOT_RUN)
    reporter = await _read_reporter(ctx, fix)
    await _notify_complete(
        ctx, fix, extra, repeat=repeat,
        refunded=refunded and _limit_enforced(ctx),
        retrying=run.searching, reporter=reporter,
        blocklisted=run.blocklisted,
        deleted_not_followed=run.deleted_not_followed,
        removing_not_followed=run.removing_not_followed)
    if not (run.deleted_not_followed or run.removing_not_followed):
        await _ask_reporter_on_ticket(ctx, fix, reporter)


def _awaiting_plex(fix) -> bool:
    """True when the download landed and the Fix waits only for Plex."""
    return bool(fix.plex_wait and fix.plex_file_since)


async def _wait_for_plex(ctx, store: UserStore, fix, plex, radarr,
                         sonarr) -> bool:
    """The Plex phase of a Fix whose download landed: record when it landed,
    ask Plex for one scan (of each Library the stored section names), then
    report whether Plex lists the new file. A
    Plex that cannot be reached counts as "not yet" (the timeout speaks).
    The scan is marked after it was asked: a failed ask is tried again next
    tick, and a scan asked twice only does the work twice."""
    if not fix.plex_file_since:
        fix.plex_file_since = await store.mark_autofix_file_landed(fix.id)
    if not fix.plex_scan_asked and fix.plex_section:
        try:
            for section in fix.plex_section.split(","):
                await plex.scan(section, fix.plex_folder or None)
            await store.mark_autofix_plex_scanned(fix.id)
            fix.plex_scan_asked = 1
        except Exception as exc:
            logger.warning("couldn't ask Plex to scan for fix %d: %s",
                           fix.id, exc)
    try:
        if await plex_lists_new_files(plex, fix, radarr, sonarr):
            return True
    except Exception as exc:
        logger.warning("couldn't check Plex for fix %d: %s", fix.id, exc)
    await _paint_progress(ctx, store, fix, final=PLEX_WAIT_LINE)
    return False


async def _missing_episodes(fix, sonarr) -> str:
    """For a timed-out TV Fix whose file held several episodes: the codes
    of the ones still without a file ("S01E02, S01E03"), but only when at
    least one other tracked episode did get its file back. '' otherwise
    (nothing came back, a single episode, a movie, or Sonarr can't say)."""
    ids = fix.tracked_episode_ids()
    if fix.media_type != "tv" or sonarr is None or len(ids) < 2:
        return ""
    try:
        states = await sonarr.episode_file_states(ids)
    except Exception:
        logger.warning("couldn't check which episodes are missing for fix %d",
                       fix.id, exc_info=True)
        return ""
    if not any(has for _, has in states):
        return ""
    return ", ".join(code for code, has in states if not has)


async def _detect_repeat(fix, radarr, sonarr) -> Optional[ReleaseFingerprint]:
    """The replacement's fingerprint when it looks like the same release as
    the file the Fix deleted, else None. An unknown comparison (nothing was
    read before, or the read after failed) is not a repeat: it must never
    block or change a completion."""
    if not fix.before_fingerprint.known:
        return None
    try:
        if fix.media_type == "movie" and radarr and fix.radarr_movie_id:
            after = await radarr.read_fingerprint(fix.radarr_movie_id)
        elif fix.media_type == "tv" and sonarr and fix.sonarr_episode_id:
            after = await sonarr.read_fingerprint(fix.sonarr_episode_id)
        else:
            return None
    except Exception as exc:
        logger.warning("repeat check: couldn't read the new file for fix %d: %s",
                       fix.id, exc)
        return None
    if compare_fingerprints(fix.before_fingerprint, after) == "same":
        return after
    return None


@dataclass(frozen=True)
class Repeat:
    """Why a finished Fix counts as a Repeat: `release` is the fingerprint of a
    replacement that looks like the same release; `language` is a phrase such as
    "no English audio" when the new file looks like it still lacks the wanted
    language. At least one is set."""
    release: Optional[ReleaseFingerprint] = None
    language: str = ""


def _combine(release: Optional[ReleaseFingerprint],
             language: str) -> Optional[Repeat]:
    """The Repeat for a same-release finding and a language finding; None
    when there is neither."""
    if release is None and not language:
        return None
    return Repeat(release=release, language=language)


async def _detect_language_gap(ctx, store: UserStore, fix) -> str:
    """The phrase for what the new file still lacks ("no English audio"), or
    "" when the Ticket is not an Audio or Subtitles Ticket, nothing is lacking
    or that cannot be told. For a Subtitles Ticket the wanted languages are the
    Reporter's Subtitle languages as they are now. Never raises, and no
    longer than file_languages.GAP_TIMEOUT_S plus the one database read.
    A whole-scope Fix of a season, the Specials or a whole show (its row has
    a season, 0 for the Specials or a whole show) is never checked: the
    check reads one episode, which cannot speak for the whole run."""
    if fix.sonarr_season is not None:
        return ""
    wanted: list[str] = []
    if (fix.issue_type == ISSUE_TYPE_SUBTITLES
            and fix.reporter_telegram_id is not None):
        try:
            wanted = await store.effective_subtitle_languages(
                fix.reporter_telegram_id, default_language(ctx.bot_data))
        except Exception:
            logger.exception("couldn't read the Subtitle languages for fix %d",
                             fix.id)
    return await language_gap(ctx.bot_data, fix, wanted)


async def _record_repeat(store: UserStore, fix, *, refund: bool) -> bool:
    """Record the repeat outcome on the Fix's event (and the refund when
    `refund`). Returns whether the use was really given back. The completion
    is already marked; a failure here costs the refund and the 'repeat'
    outcome mark, and is logged."""
    try:
        await store.mark_autofix_repeat(fix.id, refunded=refund)
    except Exception:
        logger.exception("couldn't record the repeat for fix %d", fix.id)
        return False
    return refund


def _is_subtitles_language_only(fix, repeat: Repeat) -> bool:
    """True for a Repeat that is only a missing Subtitles language (no
    same-release finding): that one never blocklists."""
    return (fix.issue_type == ISSUE_TYPE_SUBTITLES
            and repeat.release is None)


@dataclass(frozen=True)
class BlocklistRun:
    """What the bot's own Mark Failed did, read from its result: `searching`
    when a new download is tracked, `blocklisted` when a release was
    blocklisted, `file_deleted` when the file was deleted, `file_removing`
    when no check saw the file gone before the delete's wait ran out. All
    False when Mark Failed did not run."""
    searching: bool = False
    blocklisted: bool = False
    file_deleted: bool = False
    file_removing: bool = False

    @property
    def deleted_not_followed(self) -> bool:
        return self.file_deleted and not self.searching

    @property
    def removing_not_followed(self) -> bool:
        return self.file_removing and not self.searching


NOT_RUN = BlocklistRun()


async def _blocklist_on_repeat(ctx, store: UserStore, fix,
                               repeat: Repeat) -> BlocklistRun:
    """With the "Auto-fix blocklists on a repeat" switch on, run Mark Failed
    once for a Reporter's repeat: the same workflow and per-title
    serialization as an Admin's Mark Failed, enqueued as a new Fix row marked
    so its own repeat never comes back here. The Admin is DMed what Mark
    Failed did. Returns what Mark Failed did (`searching` is True when a new
    download is tracked, and the Reporter is told). Never raises: the
    completion DM must go out whatever happens here, and once Mark Failed ran
    the Admin is DMed even when a later step fails."""
    cfg = ctx.bot_data["settings_store"].settings
    admin_id = ctx.bot_data.get("admin_id")
    if (not getattr(cfg, "autofix_blocklist_on_repeat", False)
            or fix.user_id == admin_id or fix.auto_blocklisted):
        return NOT_RUN
    if _is_subtitles_language_only(fix, repeat):
        # The subtitle service may simply not have fetched yet: Mark Failed
        # would delete a good file and blocklist a good release.
        return NOT_RUN
    run: Optional[BlocklistRun] = None  # set once Mark Failed ran
    try:
        fix_ctx, err = await resolve_fix_context(
            ctx.bot_data["seerr"], fix.ticket_id, action_name="Mark Failed")
        if err is not None:
            logger.info("blocklist on repeat skipped for #%d: %s", fix.ticket_id, err)
            await _notify_admin_skipped(ctx, fix, repeat, err)
            return NOT_RUN
        assert fix_ctx is not None
        key = media_action_key(fix_ctx.media)
        # Another follow-up on this title goes first, not instead.
        async with _title_turn(key):
            if not try_begin_action(ctx, key):
                logger.info("blocklist on repeat skipped for #%d: another fix is running",
                            fix.ticket_id)
                await _notify_admin_skipped(ctx, fix, repeat,
                                            "another fix is running for this title.")
                return NOT_RUN
            try:
                plex_target = await read_plex_target(
                    ctx.bot_data.get("plex_server"),
                    rating_key=fix_ctx.rating_key,
                    media_type=fix_ctx.media["type"], season=fix_ctx.season,
                    episode=fix_ctx.episode)
                result = await run_arr_action(
                    fix_ctx.media, fix_ctx.season, fix_ctx.episode,
                    ctx.bot_data.get("radarr"), ctx.bot_data.get("sonarr"),
                    action="mark_failed")
                if result.status == "failed":
                    logger.warning("blocklist on repeat failed for #%d: %s",
                                   fix.ticket_id, result.message)
                    await _notify_admin_skipped(
                        ctx, fix, repeat, f"Mark Failed failed: {result.message}")
                    return NOT_RUN
                run = BlocklistRun(
                    blocklisted="blocklist" in result.steps_done,
                    file_deleted="delete" in result.steps_done,
                    file_removing="deleting" in result.steps_done)
                # Logged as the Admin's Fix (not counted against anyone's limit,
                # and the retry warning still sees it).
                event_id = await store.log_autofix(
                    admin_id, fix_ctx.media["type"], fix_ctx.media["tmdb_id"],
                    season=fix_ctx.season, episode=fix_ctx.episode,
                    kind=KIND_MARK_FAILED)
                if result.should_poll:
                    try:
                        await enqueue_fix_completion(
                            store, fix=fix_ctx, result=result, chat_id=fix.chat_id,
                            user_id=fix.user_id, ticket_url=fix.ticket_url,
                            event_id=event_id, auto_blocklisted=True,
                            plex=plex_target)
                        run = replace(run, searching=True)
                    except Exception:
                        logger.exception("couldn't enqueue the blocklist-on-repeat "
                                         "fix for #%d", fix.ticket_id)
            finally:
                end_action(ctx, key)
        await _notify_admin_blocklisted(ctx, fix, repeat, result.message, run)
        return run
    except Exception as exc:
        logger.exception("blocklist on repeat failed for #%d", fix.ticket_id)
        if run is None:
            await _notify_admin_skipped(
                ctx, fix, repeat, f"an error came up ({type(exc).__name__}).")
            return NOT_RUN
        # Mark Failed ran: say what it did, whatever failed after it.
        await _notify_admin_blocklisted(ctx, fix, repeat, result.message, run)
        return run


async def _notify_admin_skipped(ctx, fix, repeat: Repeat,
                                reason: str) -> None:
    """Tell the Admin the switch did not act on a Reporter's repeat. Never
    raises: a failed send must not stop the Reporter's completion DM."""
    try:
        lines = [
            f"⚠️ Auto-fix could not blocklist a repeat on its own: "
            f"<b>{html.escape(fix.label)}</b>",
            f"A Reporter's Auto-fix brought back {_admin_what(repeat)}.",
            f"Why: {html.escape(reason)}",
            *_ticket_line(fix),
            "Use Mark Failed from the Ticket if you want it blocklisted.",
        ]
        await ctx.bot.send_message(chat_id=ctx.bot_data["admin_id"],
                                   text="\n".join(lines), parse_mode="HTML")
    except Exception as exc:
        logger.exception("notify admin of skipped blocklist failed for fix %d",
                         fix.id, exc_info=exc)


async def _notify_admin_blocklisted(ctx, fix, repeat: Repeat, message: str,
                                    run: BlocklistRun) -> None:
    if run.blocklisted:
        head = "🚫 Auto-fix blocklisted a release on its own"
    elif run.file_deleted:
        head = "⚠️ Auto-fix deleted a file on its own, without blocklisting"
    elif run.file_removing:
        head = ("⚠️ Auto-fix asked to delete a file on its own, without "
                "blocklisting")
    else:
        head = "⚠️ Auto-fix ran Mark Failed on its own, without blocklisting"
    lines = [
        f"{head}: <b>{html.escape(fix.label)}</b>",
        f"A Reporter's Auto-fix brought back {_admin_what(repeat)}.",
        html.escape(message),
        *_ticket_line(fix),
    ]
    if not run.searching:
        lines.append("Usher is not tracking a new download: use Mark Failed "
                     "or search from the Ticket.")
    if run.blocklisted:
        lines.append("If it was a good release, remove it from the blocklist "
                     "in Sonarr or Radarr.")
    try:
        await ctx.bot.send_message(chat_id=ctx.bot_data["admin_id"],
                                   text="\n".join(lines), parse_mode="HTML")
    except Exception as exc:
        logger.exception("notify admin of blocklist failed for fix %d", fix.id,
                         exc_info=exc)


def _limit_enforced(ctx) -> bool:
    """Whether the daily Auto-fix limit applies (so a refund means something
    to the Reporter)."""
    cfg = ctx.bot_data["settings_store"].settings
    return not getattr(cfg, "daily_autofix_unlimited", False)


def _repeat_sentence(repeat: Repeat) -> str:
    """The repeat line for a Repeat, already escaped for HTML, worded as a hint:
    for a same-release repeat it names the group and quality when known; for a
    language repeat it names what the new file looks like it still lacks."""
    if repeat.release is None:
        return (f"Replacement looks like it still has {html.escape(repeat.language)}, "
                "so it may not have fixed the problem.")
    known = [x for x in (repeat.release.group, repeat.release.quality) if x]
    named = f" ({html.escape(', '.join(known))})" if known else ""
    sentence = (f"Replacement looks like the same release{named} "
                "and probably didn't fix the problem.")
    if repeat.language:
        sentence += f" It also looks like it still has {html.escape(repeat.language)}."
    return sentence


def _admin_what(repeat: Repeat) -> str:
    """What a Reporter's repeat brought back, for the Admin's DMs, already
    escaped for HTML (like `_repeat_sentence`)."""
    if repeat.release is None:
        return html.escape(f"a file that looks like it still has {repeat.language}")
    what = f"the same release: {release_description(repeat.release)}"
    if repeat.language:
        what += f", and it looks like it still has {repeat.language}"
    return html.escape(what)


# What _set_progress_line returns when the card should be left as it is.
_LEAVE_CARD = ""


async def _set_progress_line(sonarr, fix, tracked: list, progress, ctx):
    """The Progress line for a Fix over several episodes, whose percent
    covers the whole set, not just what is still queued; None for a Fix over
    one episode or none. _LEAVE_CARD when Sonarr knows none of the tracked
    episodes. A failed file lookup raises, which _paint_progress's handler
    turns into leaving the card as it is."""
    if len(tracked) <= 1:
        return None
    by_id = {e.id: e.has_file for e in
             await sonarr.get_series_episodes(fix.sonarr_series_id)}
    known = [i for i in tracked if i in by_id]
    with_file = {i for i in known if by_id[i]}
    if not known:
        return _LEAVE_CARD
    if progress is None and not with_file:
        return "🔎 Searching for a replacement…"
    return await resolve_set_progress_line(
        ctx, progress, known, with_file, key=fix.id,
        fallback_line=fix.last_progress)


async def _paint_progress(ctx: ContextTypes.DEFAULT_TYPE, store: UserStore,
                          fix, final: str = "") -> None:
    """Paint a fix's Progress card (the /issue confirmation, or the new
    message an admin Fix sends) through the replacement: live
    queue percent/ETA while downloading, a final line on completion or
    timeout. Each edit keeps the card's stored keyboard. Legacy rows (no
    message_id) keep the send-only behavior. All
    failures are non-fatal -- the completion/timeout DMs remain the
    guaranteed channel."""
    if not fix.message_id:
        return
    try:
        if final:
            line = final
        else:
            progress = None
            set_line = None
            if fix.media_type == "movie" and fix.radarr_movie_id:
                radarr = ctx.bot_data.get("radarr")
                if radarr:
                    progress = await radarr.get_queue_progress(fix.radarr_movie_id)
            elif fix.media_type == "tv" and fix.sonarr_series_id:
                sonarr = ctx.bot_data.get("sonarr")
                if sonarr:
                    tracked = fix.tracked_episode_ids()
                    progress = await sonarr.get_queue_progress(
                        fix.sonarr_series_id, tracked or None)
                    set_line = await _set_progress_line(
                        sonarr, fix, tracked, progress, ctx)
                    if set_line == _LEAVE_CARD:
                        return
            if set_line is not None:
                line = set_line
            elif progress is None:
                line = "🔎 Searching for a replacement…"
            else:
                line = await resolve_progress_line(
                    ctx, progress, verb="Replacing",
                    fallback_line=fix.last_progress)
            if progress is not None and not fix.bumped and progress.download_ids:
                if await maybe_bump_priority(ctx, progress.download_ids):
                    await store.mark_autofix_bumped(fix.id)
                    fix.bumped = 1
        # A download the Admin has been told about as stuck replaces the
        # line, and the card gets a Ping the Admin button (not on a final
        # line, and not on the Admin's own Fix). When it clears, the normal
        # line comes back and the stored keyboard with it.
        ping = None
        if not final:
            stuck = await card_state(ctx, fix)
            if stuck is not None:
                line, ping = stuck
        if line == fix.last_progress:
            return
        # An edit without reply_markup drops the keyboard, so pass back the
        # one the card was sent with (a Hub /issue card's back button; a
        # typed /issue card and an admin Fix's card store none).
        markup = (InlineKeyboardMarkup.de_json(json.loads(fix.reply_markup),
                                               ctx.bot)
                  if fix.reply_markup else None)
        if ping is not None:
            rows = list(markup.inline_keyboard) if markup else []
            markup = InlineKeyboardMarkup([*rows, [ping]])
        await ctx.bot.edit_message_text(
            chat_id=fix.chat_id,
            message_id=fix.message_id,
            text=f"{_progress_header(fix)}\n{line}",
            parse_mode="HTML",
            reply_markup=markup,
        )
        await store.set_autofix_progress(fix.id, line)
    except Exception as exc:
        logger.debug("autofix progress paint failed (non-fatal)", exc_info=exc)


def _fix_name(fix) -> str:
    """What a Fix is called to the person told about it: a Reporter's own
    Redownload is an "Auto-fix"; an Admin's Fix says its own name."""
    return html.escape(fix.action_name) if fix.action_name else "Auto-fix"


def _progress_header(fix) -> str:
    """The Progress card's first line. A Reporter's /issue Auto-fix says
    "Auto-fix"; an admin Fix says its own name, as its card did when painted."""
    label = f"<b>{html.escape(fix.label)}</b>"
    if fix.action_name:
        return f"🔧 {html.escape(fix.action_name)} for #{fix.ticket_id}: {label}"
    return f"🔧 Auto-fix: {label}"


def _ticket_line(fix) -> list[str]:
    """The "Ticket: <url>" line, or nothing for legacy rows enqueued
    before the admin-fix path learned to set ticket_url."""
    return [f"Ticket: {html.escape(fix.ticket_url)}"] if fix.ticket_url else []


async def _notify_media_gone(ctx: ContextTypes.DEFAULT_TYPE, fix) -> None:
    lines = [
        f"⚠️ {_fix_name(fix)} abandoned for <b>{html.escape(fix.label)}</b>.",
        "The title was removed from the download system before the new file landed.",
        *_ticket_line(fix),
    ]
    try:
        await send_result_by_dm(ctx, chat_id=fix.chat_id, user_id=fix.user_id,
                                text="\n".join(lines))
    except Exception as exc:
        logger.exception("notify_media_gone send_message failed for fix %d", fix.id, exc_info=exc)


async def _notify_complete(ctx: ContextTypes.DEFAULT_TYPE, fix, extra: str = "",
                           repeat: Optional[Repeat] = None,
                           refunded: bool = False,
                           retrying: bool = False,
                           reporter: Optional[TicketReporter] = None,
                           blocklisted: bool = True,
                           deleted_not_followed: bool = False,
                           removing_not_followed: bool = False) -> None:
    """The completion DM. When the Admin's Fix is on a Ticket the Admin did
    not file, or when whose Ticket it is can't be told, the Admin is asked as
    the fixer: close it, or add a note for the Reporter. `reporter` is None
    unless the Admin started the Fix from the Fix menu (`_is_admin_fix`).
    `deleted_not_followed` / `removing_not_followed`: the bot's own Mark
    Failed deleted the file, or no check saw it gone before the wait limit,
    and tracks no new download."""
    words = completion_words(reporter)
    no_file_followed = deleted_not_followed or removing_not_followed

    def build_head(by_dm: bool) -> list[str]:
        if no_file_followed:
            gone = ("I asked for it to be removed" if removing_not_followed
                    and not deleted_not_followed else "it was removed")
            head = [f"⚠️ {_fix_name(fix)}: the copy of "
                    f"<b>{html.escape(fix.label)}</b> that came back was the "
                    f"same one, so {gone}.",
                    "I can't track a new download for it. Ask the Admin for "
                    "a new copy."]
            if refunded:
                head.append("That use was given back, so it doesn't count "
                            "against your daily limit.")
            return head
        if repeat is None:
            return [f"🎉 {_fix_name(fix)} complete: <b>{html.escape(fix.label)}</b> downloaded{extra}."]
        head = [f"🔁 {_fix_name(fix)} complete: <b>{html.escape(fix.label)}</b> "
                f"downloaded{extra}.", _repeat_sentence(repeat)]
        if refunded:
            head.append("That use was given back, so it doesn't count "
                        "against your daily limit.")
        if retrying:
            head.append(("I'm trying a different release now and will "
                         if blocklisted else "I'm searching again now and will ")
                        + f"{'DM you' if by_dm else 'tell you'} when it lands.")
        return head

    tail = [*_ticket_line(fix)]
    if not no_file_followed:
        tail += ["", words.question]
    extra_lines: list[str] = []
    row = [InlineKeyboardButton(words.no_label,
                                callback_data=f"{RESOLVE}:{fix.ticket_id}:no")]
    if not retrying:
        # No close button while the bot's own retry runs: the Ticket is not
        # done until that retry lands.
        row.insert(0, InlineKeyboardButton(words.yes_label,
                                           callback_data=f"{RESOLVE}:{fix.ticket_id}:yes"))
    keyboard = [row]
    if no_file_followed:
        # No Yes/No: the file is gone or going. Only the ask-the-Admin button.
        keyboard = [[ask_admin_button(
            fix.ticket_id,
            SUBTITLE_ASK_LABEL if await is_subtitle_ticket(
                ctx, fix.ticket_id, fix.issue_type) else DEFAULT_ASK_LABEL)]]
    elif repeat is not None and not retrying:
        # The Admin's own repeat offers Mark Failed, except for a missing
        # subtitle language (the auto path refuses that too); a Reporter asks
        # the Admin (not while the bot is already trying a different release).
        is_admin = fix.user_id == ctx.bot_data.get("admin_id")
        if not (is_admin and _is_subtitles_language_only(fix, repeat)):
            if is_admin:
                extra_lines.append("")
                extra_lines.append("⚠️ 🚫 Mark Failed deletes the current file from "
                                   "disk before searching for a replacement.")
            keyboard.append([mark_failed_button(fix.ticket_id) if is_admin
                             else ask_admin_button(
                                 fix.ticket_id,
                                 SUBTITLE_ASK_LABEL if await is_subtitle_ticket(
                                     ctx, fix.ticket_id, fix.issue_type)
                                 else DEFAULT_ASK_LABEL)])
    try:
        await send_result_by_dm(
            ctx, chat_id=fix.chat_id, user_id=fix.user_id,
            text="\n".join([*build_head(True), *tail, *extra_lines]),
            group_text="\n".join([*build_head(False), *tail, *extra_lines]),
            reply_markup=InlineKeyboardMarkup(keyboard))
    except Exception as exc:
        logger.exception("notify_complete send_message failed for fix %d", fix.id, exc_info=exc)


def _is_admin_fix(ctx, fix) -> bool:
    """True for a Fix the Admin started from the Fix menu: it has its own
    name, belongs to a Ticket and is the Admin's. A Reporter's Auto-fix has
    no name, and the bot's own retry after a Repeat has none either."""
    admin_id = ctx.bot_data.get("admin_id")
    return bool(fix.action_name and fix.ticket_id
                and admin_id is not None and fix.user_id == admin_id)


async def _read_reporter(ctx, fix) -> Optional[TicketReporter]:
    """Whose Ticket a Fix is on, read once for the completion DM and the
    Reporter comment. None unless the Admin started the Fix from the Fix
    menu (`_is_admin_fix`)."""
    if not _is_admin_fix(ctx, fix):
        return None
    return await read_ticket_reporter(ctx, fix.ticket_id)


def _reporter_question(fix) -> str:
    """The comment that asks the Reporter whether the Ticket is resolved,
    naming what was replaced: a movie, one episode, the several episodes
    that shared one file, or, for a whole season or whole show, the count of
    episodes that were replaced (the ones whose file Usher deleted)."""
    count = len(fix.tracked_episode_ids())
    if fix.sonarr_season is not None:
        what = (f"{count} episode{'' if count == 1 else 's'} "
                f"of {fix.label}")
    elif count > 1:
        what = (f"{fix.label} and the {count - 1} other "
                f"episode{'' if count == 2 else 's'} in the same file")
    else:
        what = fix.label
    return (f"Replaced {what}. Is it working now? Reply here if not, or "
            "close the Ticket if it is.")


async def _ask_reporter_on_ticket(ctx: ContextTypes.DEFAULT_TYPE, fix,
                                  reporter: Optional[TicketReporter]) -> None:
    """After an Admin's Fix on someone else's Ticket completes, comment on
    the Ticket as the Admin (the API key's account) to ask the Reporter
    whether it is resolved. Runs from the completion branch of the poller,
    after the Admin's own DM, also when the file looks like a Repeat. Skipped
    when the Reporter is the Admin or cannot be told apart from the Admin,
    and when the Ticket is already resolved. Never raises: a Seerr error is
    logged, and the Admin's own DM has already gone. Usher's comment webhook
    sees the Admin as the commenter, so, when the Reporter is Linked and
    `tg_notify_issues` is on, it DMs the Reporter and not the Admin.
    `reporter` is the read the completion DM used; None, when the Admin did
    not start the Fix from the Fix menu (`_is_admin_fix`), asks nothing."""
    if reporter is None:
        return
    try:
        issue = reporter.issue
        if issue is None:
            logger.info("no comment on ticket #%d: the Ticket could not be "
                        "read", fix.ticket_id)
            return
        if issue.status == ISSUE_STATUS_RESOLVED:
            logger.info("no comment on ticket #%d: already resolved",
                        fix.ticket_id)
            return
        if reporter.standing != OTHER:
            if reporter.standing != OWN:
                logger.info("no comment on ticket #%d: can't tell the "
                            "Reporter from the Admin", fix.ticket_id)
            return
        await ctx.bot_data["seerr"].add_issue_comment(
            fix.ticket_id, _reporter_question(fix), as_plex_token=None)
    except Exception:
        logger.exception("couldn't ask the Reporter on ticket #%d after the "
                         "Fix", fix.ticket_id)


async def _notify_timeout(ctx: ContextTypes.DEFAULT_TYPE, fix,
                          missing: str = "") -> None:
    # The admin follows up on their own Tickets; don't tell them to comment
    # "for the admin".
    is_admin = fix.user_id == ctx.bot_data.get("admin_id")
    if _awaiting_plex(fix):
        detail = ("The new file downloaded, but Plex hasn't added it yet."
                  + (" Check the Plex library." if is_admin else ""))
    else:
        detail = ((f"Still no new file for {html.escape(missing)}." if missing
                   else "No new file was imported.")
                  + (" Check Sonarr/Radarr to see if a release was grabbed."
                     if is_admin else ""))
    lines = [
        f"⏱️ {_fix_name(fix)} timed out ({AUTOFIX_TIMEOUT_HOURS}h) for <b>{html.escape(fix.label)}</b>.",
        detail,
        *_ticket_line(fix),
        "",
        "Want to add a note to the ticket?" if is_admin
        else "Want to add a comment for the admin to follow up?",
    ]
    keyboard = [[
        InlineKeyboardButton("💬 Add a comment", callback_data=f"{RESOLVE}:{fix.ticket_id}:no"),
        InlineKeyboardButton("🙅 No, leave it", callback_data=f"{RESOLVE}:{fix.ticket_id}:skip"),
    ]]
    try:
        await send_result_by_dm(
            ctx, chat_id=fix.chat_id, user_id=fix.user_id,
            text="\n".join(lines),
            reply_markup=InlineKeyboardMarkup(keyboard))
    except Exception as exc:
        logger.exception("notify_timeout send_message failed for fix %d", fix.id, exc_info=exc)


