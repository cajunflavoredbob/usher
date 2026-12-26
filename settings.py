"""Settings management for Usher.

settings.json under /data is the source of truth for panel settings
(ADR 0005). Env vars seed it on first run, and again if settings.json is
unreadable; a blank bot token or Admin id is also filled from the
environment at start. TRUSTED_PROXIES seeds the Trusted Proxies setting the
same way, and also fills it once into a settings.json that has no such key
(saved by an older version). Deployment variables (WEBHOOK_PORT, DATA_DIR,
USHER_ENCRYPTION_KEY and similar) are read from the environment at every
start.

Includes admin password helpers (pbkdf2_sha256, stdlib-only) and the
session-secret loader used by the webui.
"""
from __future__ import annotations

import asyncio
import calendar
import json
import logging
import os
import re
import secrets
import threading
from dataclasses import asdict, dataclass, field
from hashlib import pbkdf2_hmac
from hmac import compare_digest
from pathlib import Path
from typing import Optional

import httpx

import conn_status
from former_name import legacy_env, legacy_key
from auth_util import split_trusted_proxies
from fsutil import atomic_write_bytes

logger = logging.getLogger("usher.settings")


def digest_needs_migration(data: dict) -> bool:
    """True for a saved file written before the Digest schedule settings."""
    return not data.get("digest_schedule_migrated")

PBKDF2_ITERATIONS = 600_000
SALT_BYTES = 16


# The Monthly slot's choices, in the order the panel lists them.
MONTHLY_WHEN = ("start", "middle", "end")


def monthly_send_day(when: str, year: int, month: int) -> int:
    """The day of the month a Monthly slot sends: start is the 1st, middle is
    the 15th, end is the month's last day."""
    if when == "middle":
        return 15
    if when == "end":
        return calendar.monthrange(year, month)[1]
    return 1


def _code_list(values) -> list[str]:
    """The strings of a hand-edited list of language codes, once each, in
    order: a non-list gives []; non-string and empty entries are skipped."""
    if not isinstance(values, list):
        return []
    out: list[str] = []
    for v in values:
        if isinstance(v, str) and v and v not in out:
            out.append(v)
    return out


def parse_id_list(values) -> list[int]:
    """The ids in an iterable of id-like values, in order: each is read as
    text, surrounding whitespace ignored, and kept only if it is ASCII digits
    with an optional single leading '-'. Anything else (such as "--5" or a
    non-ASCII digit) is left out, never an error. One parser for the
    Auto-fix list's settings.json load, its env seed, and the web form's
    webui `_posted_ints`, so their rules can't drift."""
    return [int(s) for s in (str(v).strip() for v in values)
            if re.fullmatch(r"-?[0-9]+", s)]


def whole_number_in_range(raw, label: str, low: int,
                          high: Optional[int]) -> tuple[Optional[int], str]:
    """(value, error): `raw` as a whole number from `low` to `high` (no top
    when `high` is None). The range rule the panel's whole-number form fields
    (webui `_whole_number`) and the bot's settings-card steppers share, with
    its one message."""
    try:
        value = int(str(raw).strip())
        if value < low or (high is not None and value > high):
            raise ValueError
    except ValueError:
        if high is not None:
            bound = f" from {low} to {high}"
        else:
            bound = f" of {low} or more" if low > 0 else ""
        return None, f"{label} must be a whole number{bound}."
    return value, ""


# The saved values of the SABnzbd queue-priority boost, off first.
SABNZBD_BOOST_CHOICES = ("off", "high", "force")

# The panel and bot whole-number limits: (label in the error, lowest,
# highest or None).
WHOLE_NUMBER_LIMITS = {
    "low_disk_percent": ("Low disk percent", 0, 100),
    "low_disk_gb": ("Low disk GB", 0, None),
    "auto_retry_tries": ("Number of tries", 1, 5),
    "daily_autofix_limit": ("Per-user daily limit", 1, None),
    "followup_delay_days": ("Follow-up delay", 1, None),
    "autoclose_days": ("Auto-close age", 1, None),
    "inactive_share_days": ("Inactive Share days", 1, None),
    "bazarr_searches_per_pass": ("Searches per pass", 1, 500),
}


