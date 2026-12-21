"""Progress cards for Requests: a message sent after the
/request confirmation, edits in place through the download's life (waiting →
grabbing with live percent/ETA → final state), plus the SABnzbd priority
boost for bot-originated grabs. The poller and webhooks do not edit the
confirmation of a new submit.

The poller paints progress (including a download-failed holding line while
the arr hunts for another release); the final states (available/declined/failed)
come only from Seerr's webhook events.
A Progress card that outlives its timeout gets one honest final edit and is
dropped -- the /requests list remains the source of truth."""
from __future__ import annotations

import html
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from telegram import InlineKeyboardMarkup
from telegram.ext import ContextTypes

from seerr import SeerrClient
from store import UserStore

from bot.stuck_downloads import (STUCK_CARD_LINE, STUCK_CARD_LINE_ADMIN,
                                 belongs_to_request, request_card_state)
from const import PROGRESS_CARD_TIMEOUT_HOURS

logger = logging.getLogger("usher")

# Progress card ids currently mid-tick (same guard as the autofix poller: a slow
# tick must not double-process against the next one).
_inflight: set[int] = set()


# When SABnzbd errors, skip it for this long: each card independently
# rediscovering an outage through client timeouts froze every card for
# minutes (the exact staleness this feature exists to fix).
_SAB_SKIP_S = 120.0
_sab_down_until = 0.0

# Post-processing stages worth naming; anything else (Queued, Running, ...)
# renders as a generic post-processing line.
_PP_STAGES = {"Verifying", "Repairing", "Extracting", "Moving"}


async def _sab_statuses(ctx, ids):
    """One batched SABnzbd lookup of `ids`, behind the outage cooldown.
    Returns the statuses ({} when SABnzbd is not configured, has no ids to
    look up, or is cooling down) or None when the lookup just failed, which
    also starts the cooldown."""
    global _sab_down_until
    sab = ctx.bot_data.get("sabnzbd")
    now = time.monotonic()
    if sab is None or not ids or now < _sab_down_until:
        return {}
    try:
        return await sab.get_items_status(ids)
    except Exception:
        logger.debug("SAB status lookup failed; skipping SAB for %.0fs",
                     _SAB_SKIP_S, exc_info=True)
        _sab_down_until = now + _SAB_SKIP_S
        return None


def _timeleft_suffix(raw, zero: str) -> str:
    """" · ~T left" for an arr or SABnzbd time left, or "" when it is empty
    or `zero` (the zero value in that source's format)."""
    timeleft = html.escape((raw or "").strip())
    return f" · ~{timeleft} left" if timeleft and timeleft != zero else ""


def _sab_state(known: list, *, failed_ok: bool = True):
    """(emoji, words) for SABnzbd jobs none of which is downloading:
    post-processing (with its stage) first, then importing, then a failed
    download when every job failed and `failed_ok`. None when none applies."""
    postproc = [s for s in known if s[0] == "postproc"]
    if postproc:
        stage = postproc[0][2]
        if stage in _PP_STAGES:
            return "📦", f"Post-processing ({html.escape(stage)})…"
        return "📦", "Post-processing…"
    if any(s[0] == "completed" for s in known):
        return "📥", "Importing…"
    if failed_ok and known and all(s[0] == "failed" for s in known):
        return "⚠️", "Download failed: waiting for another release…"
    return None


