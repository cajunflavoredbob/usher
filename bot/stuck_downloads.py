"""Stuck downloads: a download Usher started (a Fix, or a Request made in
Usher) that the app flagged as needing manual help, told to the Admin once,
and again once it clears.

The 5 minute alarm job calls `check_stuck`. It reads the queue (with status
fields) for the series and movies of the active Fix rows and the grabbing
Request Progress cards only, keeps the records that belong to one of them (a
Fix's movie, or its series and one of its expected episodes; a Request's
movie, or its series within the requested seasons), and flags those whose
tracked download status is warning or error and whose state is importPending
or importBlocked, or is downloading while the download itself is finished
(the record's status is completed): a finished download can show up in that
state. Only these structured fields are used, never message text, and
failedPending and failed are left to the failed-download handling. A flagged
download is Stuck once it has been seen flagged for 15 minutes; the
first-seen time is stored so a restart keeps the clock. One DM per (app,
downloadId) however many queue records a season pack spreads across, and a
"cleared" DM when it goes away. A queue read that fails changes nothing for
what it would have covered, so an outage never reads as "cleared".

The DM names Sonarr or Radarr: it goes to the Admin only.

The holder of the Progress card (Fix or Request) is told too: its card shows a plain
"needs the Admin" line (see `card_state`) and, unless the holder is the Admin,
a "Ping the Admin" button that sends the Admin a short reminder replying to the
Stuck download DM, at most once per 24 hours per user per Stuck download.

The Admin's DM carries "Remove, block and search again" (see `stuck_remove`):
one tap removes every queue record of the download, blocklists the release
and lets the app search again. When Usher can propose the match for every
file (see `propose_match`) it also carries an Import button that names the
match; the tap re-reads the app's preview and imports those files."""
from __future__ import annotations

import asyncio
import html
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Collection, Mapping, Optional

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup,
                      ReplyParameters, Update)
from telegram.error import (BadRequest, NetworkError, RetryAfter,
                            TelegramError, TimedOut)
from telegram.ext import ContextTypes

from bot.for_someone import send_requester_dm
from bot.callback_prefixes import STUCK_IMPORT, STUCK_PING, STUCK_REMOVE
from bot.hub import keyboard_callbacks
from bot.htmlcap import cap_html, clip
from bot.request_admin import (_BUSY_MARK, _CHANGED_MARK, _FAILURE_MARK,
                               _base_text, _link_only)
from bot.shared import (end_action, flood_wait_seconds,
                        media_action_key, try_begin_action)
from bot.tickets import require_admin
from http_util import user_friendly_message

logger = logging.getLogger("usher")

STUCK_AFTER_S = 15 * 60
TS_FORMAT = "%Y-%m-%d %H:%M:%S"
FLAGGED_STATUSES = ("warning", "error")
FLAGGED_STATES = ("importpending", "importblocked")
DOWNLOADING_STATE = "downloading"
FINISHED_STATUS = "completed"
APP_LABELS = {"radarr": "Radarr", "sonarr": "Sonarr"}
MAX_STATUS_LINES = 8
PING_WINDOW = timedelta(hours=24)
REMOVE_LABEL = "🗑 Remove, block and search again"
CALLBACK_DATA_MAX = 64      # bytes, Telegram's limit on a button's callback_data

# What the holder of a Progress card (Request or Fix) reads while its download is stuck.
STUCK_CARD_LINE = ("📥 Downloaded, but it needs the Admin to finish adding it. "
                   "They've been told.")
STUCK_CARD_LINE_ADMIN = ("📥 Downloaded, but it needs your help to finish "
                         "adding it. Check your messages.")

# (app, downloadId) -> the message id of a Stuck download DM that went out
# while its row could not be updated, so the next check keeps the DM already
# sent instead of sending it again. In memory only: a restart in that window
# can still repeat the DM once.
_told: dict = {}

Key = tuple[str, str]   # (app, downloadId)


# --- The rules (pure) --------------------------------------------------------

def is_flagged(rec) -> bool:
    """A queue record the app marked as needing manual help: tracked status
    warning or error AND either state importPending or importBlocked, or state
    downloading with the download itself finished (status completed). A
    warning on a download still in progress, and anything else (ok,
    failedPending, failed, missing fields), is not."""
    if not isinstance(rec, dict):
        return False
    status = str(rec.get("trackedDownloadStatus") or "").lower()
    state = str(rec.get("trackedDownloadState") or "").lower()
    if status not in FLAGGED_STATUSES:
        return False
    if state in FLAGGED_STATES:
        return True
    return (state == DOWNLOADING_STATE
            and str(rec.get("status") or "").lower() == FINISHED_STATUS)


def belongs_to_fix(app: str, rec, fix) -> bool:
    """A queue record counts for a Fix row only when it is for the row's
    movie, or for the row's series and one of its expected episodes."""
    if not isinstance(rec, dict):
        return False
    if app == "radarr":
        return (fix.media_type == "movie" and bool(fix.radarr_movie_id)
                and rec.get("movieId") == fix.radarr_movie_id)
    if app == "sonarr":
        if (fix.media_type != "tv" or not fix.sonarr_series_id
                or rec.get("seriesId") != fix.sonarr_series_id):
            return False
        wanted = set(fix.tracked_episode_ids())
        if rec.get("episodeId") in wanted:
            return True
        return any(isinstance(e, dict) and e.get("id") in wanted
                   for e in rec.get("episodes") or [])
    return False