def ticket_ages_error(delay_days: int, close_days: int) -> str:
    """The reason when the Auto-close age is not greater than the Follow-up
    delay, else empty. The rule the panel's Tickets page and the bot's
    Tickets card share."""
    if close_days <= delay_days:
        return "Auto-close age must be greater than the Follow-up delay."
    return ""


def linked_user_label(seerr_id: int, name: str) -> str:
    """How a Linked user is named in the panel's and the bot's Auto-fix
    pickers: their display name, else `User <Seerr id>`."""
    return name or f"User {seerr_id}"


@dataclass
class AdminAccount:
    username: str = ""
    # Format: pbkdf2_sha256$<iter>$<salt_hex>$<hash_hex>
    password_hash: str = ""
    # Bumped on every password change; session cookies embed the value they
    # were minted with, so a bump invalidates every session minted before it
    # (a stolen 7-day cookie survived a password rotation). The panel's
    # password-change handler re-issues the current session at the new
    # value, so a password change signs out every other session and keeps
    # the current one.
    password_version: int = 0

    def is_set(self) -> bool:
        return bool(self.username and self.password_hash)


DEFAULT_DAILY_AUTOFIX_LIMIT = 3
DEFAULT_FOLLOWUP_DELAY_DAYS = 3
DEFAULT_AUTOCLOSE_DAYS = 7
# The Ticket reminder text for a Reporter (one text for the DM and the Seerr
# comment); {title} stands for the Ticket's title.
DEFAULT_FOLLOWUP_REMINDER_TEXT = (
    "Just checking in on {title}. Is it still a problem? Reply here, or "
    "close it if it's working now.")
# The default before it named the Ticket. A panel that saved it as it was
# shown gets the current default; any other text is left as written.
_PREVIOUS_FOLLOWUP_REMINDER_TEXT = (
    "Just checking in on this Ticket. Is it still a problem? Reply here, or "
    "close it if it's working now.")
# The most characters the panel accepts for it (a Telegram message holds
# 4096, and the title is added to the text).
FOLLOWUP_REMINDER_MAX = 1000
DEFAULT_INACTIVE_SHARE_DAYS = 60
DEFAULT_LOW_DISK_PERCENT = 10
DEFAULT_LOW_DISK_GB = 0
DEFAULT_BAZARR_SEARCHES_PER_PASS = 20


def reminder_text_or_default(value) -> str:
    """The Ticket reminder text trimmed, or the default when it is not text
    or is empty. The previous default, saved as it was, reads as the current
    one."""
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text == _PREVIOUS_FOLLOWUP_REMINDER_TEXT:
            return DEFAULT_FOLLOWUP_REMINDER_TEXT
        return text
    return DEFAULT_FOLLOWUP_REMINDER_TEXT