async def resolve_progress_line(ctx, progress, *, verb: str = "Downloading",
                                fallback_line: str = "") -> str:
    """Human progress line for a set of queue records. Prefers SABnzbd's
    live view when it's configured and knows the downloads: the arrs only
    sync with their clients on their own schedule, so their percent lags,
    and they show nothing during SABnzbd post-processing (the old frozen
    95% / silent minutes before import).

    All ids are read in one batched SAB lookup and AGGREGATED: a season
    grabbed as several NZBs shows the mean percent of the still-downloading
    jobs, not whichever job happened to list first. On a SAB error the
    ERRORING tick keeps the previous line (fallback_line) rather than
    flashing the arr's lagging numbers, and SAB is skipped for a cooldown;
    during the cooldown cards run on the arr's own (laggier but moving)
    numbers."""
    statuses = await _sab_statuses(ctx, progress.download_ids)
    if statuses:
        known = list(statuses.values())
        downloading = [s for s in known if s[0] == "downloading"]
        if downloading:
            percent = round(sum(s[1] for s in downloading) / len(downloading))
            slowest = min(downloading, key=lambda s: s[1])
            line = (f"⬇️ {verb} - {percent}%"
                    + _timeleft_suffix(slowest[2], "0:00:00"))
            if len(progress.download_ids) > 1:
                line += f" · {len(progress.download_ids)} files"
            return line
        state = _sab_state(known)
        if state:
            return " ".join(state)
    elif statuses is None and fallback_line:
        # Transient SAB error: keep the last painted line instead of
        # flashing the arr's lagging percent backwards for one tick.
        return fallback_line
    # Fallback: the arr queue's own numbers.
    line = (f"⬇️ {verb} - {progress.percent}%"
            + _timeleft_suffix(progress.timeleft, "00:00:00"))
    if progress.count > 1:
        line += f" · {progress.count} files"
    return line


# Highest percent this process has worked out for each Fix's set line, so
# the number does not drop when an episode has left the queue and its file
# is not yet seen. In memory only: after a restart it is seeded from the
# Fix's stored line when that is a set line.
_set_floor: dict = {}

# A stored set line: a percent and "N of M episodes" (the older "N files"
# lines carry no episode count and do not match).
_SET_LINE = re.compile(r"- (\d+)%.* · \d+ of \d+ episodes")


def prune_set_floor(pending_ids) -> None:
    """Drop the floor of every Fix not in `pending_ids`."""
    for key in [k for k in _set_floor if k not in pending_ids]:
        del _set_floor[key]


async def resolve_set_progress_line(ctx, progress, tracked: list, with_file: set,
                                    *, key, verb: str = "Replacing",
                                    fallback_line: str = "") -> str:
    """Progress line for a Fix over a set of episodes: every episode counts
    equally, an episode with its file back is 100%, one in the queue is at
    its download's percent (SABnzbd's percent while it reports the job
    downloading, 100% once it is post-processing or done, else the arr
    record's; the highest record counts), one not grabbed yet is 0%, and the
    sum is divided by the size of the set. `progress` is the queue read for
    the set and may be None (nothing queued); `tracked` holds only episodes
    the arr still knows. The percent never drops below the highest one
    worked out for this Fix (`key`) since the bot started, or the percent in
    `fallback_line` (the Fix's stored line) when it is a set line and this
    process has none yet. When no job SABnzbd knows is downloading, its
    post-processing, importing or failed state replaces the time left; the
    failed wording only when no other queued job is unknown to SABnzbd."""
    statuses = (await _sab_statuses(
        ctx, progress.download_ids if progress is not None else [])) or {}

    def record_percent(rec) -> float:
        own, did = rec
        status = statuses.get(did) if did else None
        if status is not None:
            if status[0] == "downloading":
                return float(status[1])
            if status[0] in ("postproc", "completed"):
                return 100.0
        return own

    total = 0.0
    done = 0
    for episode_id in tracked:
        if episode_id in with_file:
            total += 100.0
            done += 1
            continue
        recs = []
        if progress is not None:
            recs = (progress.episode_records.get(episode_id)
                    or progress.loose_records)
        total += max((record_percent(r) for r in recs), default=0.0)
    if key not in _set_floor:
        seed = _SET_LINE.search(fallback_line)
        _set_floor[key] = int(seed.group(1)) if seed else 0
    # 100% is for a set whose every file is back.
    percent = min(100 if done == len(tracked) else 99,
                  max(int(round(total / len(tracked))), _set_floor[key]))
    _set_floor[key] = percent
    line = f"⬇️ {verb} - {percent}%"
    downloading = [s for s in statuses.values() if s[0] == "downloading"]
    if downloading:
        slowest = min(downloading, key=lambda s: s[1])
        line += _timeleft_suffix(slowest[2], "0:00:00")
    else:
        # A queued job SABnzbd does not report may still be downloading:
        # the failed wording waits for it.
        unknown = progress is not None and (
            any(d not in statuses for d in progress.download_ids)
            or progress.count > len(progress.download_ids))
        state = _sab_state(list(statuses.values()), failed_ok=not unknown)
        if state:
            line += f" · {state[1]}"
        elif progress is not None:
            line += _timeleft_suffix(progress.timeleft, "00:00:00")
    return line + f" · {done} of {len(tracked)} episodes"


