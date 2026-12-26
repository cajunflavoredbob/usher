"""SQLite-backed store of Links, each tying a Telegram user ID to a Seerr user ID.

All public methods are async and run their SQLite work in a thread pool
so they don't block the event loop. Connections enable WAL mode and a
5-second busy_timeout; locked-database errors are retried with backoff.

Token decryption distinguishes three states on the Link it returns:
  - plex_token=str, decrypt_failed=False  -> usable link
  - plex_token=None, decrypt_failed=False -> no token stored (legacy)
  - plex_token=None, decrypt_failed=True  -> token row exists but won't
    decrypt with the current encryption key. Callers should surface this
    distinctly from 'not linked'.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, NamedTuple, Optional, TypeVar

from cryptography.fernet import Fernet, InvalidToken

from const import (ACCESS_ASK_IGNORE_DAYS, ACCESS_ASK_KEEP_DAYS,
                   BROADCAST_KEEP_DAYS,
                   ACCESS_ASK_MAX_OPEN, AUTOFIX_TIMEOUT_HOURS)
from fix_kinds import (KIND_AUTO_FIX, KIND_SUBTITLE_SEARCH, OUTCOME_COMPLETE,
                       OUTCOME_FAILED,
                       OUTCOME_PENDING, OUTCOME_REPEAT, OUTCOME_TIMEOUT)
from former_name import legacy_env
from fix_result import ReleaseFingerprint
from http_util import NotFoundAPIError
from fsutil import atomic_write_bytes

logger = logging.getLogger("usher." + __name__)

T = TypeVar("T")

# poller_marks key: when the specials_tickets table first existed.
SPECIALS_SINCE_MARK = "specials_tickets_since"

# The Digest ticks by slot name, and a User's notification preferences with
# their defaults (1 on, 0 off): Weekly is the one Digest tick a new User
# starts with. The table's columns, the default row and a Linked User with no
# row all come from here.
DIGEST_TICKS = {"daily": "digest_daily", "weekly": "digest_weekly",
                "monthly": "digest_monthly"}
# The Coming soon ticks, the same way: it keeps its own, apart from the Digest.
COMING_SOON_TICKS = {"daily": "coming_soon_daily",
                     "weekly": "coming_soon_weekly",
                     "monthly": "coming_soon_monthly"}
PREF_DEFAULTS = {"auto_follow": 1, "digest_daily": 0, "digest_weekly": 1,
                 "digest_monthly": 0, "coming_soon_daily": 0,
                 "coming_soon_weekly": 1, "coming_soon_monthly": 0}
# How many titles one Digest or Coming soon message lists: the choices, and
# what a User starts with.
TITLE_CAPS = (5, 10, 20)
TITLE_CAP_DEFAULT = 10

# Fix history is kept this long, and the repeat check looks back the same
# window: shortening one without the other would blind the retry warning.
AUTOFIX_HISTORY_DAYS = 30
# "Ask the Admin" claims are dropped after this long (see the prune).
TICKET_ESCALATION_KEEP_DAYS = 90

# Locked-DB retry budget. Total worst-case sleep = 50+100+200+400+800 = 1550ms.
_LOCKED_MAX_ATTEMPTS = 5
_LOCKED_BASE_DELAY_S = 0.05


@dataclass(frozen=True)
class ShareExpiry:
    """The Expiry of one Share (or pending Invite), keyed by its Plex share
    id. `expires_at` is UTC text, "%Y-%m-%d %H:%M:%S", so it sorts and
    compares as text. email and username are what the Share listing reported,
    kept to match the Share after a re-list; an empty username is filled in
    from a later listing (fill_share_expiry_username)."""
    share_id: int
    email: str
    username: str
    expires_at: str
    admin_reminded: bool
    holder_reminded: bool
    last_attempt_at: Optional[str]     # last removal attempt, UTC
    last_error: Optional[str]          # why it failed; None when it did not
    last_alerted_at: Optional[str]     # when the Admin was last told, UTC


# The follow-up steps of a Ticket, each with its own sent-time column.
FOLLOWUP_ASKED = "asked"                    # the Reporter asked (Auto-fix ran)
# The two reminder steps (no Auto-fix) go to the Admin or the Reporter,
# whoever owes the next reply. They are step keys, stored in the
# admin_delay_at and admin_close_at columns.
FOLLOWUP_ADMIN_DELAY = "admin_delay"        # the reminder sent at the delay
FOLLOWUP_ADMIN_CLOSE = "admin_close_age"    # the reminder sent at the close age
FOLLOWUP_AUTO_CLOSED = "auto_closed"        # the Ticket closed by Usher
# Start of the note the follow-up job leaves on a Ticket it closes for want of
# a reply; the comment webhook drops it so the Reporter is told only once.
AUTO_CLOSE_NOTE_PREFIX = "Closed by Usher: no reply"
_FOLLOWUP_STEP_COLS = {
    FOLLOWUP_ASKED: "asked_at",
    FOLLOWUP_ADMIN_DELAY: "admin_delay_at",
    FOLLOWUP_ADMIN_CLOSE: "admin_close_at",
    FOLLOWUP_AUTO_CLOSED: "auto_closed_at",
}


@dataclass(frozen=True)
class TicketFollowup:
    """What Usher keeps about a Ticket it filed, for the follow-up job. Times
    are UTC text (const.db_time); a step's time is None until it was sent
    (or claimed: it is written before the message goes). `pending_id` is the
    Auto-fix's poller row when one ran."""
    ticket_id: int
    user_id: int
    chat_id: int
    label: str
    filed_at: str
    autofix_ran: bool
    pending_id: Optional[int]
    answered: bool
    closed: bool
    asked_at: Optional[str]
    admin_delay_at: Optional[str]
    admin_close_at: Optional[str]
    auto_closed_at: Optional[str]


class FirstEpisodeTimes(NamedTuple):
    """A show's earliest episode times, UTC 'YYYY-MM-DD HH:MM:SS'."""
    recorded: str  # earliest added_at: when the poller recorded a row
    # Earliest import time; a row without one counts its added_at.
    imported: str


@dataclass
class Link:
    telegram_id: int
    seerr_id: int
    seerr_display: str
    plex_token: Optional[str]      # decrypted; None for legacy or decrypt-failed
    # Stored but currently unread: kept as the stable Plex identity for a
    # future username-change reconcile (usernames can change, uuid can't).
    plex_uuid: Optional[str]
    plex_username: Optional[str]
    plex_token_decrypt_failed: bool = False  # True if a ciphertext exists but won't decrypt
    # Personal data: never logged or shown. None until read from plex.tv.
    plex_account_id: Optional[int] = None


class TokenCrypto:
    """Fernet-based encryption for Plex tokens stored at rest."""

    def __init__(self, key_path: str | Path = "/data/encryption.key"):
        self.key_path = Path(key_path)
        # Pre-rename installs may still set the former-name env name.
        env_key = (os.environ.get("USHER_ENCRYPTION_KEY")
                   or os.environ.get(legacy_env("ENCRYPTION_KEY")) or "").strip()
        if env_key:
            self.key = env_key.encode()
            logger.info("Using encryption key from env")
        else:
            self.key = self._load_or_create_key()
        try:
            self.fernet = Fernet(self.key)
        except Exception as exc:
            raise SystemExit(
                "Invalid encryption key. USHER_ENCRYPTION_KEY must be a valid "
                "urlsafe-base64-encoded 32-byte Fernet key. "
                f"Generate one with: python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'. ({exc})"
            )

    def _load_or_create_key(self) -> bytes:
        try:
            existing = self.key_path.read_bytes().strip()
            if existing:
                return existing
        except FileNotFoundError as exc:
            logger.debug("no stored encryption key yet: %s", exc)
        key = Fernet.generate_key()
        # Atomic + durable: a torn write here crash-loops the container on
        # every subsequent boot (Fernet(key) raises SystemExit).
        atomic_write_bytes(self.key_path, key)
        logger.info("Generated new encryption key at %s", self.key_path)
        return key

    def encrypt(self, plaintext: str) -> str:
        return self.fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, ciphertext: str) -> str:
        return self.fernet.decrypt(ciphertext.encode()).decode()


@dataclass(frozen=True)
class AccessAsk:
    """A stranger's request for an Invite (see GLOSSARY: Access ask)."""
    id: int
    telegram_id: int
    telegram_name: str
    plex_username: str
    plex_email: str
    status: str                       # open, approved or ignored
    admin_message_id: Optional[int]


# What a broadcasts row is: a typed Broadcast (plain text) or the What's new
# message (HTML). Rows made before the kind column read as BROADCAST_KIND.
BROADCAST_KIND = "broadcast"
WHATS_NEW_KIND = "whats_new"


@dataclass(frozen=True)
class Broadcast:
    """An Admin Broadcast (see GLOSSARY: Broadcast)."""
    id: int
    text: str
    chat_id: int
    message_id: Optional[int]
    status: str                       # sending or done
    kind: str = BROADCAST_KIND        # BROADCAST_KIND or WHATS_NEW_KIND


@dataclass(frozen=True)
class RecentFixEvent:
    """A Fix event on an item: kind ('auto-fix', 'redownload', 'mark
    failed', 'subtitle search', 'subtitle replace', 'subtitle sync'), outcome,
    and how many seconds ago it ran."""
    kind: str
    outcome: str
    age_seconds: int


@dataclass(frozen=True)
class FailedRetry:
    """One failed Request waiting for an automatic retry in Seerr."""
    request_id: int
    tmdb_id: int
    media_type: str
    requester_chat_id: Optional[int]   # None when nobody can be told
    requester_seerr_id: Optional[int]
    tries: int                         # retries already made
    next_try_at: str                   # UTC, "%Y-%m-%d %H:%M:%S"
    told: bool = False                 # the webhook handled the final failure


@dataclass
class StuckDownload:
    """A download Usher started (for a Request or a Ticket's Fix) that the app
    flagged as needing manual help."""
    app: str                    # "radarr" or "sonarr"
    download_id: str
    arr_item_id: int            # the movie or series id in the app
    fix_id: int                 # the pending_autofixes row it belongs to (0 = none)
    first_seen: str             # UTC "YYYY-MM-DD HH:MM:SS" of the first flagged check
    stuck_since: str            # same format, set once 15 minutes have passed ("" = not yet)
    admin_msg_id: Optional[int]  # the Admin DM ("" / None = not sent)
    cleared: bool               # the cleared DM is still to be sent
    label: str                  # Usher's label for the title
    who: str                    # who it is for
    release: str                # the file or release name
    card_id: int = 0            # the request_watches row it belongs to (0 = none)


@dataclass
class PendingSubtitleSearch:
    """A subtitle fix a Reporter's Ticket started (a search, a replace or a
    sync, by `fix_kind`), polled until the title shows what the fix was after
    or the time runs out."""
    id: int
    chat_id: int
    user_id: int
    item_kind: str                      # "movie" or "episode"
    item_id: int                        # the Radarr movie id or Sonarr episode id
    language: str                       # the subtitle service's code2
    language_name: str                  # shown to the Reporter
    baseline: int                       # search: separate or built-in
                                        # subtitles in the language (not
                                        # forced) when it started; sync: the
                                        # "synced" history rows for the
                                        # language and file; replace: the
                                        # distinct downloads for the slot
                                        # (download rows, older rows)
    label: str
    ticket_id: int
    ticket_url: str
    started_at: str
    timeout_at: str
    event_id: Optional[int]             # the autofix_events row it logged
    message_id: Optional[int] = None    # the Progress card (None = none)
    reply_markup: str = ""              # the card's keyboard as JSON
    file_marker: str = ""               # "name|size" of the video's file
                                        # when it started ("" = not read)
    fix_kind: str = KIND_SUBTITLE_SEARCH  # the Fix kind it logged: search,
                                        # replace or sync
    baseline_marker: str = ""           # replace: JSON {"hi", "ids",
                                        # "all", "downloads"}: the slot's
                                        # flag, the separate subtitles in
                                        # it and in the language (path,
                                        # size and id each) and the
                                        # distinct downloads, any flag,
                                        # before the Fix; sync: JSON
                                        # {"path"} of the file synced


@dataclass
class PendingAutofix:
    id: int
    chat_id: int
    user_id: int
    media_type: str                     # "movie" or "tv"
    radarr_movie_id: Optional[int]      # for movies
    sonarr_series_id: Optional[int]     # for tv
    sonarr_episode_id: Optional[int]    # for single-episode tv
    sonarr_season: Optional[int]        # whole-scope tv: the season, 0 for a whole show or the Specials
    expected_episode_ids: list[int]     # episodes the Fix waits on (tv): the reported
                                        # episode and the others its file held, or every
                                        # episode a whole-scope Fix asked to search
    label: str                          # for the notification text
    ticket_id: int
    ticket_url: str
    started_at: str
    timeout_at: str
    message_id: Optional[int] = None    # the fix's Progress card (the /issue
                                        # confirmation or an admin Fix's new
                                        # message; None = legacy row /
                                        # send-only behavior)
    last_progress: str = ""             # last rendered progress line (edit
                                        # dedupe)
    bumped: int = 0                     # SABnzbd priority boost applied
    reply_markup: str = ""              # the card's keyboard as JSON, kept on
                                        # each progress edit ("" = none)
    action_name: str = ""               # an admin Fix's own name ("Redownload");
                                        # "" = a Reporter's /issue Auto-fix
    before_fingerprint: ReleaseFingerprint = field(
        default_factory=ReleaseFingerprint)  # the release the Fix deleted
                                             # (empty = unknown)
    auto_blocklisted: int = 0           # 1 = the bot's own Mark Failed on a
                                        # repeat; its own repeat never
                                        # triggers another
    plex_wait: int = 0                  # 1 = the Plex server was connected when
                                        # the Fix was enqueued, so completion
                                        # waits for Plex to list the new file
                                        # (0 = old row / no connection)
    plex_rating_key: str = ""           # the title's Plex rating key ("" = unknown)
    plex_section: str = ""              # its Library section id ("" = unknown);
                                        # with no item under the rating key at
                                        # enqueue, every Library of its kind,
                                        # comma-joined
    plex_folder: str = ""               # its folder as Plex listed it when the
                                        # Fix was enqueued ("" = unknown)
    plex_scan_asked: int = 0            # 1 = Plex was asked to scan once
    plex_file_since: str = ""           # UTC time the download system first had
                                        # every tracked file ("" = not yet)
    plex_guids: list[str] = field(default_factory=list)
                                        # the title's guids as Plex listed them
                                        # at enqueue, its Plex guid first ([] =
                                        # unknown): how it is found again under
                                        # a new rating key
    seerr_tmdb_id: Optional[int] = None  # the TMDb id the Fix logged (Seerr's
                                        # media record; None = no logged Fix)
    seerr_tvdb_id: Optional[int] = None  # a show's TVDb id from Seerr's media
                                        # record (None = a movie or unknown)
    issue_type: int = 0                 # the Ticket's Issue type (Seerr's
                                        # number; 0 = unknown, no language check)
    reporter_telegram_id: Optional[int] = None  # the Ticket's Reporter when they
                                        # are a Linked user (their Subtitle
                                        # languages are read at completion)

    async def is_complete(self, radarr, sonarr) -> tuple[bool, str]:
        """Returns (done, extra_suffix). Polymorphic dispatch over media_type
        lives here so the poller stays flat. Only {movie_id} and
        {series_id, episode_id, episode_ids} poll shapes exist; a whole
        season or show is the second shape with every episode in
        episode_ids."""
        if self.media_type == "movie" and radarr and self.radarr_movie_id:
            return await radarr.movie_has_file(self.radarr_movie_id), ""
        if self.media_type == "tv" and sonarr and self.sonarr_episode_id:
            # Every episode the deleted file held must have a file again.
            # Rows from before sibling tracking have an empty list. A
            # sibling Sonarr no longer knows (404) is dropped from tracking
            # and the rest keep polling; the reported episode's 404 still
            # propagates (the media is gone).
            for episode_id in self.tracked_episode_ids():
                try:
                    has_file = await sonarr.episode_has_file(episode_id)
                except NotFoundAPIError:
                    if episode_id == self.sonarr_episode_id:
                        raise
                    self.expected_episode_ids = [
                        i for i in self.expected_episode_ids if i != episode_id]
                    continue
                if not has_file:
                    return False, ""
            return True, ""
        return False, ""

    def tracked_episode_ids(self) -> list[int]:
        """The reported episode first, then the siblings that shared its
        file (kept in expected_episode_ids; empty on older rows)."""
        if not self.sonarr_episode_id:
            return []
        ids = [self.sonarr_episode_id]
        ids += [i for i in self.expected_episode_ids
                if isinstance(i, int) and i not in ids]
        return ids


# One user's Fix uses in the last 24 hours (a refunded one does not count):
# the daily-limit read and log_autofix's in-transaction check share it.
_AUTOFIX_24H_COUNT_SQL = """
    SELECT COUNT(*) FROM autofix_events
    WHERE telegram_id = ?
      AND occurred_at >= datetime('now', '-24 hours')
      AND refunded = 0
"""