@dataclass
class Settings:
    telegram_bot_token: str = ""
    admin_telegram_id: int = 0
    usher_public_url: str = ""
    seerr_url: str = ""
    seerr_api_key: str = ""
    seerr_public_url: str = ""
    radarr_url: str = ""
    radarr_api_key: str = ""
    sonarr_url: str = ""
    sonarr_api_key: str = ""
    # Bazarr (optional): subtitles. The Subtitle fetch job runs whenever
    # Bazarr is set up; fetch_subtitles (on by default) gates only its fetch
    # pass, and searches_per_pass caps how many searches one fetch pass asks
    # Bazarr for.
    bazarr_url: str = ""
    bazarr_api_key: str = ""
    bazarr_fetch_subtitles: bool = True
    bazarr_searches_per_pass: int = DEFAULT_BAZARR_SEARCHES_PER_PASS
    # Subtitle languages (Bazarr code2s) Usher adds to every title's language
    # profile whoever asked, and the one language every User has until they
    # tap a language or None on their Subtitles card ("" for none).
    bazarr_always_get: list[str] = field(default_factory=list)
    bazarr_default_language: str = ""
    sabnzbd_url: str = ""
    sabnzbd_api_key: str = ""
    # Queue-priority boost for downloads that originate from this bot
    # (requests + auto-fixes): "off", "high", or "force".
    sabnzbd_boost: str = "off"
    # Tautulli (optional): watch stats and playback details. A Share counts
    # as inactive after this many days without a play.
    tautulli_url: str = ""
    tautulli_api_key: str = ""
    inactive_share_days: int = DEFAULT_INACTIVE_SHARE_DAYS
    # The Plex server itself (optional): its address and token. Both set
    # means Usher can read items and ask for a scan.
    plex_server_url: str = ""
    plex_server_token: str = ""
    # Bot DM classes, all on by default. Admin-level switches: turning one
    # off silences that class for everyone.
    tg_notify_requester: bool = True      # approved/declined/available/failed to requesters
    tg_notify_admin_requests: bool = True  # new-request + auto-approved FYIs to the admin
    tg_notify_admin_failed: bool = True    # failed-download alarm to the admin
    tg_notify_issues: bool = True          # Ticket reported/comment/resolved DMs
    tg_notify_subscriptions: bool = True   # Subscription fan-out
    tg_notify_follows: bool = True         # Follow pings (new episodes)
    # The Digest and Coming soon: each has one on/off, and both share three
    # schedule slots (Daily, Weekly, Monthly), each with its own on/off.
    # Hours are 0 to 23 in the Admin's time zone. weekly_day is 0 for Monday
    # to 6 for Sunday. monthly_when is "start" (the 1st), "middle" (the 15th)
    # or "end" (the last day of the month).
    digest_enabled: bool = True
    coming_soon_enabled: bool = True
    daily_on: bool = True
    daily_hour: int = 18
    weekly_on: bool = True
    weekly_day: int = 6
    weekly_hour: int = 18
    monthly_on: bool = True
    monthly_when: str = "start"
    monthly_hour: int = 18
    # True once the one-time move from the single Digest hour has run (see
    # from_dict). A new install starts with it set.
    digest_schedule_migrated: bool = True
    # The IANA zone name (such as America/Chicago) the Digest, the episode
    # days in Coming this week, the panel's tested times, Played and older
    # Request or Ticket dates, Share Expiry dates and the backup names use
    # (log times, Tautulli query dates and movie release days do not). Empty
    # means the container's own zone. See local_time.py.
    time_zone: str = ""
    # Failed Requests are retried in Seerr by themselves: on by default, at
    # most auto_retry_tries times (1 to 5).
    auto_retry_failed: bool = True
    auto_retry_tries: int = 3
    # Service alarms (DMs to the admin): Radarr/Sonarr health, and a disk
    # below either threshold (whichever is hit first).
    alarm_health: bool = True
    alarm_disk: bool = True
    alarm_plex: bool = True                # the Plex server going offline
    alarm_stuck: bool = True               # a Fix or Request download stuck needing the Admin
    low_disk_percent: int = DEFAULT_LOW_DISK_PERCENT
    low_disk_gb: int = DEFAULT_LOW_DISK_GB
    allowed_autofix_telegram_ids: list[int] = field(default_factory=list)
    # When True, every linked user may auto-fix regardless of the allowlist
    # (the Admin has no Auto-fix). The list above is retained either way.
    autofix_allow_all: bool = False
    # When True, a person who completes a new Link is put on the Auto-fix
    # list. Unlike autofix_allow_all it only fills the list at link time, so
    # the Admin can still take anyone off it.
    autofix_add_new_linked: bool = False
    daily_autofix_limit: int = DEFAULT_DAILY_AUTOFIX_LIMIT
    # When True, the per-user daily cap is not enforced. The numeric limit
    # above is retained for when this is turned back off.
    daily_autofix_unlimited: bool = False
    # When True, a Reporter's Auto-fix that comes back as a repeat makes the
    # bot run Mark Failed once by itself. Off by default (it blocklists).
    autofix_blocklist_on_repeat: bool = False
    # Ticket follow-ups: the hourly job reminds whoever owes the next reply
    # on a Ticket (the Admin, or the Reporter when the Admin commented last,
    # with followup_reminder_text) once it is followup_delay_days old and
    # again at autoclose_days, which must be greater than the delay; after an
    # Auto-fix it asks the Reporter instead.
    ticket_followups_enabled: bool = True
    followup_delay_days: int = DEFAULT_FOLLOWUP_DELAY_DAYS
    autoclose_days: int = DEFAULT_AUTOCLOSE_DAYS
    followup_reminder_text: str = DEFAULT_FOLLOWUP_REMINDER_TEXT
    webhook_secret: str = ""
    # Trusted Proxies: comma-separated IPs or CIDRs of the reverse proxies
    # whose X-Forwarded-For / X-Forwarded-Proto Usher believes. Blank means
    # those headers are ignored. A missing key (an older settings.json) is
    # not the same as blank: see SettingsStore._load_or_seed.
    trusted_proxies: str = ""
    # Admin dismissed the "Seerr's New Plex Sign-In is enabled" banner.
    # Cleared automatically whenever a check observes the setting OFF, so
    # the warning re-arms only on an off -> on transition.
    seerr_new_plex_login_ack: bool = False
    # Set by first-time setup: the Seerr webhook still needs pasting into
    # Seerr. Cleared when the Admin saves the Seerr page. Installs that
    # existed before it default to False, so they show no warning.
    webhook_pending: bool = False
    # Each connection's last Test (see conn_status.py): kept here so it
    # survives a restart and rides along in backups. Holds no secret.
    test_results: dict = field(default_factory=dict)
    admin: AdminAccount = field(default_factory=AdminAccount)

    def to_dict(self) -> dict:
        return asdict(self)

    def is_bot_configured(self) -> bool:
        """True iff the irreducible-minimum fields to run the Telegram bot are set."""
        return bool(self.telegram_bot_token and self.admin_telegram_id)

    @classmethod
    def from_dict(cls, data: dict) -> "Settings":
        admin_data = data.get("admin") or {}
        try:
            admin_tg_id = int(data.get("admin_telegram_id") or 0)
        except (TypeError, ValueError):
            admin_tg_id = 0
        try:
            daily_limit = int(data.get("daily_autofix_limit") or DEFAULT_DAILY_AUTOFIX_LIMIT)
        except (TypeError, ValueError):
            daily_limit = DEFAULT_DAILY_AUTOFIX_LIMIT
        if daily_limit < 1:
            daily_limit = DEFAULT_DAILY_AUTOFIX_LIMIT
        try:
            inactive_days = int(data.get("inactive_share_days")
                                or DEFAULT_INACTIVE_SHARE_DAYS)
        except (TypeError, ValueError):
            inactive_days = DEFAULT_INACTIVE_SHARE_DAYS
        if inactive_days < 1:
            inactive_days = DEFAULT_INACTIVE_SHARE_DAYS
        def _pos_int(key: str, default: int) -> int:
            try:
                v = int(data.get(key) or default)
            except (TypeError, ValueError):
                return default
            return v if v >= 1 else default
        delay_days = _pos_int("followup_delay_days", DEFAULT_FOLLOWUP_DELAY_DAYS)
        close_days = _pos_int("autoclose_days", DEFAULT_AUTOCLOSE_DAYS)
        if close_days <= delay_days:
            close_days = max(DEFAULT_AUTOCLOSE_DAYS, delay_days + 1)
        def _threshold(key: str, default: int) -> int:
            try:
                v = int(data.get(key) if data.get(key) is not None else default)
            except (TypeError, ValueError, OverflowError):
                return default
            return v if v >= 0 else default
        def _hour(key: str, default: int) -> int:
            v = _threshold(key, default)
            return v if v <= 23 else default
        def _flag(key: str) -> bool:
            return bool(data.get(key, True))
        needs_migration = digest_needs_migration(data)
        if not needs_migration:
            old_hour = 18
        else:
            # One time, for a file written before the schedule settings: the
            # Digest goes on and the old single hour carries into all three
            # slots. The saved file then holds the mark, so a later switch-off
            # sticks.
            old_hour = _hour("digest_hour", 18)
        weekly_day = _threshold("weekly_day", 6)
        if weekly_day > 6:
            weekly_day = 6
        digest_schedule = dict(
            digest_enabled=(True if needs_migration
                            else _flag("digest_enabled")),
            coming_soon_enabled=_flag("coming_soon_enabled"),
            daily_on=_flag("daily_on"),
            daily_hour=_hour("daily_hour", old_hour),
            weekly_on=_flag("weekly_on"),
            weekly_day=weekly_day,
            weekly_hour=_hour("weekly_hour", old_hour),
            monthly_on=_flag("monthly_on"),
            monthly_when=(data.get("monthly_when")
                          if data.get("monthly_when") in MONTHLY_WHEN
                          else "start"),
            monthly_hour=_hour("monthly_hour", old_hour),
            digest_schedule_migrated=True,
        )
        return cls(
            telegram_bot_token=data.get("telegram_bot_token", "") or "",
            admin_telegram_id=admin_tg_id,
            # settings.json written before the rename stores the old key;
            # keep reading it so an in-place upgrade preserves the URL.
            usher_public_url=(data.get("usher_public_url")
                              or data.get(legacy_key("public_url")) or ""),
            seerr_url=data.get("seerr_url", "") or "",
            seerr_api_key=data.get("seerr_api_key", "") or "",
            seerr_public_url=data.get("seerr_public_url", "") or "",
            radarr_url=data.get("radarr_url", "") or "",
            sabnzbd_url=data.get("sabnzbd_url", "") or "",
            sabnzbd_api_key=data.get("sabnzbd_api_key", "") or "",
            sabnzbd_boost=(data.get("sabnzbd_boost") or "off")
            if (data.get("sabnzbd_boost") or "off") in SABNZBD_BOOST_CHOICES
            else "off",
            tautulli_url=data.get("tautulli_url", "") or "",
            tautulli_api_key=data.get("tautulli_api_key", "") or "",
            inactive_share_days=inactive_days,
            plex_server_url=data.get("plex_server_url", "") or "",
            plex_server_token=data.get("plex_server_token", "") or "",
            alarm_health=bool(data.get("alarm_health", True)),
            alarm_disk=bool(data.get("alarm_disk", True)),
            alarm_plex=bool(data.get("alarm_plex", True)),
            alarm_stuck=bool(data.get("alarm_stuck", True)),
            low_disk_percent=_threshold("low_disk_percent", DEFAULT_LOW_DISK_PERCENT),
            low_disk_gb=_threshold("low_disk_gb", DEFAULT_LOW_DISK_GB),
            tg_notify_requester=bool(data.get("tg_notify_requester", True)),
            tg_notify_admin_requests=bool(data.get("tg_notify_admin_requests", True)),
            tg_notify_admin_failed=bool(data.get("tg_notify_admin_failed", True)),
            tg_notify_issues=bool(data.get("tg_notify_issues", True)),
            tg_notify_subscriptions=bool(data.get("tg_notify_subscriptions", True)),
            tg_notify_follows=bool(data.get("tg_notify_follows", True)),
            **digest_schedule,
            time_zone=str(data.get("time_zone") or "").strip(),
            auto_retry_failed=bool(data.get("auto_retry_failed", True)),
            auto_retry_tries=(_threshold("auto_retry_tries", 3)
                              if WHOLE_NUMBER_LIMITS["auto_retry_tries"][1]
                              <= _threshold("auto_retry_tries", 3)
                              <= WHOLE_NUMBER_LIMITS["auto_retry_tries"][2]
                              else 3),
            radarr_api_key=data.get("radarr_api_key", "") or "",
            sonarr_url=data.get("sonarr_url", "") or "",
            sonarr_api_key=data.get("sonarr_api_key", "") or "",
            bazarr_url=data.get("bazarr_url", "") or "",
            bazarr_api_key=data.get("bazarr_api_key", "") or "",
            bazarr_fetch_subtitles=bool(data.get("bazarr_fetch_subtitles", True)),
            bazarr_searches_per_pass=_pos_int(
                "bazarr_searches_per_pass", DEFAULT_BAZARR_SEARCHES_PER_PASS),
            bazarr_always_get=_code_list(data.get("bazarr_always_get")),
            bazarr_default_language=(
                _code_list([data.get("bazarr_default_language")]) or [""])[0],
            # Coerce to int and drop junk: hand-edited string ids used to
            # pass through untouched and silently never match the int compare.
            allowed_autofix_telegram_ids=parse_id_list(
                data.get("allowed_autofix_telegram_ids") or []),
            autofix_allow_all=bool(data.get("autofix_allow_all")),
            autofix_add_new_linked=bool(data.get("autofix_add_new_linked")),
            daily_autofix_limit=daily_limit,
            daily_autofix_unlimited=bool(data.get("daily_autofix_unlimited")),
            autofix_blocklist_on_repeat=bool(data.get("autofix_blocklist_on_repeat")),
            ticket_followups_enabled=bool(
                data.get("ticket_followups_enabled", True)),
            followup_delay_days=delay_days,
            autoclose_days=close_days,
            followup_reminder_text=reminder_text_or_default(
                data.get("followup_reminder_text")),
            webhook_secret=data.get("webhook_secret", "") or "",
            trusted_proxies=str(data.get("trusted_proxies") or "").strip(),
            seerr_new_plex_login_ack=bool(data.get("seerr_new_plex_login_ack")),
            webhook_pending=bool(data.get("webhook_pending")),
            test_results=conn_status.clean(data.get("test_results")),
            admin=AdminAccount(
                username=admin_data.get("username", "") or "",
                password_hash=admin_data.get("password_hash", "") or "",
                password_version=int(admin_data.get("password_version") or 0),
            ),
        )