# Both pollers call refresh_arr_downloads; without a shared throttle the
# arrs would see up to 6 POSTs/min each. One refresh per arr per interval
# is plenty -- the command runs async in the arr anyway, so its benefit
# lands by the NEXT tick's queue read regardless.
_REFRESH_MIN_GAP_S = 15.0
_last_refresh: dict = {}


async def refresh_arr_downloads(ctx, *, movies: bool, tv: bool) -> None:
    """Fire RefreshMonitoredDownloads on the relevant arrs (throttled to
    once per _REFRESH_MIN_GAP_S per arr across both pollers) so their queue
    data and import detection track reality instead of their own leisurely
    sync schedule."""
    now = time.monotonic()
    for enabled, key in ((movies, "radarr"), (tv, "sonarr")):
        if not enabled:
            continue
        client = ctx.bot_data.get(key)
        if client is None:
            continue
        if now - _last_refresh.get(key, 0.0) < _REFRESH_MIN_GAP_S:
            continue
        _last_refresh[key] = now
        try:
            await client.refresh_monitored_downloads()
        except Exception:
            logger.debug("%s refresh failed (non-fatal)", key, exc_info=True)


def card_text(label: str, body_line: str, *, footer: bool = True) -> str:
    text = f"<b>{html.escape(label)}</b>\n{body_line}"
    if footer:
        text += "\n\nUse /requests to check on it."
    return text


# Card line for an approved Request; also the Progress card's first line
# when Seerr approves on submit (bot.request_flow).
APPROVED_LINE = "✅ Approved, grabbing…"


async def _edit_card(ctx, card: dict, body_line: str, *,
                     footer: bool = True, reply_markup=None) -> bool:
    try:
        await ctx.bot.edit_message_text(
            chat_id=card["chat_id"],
            message_id=card["message_id"],
            text=card_text(card["label"], body_line, footer=footer),
            parse_mode="HTML",
            reply_markup=reply_markup,
        )
        return True
    except Exception:
        # "message is not modified" and deleted-message errors both land
        # here; neither is worth more than a debug line.
        logger.debug("progress card edit failed (non-fatal)", exc_info=True)
        return False


async def maybe_bump_priority(ctx, download_ids: list) -> bool:
    """Boost the given download-client items per the admin's SABnzbd boost
    setting. Returns True when a bump was attempted (so callers mark the
    row and never re-bump)."""
    sab = ctx.bot_data.get("sabnzbd")
    settings_store = ctx.bot_data.get("settings_store")
    boost = getattr(getattr(settings_store, "settings", None),
                    "sabnzbd_boost", "off")
    if sab is None or boost == "off" or not download_ids:
        return False
    for did in download_ids:
        try:
            await sab.set_priority(did, boost)
            logger.info("SABnzbd priority '%s' applied to %s", boost, did)
        except Exception:
            # A non-SABnzbd download id (torrent client) or a finished item
            # lands here; the boost is best-effort by design.
            logger.debug("SABnzbd bump failed for %s (non-fatal)", did,
                         exc_info=True)
    return True


async def _resolve_arr_id(ctx, card: dict) -> Optional[int]:
    """The arr's internal id for this Progress card's media (cached on the row)."""
    if card["arr_id"]:
        return card["arr_id"]
    store: UserStore = ctx.bot_data["store"]
    if card["media_type"] == "movie":
        radarr = ctx.bot_data.get("radarr")
        if radarr is None:
            return None
        movie = await radarr.get_movie_by_tmdb(card["tmdb_id"])
        if movie is None:
            return None
        await store.update_progress_card(card["id"], arr_id=movie.id)
        return movie.id
    sonarr = ctx.bot_data.get("sonarr")
    seerr: Optional[SeerrClient] = ctx.bot_data.get("seerr")
    if sonarr is None or seerr is None:
        return None
    _, tvdb_id = await seerr.get_tv_seasons(card["tmdb_id"])
    if not tvdb_id:
        return None
    series = await sonarr.get_series_by_tvdb(tvdb_id)
    if series is None:
        return None
    await store.update_progress_card(card["id"], arr_id=series.id)
    return series.id