class UserStore:
    def __init__(self, db_path: str | Path, crypto: Optional[TokenCrypto] = None):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.crypto = crypto or TokenCrypto(key_path=self.path.parent / "encryption.key")
        # Serializes DB access against maintenance (webui restore swaps the
        # DB file under us); see _run.
        self.maintenance_lock = asyncio.Lock()
        # The Admin's Telegram id, set by the bot at startup: a removal by
        # Plex username never unlinks this Link (the Admin's stored username
        # can collide with a Share holder's).
        self.admin_telegram_id: Optional[int] = None
        self._init_schema()
        self._migrate_schema()

    # Connection helpers

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        # busy_timeout: wait up to 5s for a writer to release the lock
        # before raising OperationalError. Combined with WAL mode (set
        # once in _init_schema), this serializes writes cleanly under
        # concurrent load without throwing.
        #
        # Context manager wraps the sqlite3 connection's own
        # commit-or-rollback semantics AND closes the connection on exit:
        # sqlite3's native `with conn` never closes, which leaked every
        # call's connection to refcount GC.
        c = sqlite3.connect(self.path, timeout=5.0)
        try:
            c.execute("PRAGMA busy_timeout = 5000")
            with c:
                yield c
        finally:
            c.close()

    def _run_sync_with_retry(self, fn: Callable[[], T]) -> T:
        """Run fn synchronously, retrying on OperationalError(locked).
        Caller is responsible for putting this inside asyncio.to_thread.
        """
        for attempt in range(_LOCKED_MAX_ATTEMPTS):
            try:
                return fn()
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == _LOCKED_MAX_ATTEMPTS - 1:
                    raise
                time.sleep(_LOCKED_BASE_DELAY_S * (2 ** attempt))
        # Unreachable -- last attempt's raise gets us out.
        raise RuntimeError("retry loop exited without success or raise")

    async def _run(self, fn: Callable[[], T]) -> T:
        """Run a sync DB function in a thread with locked-retry, serialized
        against maintenance operations (restore's DB-file swap) via
        maintenance_lock. Ordinary calls just pass through the lock; a
        restore holds it so no write can land between the DB rename and the
        stale-WAL cleanup."""
        async with self.maintenance_lock:
            return await asyncio.to_thread(self._run_sync_with_retry, fn)

    # Schema

    def _init_schema(self) -> None:
        with self._conn() as c:
            # WAL gives concurrent readers + non-blocking writers. Set once
            # per database file; persists across connections.
            c.execute("PRAGMA journal_mode = WAL")
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS user_mapping (
                    telegram_id INTEGER PRIMARY KEY,
                    seerr_id INTEGER NOT NULL,
                    seerr_display TEXT NOT NULL,
                    linked_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS autofix_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_id INTEGER NOT NULL,
                    occurred_at TEXT NOT NULL DEFAULT (datetime('now')),
                    media_type TEXT NOT NULL,
                    tmdb_id INTEGER NOT NULL,
                    season INTEGER,
                    episode INTEGER,
                    kind TEXT NOT NULL DEFAULT 'auto-fix',
                    outcome TEXT NOT NULL DEFAULT 'pending',
                    refunded INTEGER NOT NULL DEFAULT 0,
                    pending_id INTEGER
                )
                """
            )
            c.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_autofix_user_time
                ON autofix_events(telegram_id, occurred_at)
                """
            )
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_autofixes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    media_type TEXT NOT NULL,
                    radarr_movie_id INTEGER,
                    sonarr_series_id INTEGER,
                    sonarr_episode_id INTEGER,
                    sonarr_season INTEGER,
                    expected_episode_ids TEXT NOT NULL DEFAULT '[]',
                    label TEXT NOT NULL,
                    issue_id INTEGER NOT NULL,
                    issue_url TEXT NOT NULL,
                    started_at TEXT NOT NULL DEFAULT (datetime('now')),
                    timeout_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    plex_wait INTEGER NOT NULL DEFAULT 0,
                    plex_rating_key TEXT NOT NULL DEFAULT '',
                    plex_section TEXT NOT NULL DEFAULT '',
                    plex_folder TEXT NOT NULL DEFAULT '',
                    plex_scan_asked INTEGER NOT NULL DEFAULT 0,
                    plex_file_since TEXT NOT NULL DEFAULT '',
                    plex_guids TEXT NOT NULL DEFAULT '[]',
                    seerr_tvdb_id INTEGER,
                    issue_type INTEGER NOT NULL DEFAULT 0,
                    reporter_telegram_id INTEGER
                )
                """
            )
            # One row per Ticket the Reporter asked the Admin to try a
            # different release for. CREATE IF NOT EXISTS runs on every start,
            # so a database already stamped schema 4 gets it too.
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS ticket_escalations (
                    ticket_id INTEGER PRIMARY KEY,
                    escalated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS availability_subs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_id INTEGER NOT NULL,
                    media_type TEXT NOT NULL,
                    tmdb_id INTEGER NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    UNIQUE(telegram_id, media_type, tmdb_id)
                )
                """
            )
            c.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_subs_media
                ON availability_subs(media_type, tmdb_id)
                """
            )
            # A title's Subscription pinged the user on arrival. The
            # availability row is deleted then, so this keeps the record
            # (the Digest leaves such a title out).
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS availability_pinged (
                    telegram_id INTEGER NOT NULL,
                    media_type TEXT NOT NULL,
                    tmdb_id INTEGER NOT NULL,
                    pinged_at TEXT NOT NULL DEFAULT (datetime('now')),
                    by_episode INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (telegram_id, media_type, tmdb_id)
                )
                """
            )
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS request_watches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    media_type TEXT NOT NULL,
                    tmdb_id INTEGER NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    is4k INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'waiting',
                    arr_id INTEGER,
                    last_progress TEXT NOT NULL DEFAULT '',
                    bumped INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    timeout_at TEXT NOT NULL,
                    seasons TEXT,
                    stuck_ids TEXT
                )
                """
            )
            # Service alarms: one row per active problem. `key` names it
            # (kind:service:detail), `text` is what the Admin was told, and
            # `notified` is 1 once the "new problem" DM went out.
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS alarm_state (
                    key TEXT PRIMARY KEY,
                    text TEXT NOT NULL DEFAULT '',
                    started_at TEXT NOT NULL DEFAULT (datetime('now')),
                    notified INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            # Stuck downloads: one row per (app, downloadId) a Request's or
            # a Fix's queue record was flagged for. first_seen survives a restart so the
            # 15 minute clock does; stuck_since is set once the wait is up;
            # admin_msg_id is the Admin DM; cleared = 1 means the cleared DM
            # is still to be sent (the row goes once it has been).
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS stuck_downloads (
                    app TEXT NOT NULL,
                    download_id TEXT NOT NULL,
                    arr_item_id INTEGER NOT NULL DEFAULT 0,
                    fix_id INTEGER NOT NULL DEFAULT 0,
                    card_id INTEGER NOT NULL DEFAULT 0,
                    first_seen TEXT NOT NULL,
                    stuck_since TEXT NOT NULL DEFAULT '',
                    admin_msg_id INTEGER,
                    cleared INTEGER NOT NULL DEFAULT 0,
                    label TEXT NOT NULL DEFAULT '',
                    who TEXT NOT NULL DEFAULT '',
                    release TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (app, download_id)
                )
                """
            )
            # Pings: when a User last pinged the Admin about a Stuck download,
            # one row per (app, downloadId, user); the limit is once a day.
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS stuck_pings (
                    app TEXT NOT NULL,
                    download_id TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    pinged_at TEXT NOT NULL,
                    PRIMARY KEY (app, download_id, user_id)
                )
                """
            )
            # Access asks: one row per Telegram user (a stranger asking the
            # Admin for an Invite). status is open, approved or ignored.
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS access_asks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_id INTEGER NOT NULL UNIQUE,
                    telegram_name TEXT NOT NULL DEFAULT '',
                    plex_username TEXT NOT NULL DEFAULT '',
                    plex_email TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'open',
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    decided_at TEXT,
                    admin_message_id INTEGER
                )
                """
            )
            # Admin Broadcasts: one row per message, one recipient row per
            # Linked user it goes to, so a restart resumes without repeats.
            # status: sending or done (a broadcast); pending, sent or failed
            # (a recipient). chat_id and message_id name the preview message
            # the final report edits. kind: broadcast (typed, plain text) or
            # whats_new (HTML), which sets the header and the report.
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS broadcasts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    text TEXT NOT NULL,
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER,
                    status TEXT NOT NULL DEFAULT 'sending',
                    kind TEXT NOT NULL DEFAULT 'broadcast',
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS broadcast_recipients (
                    broadcast_id INTEGER NOT NULL,
                    telegram_id INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    PRIMARY KEY (broadcast_id, telegram_id)
                )
                """
            )
            # Follows: a standing ask to be told about each new episode of a
            # show. One row per user and show; removed = 1 after Unfollow so
            # a later automatic follow can tell "never followed" from
            # "followed and removed". tvdb_id 0 = unknown.
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS follows (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_id INTEGER NOT NULL,
                    tmdb_id INTEGER NOT NULL,
                    tvdb_id INTEGER NOT NULL DEFAULT 0,
                    title TEXT NOT NULL DEFAULT '',
                    auto INTEGER NOT NULL DEFAULT 0,
                    removed INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    UNIQUE(telegram_id, tmdb_id)
                )
                """
            )
            c.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_follows_show
                ON follows(tmdb_id)
                """
            )
            # New content: one row per import the poller saw. media_type is
            # movie or episode; for an episode tmdb_id and title name the
            # show. source_key ("radarr:<history id>") makes a record count
            # once however often it is read; pinged = 1 once the Follow
            # pings for the row were handled. added_at is when the poller
            # recorded the row; imported_at is the import time the poller
            # passed (UTC): the history record's date, or on the Tautulli
            # path history.first_import, else Plex's added-at; NULL when not
            # known.
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS new_content (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_key TEXT NOT NULL UNIQUE,
                    media_type TEXT NOT NULL,
                    tmdb_id INTEGER NOT NULL,
                    tvdb_id INTEGER NOT NULL DEFAULT 0,
                    title TEXT NOT NULL DEFAULT '',
                    season INTEGER,
                    episode INTEGER,
                    added_at TEXT NOT NULL DEFAULT (datetime('now')),
                    pinged INTEGER NOT NULL DEFAULT 0,
                    imported_at TEXT
                )
                """
            )
            # Where each poller source left off (an ISO time).
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS poller_marks (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            # Which intro messages a user has been shown: one row per user
            # and feature ("digest" and "coming_soon"), added when the
            # message that carried the intro went out.
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS intro_seen (
                    telegram_id INTEGER NOT NULL,
                    feature TEXT NOT NULL,
                    PRIMARY KEY (telegram_id, feature)
                )
                """
            )
            # Per-user notice preferences: the Digest and Coming soon frequency
            # ticks (Weekly on, Daily and Monthly off), the automatic-follow switch (default
            # on) and `digest`, the old Digest opt-in that nothing reads
            # now. No row = the defaults.
            c.execute(
                f"""
                CREATE TABLE IF NOT EXISTS user_prefs (
                    telegram_id INTEGER PRIMARY KEY,
                    digest INTEGER NOT NULL DEFAULT 0,
                    auto_follow INTEGER NOT NULL
                        DEFAULT {PREF_DEFAULTS["auto_follow"]},
                    digest_daily INTEGER NOT NULL
                        DEFAULT {PREF_DEFAULTS["digest_daily"]},
                    digest_weekly INTEGER NOT NULL
                        DEFAULT {PREF_DEFAULTS["digest_weekly"]},
                    digest_monthly INTEGER NOT NULL
                        DEFAULT {PREF_DEFAULTS["digest_monthly"]},
                    coming_soon_daily INTEGER NOT NULL
                        DEFAULT {PREF_DEFAULTS["coming_soon_daily"]},
                    coming_soon_weekly INTEGER NOT NULL
                        DEFAULT {PREF_DEFAULTS["coming_soon_weekly"]},
                    coming_soon_monthly INTEGER NOT NULL
                        DEFAULT {PREF_DEFAULTS["coming_soon_monthly"]},
                    title_cap INTEGER NOT NULL DEFAULT {TITLE_CAP_DEFAULT}
                )
                """
            )
            # Subtitle languages a Linked user chose: one row per user and
            # Bazarr code2. Additive: CREATE IF NOT EXISTS adds it to an
            # older database on start. Unlink deletes the user's rows.
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS subtitle_languages (
                    telegram_id INTEGER NOT NULL,
                    code2 TEXT NOT NULL,
                    PRIMARY KEY (telegram_id, code2)
                )
                """
            )
            # A user who has touched their Subtitles card (any tap on a
            # language, even one refused or one that changed nothing, or the
            # None button): from then on their picks are exactly their rows,
            # an empty set included, and the Admin's default no longer
            # applies. A direct add_subtitle_language does not mark it.
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS subtitle_choice_made (
                    telegram_id INTEGER PRIMARY KEY
                )
                """
            )
            # Subtitle languages asked for a title, kept for good and added
            # to its language profile whenever the profile lacks them. The
            # table keeps the name it had when a language was dropped once
            # added. One row per title (media_type "movie" or "tv", TMDb id)
            # and language: queued_at is when it was asked (a repeat Request
            # for the title renews it), last_tried when its title was last
            # tried (0 for never; a language added later for a title already
            # tried takes the title's last_tried, so titles take turns), and
            # applied 1 once a pass found the title's profile holding it
            # (0 before; the row limit drops applied titles first).
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_title_languages (
                    media_type TEXT NOT NULL,
                    tmdb_id INTEGER NOT NULL,
                    language TEXT NOT NULL,
                    queued_at INTEGER NOT NULL,
                    last_tried INTEGER NOT NULL DEFAULT 0,
                    applied INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (media_type, tmdb_id, language)
                )
                """
            )
            # Subtitle fetch attempts: one row per movie or episode (kind
            # "movie" or "episode", item_id = Radarr movie id or Sonarr
            # episode id) and language. file_id is the file the tries were
            # made against, tries how many searches were started, last_tried
            # the epoch seconds of the latest. Not tied to a user: a row says
            # what was asked of Bazarr for a file, whoever wanted it.
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS subtitle_attempts (
                    kind TEXT NOT NULL,
                    item_id INTEGER NOT NULL,
                    language TEXT NOT NULL,
                    file_id INTEGER NOT NULL DEFAULT 0,
                    tries INTEGER NOT NULL DEFAULT 0,
                    last_tried INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (kind, item_id, language)
                )
                """
            )
            # A subtitle search started for a Ticket (a Subtitle fix): one
            # row each, polled until the language appears or timeout_at.
            # status is 'pending', then 'complete', 'timeout' or 'failed'.
            # event_id is the autofix_events row it logged (its outcome and
            # refund are written there). Rows are Fix history like pending_autofixes:
            # an Unlink leaves them, the prune deletes finished ones.
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_subtitle_searches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    item_kind TEXT NOT NULL,
                    item_id INTEGER NOT NULL,
                    language TEXT NOT NULL,
                    language_name TEXT NOT NULL DEFAULT '',
                    baseline INTEGER NOT NULL DEFAULT 0,
                    label TEXT NOT NULL DEFAULT '',
                    ticket_id INTEGER NOT NULL,
                    ticket_url TEXT NOT NULL DEFAULT '',
                    started_at TEXT NOT NULL DEFAULT (datetime('now')),
                    timeout_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    event_id INTEGER,
                    message_id INTEGER,
                    reply_markup TEXT NOT NULL DEFAULT '',
                    file_marker TEXT NOT NULL DEFAULT '',
                    fix_kind TEXT NOT NULL DEFAULT 'subtitle search',
                    baseline_marker TEXT NOT NULL DEFAULT ''
                )
                """
            )
            c.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_watch_media
                ON request_watches(media_type, tmdb_id)
                """
            )
            # Failed Requests waiting for an automatic retry in Seerr: one
            # row per Seerr request id. tries = retries already made;
            # next_try_at is UTC text so it sorts and compares as text.
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS failed_retries (
                    request_id INTEGER PRIMARY KEY,
                    tmdb_id INTEGER NOT NULL DEFAULT 0,
                    media_type TEXT NOT NULL DEFAULT '',
                    requester_chat_id INTEGER,
                    requester_seerr_id INTEGER,
                    tries INTEGER NOT NULL DEFAULT 0,
                    next_try_at TEXT NOT NULL,
                    told INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            # Shares (and pending Invites) that expire: one row per Plex
            # share id. The reminder flags and the last attempt, error and
            # Admin alert let the expiry job send each reminder once, retry a
            # failed removal and tell the Admin at most once a day.
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS share_expiries (
                    share_id INTEGER PRIMARY KEY,
                    email TEXT NOT NULL DEFAULT '',
                    username TEXT NOT NULL DEFAULT '',
                    expires_at TEXT NOT NULL,
                    admin_reminded INTEGER NOT NULL DEFAULT 0,
                    holder_reminded INTEGER NOT NULL DEFAULT 0,
                    last_attempt_at TEXT,
                    last_error TEXT,
                    last_alerted_at TEXT
                )
                """
            )
            # One row per Ticket Usher filed (from the report flow), for the
            # follow-up job. A Ticket filed before this table existed has no
            # row and is never followed up. CREATE IF NOT EXISTS runs on every
            # start, so an existing database gets it too.
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS ticket_followups (
                    ticket_id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    chat_id INTEGER NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    filed_at TEXT NOT NULL,
                    autofix_ran INTEGER NOT NULL DEFAULT 0,
                    pending_id INTEGER,
                    answered INTEGER NOT NULL DEFAULT 0,
                    closed INTEGER NOT NULL DEFAULT 0,
                    asked_at TEXT,
                    admin_delay_at TEXT,
                    admin_close_at TEXT,
                    auto_closed_at TEXT
                )
                """
            )
            # Schema 11: a row for a Ticket the report flow filed on the
            # Specials (season 0). A season 0 Ticket with no episode is the Specials or a whole show, so
            # this row, or the Specials mark in the Ticket's Seerr message,
            # tells a Specials Ticket from a whole show. The poller mark is
            # when the table first existed: an unmarked season 0 Ticket with no episode made
            # before it cannot be told apart.
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS specials_tickets (
                    ticket_id INTEGER PRIMARY KEY,
                    filed_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            c.execute(
                "INSERT OR IGNORE INTO poller_marks (key, value) "
                "VALUES (?, datetime('now'))", (SPECIALS_SINCE_MARK,))
            # NOTE: idx_pending_status is created in _migrate_schema, after
            # column reconciliation -- an old-shape table may not have the
            # status column yet when this runs.

    # Bump when any table's expected shape changes, and add the reconciling
    # entries to _EXPECTED_COLUMNS below. Version 1 = the stamped 0.12.0
    # schema; 0 = any pre-stamp database (CREATE TABLE IF NOT
    # EXISTS never reconciles an existing old-shape table, and a missing
    # column is a permanent poller kill).
    SCHEMA_VERSION = 11

    # Full expected column sets, table -> (column, ADD COLUMN ddl). ALTER
    # TABLE ADD COLUMN needs a default for NOT NULL adds, so nullable/
    # defaulted forms are used -- fine for reconciliation, since rows that
    # predate a column have no better value anyway.
    _EXPECTED_COLUMNS: dict[str, list[tuple[str, str]]] = {
        "stuck_downloads": [
            # The Request Progress card a Stuck download belongs to (0 when
            # it belongs to a Fix row, or in a table made before this column).
            ("card_id", "ALTER TABLE stuck_downloads ADD COLUMN card_id INTEGER NOT NULL DEFAULT 0"),
        ],
        "request_watches": [
            # JSON list of the requested season numbers (TV cards); NULL
            # when unknown (movies, and cards made before this column).
            ("seasons", "ALTER TABLE request_watches ADD COLUMN seasons TEXT"),
            # JSON list of the download ids the card's Stuck line is about;
            # NULL when none is remembered (for example the line is not
            # showing, or it was painted before this column).
            ("stuck_ids", "ALTER TABLE request_watches ADD COLUMN stuck_ids TEXT"),
        ],
        "user_mapping": [
            ("plex_token_enc", "ALTER TABLE user_mapping ADD COLUMN plex_token_enc TEXT"),
            ("plex_uuid",      "ALTER TABLE user_mapping ADD COLUMN plex_uuid TEXT"),
            ("plex_username",  "ALTER TABLE user_mapping ADD COLUMN plex_username TEXT"),
            ("plex_account_id", "ALTER TABLE user_mapping ADD COLUMN plex_account_id INTEGER"),
        ],
        "autofix_events": [
            ("season",  "ALTER TABLE autofix_events ADD COLUMN season INTEGER"),
            ("episode", "ALTER TABLE autofix_events ADD COLUMN episode INTEGER"),
            # Schema 4: what Fix ran ('auto-fix', 'redownload',
            # 'mark failed'; older rows read as auto-fix), how it ended
            # ('pending', 'complete', 'repeat', 'timeout', 'failed'), whether
            # the Reporter got the use back, and the pending fix row it ties
            # to. A database already stamped 4 gets them here too, since the
            # reconcile adds any missing column.
            ("kind",     "ALTER TABLE autofix_events ADD COLUMN kind TEXT NOT NULL DEFAULT 'auto-fix'"),
            ("outcome",  "ALTER TABLE autofix_events ADD COLUMN outcome TEXT NOT NULL DEFAULT 'pending'"),
            ("refunded", "ALTER TABLE autofix_events ADD COLUMN refunded INTEGER NOT NULL DEFAULT 0"),
            ("pending_id", "ALTER TABLE autofix_events ADD COLUMN pending_id INTEGER"),
        ],
        "user_prefs": [
            # The Digest and Coming soon frequency ticks. A row made before
            # them reads as Weekly only, as a new user does.
            *[(name, f"ALTER TABLE user_prefs ADD COLUMN {name} "
                     f"INTEGER NOT NULL DEFAULT {PREF_DEFAULTS[name]}")
              for name in (*DIGEST_TICKS.values(),
                           *COMING_SOON_TICKS.values())],
            # How many titles one message lists (a row made before it reads
            # as the default).
            ("title_cap", "ALTER TABLE user_prefs ADD COLUMN title_cap "
                          f"INTEGER NOT NULL DEFAULT {TITLE_CAP_DEFAULT}"),
        ],
        "pending_title_languages": [
            # When the title was last tried (0 for never): the least
            # recently tried title is tried first.
            ("last_tried", "ALTER TABLE pending_title_languages ADD COLUMN last_tried INTEGER NOT NULL DEFAULT 0"),
            # 1 once the title's profile was found holding the language (a
            # row made before it reads as 0, not yet applied).
            ("applied", "ALTER TABLE pending_title_languages ADD COLUMN applied INTEGER NOT NULL DEFAULT 0"),
        ],
        "pending_autofixes": [
            ("radarr_movie_id",      "ALTER TABLE pending_autofixes ADD COLUMN radarr_movie_id INTEGER"),
            ("sonarr_series_id",     "ALTER TABLE pending_autofixes ADD COLUMN sonarr_series_id INTEGER"),
            ("sonarr_episode_id",    "ALTER TABLE pending_autofixes ADD COLUMN sonarr_episode_id INTEGER"),
            ("sonarr_season",        "ALTER TABLE pending_autofixes ADD COLUMN sonarr_season INTEGER"),
            ("expected_episode_ids", "ALTER TABLE pending_autofixes ADD COLUMN expected_episode_ids TEXT NOT NULL DEFAULT '[]'"),
            ("issue_url",            "ALTER TABLE pending_autofixes ADD COLUMN issue_url TEXT NOT NULL DEFAULT ''"),
            ("status",               "ALTER TABLE pending_autofixes ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'"),
            ("message_id",           "ALTER TABLE pending_autofixes ADD COLUMN message_id INTEGER"),
            ("last_progress",        "ALTER TABLE pending_autofixes ADD COLUMN last_progress TEXT NOT NULL DEFAULT ''"),
            ("bumped",               "ALTER TABLE pending_autofixes ADD COLUMN bumped INTEGER NOT NULL DEFAULT 0"),
            ("reply_markup",         "ALTER TABLE pending_autofixes ADD COLUMN reply_markup TEXT NOT NULL DEFAULT ''"),
            ("action_name",          "ALTER TABLE pending_autofixes ADD COLUMN action_name TEXT NOT NULL DEFAULT ''"),
            # Schema 4: the release the Fix deleted, as ReleaseFingerprint
            # JSON ('' = unknown, which is what every older row reads as).
            ("before_fingerprint",   "ALTER TABLE pending_autofixes ADD COLUMN before_fingerprint TEXT NOT NULL DEFAULT ''"),
            ("auto_blocklisted",     "ALTER TABLE pending_autofixes ADD COLUMN auto_blocklisted INTEGER NOT NULL DEFAULT 0"),
            # Schema 5: the Plex wait. Old rows read as 0 / '' (no wait).
            ("plex_wait",            "ALTER TABLE pending_autofixes ADD COLUMN plex_wait INTEGER NOT NULL DEFAULT 0"),
            ("plex_rating_key",      "ALTER TABLE pending_autofixes ADD COLUMN plex_rating_key TEXT NOT NULL DEFAULT ''"),
            ("plex_section",         "ALTER TABLE pending_autofixes ADD COLUMN plex_section TEXT NOT NULL DEFAULT ''"),
            ("plex_folder",          "ALTER TABLE pending_autofixes ADD COLUMN plex_folder TEXT NOT NULL DEFAULT ''"),
            ("plex_scan_asked",      "ALTER TABLE pending_autofixes ADD COLUMN plex_scan_asked INTEGER NOT NULL DEFAULT 0"),
            ("plex_file_since",      "ALTER TABLE pending_autofixes ADD COLUMN plex_file_since TEXT NOT NULL DEFAULT ''"),
            # The Ticket's Issue type and the Reporter's Telegram id, for the
            # language check on a finished Fix. Old rows read as 0 / NULL (no
            # check).
            ("issue_type",           "ALTER TABLE pending_autofixes ADD COLUMN issue_type INTEGER NOT NULL DEFAULT 0"),
            ("reporter_telegram_id", "ALTER TABLE pending_autofixes ADD COLUMN reporter_telegram_id INTEGER"),
            # Schema 11: the title's Plex guids and a show's TVDb id, to find
            # it again under a new rating key. Old rows read as [] / NULL
            # (found by TMDb id only).
            ("plex_guids",           "ALTER TABLE pending_autofixes ADD COLUMN plex_guids TEXT NOT NULL DEFAULT '[]'"),
            ("seerr_tvdb_id",        "ALTER TABLE pending_autofixes ADD COLUMN seerr_tvdb_id INTEGER"),
        ],
        "failed_retries": [
            # 1 once the webhook handled the final failure (its messages go
            # out as the switches allow); a row made before this column reads as not told.
            ("told", "ALTER TABLE failed_retries ADD COLUMN told INTEGER NOT NULL DEFAULT 0"),
        ],
        "availability_pinged": [
            # 1 when an episode DM made the row (consume_subscription), 0
            # when a "Now available" DM did. A row made before this column
            # is a "Now available" one.
            ("by_episode", "ALTER TABLE availability_pinged ADD COLUMN by_episode INTEGER NOT NULL DEFAULT 0"),
        ],
        "new_content": [
            # Schema 10: imported_at, the row's import time. A row made
            # before this column reads as NULL (its added_at stands in).
            ("imported_at", "ALTER TABLE new_content ADD COLUMN imported_at TEXT"),
        ],
        "broadcasts": [
            # A row made before this column is a typed Broadcast, so one that
            # was mid-send at the upgrade resumes unchanged.
            ("kind", "ALTER TABLE broadcasts ADD COLUMN kind TEXT NOT NULL DEFAULT 'broadcast'"),
        ],
    }

    def _migrate_schema(self) -> None:
        """Reconcile every table to the current shape, then stamp
        PRAGMA user_version so future migrations can branch on it."""
        with self._conn() as c:
            for table, expected in self._EXPECTED_COLUMNS.items():
                cols = {r[1] for r in c.execute(f"PRAGMA table_info({table})").fetchall()}
                if not cols:
                    continue  # table missing entirely; _init_schema creates it
                for col, ddl in expected:
                    if col not in cols:
                        logger.info("Schema migration: adding %s.%s", table, col)
                        c.execute(ddl)
            # Index depends on the status column, which may only just have
            # been added by the reconciliation above.
            c.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pending_status
                ON pending_autofixes(status)
                """
            )
            version = c.execute("PRAGMA user_version").fetchone()[0]
            if version < self.SCHEMA_VERSION:
                c.execute(f"PRAGMA user_version = {self.SCHEMA_VERSION}")

    # Token decryption helper

    def _decrypt_field(self, raw: Optional[str]) -> tuple[Optional[str], bool]:
        """Return (decrypted_or_None, decrypt_failed)."""
        if not raw:
            return None, False
        try:
            return self.crypto.decrypt(raw), False
        except InvalidToken:
            logger.warning("Couldn't decrypt Plex token (key rotated or row corrupted)")
            return None, True

    # Link CRUD

    async def link_with_plex(
        self,
        *,
        telegram_id: int,
        seerr_id: int,
        seerr_display: str,
        plex_token: str,
        plex_uuid: str,
        plex_username: str,
        plex_account_id: Optional[int] = None,
    ) -> None:
        """Store a Link, or replace one on a re-link. An empty plex_uuid or
        plex_username (plex.tv could not be asked) keeps the stored one, so
        a failed lookup does not erase the username a Share removal
        unlinks by. plex_account_id is replaced even by None: the new token
        may be another account's."""
        enc = self.crypto.encrypt(plex_token)

        def _do():
            with self._conn() as c:
                c.execute(
                    """
                    INSERT INTO user_mapping
                        (telegram_id, seerr_id, seerr_display, plex_token_enc, plex_uuid, plex_username,
                         plex_account_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(telegram_id) DO UPDATE SET
                        seerr_id = excluded.seerr_id,
                        seerr_display = excluded.seerr_display,
                        plex_token_enc = excluded.plex_token_enc,
                        plex_uuid = COALESCE(NULLIF(excluded.plex_uuid, ''),
                                             plex_uuid),
                        plex_username = COALESCE(
                            NULLIF(excluded.plex_username, ''), plex_username),
                        plex_account_id = excluded.plex_account_id,
                        linked_at = datetime('now')
                    """,
                    (telegram_id, seerr_id, seerr_display, enc, plex_uuid, plex_username,
                     plex_account_id),
                )

        await self._run(_do)

    async def set_plex_account_id(self, telegram_id: int, plex_token: str,
                                  account_id: int) -> bool:
        """Save the account id read with `plex_token`, unless the Link's
        token was replaced since; returns whether it was saved."""
        def _do() -> bool:
            with self._conn() as c:
                row = c.execute(
                    "SELECT plex_token_enc FROM user_mapping "
                    "WHERE telegram_id = ?", (telegram_id,)).fetchone()
                if not row or self._decrypt_field(row[0])[0] != plex_token:
                    return False
                cur = c.execute(
                    "UPDATE user_mapping SET plex_account_id = ? "
                    "WHERE telegram_id = ? AND plex_token_enc = ?",
                    (account_id, telegram_id, row[0]))
                return cur.rowcount > 0

        return await self._run(_do)

    async def saved_plex_account_ids(self, *, except_telegram_id: int) -> set:
        """The Plex account ids saved on every other Link."""
        def _do() -> set:
            with self._conn() as c:
                return {r[0] for r in c.execute(
                    "SELECT plex_account_id FROM user_mapping "
                    "WHERE plex_account_id IS NOT NULL AND telegram_id != ?",
                    (except_telegram_id,))}

        return await self._run(_do)

    async def find_by_seerr_id(self, seerr_id: int) -> Optional[Link]:
        """Lookup by Seerr user id. The robust join key for webhook events
        whose requester was resolved via the Seerr API (display names are
        user-editable in Seerr; the numeric id is not). Newest link wins,
        same as find_by_plex_username."""
        if not seerr_id:
            return None

        def _do() -> Optional[tuple]:
            with self._conn() as c:
                return c.execute(
                    """
                    SELECT telegram_id, seerr_id, seerr_display,
                           plex_token_enc, plex_uuid, plex_username, plex_account_id
                    FROM user_mapping
                    WHERE seerr_id = ?
                    ORDER BY linked_at DESC, rowid DESC
                    LIMIT 1
                    """,
                    (seerr_id,),
                ).fetchone()

        row = await self._run(_do)
        if row is None:
            return None
        token, failed = self._decrypt_field(row[3])
        return Link(
            telegram_id=row[0],
            seerr_id=row[1],
            seerr_display=row[2],
            plex_token=token,
            plex_uuid=row[4],
            plex_username=row[5],
            plex_token_decrypt_failed=failed,
            plex_account_id=row[6],
        )

    async def find_by_plex_username(self, plex_username: str) -> Optional[Link]:
        """Lookup by Plex username (case-insensitive). Maps Seerr webhook
        payloads (which carry reportedBy_username) back to a linked TG user.
        Nothing stops two Telegram accounts from linking the same Plex
        account; ordering on linked_at (refreshed on every re-link) makes
        the newest link win instead of whichever row SQLite returns first.
        telegram_id is the rowid, so ordering on rowid alone would pick the
        largest Telegram id.
        """
        if not plex_username:
            return None

        def _do() -> Optional[tuple]:
            with self._conn() as c:
                return c.execute(
                    """
                    SELECT telegram_id, seerr_id, seerr_display,
                           plex_token_enc, plex_uuid, plex_username, plex_account_id
                    FROM user_mapping
                    WHERE LOWER(plex_username) = LOWER(?)
                    ORDER BY linked_at DESC, rowid DESC
                    LIMIT 1
                    """,
                    (plex_username,),
                ).fetchone()

        row = await self._run(_do)
        if row is None:
            return None
        token, failed = self._decrypt_field(row[3])
        return Link(
            telegram_id=row[0],
            seerr_id=row[1],
            seerr_display=row[2],
            plex_token=token,
            plex_uuid=row[4],
            plex_username=row[5],
            plex_token_decrypt_failed=failed,
            plex_account_id=row[6],
        )

    # Request Progress cards
    # One row per /request Progress card (the message sent after the
    # confirmation) that edits itself through the download.
    # status: waiting (pending approval) -> grabbing -> gone
    # (finalized rows are deleted, not kept).

    async def add_progress_card(self, *, chat_id: int, message_id: int,
                                user_id: int, media_type: str, tmdb_id: int,
                                label: str, is4k: bool,
                                status: str, timeout_hours: int,
                                seasons: Optional[list] = None) -> int:
        def _do() -> int:
            with self._conn() as c:
                cur = c.execute(
                    """
                    INSERT INTO request_watches (
                        chat_id, message_id, user_id, media_type, tmdb_id,
                        label, is4k, status, timeout_at, seasons
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now', ?), ?)
                    """,
                    (chat_id, message_id, user_id, media_type, tmdb_id,
                     label, 1 if is4k else 0, status,
                     f"+{timeout_hours} hours",
                     json.dumps(sorted(seasons)) if seasons else None),
                )
                return cur.lastrowid

        return await self._run(_do)

    @staticmethod
    def _card_row(keys: tuple, row: tuple) -> dict:
        card = dict(zip(keys, row))
        raw = card["seasons"]
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = None
        card["seasons"] = parsed if isinstance(parsed, list) else None
        try:
            ids = json.loads(card["stuck_ids"]) if card["stuck_ids"] else None
        except ValueError:
            ids = None
        card["stuck_ids"] = ids if isinstance(ids, list) else None
        return card

    async def list_progress_cards(self) -> list[dict]:
        def _do() -> list[tuple]:
            with self._conn() as c:
                return c.execute(
                    """
                    SELECT id, chat_id, message_id, user_id, media_type,
                           tmdb_id, label, is4k, status, arr_id,
                           last_progress, bumped, timeout_at, seasons,
                           stuck_ids
                    FROM request_watches ORDER BY id
                    """
                ).fetchall()

        rows = await self._run(_do)
        keys = ("id", "chat_id", "message_id", "user_id", "media_type",
                "tmdb_id", "label", "is4k", "status", "arr_id",
                "last_progress", "bumped", "timeout_at", "seasons",
                "stuck_ids")
        return [self._card_row(keys, r) for r in rows]

    async def find_progress_cards(self, media_type: str,
                                  tmdb_id: int) -> list[dict]:
        def _do() -> list[tuple]:
            with self._conn() as c:
                return c.execute(
                    """
                    SELECT id, chat_id, message_id, user_id, media_type,
                           tmdb_id, label, is4k, status, arr_id,
                           last_progress, bumped, timeout_at, seasons,
                           stuck_ids
                    FROM request_watches
                    WHERE media_type = ? AND tmdb_id = ?
                    """,
                    (media_type, tmdb_id),
                ).fetchall()

        rows = await self._run(_do)
        keys = ("id", "chat_id", "message_id", "user_id", "media_type",
                "tmdb_id", "label", "is4k", "status", "arr_id",
                "last_progress", "bumped", "timeout_at", "seasons",
                "stuck_ids")
        return [self._card_row(keys, r) for r in rows]

    async def update_progress_card(self, card_id: int, **fields) -> bool:
        """Update whitelisted columns on one Progress card row. Returns True when
        the row still existed -- the poller uses this to skip painting
        progress over a card the webhook just finalized and deleted."""
        allowed = {"status", "arr_id", "last_progress", "bumped", "stuck_ids"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        if "stuck_ids" in updates and updates["stuck_ids"] is not None:
            updates["stuck_ids"] = json.dumps(sorted(updates["stuck_ids"]))
        if not updates:
            return False

        def _do() -> bool:
            with self._conn() as c:
                sets = ", ".join(f"{k} = ?" for k in updates)
                cur = c.execute(
                    f"UPDATE request_watches SET {sets} WHERE id = ?",
                    (*updates.values(), card_id))
                return cur.rowcount > 0

        return await self._run(_do)

    async def restart_progress_card_timeout(self, card_id: int,
                                            hours: int) -> None:
        """Start a card's download timeout now. Called when a waiting card
        flips to grabbing: its timeout_at was set at creation, and a Request
        approved a day later would otherwise time out on the next poll."""

        def _do() -> None:
            with self._conn() as c:
                c.execute(
                    "UPDATE request_watches SET timeout_at = datetime('now', ?) "
                    "WHERE id = ?", (f"+{int(hours)} hours", card_id))

        await self._run(_do)

    async def delete_progress_card(self, card_id: int) -> None:
        def _do():
            with self._conn() as c:
                c.execute("DELETE FROM request_watches WHERE id = ?",
                          (card_id,))

        await self._run(_do)

    # Availability subscriptions
    # Strictly per-user: a user only ever sees and manages their own rows,
    # and nothing renders who else (or how many others) subscribed to a title.

    async def add_subscription(self, telegram_id: int, media_type: str,
                               tmdb_id: int, title: str) -> bool:
        """Subscribe a user to a title's availability. Returns False when
        the subscription already existed (idempotent re-tap)."""

        def _do() -> bool:
            with self._conn() as c:
                cur = c.execute(
                    """
                    INSERT OR IGNORE INTO availability_subs
                        (telegram_id, media_type, tmdb_id, title)
                    VALUES (?, ?, ?, ?)
                    """,
                    (telegram_id, media_type, tmdb_id, title),
                )
                return cur.rowcount > 0

        return await self._run(_do)

    async def set_subscription_label(self, telegram_id: int, media_type: str,
                                     tmdb_id: int, title: str) -> None:
        """Replace a subscription's display label (set after the add, once
        the title lookup comes back)."""

        def _do() -> None:
            with self._conn() as c:
                c.execute(
                    """
                    UPDATE availability_subs SET title = ?
                    WHERE telegram_id = ? AND media_type = ? AND tmdb_id = ?
                    """,
                    (title, telegram_id, media_type, tmdb_id),
                )

        await self._run(_do)

    async def remove_subscription(self, subscription_id: int, telegram_id: int) -> bool:
        """Delete one subscription -- only the owner's (the telegram_id
        predicate makes a forged subdel callback a no-op)."""

        def _do() -> bool:
            with self._conn() as c:
                cur = c.execute(
                    "DELETE FROM availability_subs WHERE id = ? AND telegram_id = ?",
                    (subscription_id, telegram_id),
                )
                return cur.rowcount > 0

        return await self._run(_do)

    async def list_subscriptions(self, telegram_id: int) -> list[tuple]:
        """A user's own subscriptions: [(id, media_type, tmdb_id, title)]."""

        def _do() -> list[tuple]:
            with self._conn() as c:
                return c.execute(
                    """
                    SELECT id, media_type, tmdb_id, title
                    FROM availability_subs WHERE telegram_id = ?
                    ORDER BY id
                    """,
                    (telegram_id,),
                ).fetchall()

        return await self._run(_do)

    async def has_subscription(self, telegram_id: int, media_type: str,
                               tmdb_id: int) -> bool:
        """Whether the user has an availability subscription for the title."""

        def _do() -> bool:
            with self._conn() as c:
                return c.execute(
                    "SELECT 1 FROM availability_subs WHERE telegram_id = ? "
                    "AND media_type = ? AND tmdb_id = ?",
                    (telegram_id, media_type, tmdb_id)).fetchone() is not None

        return await self._run(_do)

    async def remove_subscription_for_title(self, telegram_id: int,
                                            media_type: str,
                                            tmdb_id: int) -> bool:
        """Delete the user's availability subscription for a title, found by
        the title instead of the row id (the Unsubscribe button on a card)."""

        def _do() -> bool:
            with self._conn() as c:
                cur = c.execute(
                    "DELETE FROM availability_subs WHERE telegram_id = ? "
                    "AND media_type = ? AND tmdb_id = ?",
                    (telegram_id, media_type, tmdb_id))
                return cur.rowcount > 0

        return await self._run(_do)

    async def pop_subscribers(self, media_type: str, tmdb_id: int,
                              admin_id: Optional[int] = None) -> list[int]:
        """Telegram ids subscribed to a title who currently have a Link (or
        are the Admin, who may have none), deleting their rows in the same
        transaction (one-shot semantics: re-adds, auto-fix replacements, and
        per-episode rescans can re-fire MEDIA_AVAILABLE, and a consumed
        subscription must not fire twice) and recording each as pinged in
        availability_pinged. An unlinked person's rows are kept, unsent, so
        a re-link brings them back."""

        def _do() -> list[int]:
            with self._conn() as c:
                rows = c.execute(
                    """
                    SELECT DISTINCT telegram_id FROM availability_subs
                    WHERE media_type = ? AND tmdb_id = ?
                      AND (telegram_id IN (SELECT telegram_id FROM user_mapping)
                           OR telegram_id = ?)
                    """,
                    (media_type, tmdb_id, admin_id),
                ).fetchall()
                c.executemany(
                    "INSERT INTO availability_pinged "
                    "(telegram_id, media_type, tmdb_id) VALUES (?, ?, ?) "
                    "ON CONFLICT (telegram_id, media_type, tmdb_id) DO UPDATE "
                    "SET pinged_at = datetime('now'), by_episode = 0",
                    [(r[0], media_type, tmdb_id) for r in rows],
                )
                c.executemany(
                    "DELETE FROM availability_subs "
                    "WHERE media_type = ? AND tmdb_id = ? AND telegram_id = ?",
                    [(media_type, tmdb_id, r[0]) for r in rows],
                )
                return [r[0] for r in rows]

        return await self._run(_do)

    async def consume_subscription(self, telegram_id: int, media_type: str,
                                   tmdb_id: int) -> bool:
        """Like pop_subscribers for one person, without its Link check: delete
        their availability row for the title and, when they have no
        availability_pinged row yet, add one marked as made by an episode DM
        (an existing one is left as it is), in one transaction. False when
        they had no row (nothing is recorded then)."""

        def _do() -> bool:
            with self._conn() as c:
                cur = c.execute(
                    "DELETE FROM availability_subs WHERE telegram_id = ? "
                    "AND media_type = ? AND tmdb_id = ?",
                    (telegram_id, media_type, tmdb_id))
                if cur.rowcount <= 0:
                    return False
                c.execute(
                    "INSERT OR IGNORE INTO availability_pinged "
                    "(telegram_id, media_type, tmdb_id, by_episode) "
                    "VALUES (?, ?, ?, 1)",
                    (telegram_id, media_type, tmdb_id))
                return True

        return await self._run(_do)

    async def list_availability_pinged(self, media_type: str,
                                       tmdb_id: int) -> dict[int, str]:
        """{telegram_id: pinged_at} of the people whose 'Now available' DM for
        the title went out (UTC 'YYYY-MM-DD HH:MM:SS'); a row an episode DM
        consumed is not one."""

        def _do() -> dict[int, str]:
            with self._conn() as c:
                return {r[0]: r[1] for r in c.execute(
                    "SELECT telegram_id, pinged_at FROM availability_pinged "
                    "WHERE media_type = ? AND tmdb_id = ? AND by_episode = 0",
                    (media_type, tmdb_id)).fetchall()}

        return await self._run(_do)

    async def list_new_content_times(self, ids: list[int]) -> dict[int, str]:
        """{id: added_at} for new_content rows (UTC 'YYYY-MM-DD HH:MM:SS')."""

        def _do() -> dict[int, str]:
            with self._conn() as c:
                return {i: v for i in ids for (v,) in c.execute(
                    "SELECT added_at FROM new_content WHERE id = ?",
                    (i,)).fetchall()}

        return await self._run(_do)

    # Follows

    async def add_follow(self, telegram_id: int, tmdb_id: int, tvdb_id: int,
                         title: str, auto: bool = False) -> bool:
        """Follow a show. True when the Follow is newly active (a new row,
        or a removed one switched back on); False when already active."""
        def _do() -> bool:
            with self._conn() as c:
                cur = c.execute(
                    """
                    INSERT OR IGNORE INTO follows
                        (telegram_id, tmdb_id, tvdb_id, title, auto)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (telegram_id, tmdb_id, tvdb_id or 0, title, int(auto)))
                if cur.rowcount > 0:
                    return True
                cur = c.execute(
                    """
                    UPDATE follows SET removed = 0, auto = ?
                    WHERE telegram_id = ? AND tmdb_id = ? AND removed = 1
                    """,
                    (int(auto), telegram_id, tmdb_id))
                return cur.rowcount > 0
        return await self._run(_do)

    async def set_follow_info(self, telegram_id: int, tmdb_id: int,
                              tvdb_id: int, title: str) -> None:
        """Fill in a Follow's title and TVDb id once the lookup comes back."""
        def _do() -> None:
            with self._conn() as c:
                c.execute(
                    """
                    UPDATE follows SET title = ?, tvdb_id = ?
                    WHERE telegram_id = ? AND tmdb_id = ?
                    """,
                    (title, tvdb_id or 0, telegram_id, tmdb_id))
        await self._run(_do)

    async def remove_follow(self, telegram_id: int, tmdb_id: int) -> bool:
        """Unfollow: sets the removed flag. False when there was no active
        Follow."""
        def _do() -> bool:
            with self._conn() as c:
                cur = c.execute(
                    """
                    UPDATE follows SET removed = 1
                    WHERE telegram_id = ? AND tmdb_id = ? AND removed = 0
                    """,
                    (telegram_id, tmdb_id))
                return cur.rowcount > 0
        return await self._run(_do)

    async def remove_follow_by_id(self, follow_id: int,
                                  telegram_id: int) -> bool:
        """Unfollow by row id, only the owner's (a forged id is a no-op)."""
        def _do() -> bool:
            with self._conn() as c:
                cur = c.execute(
                    """
                    UPDATE follows SET removed = 1
                    WHERE id = ? AND telegram_id = ? AND removed = 0
                    """,
                    (follow_id, telegram_id))
                return cur.rowcount > 0
        return await self._run(_do)

    async def has_follow_row(self, telegram_id: int, tmdb_id: int) -> bool:
        """Whether the user has any Follow row for the show, active or
        removed (an automatic follow must not bring a removed one back)."""
        def _do() -> bool:
            with self._conn() as c:
                return c.execute(
                    "SELECT 1 FROM follows WHERE telegram_id = ? "
                    "AND tmdb_id = ?", (telegram_id, tmdb_id)
                ).fetchone() is not None
        return await self._run(_do)

    async def is_following(self, telegram_id: int, tmdb_id: int) -> bool:
        def _do() -> bool:
            with self._conn() as c:
                return c.execute(
                    """
                    SELECT 1 FROM follows
                    WHERE telegram_id = ? AND tmdb_id = ? AND removed = 0
                    """,
                    (telegram_id, tmdb_id)).fetchone() is not None
        return await self._run(_do)

    async def list_follows(self, telegram_id: int) -> list[tuple]:
        """A user's active Follows: [(id, tmdb_id, title)]."""
        def _do() -> list[tuple]:
            with self._conn() as c:
                return c.execute(
                    """
                    SELECT id, tmdb_id, title FROM follows
                    WHERE telegram_id = ? AND removed = 0 ORDER BY id
                    """,
                    (telegram_id,)).fetchall()
        return await self._run(_do)

    async def list_follow_ids(self, telegram_id: int) -> list[tuple]:
        """A user's active Follows as [(tmdb_id, tvdb_id)]."""
        def _do() -> list[tuple]:
            with self._conn() as c:
                return c.execute(
                    """
                    SELECT tmdb_id, tvdb_id FROM follows
                    WHERE telegram_id = ? AND removed = 0
                    """,
                    (telegram_id,)).fetchall()
        return await self._run(_do)

    async def list_followers(self, tmdb_id: int,
                             admin_id: Optional[int] = None) -> list[int]:
        """Telegram ids with an active Follow on a show who currently have a
        Link (or are the Admin, who may have none). An unlinked person's
        Follows stay stored, so a re-link brings them back."""
        def _do() -> list[int]:
            with self._conn() as c:
                return [r[0] for r in c.execute(
                    """
                    SELECT telegram_id FROM follows
                    WHERE tmdb_id = ? AND removed = 0
                      AND (telegram_id IN (SELECT telegram_id FROM user_mapping)
                           OR telegram_id = ?)
                    ORDER BY id
                    """,
                    (tmdb_id, admin_id)).fetchall()]
        return await self._run(_do)

    # Failed-Request auto-retry

    async def upsert_failed_retry(
        self, request_id: int, tmdb_id: int, media_type: str,
        requester_chat_id: Optional[int], requester_seerr_id: Optional[int],
        first_try_at: str,
    ) -> str:
        """Add a failed Request, or refresh the details of one already
        waiting (its tries and next try are kept, so a failure caused by a
        retry never restarts the schedule). Returns the row's next try."""
        def _do() -> str:
            with self._conn() as c:
                c.execute(
                    """
                    INSERT INTO failed_retries
                        (request_id, tmdb_id, media_type, requester_chat_id,
                         requester_seerr_id, next_try_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(request_id) DO UPDATE SET
                        tmdb_id = excluded.tmdb_id,
                        media_type = excluded.media_type,
                        requester_chat_id = excluded.requester_chat_id,
                        requester_seerr_id = excluded.requester_seerr_id
                    """,
                    (request_id, tmdb_id or 0, media_type or "",
                     requester_chat_id, requester_seerr_id, first_try_at))
                return c.execute(
                    "SELECT next_try_at FROM failed_retries WHERE request_id = ?",
                    (request_id,)).fetchone()[0]
        return await self._run(_do)

    async def get_failed_retry(self, request_id: int) -> Optional[FailedRetry]:
        def _do() -> Optional[tuple]:
            with self._conn() as c:
                return c.execute(
                    """
                    SELECT request_id, tmdb_id, media_type, requester_chat_id,
                           requester_seerr_id, tries, next_try_at, told
                    FROM failed_retries WHERE request_id = ?
                    """,
                    (request_id,)).fetchone()
        row = await self._run(_do)
        return FailedRetry(*row[:-1], bool(row[-1])) if row else None

    async def mark_failed_retry_told(self, request_id: int) -> None:
        """Record that the webhook handled the final failure; the job then
        ends the row without a word."""
        def _do() -> None:
            with self._conn() as c:
                c.execute("UPDATE failed_retries SET told = 1 "
                          "WHERE request_id = ?", (request_id,))
        await self._run(_do)

    async def list_due_failed_retries(self, now: str) -> list[FailedRetry]:
        def _do() -> list[tuple]:
            with self._conn() as c:
                return c.execute(
                    """
                    SELECT request_id, tmdb_id, media_type, requester_chat_id,
                           requester_seerr_id, tries, next_try_at, told
                    FROM failed_retries WHERE next_try_at <= ?
                    ORDER BY next_try_at, request_id
                    """,
                    (now,)).fetchall()
        return [FailedRetry(*r[:-1], bool(r[-1]))
                for r in await self._run(_do)]

    async def schedule_failed_retry(self, request_id: int, tries: int,
                                    next_try_at: str) -> None:
        """Record a retry made: its new tries count and the next try."""
        def _do() -> None:
            with self._conn() as c:
                c.execute(
                    """
                    UPDATE failed_retries SET tries = ?, next_try_at = ?
                    WHERE request_id = ?
                    """,
                    (tries, next_try_at, request_id))
        await self._run(_do)

    async def delete_failed_retry(self, request_id: int) -> bool:
        def _do() -> bool:
            with self._conn() as c:
                return c.execute(
                    "DELETE FROM failed_retries WHERE request_id = ?",
                    (request_id,)).rowcount > 0
        return await self._run(_do)

    # Share expiries

    async def set_share_expiry(self, share_id: int, email: str, username: str,
                               expires_at: str) -> None:
        """Give a Share an Expiry, or move an existing one: the reminders
        are re-armed and the last attempt, error and alert are forgotten."""
        def _do() -> None:
            with self._conn() as c:
                c.execute(
                    """
                    INSERT INTO share_expiries
                        (share_id, email, username, expires_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(share_id) DO UPDATE SET
                        email = excluded.email,
                        username = excluded.username,
                        expires_at = excluded.expires_at,
                        admin_reminded = 0, holder_reminded = 0,
                        last_attempt_at = NULL, last_error = NULL,
                        last_alerted_at = NULL
                    """,
                    (share_id, email or "", username or "", expires_at))
        await self._run(_do)

    async def extend_share_expiry(self, share_id: int, expected: str,
                                  expires_at: str) -> bool:
        """Move an Expiry to `expires_at` only while it is still on
        `expected` (the stored date, or its digits alone), re-arming the
        reminders as set_share_expiry does. False when it has moved or is
        gone, so a double tap extends once."""
        digits = "".join(ch for ch in expected if ch.isdigit())

        def _do() -> bool:
            with self._conn() as c:
                return c.execute(
                    """
                    UPDATE share_expiries SET expires_at = ?,
                        admin_reminded = 0, holder_reminded = 0,
                        last_attempt_at = NULL, last_error = NULL,
                        last_alerted_at = NULL
                    WHERE share_id = ? AND
                        REPLACE(REPLACE(REPLACE(expires_at, '-', ''), ' ', ''),
                                ':', '') = ?
                    """,
                    (expires_at, share_id, digits)).rowcount > 0
        return await self._run(_do)

    async def fill_share_expiry_username(self, share_id: int,
                                         username: str) -> bool:
        """Store the Plex username a Share's listing now reports, only while
        the row has none (an Invite stored before it was accepted). Never
        replaces one already stored. True when the row changed."""
        def _do() -> bool:
            with self._conn() as c:
                return c.execute(
                    "UPDATE share_expiries SET username = ? "
                    "WHERE share_id = ? AND username = ''",
                    (username, share_id)).rowcount > 0
        return await self._run(_do)

    _SHARE_EXPIRY_COLS = (
        "share_id, email, username, expires_at, admin_reminded, "
        "holder_reminded, last_attempt_at, last_error, last_alerted_at")

    @staticmethod
    def _share_expiry_from_row(r) -> ShareExpiry:
        return ShareExpiry(r[0], r[1], r[2], r[3], bool(r[4]), bool(r[5]),
                           r[6], r[7], r[8])

    async def get_share_expiry(self, share_id: int) -> Optional[ShareExpiry]:
        def _do():
            with self._conn() as c:
                return c.execute(
                    f"SELECT {self._SHARE_EXPIRY_COLS} FROM share_expiries "
                    "WHERE share_id = ?", (share_id,)).fetchone()
        row = await self._run(_do)
        return None if row is None else self._share_expiry_from_row(row)

    async def list_share_expiries(self) -> list[ShareExpiry]:
        """Every Expiry, soonest first."""
        def _do() -> list[tuple]:
            with self._conn() as c:
                return c.execute(
                    f"SELECT {self._SHARE_EXPIRY_COLS} FROM share_expiries "
                    "ORDER BY expires_at, share_id").fetchall()
        return [self._share_expiry_from_row(r) for r in await self._run(_do)]

    async def mark_share_expiry_reminded(self, share_id: int, *,
                                         admin: bool = False,
                                         holder: bool = False) -> None:
        """Record that the Admin and/or the holder got their reminder."""
        def _do() -> None:
            with self._conn() as c:
                if admin:
                    c.execute("UPDATE share_expiries SET admin_reminded = 1 "
                              "WHERE share_id = ?", (share_id,))
                if holder:
                    c.execute("UPDATE share_expiries SET holder_reminded = 1 "
                              "WHERE share_id = ?", (share_id,))
        await self._run(_do)

    async def record_share_removal_failure(self, share_id: int, at: str,
                                           error: str, alerted: bool) -> None:
        """A removal attempt failed at `at` (UTC text). The row stays;
        `alerted` also stamps the Admin alert time."""
        def _do() -> None:
            with self._conn() as c:
                c.execute(
                    "UPDATE share_expiries SET last_attempt_at = ?, "
                    "last_error = ?, last_alerted_at = CASE WHEN ? THEN ? "
                    "ELSE last_alerted_at END WHERE share_id = ?",
                    (at, error, 1 if alerted else 0, at, share_id))
        await self._run(_do)

    async def clear_share_expiry(self, share_id: int) -> bool:
        def _do() -> bool:
            with self._conn() as c:
                return c.execute(
                    "DELETE FROM share_expiries WHERE share_id = ?",
                    (share_id,)).rowcount > 0
        return await self._run(_do)

    # Ticket follow-ups

    _FOLLOWUP_COLS = ("ticket_id, user_id, chat_id, label, filed_at, "
                      "autofix_ran, pending_id, answered, closed, asked_at, "
                      "admin_delay_at, admin_close_at, auto_closed_at")

    @staticmethod
    def _followup_from_row(r) -> TicketFollowup:
        return TicketFollowup(r[0], r[1], r[2], r[3], r[4], bool(r[5]), r[6],
                              bool(r[7]), bool(r[8]), r[9], r[10], r[11],
                              r[12])

    async def add_ticket_followup(self, *, ticket_id: int, user_id: int,
                                  chat_id: int, label: str, filed_at: str,
                                  autofix_ran: bool = False,
                                  pending_id: Optional[int] = None) -> None:
        """Record a Ticket the report flow just filed. A second write for the
        same Ticket is ignored."""
        def _do() -> None:
            with self._conn() as c:
                c.execute(
                    """
                    INSERT OR IGNORE INTO ticket_followups
                        (ticket_id, user_id, chat_id, label, filed_at,
                         autofix_ran, pending_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (ticket_id, user_id, chat_id, label or "", filed_at,
                     1 if autofix_ran else 0, pending_id))
        await self._run(_do)

    async def add_specials_ticket(self, ticket_id: int) -> None:
        """Record a Ticket the report flow filed on the Specials. A second
        write for the same Ticket is ignored."""
        def _do() -> None:
            with self._conn() as c:
                c.execute("INSERT OR IGNORE INTO specials_tickets (ticket_id) "
                          "VALUES (?)", (ticket_id,))
        await self._run(_do)

    async def is_specials_ticket(self, ticket_id: int) -> bool:
        def _do() -> bool:
            with self._conn() as c:
                return c.execute(
                    "SELECT 1 FROM specials_tickets WHERE ticket_id = ?",
                    (ticket_id,)).fetchone() is not None
        return await self._run(_do)

    async def specials_known_since(self) -> Optional[str]:
        """When Usher began recording Specials Tickets (a stored UTC time),
        or None when the mark is missing."""
        def _do() -> Optional[str]:
            with self._conn() as c:
                return self._read_mark(c, SPECIALS_SINCE_MARK)
        return await self._run(_do)

    async def get_ticket_followup(self, ticket_id: int
                                  ) -> Optional[TicketFollowup]:
        def _do():
            with self._conn() as c:
                return c.execute(
                    f"SELECT {self._FOLLOWUP_COLS} FROM ticket_followups "
                    "WHERE ticket_id = ?", (ticket_id,)).fetchone()
        row = await self._run(_do)
        return None if row is None else self._followup_from_row(row)

    async def list_open_ticket_followups(self) -> list[TicketFollowup]:
        """Rows not yet closed, oldest first."""
        def _do() -> list[tuple]:
            with self._conn() as c:
                return c.execute(
                    f"SELECT {self._FOLLOWUP_COLS} FROM ticket_followups "
                    "WHERE closed = 0 ORDER BY filed_at, ticket_id"
                ).fetchall()
        return [self._followup_from_row(r) for r in await self._run(_do)]

    async def mark_ticket_followup_closed(self, ticket_id: int) -> None:
        """The Ticket is closed (by any route): no step fires for it again."""
        def _do() -> None:
            with self._conn() as c:
                c.execute("UPDATE ticket_followups SET closed = 1 "
                          "WHERE ticket_id = ?", (ticket_id,))
        await self._run(_do)

    async def mark_ticket_followup_answered(self, ticket_id: int) -> None:
        """The Reporter answered (the completion message or a follow-up)."""
        def _do() -> None:
            with self._conn() as c:
                c.execute("UPDATE ticket_followups SET answered = 1 "
                          "WHERE ticket_id = ?", (ticket_id,))
        await self._run(_do)

    async def clear_ticket_followup_answered(self, ticket_id: int) -> None:
        """Take the Reporter's answered mark back (a cancelled comment prompt)."""
        def _do() -> None:
            with self._conn() as c:
                c.execute("UPDATE ticket_followups SET answered = 0 "
                          "WHERE ticket_id = ?", (ticket_id,))
        await self._run(_do)

    async def reopen_ticket_followup(self, ticket_id: int) -> None:
        """The Ticket was reopened in Seerr: clear the closed flag so the job
        walks it again. Steps already sent stay sent."""
        def _do() -> None:
            with self._conn() as c:
                c.execute("UPDATE ticket_followups SET closed = 0 "
                          "WHERE ticket_id = ?", (ticket_id,))
        await self._run(_do)

    async def release_ticket_followup_step(self, ticket_id: int,
                                           step: str) -> None:
        """Clear a step's sent time so the next run tries it again (for a
        step whose action failed, such as the close)."""
        col = _FOLLOWUP_STEP_COLS[step]

        def _do() -> None:
            with self._conn() as c:
                c.execute(f"UPDATE ticket_followups SET {col} = NULL "
                          "WHERE ticket_id = ?", (ticket_id,))
        await self._run(_do)

    async def claim_ticket_followup_step(self, ticket_id: int, step: str,
                                         at: str) -> bool:
        """Stamp a step's sent time if it has none; True when this call set
        it. Callers claim before sending, so a failed send is not retried."""
        col = _FOLLOWUP_STEP_COLS[step]

        def _do() -> bool:
            with self._conn() as c:
                return c.execute(
                    f"UPDATE ticket_followups SET {col} = ? "
                    f"WHERE ticket_id = ? AND {col} IS NULL",
                    (at, ticket_id)).rowcount > 0
        return await self._run(_do)

    # New-content poller

    async def get_poller_mark(self, key: str) -> Optional[str]:
        def _do() -> Optional[str]:
            with self._conn() as c:
                return self._read_mark(c, key)
        return await self._run(_do)

    async def set_poller_mark(self, key: str, value: str) -> None:
        def _do() -> None:
            with self._conn() as c:
                self._write_mark(c, key, value)
        await self._run(_do)

    async def add_new_content(self, source_key: str, media_type: str,
                              tmdb_id: int, title: str,
                              season: Optional[int] = None,
                              episode: Optional[int] = None,
                              tvdb_id: int = 0,
                              added_at: Optional[str] = None,
                              imported_at: Optional[str] = None) -> bool:
        """Record one import. `imported_at` (UTC 'YYYY-MM-DD HH:MM:SS') is
        the import time the caller passes, None when not known. False when
        this source record was already recorded, or the same movie or episode
        already has a row (from either source), so an upgrade import never
        pings twice."""
        def _do() -> bool:
            with self._conn() as c:
                if media_type == "episode" and c.execute(
                        """
                        SELECT 1 FROM new_content WHERE media_type = 'episode'
                        AND tmdb_id = ? AND season = ? AND episode = ?
                        """,
                        (tmdb_id, season, episode)).fetchone():
                    return False
                if media_type == "movie" and c.execute(
                        "SELECT 1 FROM new_content WHERE media_type = 'movie' "
                        "AND tmdb_id = ?", (tmdb_id,)).fetchone():
                    return False
                cur = c.execute(
                    """
                    INSERT OR IGNORE INTO new_content
                        (source_key, media_type, tmdb_id, tvdb_id, title,
                         season, episode, added_at, imported_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, COALESCE(?, datetime('now')),
                            ?)
                    """,
                    (source_key, media_type, tmdb_id, tvdb_id or 0, title,
                     season, episode, added_at, imported_at))
                return cur.rowcount > 0
        return await self._run(_do)

    async def list_unpinged_episodes(self) -> list[tuple]:
        """Episode rows whose Follow pings are not handled yet:
        [(id, tmdb_id, title, season, episode)] oldest first."""
        def _do() -> list[tuple]:
            with self._conn() as c:
                return c.execute(
                    """
                    SELECT id, tmdb_id, title, season, episode FROM new_content
                    WHERE media_type = 'episode' AND pinged = 0 ORDER BY id
                    """).fetchall()
        return await self._run(_do)

    async def list_new_content_between(self, start: str, end: str) -> list[tuple]:
        """New-content rows added in [start, end) (UTC 'YYYY-MM-DD HH:MM:SS'):
        [(media_type, tmdb_id, title, season, episode, tvdb_id)] oldest
        first; tvdb_id is 0 when the import did not carry one."""
        def _do() -> list[tuple]:
            with self._conn() as c:
                return c.execute(
                    """
                    SELECT media_type, tmdb_id, title, season, episode, tvdb_id
                    FROM new_content WHERE added_at >= ? AND added_at < ?
                    ORDER BY id
                    """, (start, end)).fetchall()
        return await self._run(_do)

    async def first_episode_times(self, tmdb_id: int
                                  ) -> Optional[FirstEpisodeTimes]:
        """The earliest added_at and earliest import time of the show's
        episode rows still in new_content, or None when it has none. A row
        with no imported_at counts its added_at."""
        def _do() -> Optional[FirstEpisodeTimes]:
            with self._conn() as c:
                row = c.execute(
                    "SELECT MIN(added_at), "
                    "MIN(COALESCE(imported_at, added_at)) FROM new_content "
                    "WHERE media_type = 'episode' AND tmdb_id = ?",
                    (tmdb_id,)).fetchone()
            return FirstEpisodeTimes(row[0], row[1]) if row and row[0] else None
        return await self._run(_do)

    # The Digest and Coming soon frequency ticks, by slot name.
    _DIGEST_TICKS = DIGEST_TICKS
    _COMING_SOON_TICKS = COMING_SOON_TICKS
    _PREF_NAMES = tuple(PREF_DEFAULTS)

    async def get_prefs(self, telegram_id: int) -> dict:
        """{'auto_follow', the three 'digest_' ticks and the three
        'coming_soon_' ticks} as bools; the defaults (Weekly only for each,
        auto_follow on) when no row."""
        def _do() -> dict:
            with self._conn() as c:
                row = c.execute(
                    f"SELECT {', '.join(self._PREF_NAMES)} FROM user_prefs "
                    "WHERE telegram_id = ?", (telegram_id,)).fetchone()
            if row is None:
                row = tuple(PREF_DEFAULTS.values())
            return dict(zip(self._PREF_NAMES, map(bool, row)))
        return await self._run(_do)

    async def set_pref(self, telegram_id: int, name: str, value: bool) -> None:
        if name not in self._PREF_NAMES:
            raise ValueError(f"unknown preference: {name}")
        def _do() -> None:
            with self._conn() as c:
                c.execute(
                    "INSERT OR IGNORE INTO user_prefs (telegram_id) VALUES (?)",
                    (telegram_id,))
                c.execute(f"UPDATE user_prefs SET {name} = ? "
                          "WHERE telegram_id = ?", (int(bool(value)), telegram_id))
        await self._run(_do)

    async def get_title_cap(self, telegram_id: int) -> int:
        """How many titles one Digest or Coming soon message lists for the
        user: 5, 10 or 20, and 10 when they never chose (or no row)."""
        def _do() -> int:
            with self._conn() as c:
                row = c.execute("SELECT title_cap FROM user_prefs "
                                "WHERE telegram_id = ?",
                                (telegram_id,)).fetchone()
            return row[0] if row and row[0] in TITLE_CAPS else TITLE_CAP_DEFAULT
        return await self._run(_do)

    async def set_title_cap(self, telegram_id: int, cap: int) -> None:
        if cap not in TITLE_CAPS:
            raise ValueError(f"unknown title cap: {cap}")
        def _do() -> None:
            with self._conn() as c:
                c.execute(
                    "INSERT OR IGNORE INTO user_prefs (telegram_id) VALUES (?)",
                    (telegram_id,))
                c.execute("UPDATE user_prefs SET title_cap = ? "
                          "WHERE telegram_id = ?", (cap, telegram_id))
        await self._run(_do)

    async def intro_seen(self, telegram_id: int, feature: str) -> bool:
        """Whether the user was already shown `feature`'s intro."""
        def _do() -> bool:
            with self._conn() as c:
                return c.execute(
                    "SELECT 1 FROM intro_seen WHERE telegram_id = ? "
                    "AND feature = ?",
                    (telegram_id, feature)).fetchone() is not None
        return await self._run(_do)

    async def mark_intro_seen(self, telegram_id: int, feature: str) -> None:
        """Record that the user was shown `feature`'s intro."""
        def _do() -> None:
            with self._conn() as c:
                c.execute("INSERT OR IGNORE INTO intro_seen "
                          "(telegram_id, feature) VALUES (?, ?)",
                          (telegram_id, feature))
        await self._run(_do)

    async def list_subscribed_titles(self, telegram_id: int) -> set[tuple]:
        """The titles the user Subscribes to, as {(media_type, tmdb_id)} with
        media_type "movie" or "tv": their availability rows, the titles
        whose Subscription already pinged them on arrival, and their active
        Follows (a show)."""
        def _do() -> set[tuple]:
            with self._conn() as c:
                subs = c.execute(
                    "SELECT media_type, tmdb_id FROM availability_subs "
                    "WHERE telegram_id = ?", (telegram_id,)).fetchall()
                pinged = c.execute(
                    "SELECT media_type, tmdb_id FROM availability_pinged "
                    "WHERE telegram_id = ?", (telegram_id,)).fetchall()
                follows = c.execute(
                    "SELECT tmdb_id FROM follows "
                    "WHERE telegram_id = ? AND removed = 0",
                    (telegram_id,)).fetchall()
            return ({(t, i) for t, i in subs}
                    | {(t, i) for t, i in pinged}
                    | {("tv", i) for (i,) in follows})
        return await self._run(_do)

    async def list_digest_users(self, slot: str) -> list[int]:
        """Telegram ids of Linked users who ticked the Digest's `slot`
        ("daily", "weekly" or "monthly"); Linked means a Plex sign-in is held
        that decrypts to a non-empty token. A Linked user with no saved row
        has the default ticks (Weekly)."""
        return await self._list_tick_users(self._DIGEST_TICKS[slot])

    async def list_coming_soon_users(self, slot: str) -> list[int]:
        """The same for Coming soon's own ticks, apart from the Digest's."""
        return await self._list_tick_users(self._COMING_SOON_TICKS[slot])

    async def _list_tick_users(self, column: str) -> list[int]:
        default = PREF_DEFAULTS[column]
        def _do() -> list[tuple]:
            with self._conn() as c:
                return c.execute(
                    f"""
                    SELECT m.telegram_id, m.plex_token_enc FROM user_mapping m
                    LEFT JOIN user_prefs p ON p.telegram_id = m.telegram_id
                    WHERE COALESCE(p.{column}, {default}) = 1
                      AND m.plex_token_enc IS NOT NULL
                    ORDER BY m.telegram_id
                    """).fetchall()
        return [tid for tid, raw in await self._run(_do)
                if self._decrypt_field(raw)[0]]

    async def mark_pinged(self, ids: list[int]) -> None:
        def _do() -> None:
            with self._conn() as c:
                c.executemany("UPDATE new_content SET pinged = 1 WHERE id = ?",
                              [(i,) for i in ids])
        await self._run(_do)

    async def list_subtitle_languages(self, telegram_id: int) -> list[str]:
        """The user's chosen Subtitle languages (Bazarr code2), in the order
        they were chosen."""
        def _do() -> list[str]:
            with self._conn() as c:
                return [r[0] for r in c.execute(
                    "SELECT code2 FROM subtitle_languages "
                    "WHERE telegram_id = ? ORDER BY rowid",
                    (telegram_id,)).fetchall()]
        return await self._run(_do)

    async def add_subtitle_language(self, telegram_id: int, code2: str) -> bool:
        """True when the language was newly chosen."""
        def _do() -> bool:
            with self._conn() as c:
                # Only while the user still has a mapping row, in one
                # statement, so an Unlink in between cannot leave an
                # orphan row.
                return c.execute(
                    "INSERT OR IGNORE INTO subtitle_languages "
                    "(telegram_id, code2) SELECT ?, ? WHERE EXISTS "
                    "(SELECT 1 FROM user_mapping WHERE telegram_id = ?)",
                    (telegram_id, code2, telegram_id)).rowcount > 0
        return await self._run(_do)

    async def remove_subtitle_language(self, telegram_id: int,
                                       code2: str) -> bool:
        """True when the user had chosen it."""
        def _do() -> bool:
            with self._conn() as c:
                return c.execute(
                    "DELETE FROM subtitle_languages "
                    "WHERE telegram_id = ? AND code2 = ?",
                    (telegram_id, code2)).rowcount > 0
        return await self._run(_do)

    @staticmethod
    def _effective_subtitle_rows(c, default: str,
                                 telegram_id: Optional[int] = None
                                 ) -> dict[int, list[str]]:
        """{telegram_id: Subtitle languages as Usher uses them} for every
        user with a mapping row (only `telegram_id` when given), the users
        with none left out. A user's languages are their own rows once they
        have tapped a language or None on their Subtitles card or hold any row, else the Admin's
        `default` (none when it is empty). A user who tapped None has an
        explicit empty choice, which the default does not override."""
        one = telegram_id is not None
        args = (telegram_id,) if one else ()
        out: dict[int, list[str]] = {}
        for (tid,) in c.execute(
                "SELECT telegram_id FROM user_mapping"
                + (" WHERE telegram_id = ?" if one else ""), args):
            out[tid] = []
        for tid, code in c.execute(
                "SELECT s.telegram_id, s.code2 FROM subtitle_languages s "
                "JOIN user_mapping m ON m.telegram_id = s.telegram_id"
                + (" WHERE s.telegram_id = ?" if one else "")
                + " ORDER BY s.rowid", args):
            out[tid].append(code)
        touched = {r[0] for r in c.execute(
            "SELECT telegram_id FROM subtitle_choice_made").fetchall()}
        for tid, picks in out.items():
            if not picks and tid not in touched and default:
                out[tid] = [default]
        return {tid: picks for tid, picks in out.items() if picks}

    async def effective_subtitle_languages(self, telegram_id: int,
                                           default: str = "") -> list[str]:
        """One user's Subtitle languages as Usher uses them: their own rows
        once they have tapped a language or None on their Subtitles card or hold any row, else the
        Admin's `default` (none when it is empty). A user who tapped None
        has an explicit empty choice, which the default does not override.
        A user with no mapping row has none."""
        def _do() -> list[str]:
            with self._conn() as c:
                return self._effective_subtitle_rows(
                    c, default, telegram_id).get(telegram_id, [])
        return await self._run(_do)

    async def effective_subtitle_languages_by_user(
            self, default: str = "") -> dict[int, list[str]]:
        """{telegram_id: Subtitle languages} for every Linked user with at
        least one, counted the way effective_subtitle_languages counts."""
        def _do() -> dict[int, list[str]]:
            with self._conn() as c:
                return self._effective_subtitle_rows(c, default)
        return await self._run(_do)

    async def begin_subtitle_choice(self, telegram_id: int,
                                    default: str = "") -> None:
        """Mark the user's Subtitles card as touched: called on any tap on a
        language, whether or not the tap then changes anything (the None
        button marks it through clear_subtitle_choice). For a
        user who had not touched it and holds no row, their picks until now
        were the `default`, so it becomes their own row first and the change
        applies to it. Needs the user's mapping row, like adding a pick."""
        def _do() -> None:
            with self._conn() as c:
                if c.execute("SELECT 1 FROM subtitle_choice_made "
                             "WHERE telegram_id = ?",
                             (telegram_id,)).fetchone():
                    return
                if not c.execute(
                        "SELECT 1 FROM user_mapping WHERE telegram_id = ?",
                        (telegram_id,)).fetchone():
                    return
                if default and not c.execute(
                        "SELECT 1 FROM subtitle_languages "
                        "WHERE telegram_id = ?", (telegram_id,)).fetchone():
                    c.execute("INSERT OR IGNORE INTO subtitle_languages "
                              "(telegram_id, code2) VALUES (?, ?)",
                              (telegram_id, default))
                c.execute("INSERT OR IGNORE INTO subtitle_choice_made "
                          "(telegram_id) VALUES (?)", (telegram_id,))
        await self._run(_do)

    async def clear_subtitle_choice(self, telegram_id: int) -> None:
        """The None button: remove every pick the user has and mark their
        Subtitles card as touched, so the Admin's default no longer applies.
        Needs the user's mapping row, like adding a pick."""
        def _do() -> None:
            with self._conn() as c:
                if not c.execute(
                        "SELECT 1 FROM user_mapping WHERE telegram_id = ?",
                        (telegram_id,)).fetchone():
                    return
                c.execute("DELETE FROM subtitle_languages "
                          "WHERE telegram_id = ?", (telegram_id,))
                c.execute("INSERT OR IGNORE INTO subtitle_choice_made "
                          "(telegram_id) VALUES (?)", (telegram_id,))
        await self._run(_do)

    async def add_title_languages(self, media_type: str, tmdb_id: int,
                                  languages: list[str], now: int,
                                  max_rows: int = 0) -> int:
        """Save languages asked for a title, a lasting record: rows go only
        by the row limit. A repeat Request renews the age of the title's
        rows, and a language already saved keeps its row. A new language
        starts with the title's last_tried, so a title already tried keeps its
        place in the line. With `max_rows`, when more rows than that are
        saved, titles go with all their rows until the rest fit (never the
        title just added to): titles whose languages a pass found applied
        first, then the rest, the oldest first in each group. Only the title
        just added to may be left. Returns how many titles went."""
        def _do() -> int:
            with self._conn() as c:
                if languages:
                    c.execute("UPDATE pending_title_languages "
                              "SET queued_at = ? WHERE media_type = ? "
                              "AND tmdb_id = ?", (now, media_type, tmdb_id))
                c.executemany(
                    "INSERT OR IGNORE INTO pending_title_languages "
                    "(media_type, tmdb_id, language, queued_at, last_tried) "
                    "VALUES (?, ?, ?, ?, COALESCE((SELECT MAX(last_tried) "
                    "FROM pending_title_languages WHERE media_type = ? "
                    "AND tmdb_id = ?), 0))",
                    [(media_type, tmdb_id, lang, now, media_type, tmdb_id)
                     for lang in languages])
                if max_rows <= 0:
                    return 0
                rows = c.execute(
                    "SELECT COUNT(*) FROM pending_title_languages").fetchone()[0]
                dropped = 0
                for mt, tmdb, n in c.execute(
                        "SELECT media_type, tmdb_id, COUNT(*) "
                        "FROM pending_title_languages "
                        "WHERE NOT (media_type = ? AND tmdb_id = ?) "
                        "GROUP BY media_type, tmdb_id "
                        "ORDER BY MIN(applied) DESC, MIN(queued_at), "
                        "MIN(rowid)",
                        (media_type, tmdb_id)).fetchall():
                    if rows <= max_rows:
                        break
                    c.execute("DELETE FROM pending_title_languages "
                              "WHERE media_type = ? AND tmdb_id = ?",
                              (mt, tmdb))
                    rows -= n
                    dropped += 1
                return dropped
        return await self._run(_do)

    async def list_title_languages(self) -> dict[tuple[str, int], set[str]]:
        """{(media_type, tmdb_id): queued languages} for every title with a
        queued language, the least recently tried title first (never tried
        first of all, then oldest queued)."""
        def _do() -> dict:
            out: dict = {}
            with self._conn() as c:
                for mt, tmdb, lang in c.execute(
                        "SELECT media_type, tmdb_id, language "
                        "FROM pending_title_languages "
                        "ORDER BY last_tried, queued_at, rowid").fetchall():
                    out.setdefault((mt, tmdb), set()).add(lang)
            return out
        return await self._run(_do)

    async def mark_title_languages_applied(self, media_type: str,
                                           tmdb_id: int,
                                           applied: bool) -> None:
        """Record whether a pass found the title's profile holding its saved
        languages (they can then go first when the row limit trims)."""
        def _do() -> None:
            with self._conn() as c:
                c.execute(
                    "UPDATE pending_title_languages SET applied = ? "
                    "WHERE media_type = ? AND tmdb_id = ?",
                    (1 if applied else 0, media_type, tmdb_id))
        await self._run(_do)

    async def mark_title_languages_tried(self, media_type: str, tmdb_id: int,
                                         now: int) -> None:
        """Record that a title's queued languages were tried at `now`."""
        def _do() -> None:
            with self._conn() as c:
                c.execute(
                    "UPDATE pending_title_languages SET last_tried = ? "
                    "WHERE media_type = ? AND tmdb_id = ?",
                    (now, media_type, tmdb_id))
        await self._run(_do)

    async def list_chosen_subtitle_languages(self, default: str = "") -> list[str]:
        """Every language any user has, once each, sorted: their picks, and
        the Admin's `default` for each user who has not tapped a language or None on the card."""
        by_user = await self.effective_subtitle_languages_by_user(default)
        return sorted({code for picks in by_user.values() for code in picks})

    async def get_subtitle_attempts(
            self, kind: str, item_ids: list[int]
    ) -> dict[tuple[int, str], tuple[int, int, int]]:
        """{(item_id, language): (file_id, tries, last_tried)} for the given
        movies or episodes."""
        def _do() -> dict:
            out: dict = {}
            with self._conn() as c:
                for i in range(0, len(item_ids), 500):
                    chunk = item_ids[i:i + 500]
                    marks = ",".join("?" * len(chunk))
                    for row in c.execute(
                            "SELECT item_id, language, file_id, tries, "
                            "last_tried FROM subtitle_attempts "
                            f"WHERE kind = ? AND item_id IN ({marks})",
                            (kind, *chunk)).fetchall():
                        out[(row[0], row[1])] = (row[2], row[3], row[4])
            return out
        return await self._run(_do)

    async def record_subtitle_attempt(self, kind: str, item_id: int,
                                      language: str, file_id: int,
                                      now: int) -> None:
        """Count one search started for this file and language. A different
        file id than the row holds starts the count again at 1."""
        def _do() -> None:
            with self._conn() as c:
                c.execute(
                    "INSERT INTO subtitle_attempts "
                    "(kind, item_id, language, file_id, tries, last_tried) "
                    "VALUES (?, ?, ?, ?, 1, ?) "
                    "ON CONFLICT(kind, item_id, language) DO UPDATE SET "
                    "tries = CASE WHEN file_id = excluded.file_id "
                    "THEN tries + 1 ELSE 1 END, "
                    "file_id = excluded.file_id, "
                    "last_tried = excluded.last_tried",
                    (kind, item_id, language, file_id, now))
        await self._run(_do)

    async def clear_subtitle_attempts(self, kind: str, item_id: int,
                                      languages: list[str]) -> None:
        """Delete the attempt rows of one movie or episode for the given
        languages (rows that do not exist are ignored)."""
        def _do() -> None:
            with self._conn() as c:
                c.executemany(
                    "DELETE FROM subtitle_attempts WHERE kind = ? "
                    "AND item_id = ? AND language = ?",
                    [(kind, item_id, lang) for lang in languages])
        await self._run(_do)

    async def prune_subtitle_attempts(self, keep: dict[str, set[int]]) -> int:
        """Delete every attempt row whose (kind, item_id) is not in `keep`
        ({kind: item ids}); returns how many rows went."""
        def _do() -> int:
            with self._conn() as c:
                gone = [(k, i) for k, i in c.execute(
                    "SELECT DISTINCT kind, item_id FROM subtitle_attempts"
                ).fetchall() if i not in keep.get(k, ())]
                if not gone:
                    return 0
                return c.executemany(
                    "DELETE FROM subtitle_attempts WHERE kind = ? "
                    "AND item_id = ?", gone).rowcount
        return await self._run(_do)

    async def list_recent_new_content(self, limit: int) -> list[tuple]:
        """The newest new-content rows, newest first:
        [(media_type, tmdb_id, season, episode)]."""
        def _do() -> list[tuple]:
            with self._conn() as c:
                return c.execute(
                    "SELECT media_type, tmdb_id, season, episode "
                    "FROM new_content ORDER BY id DESC LIMIT ?",
                    (limit,)).fetchall()
        return await self._run(_do)

    @staticmethod
    def _delete_subtitle_rows(c, telegram_ids: list[int]) -> None:
        c.executemany("DELETE FROM subtitle_languages WHERE telegram_id = ?",
                      [(i,) for i in telegram_ids])
        c.executemany("DELETE FROM subtitle_choice_made WHERE telegram_id = ?",
                      [(i,) for i in telegram_ids])

    async def unlink(self, telegram_id: int) -> bool:
        def _do() -> bool:
            with self._conn() as c:
                self._delete_subtitle_rows(c, [telegram_id])
                cur = c.execute(
                    "DELETE FROM user_mapping WHERE telegram_id = ?",
                    (telegram_id,),
                )
                return cur.rowcount > 0

        return await self._run(_do)

    async def unlink_plex_username(self, plex_username: str) -> list[int]:
        """Unlink every Link whose Plex username matches (case-insensitive),
        except the Admin's; returns the telegram ids unlinked."""
        if not plex_username:
            return []

        def _do() -> list[int]:
            with self._conn() as c:
                ids = [r[0] for r in c.execute(
                    "SELECT telegram_id FROM user_mapping "
                    "WHERE LOWER(plex_username) = LOWER(?)",
                    (plex_username,)).fetchall()
                    if r[0] != self.admin_telegram_id]
                c.executemany("DELETE FROM user_mapping WHERE telegram_id = ?",
                              [(i,) for i in ids])
                self._delete_subtitle_rows(c, ids)
                return ids

        return await self._run(_do)

    async def get(self, telegram_id: int) -> Optional[Link]:
        def _do() -> Optional[tuple]:
            with self._conn() as c:
                return c.execute(
                    """
                    SELECT telegram_id, seerr_id, seerr_display,
                           plex_token_enc, plex_uuid, plex_username, plex_account_id
                    FROM user_mapping WHERE telegram_id = ?
                    """,
                    (telegram_id,),
                ).fetchone()

        row = await self._run(_do)
        if row is None:
            return None
        token, failed = self._decrypt_field(row[3])
        return Link(
            telegram_id=row[0],
            seerr_id=row[1],
            seerr_display=row[2],
            plex_token=token,
            plex_uuid=row[4],
            plex_username=row[5],
            plex_token_decrypt_failed=failed,
            plex_account_id=row[6],
        )

    async def count_decrypt_failures(self) -> int:
        """Count user_mapping rows whose plex_token_enc is non-empty but
        won't decrypt with the current encryption key. Called at startup
        so the admin can be alerted if a key rotation orphaned linked users.
        """
        def _do() -> list[Optional[str]]:
            with self._conn() as c:
                return [
                    r[0] for r in c.execute(
                        "SELECT plex_token_enc FROM user_mapping WHERE plex_token_enc IS NOT NULL AND plex_token_enc != ''"
                    ).fetchall()
                ]

        rows = await self._run(_do)
        count = 0
        for raw in rows:
            _, failed = self._decrypt_field(raw)
            if failed:
                count += 1
        return count

    # Auto-fix rate limiting

    async def count_autofix_24h(self, telegram_id: int) -> int:
        def _do() -> int:
            with self._conn() as c:
                row = c.execute(
                    _AUTOFIX_24H_COUNT_SQL, (telegram_id,)).fetchone()
            return row[0] if row else 0

        return await self._run(_do)

    async def log_autofix(
        self,
        telegram_id: int,
        media_type: str,
        tmdb_id: int,
        season: Optional[int] = None,
        episode: Optional[int] = None,
        kind: str = KIND_AUTO_FIX,
        limit: Optional[int] = None,
    ) -> Optional[int]:
        """Record a Fix event; returns its id so the caller can tie it to
        the pending fix row (add_pending_autofix event_id=). kind is
        'auto-fix', 'redownload', 'mark failed', 'subtitle search',
        'subtitle replace' or 'subtitle sync'. With
        limit, the daily count and the insert happen in one write transaction and None comes
        back, with nothing recorded, when the user already has limit uses in
        the last 24 hours: overlapping submits cannot all pass a count taken
        before any of them recorded its use."""
        def _do() -> Optional[int]:
            with self._conn() as c:
                if limit is not None:
                    c.execute("BEGIN IMMEDIATE")
                    row = c.execute(
                        _AUTOFIX_24H_COUNT_SQL, (telegram_id,)).fetchone()
                    if row and row[0] >= limit:
                        return None
                return c.execute(
                    """
                    INSERT INTO autofix_events
                        (telegram_id, media_type, tmdb_id, season, episode, kind)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (telegram_id, media_type, tmdb_id, season, episode, kind),
                ).lastrowid

        return await self._run(_do)

    async def release_autofix(self, event_id: int) -> None:
        """Give back a use that log_autofix reserved for a Fix that then did
        not run. Only a row no pending fix has claimed is removed."""
        def _do() -> None:
            with self._conn() as c:
                c.execute(
                    "DELETE FROM autofix_events WHERE id = ? AND pending_id IS NULL",
                    (event_id,),
                )

        await self._run(_do)

    async def recent_fix_event(
        self,
        media_type: str,
        tmdb_id: int,
        season: Optional[int] = None,
        episode: Optional[int] = None,
        kinds: Optional[tuple] = None,
    ) -> Optional[RecentFixEvent]:
        """The newest Fix event on this item from anyone in the last 30
        days: a movie by tmdb_id; an episode by tmdb_id, season and episode.
        With `kinds`, only events of those kinds count. None when there is
        none."""
        kind_sql = ""
        kind_args: tuple = ()
        if kinds is not None:
            kind_sql = f"AND kind IN ({', '.join('?' * len(kinds))})"
            kind_args = tuple(kinds)

        def _do() -> Optional[RecentFixEvent]:
            with self._conn() as c:
                row = c.execute(
                    """
                    SELECT kind, outcome,
                           CAST((julianday('now') - julianday(occurred_at)) * 86400
                                AS INTEGER)
                    FROM autofix_events
                    WHERE media_type = ? AND tmdb_id = ?
                      AND season IS ? AND episode IS ?
                      AND occurred_at >= datetime('now', ?)
                      """ + kind_sql + """
                    ORDER BY occurred_at DESC, id DESC LIMIT 1
                    """,
                    (media_type, tmdb_id, season, episode,
                     f"-{AUTOFIX_HISTORY_DAYS} days") + kind_args,
                ).fetchone()
            return RecentFixEvent(row[0], row[1], max(0, row[2])) if row else None

        return await self._run(_do)

    async def mark_autofix_repeat(self, pending_id: int, *, refunded: bool) -> None:
        """The Fix tied to this pending row came back as a repeat: outcome
        'repeat', and refunded when the Reporter gets the use back (the
        24-hour count then skips the event)."""
        def _do():
            with self._conn() as c:
                c.execute(
                    "UPDATE autofix_events SET outcome = ?, refunded = ? "
                    "WHERE pending_id = ?",
                    (OUTCOME_REPEAT, 1 if refunded else 0, pending_id),
                )

        await self._run(_do)

    # Pending autofix tracking

    async def add_pending_autofix(
        self,
        *,
        chat_id: int,
        user_id: int,
        media_type: str,
        label: str,
        ticket_id: int,
        ticket_url: str,
        # Single source of truth: no caller passes this, so the
        # const IS the effective timeout, and the DM text derives from the
        # same value instead of lying when it's tuned.
        timeout_hours: int = AUTOFIX_TIMEOUT_HOURS,
        radarr_movie_id: Optional[int] = None,
        sonarr_series_id: Optional[int] = None,
        sonarr_episode_id: Optional[int] = None,
        # sonarr_season: set only by an Admin's whole-season or whole-show
        # Fix (the season, 0 for a whole show or the Specials); the poller then skips the
        # language check. expected_episode_ids: the episodes the deleted
        # file or files held.
        sonarr_season: Optional[int] = None,
        expected_episode_ids: Optional[list[int]] = None,
        message_id: Optional[int] = None,
        action_name: str = "",
        before_fingerprint: Optional[ReleaseFingerprint] = None,
        event_id: Optional[int] = None,
        auto_blocklisted: bool = False,
        plex_wait: bool = False,
        plex_rating_key: str = "",
        plex_section: str = "",
        plex_folder: str = "",
        plex_guids: Optional[list[str]] = None,
        seerr_tvdb_id: Optional[int] = None,
        issue_type: int = 0,
        reporter_telegram_id: Optional[int] = None,
    ) -> int:
        """issue_type and reporter_telegram_id: what the language check on the
        finished Fix needs (see bot/file_languages.py).
        event_id: the autofix_events row this Fix logged; it is tied to
        the new pending row so the poller can record the outcome on it.
        auto_blocklisted: the bot's own Mark Failed after a repeat (the
        blocklist-on-repeat switch); a row so marked never triggers it."""
        fingerprint_json = before_fingerprint.to_json() if before_fingerprint else ""

        def _do() -> int:
            with self._conn() as c:
                cur = c.execute(
                    """
                    INSERT INTO pending_autofixes (
                        chat_id, user_id, media_type,
                        radarr_movie_id, sonarr_series_id, sonarr_episode_id, sonarr_season,
                        expected_episode_ids, label, issue_id, issue_url,
                        message_id, action_name, before_fingerprint, auto_blocklisted,
                        plex_wait, plex_rating_key, plex_section, plex_folder,
                        plex_guids, seerr_tvdb_id, issue_type,
                        reporter_telegram_id, timeout_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now', ?))
                    """,
                    (
                        chat_id, user_id, media_type,
                        radarr_movie_id, sonarr_series_id, sonarr_episode_id, sonarr_season,
                        json.dumps(expected_episode_ids or []), label, ticket_id, ticket_url,
                        message_id, action_name, fingerprint_json,
                        1 if auto_blocklisted else 0,
                        1 if plex_wait else 0, plex_rating_key or "",
                        plex_section or "", plex_folder or "",
                        json.dumps(plex_guids or []), seerr_tvdb_id or None,
                        issue_type, reporter_telegram_id,
                        f"+{timeout_hours} hours",
                    ),
                )
                if event_id is not None:
                    c.execute(
                        "UPDATE autofix_events SET pending_id = ? WHERE id = ?",
                        (cur.lastrowid, event_id),
                    )
                return cur.lastrowid

        return await self._run(_do)

    _PENDING_COLUMNS = """id, chat_id, user_id, media_type, radarr_movie_id,
                           sonarr_series_id, sonarr_episode_id, sonarr_season,
                           expected_episode_ids, label, issue_id, issue_url,
                           started_at, timeout_at, message_id, last_progress,
                           bumped, reply_markup, action_name, before_fingerprint,
                           auto_blocklisted, plex_wait, plex_rating_key,
                           plex_section, plex_folder, plex_scan_asked,
                           plex_file_since, issue_type, reporter_telegram_id,
                           plex_guids, seerr_tvdb_id,
                           (SELECT e.tmdb_id FROM autofix_events e
                            WHERE e.pending_id = pending_autofixes.id
                            ORDER BY e.id LIMIT 1)"""

    @staticmethod
    def _pending_from_row(r) -> PendingAutofix:
        ids = json.loads(r[8] or "[]")
        if not isinstance(ids, list):
            raise ValueError(f"expected_episode_ids is {type(ids).__name__}, not list")
        guids = json.loads(r[29] or "[]")
        if not isinstance(guids, list):
            raise ValueError(f"plex_guids is {type(guids).__name__}, not list")
        return PendingAutofix(
            id=r[0], chat_id=r[1], user_id=r[2], media_type=r[3],
            radarr_movie_id=r[4], sonarr_series_id=r[5],
            sonarr_episode_id=r[6], sonarr_season=r[7],
            expected_episode_ids=ids,
            label=r[9], ticket_id=r[10], ticket_url=r[11],
            started_at=r[12], timeout_at=r[13],
            message_id=r[14], last_progress=r[15] or "",
            bumped=r[16] or 0,
            reply_markup=r[17] or "",
            action_name=r[18] or "",
            before_fingerprint=ReleaseFingerprint.from_json(r[19]),
            auto_blocklisted=r[20] or 0,
            plex_wait=r[21] or 0, plex_rating_key=r[22] or "",
            plex_section=r[23] or "", plex_folder=r[24] or "",
            plex_scan_asked=r[25] or 0, plex_file_since=r[26] or "",
            issue_type=r[27] or 0, reporter_telegram_id=r[28],
            plex_guids=[g for g in guids if isinstance(g, str) and g],
            seerr_tvdb_id=r[30], seerr_tmdb_id=r[31],
        )

    async def list_pending_autofixes(self) -> list[PendingAutofix]:
        def _do() -> list[tuple]:
            with self._conn() as c:
                return c.execute(
                    f"""
                    SELECT {self._PENDING_COLUMNS}
                    FROM pending_autofixes
                    WHERE status = ?
                    ORDER BY id
                    """,
                    (OUTCOME_PENDING,),
                ).fetchall()

        rows = await self._run(_do)
        # One bad item must not kill the batch: a single corrupt row (garbage
        # JSON in expected_episode_ids, wrong types) previously raised here
        # on every poll tick, permanently stopping ALL completion/timeout DMs
        # for everyone. Skip and log the bad row; process the rest.
        out: list[PendingAutofix] = []
        for r in rows:
            try:
                out.append(self._pending_from_row(r))
            except Exception as exc:
                logger.exception("Skipping corrupt pending_autofix row id=%s", r[0], exc_info=exc)
        return out

    async def latest_autofix_for_ticket(self, ticket_id: int) -> Optional[PendingAutofix]:
        """The newest Fix row for a Ticket in any state (the row outlives its
        poll for 7 days), or None when there is none or it is unreadable."""
        def _do():
            with self._conn() as c:
                return c.execute(
                    f"""
                    SELECT {self._PENDING_COLUMNS}
                    FROM pending_autofixes
                    WHERE issue_id = ?
                    ORDER BY id DESC LIMIT 1
                    """, (ticket_id,)).fetchone()

        r = await self._run(_do)
        if r is None:
            return None
        try:
            return self._pending_from_row(r)
        except Exception as exc:
            logger.exception("corrupt pending_autofix row id=%s", r[0], exc_info=exc)
            return None

    async def claim_ticket_escalation(self, ticket_id: int) -> bool:
        """Record that the Reporter asked the Admin about this Ticket.
        True for the first claim, False when it was already made."""
        def _do() -> bool:
            with self._conn() as c:
                return c.execute(
                    "INSERT OR IGNORE INTO ticket_escalations (ticket_id) VALUES (?)",
                    (ticket_id,)).rowcount == 1

        return await self._run(_do)

    async def release_ticket_escalation(self, ticket_id: int) -> None:
        """Undo a claim whose DM never reached the Admin, so a retap can retry."""
        def _do():
            with self._conn() as c:
                c.execute("DELETE FROM ticket_escalations WHERE ticket_id = ?",
                          (ticket_id,))

        await self._run(_do)

    async def set_autofix_message(self, pending_id: int, message_id: int,
                                  reply_markup: str = "") -> None:
        """Attach the message a fix's Progress card lives on,
        with its keyboard as JSON ("" for none) so progress edits keep it."""

        def _do():
            with self._conn() as c:
                c.execute(
                    "UPDATE pending_autofixes SET message_id = ?, "
                    "reply_markup = ? WHERE id = ?",
                    (message_id, reply_markup, pending_id))

        await self._run(_do)

    async def set_autofix_progress(self, pending_id: int,
                                   last_progress: str) -> None:
        """Remember the last rendered progress line (edit dedupe)."""

        def _do():
            with self._conn() as c:
                c.execute(
                    "UPDATE pending_autofixes SET last_progress = ? WHERE id = ?",
                    (last_progress, pending_id))

        await self._run(_do)

    async def set_autofix_expected_episodes(self, pending_id: int,
                                            episode_ids: list[int]) -> None:
        """Persist the tracked sibling episodes after one was dropped, so a
        restart does not poll a vanished episode again."""

        def _do():
            with self._conn() as c:
                c.execute(
                    "UPDATE pending_autofixes SET expected_episode_ids = ? "
                    "WHERE id = ?", (json.dumps(episode_ids), pending_id))

        await self._run(_do)

    async def mark_autofix_bumped(self, pending_id: int) -> None:
        def _do():
            with self._conn() as c:
                c.execute(
                    "UPDATE pending_autofixes SET bumped = 1 WHERE id = ?",
                    (pending_id,))

        await self._run(_do)

    async def mark_autofix_file_landed(self, pending_id: int) -> str:
        """Record when the download system first had every tracked file (kept
        if already set). Returns the stored UTC time."""
        def _do() -> str:
            with self._conn() as c:
                c.execute(
                    "UPDATE pending_autofixes SET plex_file_since = "
                    "datetime('now') WHERE id = ? AND plex_file_since = ''",
                    (pending_id,))
                return c.execute(
                    "SELECT plex_file_since FROM pending_autofixes WHERE id = ?",
                    (pending_id,)).fetchone()[0]

        return await self._run(_do)

    async def mark_autofix_plex_scanned(self, pending_id: int) -> None:
        """Record that Plex was asked to scan for this Fix (once per Fix, kept
        across a restart)."""
        def _do():
            with self._conn() as c:
                c.execute(
                    "UPDATE pending_autofixes SET plex_scan_asked = 1 "
                    "WHERE id = ?", (pending_id,))

        await self._run(_do)

    async def mark_autofix_status(self, pending_id: int, status: str) -> None:
        """status: 'complete', 'timeout', or 'failed'."""
        def _do():
            with self._conn() as c:
                c.execute(
                    "UPDATE pending_autofixes SET status = ? WHERE id = ?",
                    (status, pending_id),
                )
                # The tied event ends the same way (a repeat is recorded
                # after, by mark_autofix_repeat).
                c.execute(
                    "UPDATE autofix_events SET outcome = ? WHERE pending_id = ?",
                    (status, pending_id),
                )

        await self._run(_do)

    # Pending subtitle searches

    _SUBTITLE_SEARCH_COLUMNS = (
        "id, chat_id, user_id, item_kind, item_id, language, language_name, "
        "baseline, label, ticket_id, ticket_url, started_at, timeout_at, "
        "event_id, message_id, reply_markup, file_marker, fix_kind, "
        "baseline_marker")

    async def add_pending_subtitle_search(
            self, *, chat_id: int, user_id: int, item_kind: str, item_id: int,
            language: str, language_name: str, baseline: int, label: str,
            ticket_id: int, ticket_url: str, timeout_minutes: int,
            event_id: Optional[int] = None, file_marker: str = "",
            fix_kind: str = KIND_SUBTITLE_SEARCH,
            baseline_marker: str = "") -> int:
        """Start polling a subtitle fix; returns the row id. event_id is
        the autofix_events row the fix logged, where its outcome and any
        refund are written. fix_kind is the Fix kind it logged."""
        def _do() -> int:
            with self._conn() as c:
                return c.execute(
                    """
                    INSERT INTO pending_subtitle_searches (
                        chat_id, user_id, item_kind, item_id, language,
                        language_name, baseline, label, ticket_id, ticket_url,
                        event_id, file_marker, fix_kind, baseline_marker,
                        timeout_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                              datetime('now', ?))
                    """,
                    (chat_id, user_id, item_kind, item_id, language,
                     language_name, baseline, label, ticket_id, ticket_url,
                     event_id, file_marker, fix_kind, baseline_marker,
                     f"+{int(timeout_minutes)} minutes"),
                ).lastrowid
        return await self._run(_do)

    async def list_pending_subtitle_searches(
            self) -> list[PendingSubtitleSearch]:
        """The searches still being polled, oldest first."""
        def _do() -> list[tuple]:
            with self._conn() as c:
                return c.execute(
                    f"SELECT {self._SUBTITLE_SEARCH_COLUMNS} "
                    "FROM pending_subtitle_searches WHERE status = ? "
                    "ORDER BY id", (OUTCOME_PENDING,)).fetchall()
        return [self._subtitle_search_from_row(r)
                for r in await self._run(_do)]

    @staticmethod
    def _subtitle_search_from_row(r: tuple) -> PendingSubtitleSearch:
        return PendingSubtitleSearch(
            id=r[0], chat_id=r[1], user_id=r[2], item_kind=r[3], item_id=r[4],
            language=r[5], language_name=r[6] or r[5], baseline=r[7] or 0,
            label=r[8] or "", ticket_id=r[9], ticket_url=r[10] or "",
            started_at=r[11], timeout_at=r[12], event_id=r[13],
            message_id=r[14], reply_markup=r[15] or "", file_marker=r[16] or "",
            fix_kind=r[17] or KIND_SUBTITLE_SEARCH,
            baseline_marker=r[18] or "")

    async def latest_subtitle_search_for_ticket(
            self, ticket_id: int) -> Optional[PendingSubtitleSearch]:
        """The newest subtitle fix row filed for this Ticket, whatever its
        status; None when the Ticket never had one or the daily prune has
        since deleted it (finished rows go after 7 days)."""
        def _do() -> Optional[tuple]:
            with self._conn() as c:
                return c.execute(
                    f"SELECT {self._SUBTITLE_SEARCH_COLUMNS} "
                    "FROM pending_subtitle_searches WHERE ticket_id = ? "
                    "ORDER BY id DESC LIMIT 1", (ticket_id,)).fetchone()
        r = await self._run(_do)
        return None if r is None else self._subtitle_search_from_row(r)

    async def set_subtitle_search_message(self, search_id: int,
                                          message_id: int,
                                          reply_markup: str = "") -> None:
        """Attach the message the search's Progress card lives on, with its
        keyboard as JSON ("" for none) so the final edit keeps it."""
        def _do() -> None:
            with self._conn() as c:
                c.execute(
                    "UPDATE pending_subtitle_searches SET message_id = ?, "
                    "reply_markup = ? WHERE id = ?",
                    (message_id, reply_markup, search_id))
        await self._run(_do)

    async def has_pending_subtitle_search(self, item_kind: str, item_id: int,
                                          language: str) -> bool:
        """True when a search for this video and language is still pending."""
        def _do() -> bool:
            with self._conn() as c:
                return c.execute(
                    "SELECT 1 FROM pending_subtitle_searches WHERE "
                    "item_kind = ? AND item_id = ? AND language = ? "
                    "AND status = ? LIMIT 1",
                    (item_kind, item_id, language, OUTCOME_PENDING)
                ).fetchone() is not None
        return await self._run(_do)

    async def finish_subtitle_search(self, search_id: int, status: str, *,
                                     refund: bool = False) -> bool:
        """End a search: status 'complete', 'timeout' or 'failed'. Only a search still
        pending is ended, so of two callers racing, one gets True and the
        other False (it must not notify). The logged Fix event gets the same
        outcome and, with refund, stops counting against the daily limit."""
        def _do() -> bool:
            with self._conn() as c:
                row = c.execute(
                    "SELECT event_id FROM pending_subtitle_searches "
                    "WHERE id = ? AND status = ?",
                    (search_id, OUTCOME_PENDING)).fetchone()
                if row is None:
                    return False
                c.execute(
                    "UPDATE pending_subtitle_searches SET status = ? "
                    "WHERE id = ?", (status, search_id))
                if row[0] is not None:
                    c.execute(
                        "UPDATE autofix_events SET outcome = ?, refunded = ? "
                        "WHERE id = ?", (status, 1 if refund else 0, row[0]))
                return True
        return await self._run(_do)

    # Service alarms

    async def list_alarms(self) -> list[tuple[str, str, bool]]:
        """Every active alarm as (key, text, notified)."""
        def _do():
            with self._conn() as c:
                return [(r[0], r[1], bool(r[2])) for r in c.execute(
                    "SELECT key, text, notified FROM alarm_state ORDER BY started_at, key")]
        return await self._run(_do)

    async def add_alarm(self, key: str, text: str) -> None:
        """Start tracking a problem (not yet notified). A key already
        tracked keeps its start time and notified flag."""
        def _do():
            with self._conn() as c:
                c.execute(
                    "INSERT OR IGNORE INTO alarm_state (key, text) VALUES (?, ?)",
                    (key, text))
        await self._run(_do)

    async def mark_alarm_notified(self, key: str) -> None:
        def _do():
            with self._conn() as c:
                c.execute("UPDATE alarm_state SET notified = 1 WHERE key = ?", (key,))
        await self._run(_do)

    async def delete_alarm(self, key: str) -> None:
        def _do():
            with self._conn() as c:
                c.execute("DELETE FROM alarm_state WHERE key = ?", (key,))
        await self._run(_do)

    # Stuck downloads

    async def list_stuck_downloads(self) -> list["StuckDownload"]:
        def _do():
            with self._conn() as c:
                return c.execute(
                    """SELECT app, download_id, arr_item_id, fix_id, first_seen,
                              stuck_since, admin_msg_id, cleared, label, who,
                              release, card_id
                       FROM stuck_downloads ORDER BY first_seen, app, download_id"""
                ).fetchall()
        return [StuckDownload(
            app=r[0], download_id=r[1], arr_item_id=r[2], fix_id=r[3],
            first_seen=r[4], stuck_since=r[5], admin_msg_id=r[6],
            cleared=bool(r[7]), label=r[8], who=r[9], release=r[10],
            card_id=r[11])
            for r in await self._run(_do)]

    async def add_stuck_download(self, app: str, download_id: str, *,
                                 arr_item_id: int, first_seen: str,
                                 label: str, who: str, release: str,
                                 fix_id: int = 0, card_id: int = 0) -> None:
        """Start the clock on a flagged download. One already tracked keeps
        its first_seen."""
        def _do():
            with self._conn() as c:
                c.execute(
                    """INSERT OR IGNORE INTO stuck_downloads
                       (app, download_id, arr_item_id, fix_id, card_id,
                        first_seen, label, who, release)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (app, download_id, arr_item_id, fix_id, card_id, first_seen,
                     label, who, release))
        await self._run(_do)

    async def set_stuck_since(self, app: str, download_id: str,
                              since: str) -> None:
        def _do():
            with self._conn() as c:
                c.execute("UPDATE stuck_downloads SET stuck_since = ? "
                          "WHERE app = ? AND download_id = ? AND stuck_since = ''",
                          (since, app, download_id))
        await self._run(_do)

    async def set_stuck_admin_msg(self, app: str, download_id: str,
                                  message_id: Optional[int]) -> None:
        def _do():
            with self._conn() as c:
                c.execute("UPDATE stuck_downloads SET admin_msg_id = ? "
                          "WHERE app = ? AND download_id = ?",
                          (message_id, app, download_id))
        await self._run(_do)

    async def set_stuck_owner(self, app: str, download_id: str, fix_id: int,
                              card_id: int, *, label: Optional[str] = None,
                              who: Optional[str] = None) -> None:
        """Hand a row to another watch (a Fix row id or a card id; the other
        is 0) when its owner's watch ended but another still flags it. The
        new holder's label and who replace the old ones when given."""
        def _do():
            with self._conn() as c:
                c.execute("UPDATE stuck_downloads SET fix_id = ?, card_id = ?, "
                          "label = COALESCE(?, label), who = COALESCE(?, who) "
                          "WHERE app = ? AND download_id = ?",
                          (fix_id, card_id, label, who, app, download_id))
        await self._run(_do)

    async def mark_stuck_cleared(self, app: str, download_id: str) -> None:
        def _do():
            with self._conn() as c:
                c.execute("UPDATE stuck_downloads SET cleared = 1 "
                          "WHERE app = ? AND download_id = ?", (app, download_id))
        await self._run(_do)

    async def delete_stuck_download(self, app: str, download_id: str) -> None:
        def _do():
            with self._conn() as c:
                c.execute("DELETE FROM stuck_downloads "
                          "WHERE app = ? AND download_id = ?", (app, download_id))
        await self._run(_do)

    async def set_stuck_first_seen(self, app: str, download_id: str,
                                   first_seen: str) -> None:
        """Replace a stored first-seen time (used to repair an unreadable one)."""
        def _do():
            with self._conn() as c:
                c.execute("UPDATE stuck_downloads SET first_seen = ? "
                          "WHERE app = ? AND download_id = ?",
                          (first_seen, app, download_id))
        await self._run(_do)

    async def claim_stuck_ping(self, app: str, download_id: str, user_id: int,
                               now: str, cutoff: str) -> Optional[str]:
        """Record a ping by `user_id` at `now` ("%Y-%m-%d %H:%M:%S", UTC).
        None when it is recorded; otherwise the time of the earlier ping
        (later than `cutoff`, which is now minus the window) that blocks it.
        Pings at or before `cutoff` no longer count and are dropped."""
        def _do() -> Optional[str]:
            with self._conn() as c:
                c.execute("DELETE FROM stuck_pings WHERE pinged_at <= ?",
                          (cutoff,))
                r = c.execute(
                    "SELECT pinged_at FROM stuck_pings "
                    "WHERE app = ? AND download_id = ? AND user_id = ?",
                    (app, download_id, user_id)).fetchone()
                if r is not None:
                    return r[0]
                c.execute("INSERT INTO stuck_pings (app, download_id, user_id, "
                          "pinged_at) VALUES (?, ?, ?, ?)",
                          (app, download_id, user_id, now))
                return None
        return await self._run(_do)

    async def release_stuck_ping(self, app: str, download_id: str,
                                 user_id: int) -> None:
        """Undo a claim whose DM never reached the Admin, so a retap can retry."""
        def _do():
            with self._conn() as c:
                c.execute("DELETE FROM stuck_pings WHERE app = ? "
                          "AND download_id = ? AND user_id = ?",
                          (app, download_id, user_id))
        await self._run(_do)

    # Access asks

    @staticmethod
    def _ask_from_row(r) -> "AccessAsk":
        return AccessAsk(id=r[0], telegram_id=r[1], telegram_name=r[2],
                         plex_username=r[3], plex_email=r[4], status=r[5],
                         admin_message_id=r[6])

    _ASK_COLS = ("id, telegram_id, telegram_name, plex_username, plex_email, "
                 "status, admin_message_id")

    async def create_access_ask(self, telegram_id: int, telegram_name: str,
                                plex_username: str, plex_email: str
                                ) -> tuple[Optional[int], str]:
        """Store a new open ask. Returns (id, "") or (None, reason) with
        reason "open" (this person already has an open ask), "ignored"
        (ignored within ACCESS_ASK_IGNORE_DAYS) or "full" (ACCESS_ASK_MAX_OPEN
        asks are open). An approved or long-ago ignored ask is replaced."""
        def _do() -> tuple[Optional[int], str]:
            with self._conn() as c:
                row = c.execute(
                    "SELECT status, decided_at > datetime('now', ?) "
                    "FROM access_asks WHERE telegram_id = ?",
                    (f"-{ACCESS_ASK_IGNORE_DAYS} days", telegram_id)).fetchone()
                if row is not None:
                    if row[0] == "open":
                        return None, "open"
                    if row[0] == "ignored" and row[1]:
                        return None, "ignored"
                open_count = c.execute(
                    "SELECT COUNT(*) FROM access_asks WHERE status = 'open'"
                ).fetchone()[0]
                if open_count >= ACCESS_ASK_MAX_OPEN:
                    return None, "full"
                c.execute("DELETE FROM access_asks WHERE telegram_id = ?",
                          (telegram_id,))
                cur = c.execute(
                    "INSERT INTO access_asks (telegram_id, telegram_name, "
                    "plex_username, plex_email) VALUES (?, ?, ?, ?)",
                    (telegram_id, telegram_name, plex_username, plex_email))
                return cur.lastrowid, ""
        return await self._run(_do)

    async def get_access_ask(self, ask_id: int) -> Optional["AccessAsk"]:
        def _do():
            with self._conn() as c:
                return c.execute(
                    f"SELECT {self._ASK_COLS} FROM access_asks WHERE id = ?",
                    (ask_id,)).fetchone()
        row = await self._run(_do)
        return None if row is None else self._ask_from_row(row)

    async def get_access_ask_for(self, telegram_id: int
                                 ) -> Optional["AccessAsk"]:
        """This person's Access ask, in any status."""
        def _do():
            with self._conn() as c:
                return c.execute(
                    f"SELECT {self._ASK_COLS} FROM access_asks "
                    "WHERE telegram_id = ?", (telegram_id,)).fetchone()
        row = await self._run(_do)
        return None if row is None else self._ask_from_row(row)

    async def set_access_ask_message(self, ask_id: int, message_id: int) -> None:
        def _do():
            with self._conn() as c:
                c.execute("UPDATE access_asks SET admin_message_id = ? "
                          "WHERE id = ?", (message_id, ask_id))
        await self._run(_do)

    async def decide_access_ask(self, ask_id: int, status: str) -> bool:
        """Move an OPEN ask to `status` (approved or ignored). False when it
        was no longer open, so a second tap does nothing."""
        def _do() -> bool:
            with self._conn() as c:
                return c.execute(
                    "UPDATE access_asks SET status = ?, "
                    "decided_at = datetime('now') "
                    "WHERE id = ? AND status = 'open'",
                    (status, ask_id)).rowcount > 0
        return await self._run(_do)

    async def delete_access_ask(self, ask_id: int) -> None:
        def _do():
            with self._conn() as c:
                c.execute("DELETE FROM access_asks WHERE id = ?", (ask_id,))
        await self._run(_do)

    # Admin Broadcasts

    async def list_linked_ids(self) -> list[int]:
        """Telegram ids of every Linked user (a row in user_mapping)."""
        def _do() -> list[int]:
            with self._conn() as c:
                return [r[0] for r in c.execute(
                    "SELECT telegram_id FROM user_mapping "
                    "ORDER BY telegram_id").fetchall()]
        return await self._run(_do)

    async def list_linked_users(self) -> list[tuple[int, int, str]]:
        """(telegram_id, seerr_id, seerr_display) of every Linked user, by
        name. No Plex token is read or decrypted."""
        def _do() -> list[tuple[int, int, str]]:
            with self._conn() as c:
                return [(r[0], r[1], r[2] or "") for r in c.execute(
                    "SELECT telegram_id, seerr_id, seerr_display "
                    "FROM user_mapping "
                    "ORDER BY seerr_display COLLATE NOCASE, telegram_id"
                ).fetchall()]
        return await self._run(_do)

    async def create_broadcast(self, text: str, chat_id: int,
                               message_id: Optional[int],
                               recipient_ids: list[int],
                               kind: str = BROADCAST_KIND) -> int:
        """Store a broadcast and its recipients (all pending) in one
        transaction. Returns its id."""
        def _do() -> int:
            with self._conn() as c:
                return self._insert_broadcast(
                    c, text, chat_id, message_id, recipient_ids, kind)
        return await self._run(_do)

    @staticmethod
    def _insert_broadcast(c, text, chat_id, message_id, recipient_ids,
                          kind) -> int:
        bid = c.execute(
            "INSERT INTO broadcasts (text, chat_id, message_id, kind) "
            "VALUES (?, ?, ?, ?)",
            (text, chat_id, message_id, kind)).lastrowid
        c.executemany(
            "INSERT OR IGNORE INTO broadcast_recipients "
            "(broadcast_id, telegram_id) VALUES (?, ?)",
            [(bid, tid) for tid in recipient_ids])
        return bid

    async def create_whats_new_broadcast(
            self, mark_key: str, expected: Optional[str], version: str,
            text: str, chat_id: int, message_id: Optional[int],
            recipient_ids: list[int]) -> Optional[int]:
        """Create a What's new broadcast and set poller mark `mark_key` to
        `version` in one write transaction, only if the mark still holds
        `expected` (None = no row). Returns the broadcast id, or None with
        nothing written when the mark changed since it was read: the loser
        of two concurrent taps. A kill leaves both or neither."""
        def _do() -> Optional[int]:
            with self._conn() as c:
                c.execute("BEGIN IMMEDIATE")
                if self._read_mark(c, mark_key) != expected:
                    return None
                bid = self._insert_broadcast(
                    c, text, chat_id, message_id, recipient_ids,
                    WHATS_NEW_KIND)
                self._write_mark(c, mark_key, version)
                return bid
        return await self._run(_do)

    async def compare_and_set_poller_mark(
            self, key: str, expected: Optional[str], value: str) -> bool:
        """Set poller mark `key` to `value` only if it still holds `expected`
        (None = no row). False when it changed."""
        def _do() -> bool:
            with self._conn() as c:
                c.execute("BEGIN IMMEDIATE")
                if self._read_mark(c, key) != expected:
                    return False
                self._write_mark(c, key, value)
                return True
        return await self._run(_do)

    @staticmethod
    def _read_mark(c, key: str) -> Optional[str]:
        row = c.execute("SELECT value FROM poller_marks WHERE key = ?",
                        (key,)).fetchone()
        return row[0] if row else None

    @staticmethod
    def _write_mark(c, key: str, value: str) -> None:
        c.execute("INSERT INTO poller_marks (key, value) VALUES (?, ?) "
                  "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                  (key, value))

    async def get_broadcast(self, broadcast_id: int) -> Optional["Broadcast"]:
        def _do():
            with self._conn() as c:
                return c.execute(
                    "SELECT id, text, chat_id, message_id, status, kind "
                    "FROM broadcasts WHERE id = ?", (broadcast_id,)).fetchone()
        row = await self._run(_do)
        return None if row is None else Broadcast(*row)

    async def unfinished_broadcast_ids(self) -> list[int]:
        def _do() -> list[int]:
            with self._conn() as c:
                return [r[0] for r in c.execute(
                    "SELECT id FROM broadcasts WHERE status = 'sending' "
                    "ORDER BY id").fetchall()]
        return await self._run(_do)

    async def pending_broadcast_recipients(self, broadcast_id: int,
                                           limit: int = 50) -> list[int]:
        def _do() -> list[int]:
            with self._conn() as c:
                return [r[0] for r in c.execute(
                    "SELECT telegram_id FROM broadcast_recipients "
                    "WHERE broadcast_id = ? AND status = 'pending' "
                    "ORDER BY telegram_id LIMIT ?",
                    (broadcast_id, limit)).fetchall()]
        return await self._run(_do)

    async def mark_broadcast_recipient(self, broadcast_id: int,
                                       telegram_id: int, status: str) -> None:
        """status is sent or failed."""
        def _do():
            with self._conn() as c:
                c.execute(
                    "UPDATE broadcast_recipients SET status = ? "
                    "WHERE broadcast_id = ? AND telegram_id = ?",
                    (status, broadcast_id, telegram_id))
        await self._run(_do)

    async def broadcast_counts(self, broadcast_id: int) -> dict[str, int]:
        """{"pending": n, "sent": n, "failed": n} for one broadcast."""
        def _do():
            with self._conn() as c:
                return c.execute(
                    "SELECT status, COUNT(*) FROM broadcast_recipients "
                    "WHERE broadcast_id = ? GROUP BY status",
                    (broadcast_id,)).fetchall()
        counts = {"pending": 0, "sent": 0, "failed": 0}
        counts.update(dict(await self._run(_do)))
        return counts

    async def finish_broadcast(self, broadcast_id: int) -> bool:
        """Move a sending broadcast to done. False when it already was, so
        its report goes out once."""
        def _do() -> bool:
            with self._conn() as c:
                return c.execute(
                    "UPDATE broadcasts SET status = 'done' "
                    "WHERE id = ? AND status = 'sending'",
                    (broadcast_id,)).rowcount > 0
        return await self._run(_do)

    async def prune_autofix_history(self) -> tuple[int, int]:
        """Delete old finished rows, so the tables do not grow for the life
        of the install. A reader that must outlive a row (the Ask the Admin
        wording of a subtitle Ticket) does not depend on it. Among other things: pending_autofixes rows in a terminal state
        (only 'pending' is ever polled) older than 7 days;
        pending_subtitle_searches rows that are no longer pending, also older
        than 7 days (not counted in the return value); autofix_events older
        than 30 days (count_autofix_24h looks back 24h; the rest is kept for
        later lookups by item); and "Ask the Admin" claims older than
        TICKET_ESCALATION_KEEP_DAYS. Returns (pending_deleted,
        events_deleted).
        Called at startup and daily by the bot's job queue."""
        def _do() -> tuple[int, int]:
            with self._conn() as c:
                pending = c.execute(
                    """
                    DELETE FROM pending_autofixes
                    WHERE status IN (?, ?, ?)
                      AND started_at < datetime('now', '-7 days')
                    """,
                    (OUTCOME_COMPLETE, OUTCOME_TIMEOUT, OUTCOME_FAILED),
                ).rowcount
                # Finished subtitle searches, the same 7 days (not counted
                # in the return value).
                c.execute(
                    "DELETE FROM pending_subtitle_searches "
                    "WHERE status != ? AND started_at < datetime('now', "
                    "'-7 days')", (OUTCOME_PENDING,))
                events = c.execute(
                    "DELETE FROM autofix_events WHERE occurred_at < datetime('now', ?)",
                    (f"-{AUTOFIX_HISTORY_DAYS} days",),
                ).rowcount
                # Escalations are keyed by Seerr's ticket id alone; a new
                # Seerr install reuses ids, so an old claim must not block
                # "Ask the Admin" on a new Ticket forever.
                c.execute(
                    "DELETE FROM ticket_escalations WHERE escalated_at < datetime('now', ?)",
                    (f"-{TICKET_ESCALATION_KEEP_DAYS} days",),
                )
                # Access asks older than ACCESS_ASK_KEEP_DAYS, in any state
                # (not counted in the return value).
                c.execute(
                    "DELETE FROM access_asks WHERE created_at < datetime('now', ?)",
                    (f"-{ACCESS_ASK_KEEP_DAYS} days",),
                )
                # Finished broadcasts older than BROADCAST_KEEP_DAYS, with
                # their recipients (not counted in the return value).
                old = f"-{BROADCAST_KEEP_DAYS} days"
                c.execute(
                    "DELETE FROM broadcast_recipients WHERE broadcast_id IN "
                    "(SELECT id FROM broadcasts WHERE status = 'done' "
                    "AND created_at < datetime('now', ?))", (old,))
                c.execute(
                    "DELETE FROM broadcasts WHERE status = 'done' "
                    "AND created_at < datetime('now', ?)", (old,))
                # New content older than 30 days (not counted either).
                c.execute(
                    "DELETE FROM new_content "
                    "WHERE added_at < datetime('now', '-30 days')")
                return pending, events

        return await self._run(_do)