def _trusted_proxies_from_env() -> str:
    """TRUSTED_PROXIES as the setting stores it: the valid entries, comma
    separated. Invalid ones are logged and left out, so the panel's field
    can be saved as it shows."""
    valid, invalid = split_trusted_proxies(os.environ.get("TRUSTED_PROXIES", ""))
    for part in invalid:
        logger.warning(
            "TRUSTED_PROXIES entry %r is not a valid IP/CIDR; ignored", part)
    return ", ".join(valid)


class SettingsStore:
    """Loads/persists Settings JSON. Seeds from env on first run."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Saves run in worker threads (save_async) and share one temp file:
        # two overlapping saves would race on it, and the loser's rename
        # would find it gone.
        self._write_lock = threading.Lock()
        # Set once a restore has replaced settings.json: a save still queued
        # in a worker thread would otherwise write the stale in-memory
        # settings back over it.
        self._restored = False
        self.settings = self._load_or_seed()

    def _load_or_seed(self) -> Settings:
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text())
                logger.info("Loaded settings from %s", self.path)
                s = Settings.from_dict(data)
                migrated = digest_needs_migration(data)
                # A file saved before the Trusted Proxies setting has no such
                # key: fill it from the environment once and save it, so an
                # upgrade changes nothing. A saved blank is a key, and stays.
                if "trusted_proxies" not in data:
                    s.trusted_proxies = _trusted_proxies_from_env()
                    migrated = True
            except Exception:
                # An existing-but-unreadable file is an anomaly, not a fresh
                # install: it usually means an unsafe shutdown truncated the
                # last write (see _write). Preserve the corrupt bytes -- never
                # silently destroy the admin password hash / webhook secret /
                # autofix allowlist -- before reseeding from env. Loud ERROR so
                # the operator can recover values from the sidecar.
                backup = self._preserve_corrupt_file()
                logger.error(
                    "Could not parse %s; preserved corrupt file at %s and "
                    "seeding fresh from env. Recover values from the backup if needed.",
                    self.path, backup,
                )
                s = self._seed_from_env()
                self._write(s)
                logger.info("Seeded settings from env vars -> %s", self.path)
            else:
                if migrated:
                    # Save the migrated values so a one-time migration never
                    # runs again and a later switch-off sticks.
                    try:
                        self._write(s)
                    except OSError:
                        logger.warning(
                            "Could not save the settings migration (Digest "
                            "schedule migration or Trusted Proxies) to %s; "
                            "carrying on with the migrated settings in "
                            "memory.", self.path, exc_info=True)
        else:
            s = self._seed_from_env()
            self._write(s)
            logger.info("Seeded settings from env vars -> %s", self.path)

        # Auto-generate webhook_secret if missing. Covers fresh installs
        # (env var unset) and upgrades from <0.11.0 (where the secret was
        # optional). The webhook handler refuses POSTs without a secret,
        # so we guarantee one exists before the bot starts.
        if not s.webhook_secret:
            s.webhook_secret = secrets.token_urlsafe(32)
            logger.warning(
                "Auto-generated webhook_secret. Before Seerr can deliver events, "
                "copy the webhook URL from the Seerr page (/admin/seerr) into Seerr "
                "first, then Generate a new secret on that page, Copy it, paste it "
                "into your Seerr webhook 'Authorization' header and Save."
            )
            self._write(s)

        return s

    @staticmethod
    def _seed_from_env() -> Settings:
        def ids(raw: str) -> list[int]:
            return parse_id_list((raw or "").split(","))

        try:
            admin_tg_id = int(os.environ.get("ADMIN_TELEGRAM_ID", "0") or "0")
        except ValueError:
            admin_tg_id = 0

        return Settings(
            telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
            admin_telegram_id=admin_tg_id,
            seerr_url=os.environ.get("SEERR_URL", "").strip(),
            seerr_api_key=os.environ.get("SEERR_API_KEY", "").strip(),
            seerr_public_url=os.environ.get("SEERR_PUBLIC_URL", "").strip(),
            # Pre-rename installs may still set the former-name env names.
            usher_public_url=(os.environ.get("USHER_PUBLIC_URL")
                              or os.environ.get(legacy_env("PUBLIC_URL")) or "").strip(),
            radarr_url=os.environ.get("RADARR_URL", "").strip(),
            radarr_api_key=os.environ.get("RADARR_API_KEY", "").strip(),
            sonarr_url=os.environ.get("SONARR_URL", "").strip(),
            sonarr_api_key=os.environ.get("SONARR_API_KEY", "").strip(),
            allowed_autofix_telegram_ids=ids(os.environ.get("ALLOWED_AUTOFIX_TELEGRAM_IDS", "")),
            trusted_proxies=_trusted_proxies_from_env(),
            webhook_secret=(os.environ.get("USHER_WEBHOOK_SECRET")
                            or os.environ.get(legacy_env("WEBHOOK_SECRET")) or "").strip(),
            admin=AdminAccount(),  # always unset on first run
        )

    def _preserve_corrupt_file(self) -> Optional[Path]:
        """Move the unparseable settings file aside to a numbered sidecar so
        its contents survive the reseed. Numbered (.corrupt.1, .corrupt.2, ...)
        so a bad file that reappears boot-after-boot never clobbers an earlier
        rescue copy. Returns the sidecar path, or None if it could not be
        preserved (in which case the caller's reseed overwrites in place)."""
        for n in range(1, 1000):
            candidate = self.path.parent / f"{self.path.name}.corrupt.{n}"
            if not candidate.exists():
                try:
                    os.replace(self.path, candidate)
                    return candidate
                except OSError:
                    logger.exception("Failed to preserve corrupt %s", self.path)
                    return None
        return None

    def _fsync_parent_dir(self) -> None:
        """fsync the containing directory so a rename is itself durable.
        Best-effort: some platforms/filesystems can't open a dir for fsync."""
        try:
            dir_fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError as exc:
            logger.debug("directory fsync failed", exc_info=exc)

    def _write(self, s: Settings) -> bool:
        """Write the settings; False when a restore froze saves (nothing was
        written), so a caller can tell the user instead of saying "Saved"."""
        with self._write_lock:
            if self._restored:
                logger.info("settings save skipped: a restore replaced "
                            "settings.json and a restart is pending")
                return False
            self._write_unlocked(s)
            return True

    def write_restored(self, data: bytes) -> None:
        """Replace settings.json with a restored copy under the write lock
        (so no save is mid-rename) and stop every later save from writing
        the old in-memory settings over it. Lasts until the restart."""
        with self._write_lock:
            atomic_write_bytes(self.path, data)
            self._restored = True

    def _write_unlocked(self, s: Settings) -> None:
        # Crash-safe write: flush + fsync the temp file's contents to disk
        # BEFORE the atomic rename, then fsync the parent directory so the
        # rename is durable too. Without this, an unsafe shutdown (the host
        # loses power mid-write) can land the rename before the data, leaving a
        # truncated settings.json -- which _load_or_seed would then have to
        # preserve-and-reseed, locking the admin out. POSIX rename is already
        # atomic; durability is what we add here.
        tmp = self.path.with_suffix(".tmp")
        # Create the temp file 0600 up front (like fsutil.atomic_write_bytes)
        # so the secrets file never exists with looser permissions, not even
        # between the rename and a chmod.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(s.to_dict(), indent=2))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        self._fsync_parent_dir()

    def save(self) -> bool:
        """True when written, False when skipped by the restore freeze."""
        return self._write(self.settings)

    async def save_async(self) -> bool:
        """save() off the event loop: _write does two fsyncs synchronously,
        which stalls the webhook receiver and bot when called from an
        aiohttp handler on slow storage."""
        return await asyncio.to_thread(self.save)


def hash_password(plaintext: str) -> str:
    salt = secrets.token_bytes(SALT_BYTES)
    h = pbkdf2_hmac("sha256", plaintext.encode(), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${h.hex()}"


def iterations_of(stored: str) -> int:
    """PBKDF2 iteration count embedded in a stored hash, 0 if unparseable.
    Lives here so the "pbkdf2_sha256$iters$salt$hash" format has one owner;
    the login auto-upgrade must not hand-parse it."""
    try:
        return int(stored.split("$")[1])
    except (IndexError, ValueError, AttributeError):
        return 0


def verify_password(plaintext: str, stored: str) -> bool:
    try:
        algo, iters_s, salt_hex, hash_hex = stored.split("$")
    except (ValueError, AttributeError):
        return False
    if algo != "pbkdf2_sha256":
        return False
    try:
        iters = int(iters_s)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
    except ValueError:
        return False
    try:
        data = plaintext.encode()
    except UnicodeEncodeError:
        return False
    candidate = pbkdf2_hmac("sha256", data, salt, iters)
    return compare_digest(candidate, expected)


def public_base_url(url: str) -> str:
    """The configured Usher URL as a bare base, for building links.
    Strips whitespace, trailing slashes and one trailing "/admin" (the panel
    path), so a value pasted from the address bar still yields working
    /admin and /webhook/seerr links."""
    base = (url or "").strip().rstrip("/")
    if base.endswith("/admin"):
        base = base[: -len("/admin")].rstrip("/")
    return base


def admin_ui_url(url: str, http_port: int) -> str:
    """The panel's address for the bot's startup DM: the configured Usher
    Admin UI URL (which may carry a path, such as a reverse proxy's prefix)
    plus /admin, or a placeholder host with Usher's port when none is set."""
    base = public_base_url(url)
    if base:
        return f"{base}/admin"
    return f"http://<host>:{http_port}/admin"


def validate_bot_token(token: str) -> Optional[str]:
    """None if the token can be used in a Telegram API URL, else an error.
    Telegram decides whether the token is right; this only refuses what
    could never form a URL (a space or tab inside, non-ASCII, absurd
    length), which would otherwise stop the bot before the Admin page
    starts."""
    token = token or ""
    if len(token) > 200:
        return "That bot token is far too long."
    if not token.isascii() or any(c.isspace() or not c.isprintable()
                                  for c in token):
        return "That bot token contains spaces or unusual characters."
    return None


def validate_public_url(url: str) -> Optional[str]:
    """Return None if the URL is acceptable, else a user-facing error string.
    Empty is acceptable (means: not configured)."""
    url = (url or "").strip()
    if not url:
        return None
    if not (url.startswith("http://") or url.startswith("https://")):
        return "URL must start with http:// or https://"
    # Parse it the way the service clients will: a URL httpx refuses (a
    # port that isn't a number, an unclosed IPv6 bracket) would otherwise
    # be saved and then stop the clients from being built at startup.
    try:
        parsed = httpx.URL(url)
        _ = parsed.port
    except Exception:
        return "That URL isn't valid. Check the host and port."
    if not parsed.host:
        return "That URL has no host name."
    return None


def load_or_create_session_secret(path: str | Path) -> bytes:
    p = Path(path)
    if p.exists():
        try:
            # Read raw bytes -- never .strip(), since the secret is random
            # binary and may legitimately start or end with byte 0x0a, 0x20,
            # 0x09, etc. (CI flake: a `\n` first byte got silently lost.)
            data = p.read_bytes()
            if data:
                return data
        except OSError as exc:
            logger.debug("secret file unreadable", exc_info=exc)
    secret = secrets.token_bytes(32)
    # Atomic + durable (fsutil): a torn write here truncates the HMAC
    # signing key and silently weakens every session token.
    atomic_write_bytes(p, secret)
    return secret