async def poll_progress_cards(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Paint download progress onto each grabbing Progress card."""
    store: UserStore = ctx.bot_data["store"]
    cards = await store.list_progress_cards()
    grabbing = [w for w in cards if w["status"] == "grabbing"]
    if grabbing:
        await refresh_arr_downloads(
            ctx,
            movies=any(w["media_type"] == "movie" for w in grabbing),
            tv=any(w["media_type"] == "tv" for w in grabbing))
    for card in cards:
        if card["id"] in _inflight:
            continue
        _inflight.add(card["id"])
        try:
            await _poll_one(ctx, store, card)
        except Exception:
            logger.exception("progress-card poll failed for %d", card["id"])
        finally:
            _inflight.discard(card["id"])


# A Request card still waiting for approval closes after this many days.
WAITING_CARD_MAX_DAYS = 14


def _timeout_at(card: dict) -> Optional[datetime]:
    """The card's stored timeout as a UTC time, None when it is unreadable."""
    try:
        return datetime.fromisoformat(
            card["timeout_at"].replace(" ", "T")).replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _past_waiting_backstop(card: dict) -> bool:
    """timeout_at is creation + PROGRESS_CARD_TIMEOUT_HOURS for a card that
    never left waiting."""
    timeout_at = _timeout_at(card)
    if timeout_at is None:
        return True
    created = timeout_at - timedelta(hours=PROGRESS_CARD_TIMEOUT_HOURS)
    return datetime.now(timezone.utc) >= created + timedelta(
        days=WAITING_CARD_MAX_DAYS)


LOOKING_LINE = "🔎 Looking for another release…"
# The same words the Fix card uses once the download has landed.
PLEX_WAIT_LINE = "📥 Downloaded, waiting for Plex to add it…"
PART_IMPORTED_LINE = ("📥 Part of it is imported. This card updates when the "
                      "rest arrives.")


def _grab_start(card: dict) -> Optional[datetime]:
    """When the card started grabbing (its timeout is that plus the timeout
    hours), None when the stored time is unreadable."""
    timeout_at = _timeout_at(card)
    if timeout_at is None:
        return None
    return timeout_at - timedelta(hours=PROGRESS_CARD_TIMEOUT_HOURS)


async def _card_stuck_ids(store: UserStore, card: dict, app: str) -> set[str]:
    """The download ids of the card's Stuck rows for `app` still stored."""
    try:
        return {r.download_id for r in await store.list_stuck_downloads()
                if r.card_id == card["id"] and r.app == app}
    except Exception:
        logger.debug("stuck rows unreadable for card %d", card["id"],
                     exc_info=True)
        return set()


async def _line_after_stuck_exit(ctx, store: UserStore, card: dict,
                                 arr_id: int) -> Optional[str]:
    """The line for a card that showed the Stuck line once its download left
    the queue: PLEX_WAIT_LINE when the app's history holds an import of it and
    every requested episode has a file (a movie: any import), PART_IMPORTED_LINE
    when an episode has no file, the episodes cannot be read or the requested
    seasons have no episodes, LOOKING_LINE when the history holds no import of
    it. None (the card is left alone) when the history, the app client or the
    stored grab time cannot be used.

    Only an import recorded since the card started grabbing counts. The
    download must be one remembered on the card when its Stuck line was
    painted, else one of the card's Stuck rows still stored; a card with
    neither takes any import of the Request."""
    since = _grab_start(card)
    if since is None:
        return None
    movie = card["media_type"] == "movie"
    app = "radarr" if movie else "sonarr"
    client = ctx.bot_data.get(app)
    if client is None:
        return None
    ids = set(card.get("stuck_ids") or ())
    try:
        ids = ids or await _card_stuck_ids(store, card, app)
        records = await client.get_history_imports_since(
            since.strftime("%Y-%m-%dT%H:%M:%SZ"))
    except Exception:
        logger.debug("import check failed for card %d", card["id"],
                     exc_info=True)
        return None
    mine = [r for r in records
            if isinstance(r, dict) and (not ids or r.get("downloadId") in ids)
            and belongs_to_request(app, r, {**card, "arr_id": arr_id})]
    if not mine:
        return LOOKING_LINE
    if movie:
        return PLEX_WAIT_LINE
    try:
        episodes = await client.get_series_episodes(arr_id)
    except Exception:
        return PART_IMPORTED_LINE
    wanted = card.get("seasons")
    scope = [e for e in episodes
             if (e.season in wanted if wanted else e.season)]
    if scope and all(e.has_file for e in scope):
        return PLEX_WAIT_LINE
    return PART_IMPORTED_LINE


async def _poll_one(ctx, store: UserStore, card: dict) -> None:
    # Timeout: one final honest edit, then drop the row.
    timeout_at = _timeout_at(card)
    timed_out = (timeout_at is None
                 or datetime.now(timezone.utc) >= timeout_at)
    # Pending-approval cards have nothing to poll; the MEDIA_APPROVED
    # webhook flips them to grabbing (and restarts the timeout). The 24h
    # download timeout is for grabbing cards: a Request can wait days for
    # the Admin. Waiting cards get a long backstop instead, since Seerr sends
    # no event when a Request is deleted and the card would wait forever.
    if card["status"] != "grabbing":
        if timed_out and _past_waiting_backstop(card):
            await _edit_card(
                ctx, card,
                f"⏳ Still waiting for approval after {WAITING_CARD_MAX_DAYS} "
                "days. This card stops updating now; /requests shows the "
                "latest.")
            await store.delete_progress_card(card["id"])
        return
    if timed_out:
        await _edit_card(
            ctx, card,
            f"⏳ Still processing after {PROGRESS_CARD_TIMEOUT_HOURS}h. "
            "This card stops updating now; /requests shows the latest.")
        await store.delete_progress_card(card["id"])
        return

    arr_id = await _resolve_arr_id(ctx, card)
    if arr_id is None:
        return
    if card["media_type"] == "movie":
        radarr = ctx.bot_data.get("radarr")
        progress = await radarr.get_queue_progress(arr_id) if radarr else None
    else:
        sonarr = ctx.bot_data.get("sonarr")
        progress = await sonarr.get_queue_progress(arr_id) if sonarr else None
    if progress is None:
        # Not grabbed yet, or already imported (the webhook closes those).
        # One special case: after a failed download the arr drops the queue
        # record while it hunts for another release; without this the card
        # would sit on the failure line until the timeout edit contradicted
        # it.
        # The same when the card showed the stuck line and the download left
        # the queue: the stuck line and its Ping the Admin button must not
        # stay. Imported (the Admin's Import, or in the app) is told from
        # removed first (by the download ids remembered on the card or still
        # stored as its Stuck rows, else by the Request alone); a history read
        # that fails claims neither.
        if card["last_progress"] in (STUCK_CARD_LINE, STUCK_CARD_LINE_ADMIN):
            line = await _line_after_stuck_exit(ctx, store, card, arr_id)
        elif card["last_progress"].startswith("⚠️"):
            line = LOOKING_LINE
        else:
            line = None
        if line is not None:
            # The remembered Stuck download goes with the Stuck line.
            if await store.update_progress_card(card["id"], last_progress=line,
                                                stuck_ids=None):
                if not await _edit_card(ctx, card, line):
                    # Roll back so the next tick retries the edit (persist-
                    # first is the race guard, but a swallowed failure on a
                    # static line would otherwise never repaint).
                    await store.update_progress_card(
                        card["id"], last_progress=card["last_progress"],
                        stuck_ids=card.get("stuck_ids"))
        return

    if not card["bumped"]:
        if await maybe_bump_priority(ctx, progress.download_ids):
            await store.update_progress_card(card["id"], bumped=1)

    line = await resolve_progress_line(ctx, progress,
                                       fallback_line=card["last_progress"])
    # A download the Admin has been told is stuck replaces the line, and the
    # card gets a Ping the Admin button; an edit without a keyboard takes it
    # away again once the normal line is back.
    ping = None
    stuck = await request_card_state(ctx, card)
    remembered = card.get("stuck_ids") or []
    if stuck is not None:
        line, ping = stuck
        app = "radarr" if card["media_type"] == "movie" else "sonarr"
        ids = sorted(set(remembered) | await _card_stuck_ids(store, card, app))
        if ids != remembered:
            await store.update_progress_card(card["id"], stuck_ids=ids)
    elif remembered:
        await store.update_progress_card(card["id"], stuck_ids=None)
    markup = InlineKeyboardMarkup([[ping]]) if ping is not None else None
    if line == card["last_progress"]:
        return  # nothing changed; skip the edit
    # Persist BEFORE editing: update_progress_card reports whether the row
    # still exists, so a Progress card the webhook just finalized (and deleted)
    # mid-tick doesn't get its terminal card overwritten with stale
    # progress.
    if await store.update_progress_card(card["id"], last_progress=line):
        if not await _edit_card(ctx, card, line, reply_markup=markup):
            # Roll back so static lines (postproc/importing) retry next tick;
            # without this a transient Telegram failure on a line that never
            # changes text would strand the card (percent lines self-heal).
            await store.update_progress_card(
                card["id"], last_progress=card["last_progress"])


# --- Webhook-driven state changes --------------------------------------------

_FINAL_LINES = {
    "MEDIA_AVAILABLE": "✅ Available in Plex. Enjoy!",
    "MEDIA_DECLINED": "🚫 Declined by the admin.",
    "MEDIA_FAILED": "⚠️ Download failed. The admin has been notified.",
}

# "The admin has been notified" must not survive on the card when the
# failed-download alarm is off (same rule as the requester DM copy).
_FAILED_LINE_NO_ALARM = "⚠️ Download failed."
_DECLINED_LINE_ADMIN = "🚫 Declined."


def _final_line(nt: str, card, app) -> Optional[str]:
    """The terminal line for the card, worded for who views it: the Admin's
    own chat never says the admin was told, or that it was declined by the
    admin."""
    line = _FINAL_LINES.get(nt)
    in_admin_chat = (card.get("chat_id") is not None
                     and card["chat_id"] == app.bot_data.get("admin_id"))
    if nt == "MEDIA_FAILED" and (
            in_admin_chat
            or not app.bot_data["settings_store"].settings.tg_notify_admin_failed):
        return _FAILED_LINE_NO_ALARM
    if nt == "MEDIA_DECLINED" and in_admin_chat:
        return _DECLINED_LINE_ADMIN
    return line


async def apply_webhook_event(app, nt: str, media_type: str,
                              tmdb_id: int, *,
                              requester_id: Optional[int] = None,
                              requester_known: bool = False) -> None:
    """Update the Progress cards for this media per the lifecycle event.
    Approved -> grabbing (poller takes over); terminal events paint the
    final line and close the Progress card.

    Approved, declined and failed belong to one Request, so when the
    requester's Telegram id is known only their cards change: another
    user's Request for the same title must not flip or close yours.
    MEDIA_AVAILABLE is about the title being in Plex and reaches every
    card for it. requester_known with no requester_id means the requester
    is someone with no Usher Link (a Seerr web UI Request): no card is
    theirs, so none changes. Only when the requester could not be told at
    all do the events reach every card, as before."""
    store: UserStore = app.bot_data["store"]
    try:
        cards = await store.find_progress_cards(media_type, tmdb_id)
    except Exception:
        logger.exception("progress card lookup failed for %s/%s",
                         media_type, tmdb_id)
        return
    if (requester_id is not None or requester_known) and nt != "MEDIA_AVAILABLE":
        cards = [c for c in cards if c["user_id"] == requester_id]
    if not cards:
        return

    class _Shim:  # _edit_card/maybe_bump take a ctx-shaped object
        bot = app.bot
        bot_data = app.bot_data

    ctx = _Shim()
    if nt in ("MEDIA_APPROVED", "MEDIA_AUTO_APPROVED"):
        for card in cards:
            if card["status"] != "grabbing":
                # Timeout first: a poll between the two writes must not see
                # a grabbing card still carrying its creation-time timeout.
                await store.restart_progress_card_timeout(
                    card["id"], PROGRESS_CARD_TIMEOUT_HOURS)
                await store.update_progress_card(card["id"], status="grabbing")
                await _edit_card(ctx, card, APPROVED_LINE)
        return
    if nt not in _FINAL_LINES:
        return
    for card in cards:
        line = _final_line(nt, card, app)
        # Delete first: the poller guards its progress edits on the row
        # still existing, so removing the row before painting the terminal
        # line closes the overwrite race (a mid-tick poller would otherwise
        # stamp stale progress over the final state).
        await store.delete_progress_card(card["id"])
        await _edit_card(ctx, card, line, footer=False)