def belongs_to_request(app: str, rec, card: Mapping) -> bool:
    """A queue record counts for a Request Progress card only when it is for
    the Request's movie, or for its series within the requested seasons (a
    record with no season info, or outside them, is ignored; a card that
    stored no seasons counts the whole series). The card's `arr_id` is the
    movie or series id; a card the poller has not resolved yet counts nothing."""
    if not isinstance(rec, dict) or not card.get("arr_id"):
        return False
    if app == "radarr":
        return (card["media_type"] == "movie"
                and rec.get("movieId") == card["arr_id"])
    if app == "sonarr":
        if card["media_type"] != "tv" or rec.get("seriesId") != card["arr_id"]:
            return False
        seasons = card.get("seasons")
        if not seasons:
            return True
        found = [rec.get("seasonNumber")]
        ep = rec.get("episode")
        if isinstance(ep, dict):
            found.append(ep.get("seasonNumber"))
        found += [e.get("seasonNumber") for e in rec.get("episodes") or []
                  if isinstance(e, dict)]
        return any(n in seasons for n in found if isinstance(n, int))
    return False


@dataclass
class _Watch:
    """One thing Usher watches: a Fix row or a Request Progress card."""
    kind: str                   # "fix" or "request"
    id: int
    user_id: int                # the holder of the Progress card
    label: str
    scope: tuple[str, int]      # (app, the movie or series id in the app)
    source: object              # the PendingAutofix or the card dict

    @property
    def owner(self) -> tuple[str, int]:
        return (self.kind, self.id)

    def counts(self, rec) -> bool:
        if self.kind == "fix":
            return belongs_to_fix(self.scope[0], rec, self.source)
        return belongs_to_request(self.scope[0], rec, self.source)


def _row_owner(row) -> tuple[str, int]:
    return ("request", row.card_id) if row.card_id else ("fix", row.fix_id)


def _watches(fixes, cards) -> list[_Watch]:
    out = []
    for fix in fixes:
        scope = _scope(fix)
        if scope is not None:
            out.append(_Watch("fix", fix.id, fix.user_id, fix.label, scope, fix))
    for card in cards:
        if card.get("status") != "grabbing" or not card.get("arr_id"):
            continue
        app = "radarr" if card["media_type"] == "movie" else "sonarr"
        out.append(_Watch("request", card["id"], card["user_id"], card["label"],
                          (app, card["arr_id"]), card))
    return out


def detect_stuck(flagged: Collection[Key], first_seen: Mapping[Key, datetime],
                 now: datetime, after_s: int = STUCK_AFTER_S
                 ) -> tuple[dict[Key, datetime], set[Key]]:
    """(first-seen times to keep, the Stuck ones). `flagged` is what this
    check found flagged; a download not in it loses its first-seen time, so
    the 15 minutes must run on consecutive checks. A new one starts at `now`;
    one already seen keeps its stored time (so a restart does not reset it)."""
    kept = {k: first_seen.get(k, now) for k in flagged}
    stuck = {k for k, t in kept.items()
             if (now - t).total_seconds() >= after_s}
    return kept, stuck


# --- Time --------------------------------------------------------------------

def _fmt(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime(TS_FORMAT)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(s: str) -> Optional[datetime]:
    try:
        return datetime.strptime(s, TS_FORMAT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


# --- DM text -----------------------------------------------------------------

def _status_lines(records: list[dict]) -> list[str]:
    seen: list[str] = []
    for rec in records:
        for sm in rec.get("statusMessages") or []:
            if not isinstance(sm, dict):
                continue
            title = str(sm.get("title") or "").strip()
            msgs = [str(m).strip() for m in sm.get("messages") or [] if str(m).strip()]
            for line in ([f"{title}: {m}" if title else m for m in msgs]
                         or ([title] if title else [])):
                if line not in seen:
                    seen.append(line)
    return seen


def stuck_text(app: str, label: str, who: str, release: str,
               records: list[dict]) -> str:
    lines = _status_lines(records)
    out = [f"⚠️ <b>Stuck download</b> ({APP_LABELS.get(app, app)})",
           f"<b>{html.escape(clip(label))}</b>, for {html.escape(clip(who))}"]
    if release:
        out.append(html.escape(clip(release)))
    for line in lines[:MAX_STATUS_LINES]:
        out.append("• " + html.escape(clip(line)))
    if len(lines) > MAX_STATUS_LINES:
        out.append(f"(+{len(lines) - MAX_STATUS_LINES} more)")
    return "\n".join(out)


def cleared_text(row, ended: bool) -> str:
    """The cleared DM. An ended row's watch (a Fix, or a Request's Progress
    card) is gone, so nothing says the download cleared: the wording names
    which watch ended and that it may still be stuck."""
    what = f"<b>{html.escape(clip(row.label))}</b>"
    if row.release:
        what += f" ({html.escape(clip(row.release))})"
    if ended:
        return (f"⚠️ No longer watched: stuck download {what} "
                f"(its {'Request' if row.card_id else 'Fix'} ended). "
                "It may still be stuck.")
    return f"✅ Cleared: stuck download {what}"


def _page_url(ctx, app: str, records: list[dict]) -> str:
    """The item's page in the app, or the app's own address when the records
    do not say; "" when the app has no address."""
    cfg = ctx.bot_data["settings_store"].settings
    base = str(getattr(cfg, f"{app}_url", "") or "").rstrip("/")
    if not base:
        return ""
    for rec in records:
        if app == "sonarr":
            slug = (rec.get("series") or {}).get("titleSlug")
            if slug:
                return f"{base}/series/{slug}"
        elif app == "radarr":
            tmdb = (rec.get("movie") or {}).get("tmdbId")
            if tmdb:
                return f"{base}/movie/{tmdb}"
    return base


# --- Sending -----------------------------------------------------------------

def remove_data(app: str, download_id: str) -> Optional[str]:
    """The callback_data of "Remove, block and search again", or None when
    the download id would not fit in a button."""
    data = f"{STUCK_REMOVE}:{app[:1]}:{download_id}"
    return data if len(data.encode("utf-8")) <= CALLBACK_DATA_MAX else None


async def _send(ctx, text: str, url: str = "", reply_to: Optional[int] = None,
                remove: Optional[str] = None,
                importing: Optional[tuple[str, str]] = None):
    """DM the Admin; the Message, or None when the send failed (the next
    check retries). `importing` is the Import button's (text, callback_data).
    A button Telegram rejects is dropped and sent again: first the link, then
    the action buttons. Other errors never change the keyboard (see
    `_try_send`)."""
    try:
        admin_id = ctx.bot_data.get("admin_id")
        if not admin_id:
            logger.warning("Stuck download DM skipped: there is no Admin id")
            return None
        kwargs = dict(chat_id=admin_id, text=cap_html(text), parse_mode="HTML",
                      disable_web_page_preview=True)
        if reply_to and reply_to > 0:
            kwargs["reply_parameters"] = ReplyParameters(
                message_id=reply_to, allow_sending_without_reply=True)
        actions = []
        if importing:
            actions.append([InlineKeyboardButton(
                importing[0], callback_data=importing[1])])
        if remove:
            actions.append([InlineKeyboardButton(REMOVE_LABEL,
                                                 callback_data=remove)])
        attempts = []
        if url:
            attempts.append(InlineKeyboardMarkup(
                actions + [[InlineKeyboardButton("Open in the app", url=url)]]))
        if actions:
            attempts.append(InlineKeyboardMarkup(actions))
        attempts.append(None)
    except Exception:
        logger.exception("Stuck download DM could not be built")
        return None
    for markup in attempts:
        sent, rejected = await _try_send(ctx, markup, kwargs)
        if sent is not None or not rejected:
            return sent
    return None


async def _try_send(ctx, markup, kwargs):
    """(Message or None, rejected). `rejected` is True only when Telegram
    refused the message itself (a bad button, bad markup), so the caller may
    try a plainer keyboard. A flood wait (Telegram refused it, nothing was
    sent) is retried once with the same keyboard. A timeout or dropped
    connection is not retried here because the DM may have gone out, and a
    resend would risk a duplicate: the next check retries."""
    for attempt in range(2):
        try:
            if markup is not None:
                return await ctx.bot.send_message(reply_markup=markup,
                                                  **kwargs), False
            return await ctx.bot.send_message(**kwargs), False
        except BadRequest:
            logger.exception("Stuck download DM rejected")
            return None, True
        except RetryAfter as exc:
            logger.warning("Stuck download DM flood wait: %s", exc)
            if attempt:
                return None, False
            await asyncio.sleep(flood_wait_seconds(exc))
        except (TimedOut, NetworkError) as exc:
            logger.warning("Stuck download DM not confirmed (it may have gone "
                           "out): %s", exc)
            return None, False
        except Exception:
            logger.exception("Stuck download DM failed")
            return None, False
    return None, False


def _admin_removed(bot_data) -> set:
    """The Stuck downloads the Admin removed from the DM, as (app, download
    id). In memory: a restart may cost one extra Cleared DM."""
    return bot_data.setdefault("stuck_removed", set())


async def _who(ctx, user_id: int) -> str:
    bd = ctx.bot_data
    if user_id == bd.get("admin_id"):
        return "you"
    try:
        link = await bd["store"].get(user_id)
    except Exception:
        link = None
    name = (getattr(link, "seerr_display", "") or getattr(link, "plex_username", "")
            or "") if link else ""
    return str(name) or f"user {user_id}"


# --- The job -----------------------------------------------------------------

def _scope(fix) -> Optional[tuple[str, int]]:
    if fix.media_type == "movie" and fix.radarr_movie_id:
        return ("radarr", fix.radarr_movie_id)
    if fix.media_type == "tv" and fix.sonarr_series_id:
        return ("sonarr", fix.sonarr_series_id)
    return None


async def _read_queues(ctx, watches) -> tuple[dict, set]:
    """(records by scope, scopes whose read failed). Only the series and
    movies of the given watches are asked about."""
    records: dict[tuple[str, int], list] = {}
    failed: set[tuple[str, int]] = set()
    for watch in watches:
        scope = watch.scope
        if scope in records or scope in failed:
            continue
        client = ctx.bot_data.get(scope[0])
        if client is None:
            failed.add(scope)
            continue
        try:
            records[scope] = list(await client.get_queue_records(scope[1]))
        except Exception as exc:
            logger.warning("Stuck download check: queue read failed: %s", exc)
            failed.add(scope)
    return records, failed


async def drop_stuck(ctx) -> None:
    """Forget every tracked Stuck download without a DM (the switch is off),
    so turning it back on starts afresh."""
    store = ctx.bot_data["store"]
    for row in await store.list_stuck_downloads():
        await store.delete_stuck_download(row.app, row.download_id)
    _admin_removed(ctx.bot_data).clear()


async def check_stuck(ctx, now: Optional[datetime] = None) -> None:
    store = ctx.bot_data["store"]
    now = now or datetime.now(timezone.utc)
    fixes = list(await store.list_pending_autofixes())
    cards = list(await store.list_progress_cards())
    watches = _watches(fixes, cards)
    rows = await store.list_stuck_downloads()
    by_key = {(r.app, r.download_id): r for r in rows}
    queues, failed = await _read_queues(ctx, watches)

    # What is flagged right now, per (app, downloadId), first Fix wins, then
    # the first Request card.
    flagged: dict[Key, dict] = {}
    for watch in watches:
        scope = watch.scope
        if scope not in queues:
            continue
        app = scope[0]
        for rec in queues[scope]:
            did = rec.get("downloadId") if isinstance(rec, dict) else None
            if not (isinstance(did, str) and did):
                continue
            if not (is_flagged(rec) and watch.counts(rec)):
                continue
            entry = flagged.setdefault((app, did), {
                "watch": watch, "item": scope[1], "records": []})
            if entry["watch"].owner == watch.owner:
                entry["records"].append(rec)

    # Rows that are over: no longer flagged on a check that could read their
    # queue, or their watch (Fix or Request card) ended. Rows whose queue
    # could not be read stay.
    # A row whose cleared DM never went out but that is flagged again starts
    # over as a new one.
    # One the Admin removed from the DM stays while it is still flagged, and goes once it is not.
    for key in [k for k, r in by_key.items() if r.cleared and k in flagged
                and k not in _admin_removed(ctx.bot_data)]:
        await store.delete_stuck_download(*key)
        del by_key[key]
    live_owners = {w.owner for w in watches}
    for key, row in by_key.items():
        if key in flagged:
            # Its owner's watch ended but another live watch still flags the
            # same download: hand the row over (same Stuck download, so no
            # new DM) so that watch's card shows the line and can ping.
            if _row_owner(row) not in live_owners:
                heir = flagged[key]["watch"]
                fix_id = heir.id if heir.kind == "fix" else 0
                card_id = heir.id if heir.kind == "request" else 0
                who = await _who(ctx, heir.user_id)
                await store.set_stuck_owner(key[0], key[1], fix_id, card_id,
                                            label=heir.label, who=who)
                row.fix_id, row.card_id = fix_id, card_id
                row.label, row.who = heir.label, who
            continue
        scope = (row.app, row.arr_item_id)
        if scope in failed:
            continue
        ended = _row_owner(row) not in live_owners
        if not (row.cleared or row.admin_msg_id):
            await store.delete_stuck_download(*key)   # never told: silent
            _admin_removed(ctx.bot_data).discard(key)
            continue
        if key in _admin_removed(ctx.bot_data):
            # The Admin removed it from the DM: no DM about their own tap.
            await store.delete_stuck_download(*key)
            _admin_removed(ctx.bot_data).discard(key)
            continue
        if ended:
            # No live watch looked at this download. Ask the queue whether
            # it is still blocked; an unreadable queue keeps the row.
            client = ctx.bot_data.get(row.app)
            if scope in queues:
                recs = queues[scope]
            elif client is None:
                recs = None         # the app is not set up: cannot be told
            else:
                try:
                    recs = list(await client.get_queue_records(row.arr_item_id))
                except Exception as exc:
                    logger.warning("Stuck download check: queue read failed: "
                                   "%s", exc)
                    continue
            ended = recs is None or any(
                isinstance(r, dict) and r.get("downloadId") == key[1]
                and is_flagged(r) for r in recs)
        await store.mark_stuck_cleared(*key)
        # A tap may have landed since the rows were read.
        if key in _admin_removed(ctx.bot_data):
            await store.delete_stuck_download(*key)
            _admin_removed(ctx.bot_data).discard(key)
            continue
        sent = await _send(ctx, cleared_text(row, ended=ended),
                           reply_to=row.admin_msg_id)
        if sent is not None:
            await store.delete_stuck_download(*key)
            _admin_removed(ctx.bot_data).discard(key)

    # Flagged now: start or keep the clock, and tell once when it is up.
    first_seen: dict[Key, datetime] = {}
    for key, row in by_key.items():
        if key not in flagged:
            continue
        t = _parse(row.first_seen)
        if t is None:
            # An unreadable stored time: start the clock now and store that,
            # so it is read next check instead of restarting every time.
            logger.warning("Stuck download %s has an unreadable first-seen "
                           "time; restarting its clock", key)
            await store.set_stuck_first_seen(key[0], key[1], _fmt(now))
        else:
            first_seen[key] = t
    kept, stuck = detect_stuck(list(flagged), first_seen, now)
    for key, entry in flagged.items():
        watch = entry["watch"]
        row = by_key.get(key)
        if row is None and key in _admin_removed(ctx.bot_data):
            continue                # the Admin removed it: no new row or DM
        if row is None:
            label = watch.label
            who = await _who(ctx, watch.user_id)
            release = str((entry["records"][0].get("title") or "")) \
                if entry["records"] else ""
            await store.add_stuck_download(
                key[0], key[1], arr_item_id=entry["item"],
                fix_id=watch.id if watch.kind == "fix" else 0,
                card_id=watch.id if watch.kind == "request" else 0,
                first_seen=_fmt(kept[key]), label=label, who=who,
                release=release)
            row = next((r for r in await store.list_stuck_downloads()
                        if (r.app, r.download_id) == key), None)
            if row is None:
                continue
        if key not in stuck:
            continue
        if not row.stuck_since:
            await store.set_stuck_since(key[0], key[1], _fmt(now))
        if row.admin_msg_id:
            _told.pop(key, None)
            continue
        mid = _told.get(key)
        if mid is None:
            text = stuck_text(key[0], row.label, row.who, row.release,
                              entry["records"])
            importing = None
            idata = import_data(key[0], key[1])
            if idata:
                match = await proposed_match(ctx, key[0], entry["item"], key[1],
                                             entry["records"])
                if match:
                    importing = (match.button, idata)
            sent = await _send(ctx, text,
                               url=_page_url(ctx, key[0], entry["records"]),
                               remove=remove_data(key[0], key[1]),
                               importing=importing)
            if sent is None:
                continue
            got = getattr(sent, "message_id", None)
            mid = got if isinstance(got, int) and got else -1
            _told[key] = mid
        try:
            await store.set_stuck_admin_msg(key[0], key[1], mid)
        except Exception:
            # The DM is out; the next check retries only the write.
            logger.exception("Stuck download DM sent but not recorded")
            continue
        _told.pop(key, None)
        await _tell_picked_users(ctx, watches, (key[0], entry["item"]),
                                 entry["records"])
    for key in [k for k in _told if k not in flagged]:
        del _told[key]


async def _tell_picked_users(ctx, watches, scope, records) -> None:
    """A Request the Admin filed for someone has its card in the Admin's chat,
    so each picked User whose card tracks this download is told once, by DM,
    that it waits on the Admin."""
    admin_id = ctx.bot_data.get("admin_id")
    if not admin_id:
        return
    told: set[int] = set()
    for watch in watches:
        if (watch.kind != "request" or watch.scope != scope
                or watch.source.get("chat_id") != admin_id
                or watch.user_id == admin_id or watch.user_id in told
                or not any(watch.counts(r) for r in records)):
            continue
        told.add(watch.user_id)
        await send_requester_dm(
            ctx.bot, ctx.bot_data, watch.user_id,
            f"📥 <b>{html.escape(clip(watch.label))}</b> has downloaded, "
            "but it needs the Admin to finish adding it. The Admin has been "
            "told.")


# --- /status -----------------------------------------------------------------

async def status_lines(ctx) -> list[str]:
    """One line per current Stuck download (flagged for 15 minutes)."""
    gone = _admin_removed(ctx.bot_data)
    rows = [r for r in await ctx.bot_data["store"].list_stuck_downloads()
            if r.stuck_since and not r.cleared
            and (r.app, r.download_id) not in gone]
    return [f"  • <b>{html.escape(clip(r.label))}</b> "
            f"({APP_LABELS.get(r.app, r.app)}, for {html.escape(clip(r.who))})"
            + (f": {html.escape(clip(r.release))}" if r.release else "")
            for r in rows]


# --- The Progress card -------------------------------------------------------

async def card_state(ctx, fix) -> Optional[tuple[str, Optional[InlineKeyboardButton]]]:
    """What a Fix's or Request's Progress card shows while its download is stuck: (the
    line, the Ping the Admin button or None), or None when nothing is stuck.
    Stuck means the Admin has been told and no cleared note is due. The button
    is left off for the Admin's own Fix (they already have the DM), and when
    the download id is too long for a button."""
    return await _holder_state(ctx, lambda r: r.fix_id == fix.id,
                               lambda: fix.user_id)


async def request_card_state(ctx, card: Mapping
                             ) -> Optional[tuple[str, Optional[InlineKeyboardButton]]]:
    """The same for a Request Progress card (a row of `request_watches`)."""
    # The card is worded for whoever views it: one in the Admin's chat is
    # the Admin's, even when its row belongs to the picked User.
    admin_id = ctx.bot_data.get("admin_id")
    viewer = (card["chat_id"] if card.get("chat_id") == admin_id
              else card["user_id"])
    return await _holder_state(ctx, lambda r: r.card_id == card["id"],
                               lambda: viewer)


async def _holder_state(ctx, mine, holder
                        ) -> Optional[tuple[str, Optional[InlineKeyboardButton]]]:
    try:
        rows = [r for r in await ctx.bot_data["store"].list_stuck_downloads()
                if mine(r) and r.stuck_since and r.admin_msg_id
                and not r.cleared
                and (r.app, r.download_id) not in _admin_removed(ctx.bot_data)]
    except Exception:
        logger.exception("Stuck download card lookup failed")
        return None
    if not rows:
        return None
    if holder() == ctx.bot_data.get("admin_id"):
        return STUCK_CARD_LINE_ADMIN, None
    data = ping_data(rows[0].app, rows[0].download_id)
    if len(data.encode("utf-8")) > CALLBACK_DATA_MAX:
        return STUCK_CARD_LINE, None
    return STUCK_CARD_LINE, InlineKeyboardButton("🔔 Ping the Admin",
                                                 callback_data=data)


def ping_data(app: str, download_id: str) -> str:
    return f"{STUCK_PING}:{app[:1]}:{download_id}"


def _in_words(seconds: float) -> str:
    if seconds >= 3600:
        hours = math.ceil(seconds / 3600)
        return f"about {hours} hour{'s' if hours != 1 else ''}"
    minutes = max(1, math.ceil(seconds / 60))
    return f"{minutes} minute{'s' if minutes != 1 else ''}"


async def stuck_ping(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """The holder of a Progress card (Request or Fix) tapped "Ping the Admin": a short
    reminder DM to the Admin, replying to the Stuck download DM. Once per 24
    hours per user per Stuck download; the claim is stored, so it survives a
    restart."""
    q = update.callback_query
    parts = (q.data or "").split(":", 2)
    if len(parts) != 3 or parts[1] not in ("s", "r") or not parts[2]:
        await q.answer()
        logger.warning("Unparseable callback data: %r", q.data)
        return
    # Only a tap on a message that really offers this button counts.
    if q.data not in keyboard_callbacks(q.message):
        await q.answer()
        return
    app = {"s": "sonarr", "r": "radarr"}[parts[1]]
    download_id = parts[2]
    user_id = q.from_user.id
    store = ctx.bot_data["store"]
    admin_id = ctx.bot_data.get("admin_id")
    key = f"stkping:{app}:{download_id}:{user_id}"
    if not try_begin_action(ctx, key):
        await q.answer("Already pinged.")
        return
    try:
        if user_id == admin_id:
            await q.answer("You already have the message about this one.")
            return
        row = next((r for r in await store.list_stuck_downloads()
                    if (r.app, r.download_id) == (app, download_id)), None)
        if (row is None or row.cleared or not row.stuck_since
                or (app, download_id) in _admin_removed(ctx.bot_data)):
            await q.answer("That one isn't stuck any more.", show_alert=True)
            return
        if row.card_id:
            holder = next((c["user_id"] for c in await store.list_progress_cards()
                           if c["id"] == row.card_id), None)
        else:
            holder = next((f.user_id for f in await store.list_pending_autofixes()
                           if f.id == row.fix_id), None)
        if holder is None or holder != user_id:
            await q.answer()
            return
        if not admin_id:
            await q.answer("There is no Admin to ping.", show_alert=True)
            return
        now = _now()
        blocked = await store.claim_stuck_ping(
            app, download_id, user_id, _fmt(now), _fmt(now - PING_WINDOW))
        if blocked is not None:
            last = _parse(blocked)
            wait = ((last + PING_WINDOW - now).total_seconds()
                    if last is not None else PING_WINDOW.total_seconds())
            await q.answer(f"You already pinged the Admin. You can ping again "
                           f"in {_in_words(wait)}.", show_alert=True)
            return
        text = (f"🔔 <b>{html.escape(clip(row.who))}</b> is asking about a "
                f"stuck download: <b>{html.escape(clip(row.label))}</b>")
        if row.release:
            text += f"\n{html.escape(clip(row.release))}"
        sent = await _send(ctx, text, reply_to=row.admin_msg_id)
        if sent is None:
            await store.release_stuck_ping(app, download_id, user_id)
            await q.answer("Couldn't reach the Admin. Try again in a moment.",
                           show_alert=True)
            return
        try:
            await q.answer("Pinged the Admin. You can ping again in 24 hours.",
                           show_alert=True)
        except TelegramError as exc:
            logger.debug("callback answer failed", exc_info=exc)
    finally:
        end_action(ctx, key)


# --- Remove, block and search again -----------------------------------------

async def _owner_tmdb(ctx, store, row) -> Optional[int]:
    """The TMDb id of the title the row's owner is about: a Request card
    stores it; a Fix reaches it through its Ticket. None when unknown."""
    try:
        if row.card_id:
            card = next((c for c in await store.list_progress_cards()
                         if c["id"] == row.card_id), None)
            return (card or {}).get("tmdb_id") or None
        if row.fix_id:
            fix = next((f for f in await store.list_pending_autofixes()
                        if f.id == row.fix_id), None)
            if fix is not None:
                issue = await ctx.bot_data["seerr"].get_issue(fix.ticket_id)
                return issue.tmdb_id or None
    except Exception:
        logger.warning("Stuck download remove: owner's TMDb id lookup failed",
                       exc_info=True)
    return None


async def _guard_key(ctx, store, row, records: list[dict]) -> str:
    """The per-media key Fixes take (`media_action_key`): the TMDb id the
    queue records carry, else (Sonarr v3 series carry none) the one the row's
    owner holds. Only when no TMDb id is known anywhere does it fall back to
    the app's own id, which guards double taps but cannot see a running Fix."""
    kind = "movie" if row.app == "radarr" else "tv"
    record_key = "movie" if row.app == "radarr" else "series"
    tmdb = next((r[record_key]["tmdbId"] for r in records
                 if isinstance(r.get(record_key), dict)
                 and r[record_key].get("tmdbId")), None)
    if not tmdb:
        tmdb = await _owner_tmdb(ctx, store, row)
    return media_action_key(
        {"type": kind, "tmdb_id": tmdb or f"{row.app}-{row.arr_item_id}"})


async def _removed(client, item_id: int, download_id: str) -> bool:
    """True when a fresh queue read shows no record of the download."""
    try:
        return not any(isinstance(r, dict) and r.get("downloadId") == download_id
                       for r in await client.get_queue_records(item_id))
    except Exception:
        logger.warning("Stuck download remove: re-check failed", exc_info=True)
        return False


async def _download_in_queue(client, download_id: str) -> list[dict]:
    """Every record of the download in the app's whole queue."""
    read = getattr(client, "get_all_queue_records", None)
    if read is None:
        raise RuntimeError("The app can't list its whole queue.")
    return [r for r in await read()
            if isinstance(r, dict) and r.get("downloadId") == download_id]


def _row_from_records(app: str, download_id: str, records: list[dict]):
    """A stand-in for the stored row, built from the flagged queue records;
    None when none is flagged or they do not say which title they are for."""
    for rec in records:
        if not is_flagged(rec):
            continue
        obj = rec.get("series" if app == "sonarr" else "movie")
        obj = obj if isinstance(obj, dict) else {}
        item = _id_of({"id": rec.get("seriesId" if app == "sonarr"
                                     else "movieId")}) or _id_of(obj)
        if item is None:
            continue
        return SimpleNamespace(
            app=app, download_id=download_id, arr_item_id=item, fix_id=0,
            card_id=0, cleared=False, admin_msg_id=0, who="",
            label=str(obj.get("title") or rec.get("title") or "this download"),
            release=str(rec.get("title") or ""))
    return None


# --- The Admin's taps (Remove, block and search again; Import) ---------------

@dataclass
class _Tap:
    """What a tap on a Stuck download DM button works with, once the Admin
    check, the stale-tap checks and the per-media guard have passed."""
    q: object
    ctx: object
    app: str
    download_id: str
    row: object
    client: object
    records: list           # the queue records sharing the downloadId
    markup: object          # the tapped DM's keyboard
    done: object            # the keyboard once it is done: the page link only
    base: str               # the DM's text without earlier notes of a tap

    async def edit(self, note: str, keep) -> None:
        try:
            await self.q.edit_message_text(
                f"{self.base}\n\n{note}", parse_mode="HTML",
                disable_web_page_preview=True, reply_markup=keep)
        except Exception:
            logger.exception("Couldn't edit the Stuck download DM")

    async def fail(self, reason: str, verb: str) -> None:
        # The buttons stay so the Admin can tap again.
        await self.edit(f"{_FAILURE_MARK}{verb}. {html.escape(reason)}",
                        self.markup)


# The verb in a failure line ("Couldn't remove it.") per tap.
_VERBS = {"stuck_remove": "remove it", "stuck_import": "import it"}


async def _admin_tap(update: Update, ctx, *, name: str, prefix_label: str,
                     act) -> None:
    """The shared front of the Stuck download DM buttons: Admin only, the
    tapped message must offer the button, one tap at a time per download,
    a download that is no longer flagged is reported as cleared and left
    alone, and the per-media guard Fixes use is held while `act` runs."""
    q = update.callback_query
    parts = (q.data or "").split(":", 2)
    if len(parts) != 3 or parts[1] not in ("s", "r") or not parts[2]:
        await q.answer()
        logger.warning("Unparseable callback data: %r", q.data)
        return
    if not await require_admin(q, ctx, action_label=name):
        return
    # Only a tap on a message that really offers this button counts.
    if q.data not in keyboard_callbacks(q.message):
        await q.answer()
        return
    app = {"s": "sonarr", "r": "radarr"}[parts[1]]
    download_id = parts[2]
    key = f"{prefix_label}:{app}:{download_id}"
    if not try_begin_action(ctx, key):
        await q.answer("Already working on that.")
        return
    media_key = None
    try:
        # Ack before any network work; the outcome rides the message edit.
        await q.answer()
        markup = getattr(q.message, "reply_markup", None)
        tap = _Tap(q=q, ctx=ctx, app=app, download_id=download_id, row=None,
                   client=None, records=[], markup=markup,
                   done=_link_only(markup), base=_base_text(q.message))
        store = ctx.bot_data["store"]
        row = next((r for r in await store.list_stuck_downloads()
                    if (r.app, r.download_id) == (app, download_id)), None)
        tap.client = ctx.bot_data.get(app)
        if tap.client is None:
            await tap.fail(f"{APP_LABELS[app]} isn't set up.", _VERBS[name])
            return
        try:
            if row is None or row.cleared:
                # Usher's note is gone (the Fix or Request timed out, or the
                # switch was turned off), but the server may still hold the
                # download: look for it in the whole queue.
                tap.records = await _download_in_queue(tap.client, download_id)
                row = _row_from_records(app, download_id, tap.records)
            else:
                tap.records = [
                    r for r in await tap.client.get_queue_records(
                        row.arr_item_id)
                    if isinstance(r, dict) and r.get("downloadId") == download_id]
        except Exception as exc:
            logger.exception("Stuck download %s: queue read failed", name)
            await tap.fail(user_friendly_message(exc, admin=True), _VERBS[name])
            return
        if row is None or not any(is_flagged(r) for r in tap.records):
            await tap.edit("ℹ️ This one already cleared. Nothing was done.",
                           tap.done)
            return
        tap.row = row
        media_key = await _guard_key(ctx, store, row, tap.records)
        if not try_begin_action(ctx, media_key):
            media_key = None
            await tap.edit(f"{_BUSY_MARK}{html.escape(clip(row.label))} is "
                           "already running. Try again when it finishes.",
                           markup)
            return
        await act(tap)
    finally:
        if media_key is not None:
            end_action(ctx, media_key)
        end_action(ctx, key)


async def stuck_remove(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """The Admin tapped "Remove, block and search again" on a Stuck download
    DM: delete every queue record sharing the downloadId in one call (remove
    from the client, blocklist, search again), then edit the DM with the
    outcome. A failure keeps the buttons for another try; a download that is
    no longer flagged is reported as cleared and left alone."""
    await _admin_tap(update, ctx, name="stuck_remove",
                     prefix_label="stkremove", act=_do_remove)


async def _do_remove(tap: _Tap) -> None:
    ids = [r["id"] for r in tap.records if isinstance(r.get("id"), int)]
    if not ids:
        await tap.fail("The queue records have no ids.", _VERBS["stuck_remove"])
        return
    try:
        await tap.client.remove_queue_records(ids)
    except Exception as exc:
        # DELETE is retried after a timeout; when the first attempt
        # landed the retry gets a 404. Re-read before reporting failure.
        if not await _removed(tap.client, tap.row.arr_item_id,
                              tap.download_id):
            logger.exception("Stuck download remove failed")
            await tap.fail(user_friendly_message(exc, admin=True),
                           _VERBS["stuck_remove"])
            return
        logger.info("Stuck download remove errored (%s) but %s %s is "
                    "gone from the queue", exc, tap.app, tap.download_id)
    logger.info("Admin removed and blocklisted stuck download %s %s",
                tap.app, tap.download_id)
    # The DM says it is removed: mark the told row so no check sends a
    # "Cleared" or a new Stuck DM about the Admin's own tap.
    try:
        rows = await tap.ctx.bot_data["store"].list_stuck_downloads()
    except Exception:
        logger.exception("Couldn't mark the removed Stuck download")
        return
    if any((r.app, r.download_id) == (tap.app, tap.download_id) for r in rows):
        _admin_removed(tap.ctx.bot_data).add((tap.app, tap.download_id))
    await tap.edit("🗑 Removed it, blocked that release and started a search "
                   "for another.", tap.done)


# --- Import ------------------------------------------------------------------

# A rejection whose reason mentions one of these is a sample, an unpack
# failure or "no usable files": Usher never proposes an import for those.
# (The apps give a rejection's kind only as its reason text.)
BAD_REJECTION_WORDS = ("sample", "unpack", "no video file", "no files")
# What an import command carries over from a preview file besides its match.
_CARRIED = ("quality", "languages", "releaseGroup", "downloadId",
            "indexerFlags", "releaseType")


@dataclass
class Match:
    button: str             # "Import as S02E05"
    what: str               # "S02E05"
    files: list             # the files for the import command, match included


def _bad_rejection(f: dict) -> bool:
    for rej in f.get("rejections") or []:
        reason = rej.get("reason") if isinstance(rej, dict) else rej
        if any(w in str(reason or "").lower() for w in BAD_REJECTION_WORDS):
            return True
    return False


def _carry(f: dict) -> dict:
    return {k: f[k] for k in _CARRIED if k in f}


def _id_of(obj) -> Optional[int]:
    got = obj.get("id") if isinstance(obj, dict) else None
    return got if isinstance(got, int) and got else None


def _queue_episode(records: list) -> Optional[dict]:
    """The one episode every queue record of the download is for (a
    single-episode grab), or None when there is not exactly one."""
    eps = {}
    for rec in records:
        eid = rec.get("episodeId")
        if isinstance(eid, int) and eid:
            ep = rec.get("episode") if isinstance(rec.get("episode"), dict) else {}
            eps[eid] = {"id": eid, "seasonNumber": ep.get("seasonNumber"),
                        "episodeNumber": ep.get("episodeNumber")}
    return next(iter(eps.values())) if len(eps) == 1 else None


def propose_match(app: str, item_id: int, records: list,
                  preview: list) -> Optional[Match]:
    """The match Usher can propose for the import, or None. Offered only when
    every file of the preview resolves to the title (its own series or movie
    id, present and equal to the queue's) and, for shows, to at least one
    episode (the preview's, else for a single-file single-episode grab the
    queue record's),
    no episode is claimed by two files, and no rejection is a sample, unpack
    or no-usable-files kind. A movie needs exactly one file."""
    files = [f for f in preview if isinstance(f, dict)]
    if (not files or len(files) != len(preview)
            or any(not f.get("path") for f in files)
            or any(_bad_rejection(f) for f in files)):
        return None
    if app == "radarr":
        if len(files) != 1:
            return None
        f = files[0]
        movie = _id_of(f.get("movie"))
        if movie != item_id:
            return None
        return Match("Import the movie", "the movie",
                     [{"path": f["path"], "movieId": item_id, **_carry(f)}])
    if app != "sonarr":
        return None
    out, taken, eps_all = [], set(), []
    for f in files:
        series = _id_of(f.get("series"))
        if series != item_id:
            return None
        eps = list(f.get("episodes") or [])
        if any(_id_of(e) is None for e in eps):
            return None
        if not eps and len(files) == 1:
            single = _queue_episode(records)
            eps = [single] if single else []
        if not eps:
            return None
        ids = [e["id"] for e in eps]
        if len(set(ids)) != len(ids) or taken & set(ids):
            return None
        taken.update(ids)
        eps_all.extend(eps)
        out.append({"path": f["path"], "seriesId": item_id, "episodeIds": ids,
                    **_carry(f)})
    if len(eps_all) == 1:
        s, n = eps_all[0].get("seasonNumber"), eps_all[0].get("episodeNumber")
        what = (f"S{s:02d}E{n:02d}" if isinstance(s, int) and isinstance(n, int)
                else "that episode")
        return Match(f"Import as {what}", what, out)
    what = f"{len(eps_all)} episodes"
    return Match(f"Import {what}", what, out)


def import_data(app: str, download_id: str) -> Optional[str]:
    """The callback_data of the Import button, or None when the download id
    would not fit in a button."""
    data = f"{STUCK_IMPORT}:{app[:1]}:{download_id}"
    return data if len(data.encode("utf-8")) <= CALLBACK_DATA_MAX else None


async def proposed_match(ctx, app: str, item_id: int, download_id: str,
                         records: list) -> Optional[Match]:
    """Read the app's manual-import preview and propose a match; None when
    the app can't say (no preview client, or the read failed)."""
    client = ctx.bot_data.get(app)
    read = getattr(client, "get_manual_import", None)
    if read is None:
        return None
    try:
        preview = list(await read(download_id))
    except Exception as exc:
        logger.warning("Stuck download: manual import preview failed: %s", exc)
        return None
    return propose_match(app, item_id, records, preview)


def _without(markup, data: str):
    """The keyboard without the button carrying `data`, or None when empty."""
    rows = []
    for row in getattr(markup, "inline_keyboard", None) or ():
        kept = [b for b in row if getattr(b, "callback_data", None) != data]
        if kept:
            rows.append(kept)
    return InlineKeyboardMarkup(rows) if rows else None


def _button_text(markup, data: str) -> Optional[str]:
    for row in getattr(markup, "inline_keyboard", None) or ():
        for b in row:
            if getattr(b, "callback_data", None) == data:
                return b.text
    return None


async def stuck_import(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """The Admin tapped Import on a Stuck download DM: re-read the app's
    preview and, only if it still gives the same match the button names, send
    the manual import command for those files. Otherwise say so and do
    nothing (the Import button goes, the others stay)."""
    await _admin_tap(update, ctx, name="stuck_import",
                     prefix_label="stkimport", act=_do_import)


async def _do_import(tap: _Tap) -> None:
    verb = _VERBS["stuck_import"]
    data = import_data(tap.app, tap.download_id)
    client = tap.client
    read = getattr(client, "get_manual_import", None)
    send = getattr(client, "manual_import", None)
    if read is None or send is None:
        await tap.fail(f"{APP_LABELS[tap.app]} can't import from here.", verb)
        return
    try:
        preview = list(await read(tap.download_id))
    except Exception as exc:
        logger.exception("Stuck download import: preview read failed")
        await tap.fail(user_friendly_message(exc, admin=True), verb)
        return
    match = propose_match(tap.app, tap.row.arr_item_id, tap.records, preview)
    offered = _button_text(tap.markup, data) if data else None
    if match is None or match.button != offered:
        await tap.edit(f"{_CHANGED_MARK}, so Usher can't propose that "
                       "match any more. Nothing was imported.",
                       _without(tap.markup, data) if data else tap.markup)
        return
    try:
        await send(match.files)
    except Exception as exc:
        logger.exception("Stuck download import failed")
        await tap.fail(user_friendly_message(exc, admin=True), verb)
        return
    logger.info("Admin imported stuck download %s %s (%s)", tap.app,
                tap.download_id, match.what)
    await tap.edit(f"📥 Sent the import ({html.escape(match.what)}). It "
                   "should finish adding shortly.", tap.done)
