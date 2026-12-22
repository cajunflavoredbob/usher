"""The Admin Hub's Settings menu and its pages. The menu lists a Connections
page (for the panel's Connections group) and the panel's "What Usher does"
pages, in the panel's names and order, only the ones built here, with a link
to the panel for keys and
connection setup, there only when the Usher admin page address is set. A page
is a list of fields; this module draws a page's card and handles a tap on any
of its fields, so a page is data, not handler code. A field can name the
connection settings it needs, and then shows only while that connection has
an address and a key. Admin-only and DM-only through the Admin gate, edited in
place, each page ending with "⬅️ Settings" and the menu with "⬅️ Admin".

Every tap changes the one setting its field names in the live settings the
panel edits, saves at once, and redraws the card (see bot.settings_save)."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from bot.admin_hub import ADMIN_HUB, refuse_outside_admin_dm
from bot.callback_prefixes import ADMIN_SETTINGS
from bot.hub import back_button, hub_rows
from bot.settings_save import mark, save_setting
from bot.settings_zone import CARD as ZONE_CARD, ZONE_KEY, zone_card
from bot.shared import edit_or_send, record_btn
from settings import (SABNZBD_BOOST_CHOICES, WHOLE_NUMBER_LIMITS,
                      linked_user_label, public_base_url, ticket_ages_error,
                      whole_number_in_range)

logger = logging.getLogger("usher")

# adst (the menu), adst:<page> (a page) or adst:<page>:<field>:<value> (a tap
# on one of its fields, carrying the value the card offered: 1 or 0 for a
# toggle, a whole number for a stepper, with a minus sign when the step goes
# below zero, the number of a choice for a cycler; for a users field a letter
# and a number: a<id> adds that Linked user, r<id> removes it, p<n> shows
# page n, c<n> removes every listed ID that is no longer a Linked user and
# redraws page n).
PATTERN = re.compile(
    rf"^{ADMIN_SETTINGS}(:[a-z_0-9]+(:[a-z_0-9]+(:(-?[0-9]+|[arpc][0-9]+))?)?)?$")

# The kinds of field a page can hold. A new kind adds its name here, its
# button to _field_row and its change to _changed (a users field's taps are
# handled by settings_card and _picker_tap instead, as they need the Linked
# users; a zone field is a button that opens the Time zone card of
# bot.settings_zone).
KINDS = ("toggle", "stepper", "users", "cycler", "zone")

# What a page with every field hidden says (a page that has any field that
# needs no connection never says it).
NONE_SET_UP = ("None of the connections these options belong to is set up. "
               "Set them up in the admin panel.")

# Linked users on one page of a users field's picker.
PICKER_PER_PAGE = 10

# The panel's restart banner words (webui.py, Telegram bot page).
RESTART_NOTE = "Saving restarts Usher."


@dataclass(frozen=True)
class Field:
    key: str            # the setting it changes
    label: str          # as the panel words it, except where the bot's wording rules differ
    kind: str = "toggle"
    restart: bool = False  # the panel says saving it restarts Usher
    # A stepper's range and step (max None = no top), the name its refusal
    # uses, and the unit after its value and on its buttons.
    min: int = 0
    max: Optional[int] = None
    step: int = 1
    range_label: str = ""
    unit: str = ""
    # A cycler's choices, (saved value, name shown), in the order a tap
    # steps through them and back to the first.
    choices: tuple[tuple[str, str], ...] = ()
    # The settings that make the connection this field belongs to: it is set
    # up when each holds a value (an address and a key). Empty means the
    # field always shows.
    needs: tuple[str, ...] = ()

    def __post_init__(self):
        if self.kind not in KINDS:
            raise ValueError(f"unknown field kind {self.kind!r}")


def stepper(key: str, label: str, step: int, unit: str = "",
            needs: tuple[str, ...] = ()) -> Field:
    """A stepper held to the panel's whole-number limits for `key`."""
    name, low, high = WHOLE_NUMBER_LIMITS[key]
    return Field(key, label, "stepper", min=low, max=high, step=step,
                 range_label=name, unit=unit, needs=needs)


@dataclass(frozen=True)
class Page:
    key: str            # the panel's page key, in callback data
    title: str          # the panel's page name
    icon: str
    note: str           # the line under the title
    fields: tuple[Field, ...]


MESSAGES = Page(
    "messages", "Messages to Users", "💬",
    "Off silences that class for everyone. Missed events are not replayed.",
    (Field("tg_notify_requester", "Request updates to requesters"),
     Field("tg_notify_admin_requests", "New-request notices to the admin"),
     Field("tg_notify_admin_failed", "Failed-download alarm to the admin"),
     Field("tg_notify_issues", "Ticket DMs"),
     Field("tg_notify_subscriptions", "Subscription DMs"),
     Field("tg_notify_follows", "New-episode pings"),
     Field("time_zone", "Time zone", "zone")))

ALARMS = Page(
    "alarms", "Alarms", "🚨",
    "DMs to the admin when something needs attention, checked every 5 "
    "minutes, once for each new problem and once when it clears.",
    (Field("alarm_health", "Radarr and Sonarr health warnings and errors"),
     Field("alarm_disk", "Low disk space"),
     Field("alarm_plex", "Plex server offline (after two failed checks in a row)"),
     # The panel's label ("Downloads from a Fix or a Request that need your
     # help to finish (stuck for 15 minutes)") is much longer than the other
     # button labels, so the button shortens it.
     Field("alarm_stuck", "Stuck downloads that need your help (15 minutes)"),
     stepper("low_disk_percent",
             "Alarm when a disk has less free space than (percent, "
             "whichever is hit first)", 1, "%"),
     stepper("low_disk_gb",
             "or less than (GB, 0 turns the GB limit off)", 10, " GB")))

RETRIES = Page(
    "retries", "Failed requests", "🔁",
    "When a Request fails to download, Usher retries it in Seerr by itself "
    "after 1 hour, then 6 hours, then every 24 hours, and stops as soon as "
    "it is no longer failed. The Requester is told when the next try is, "
    "and again if every try failed.",
    (Field("auto_retry_failed", "Retry failed Requests automatically"),
     stepper("auto_retry_tries", "Number of tries (1 to 5)", 1)))

AUTOFIX = Page(
    "autofix", "Auto-fix", "🛠",
    "On a Video Ticket, Auto-fix deletes the file and searches for a "
    "replacement. On an Audio Ticket it first blocklists the release on "
    "disk when it can be identified, then does the same. On a Subtitles "
    "Ticket for one episode or a movie, it fixes the subtitles and leaves "
    "the video alone when the subtitle service is connected, and deletes "
    "the file and searches otherwise. "
    "The Admin has no Auto-fix and fixes a Ticket from its Fix menu. "
    "Unlimited keeps the daily number for later, and the Auto-fix list is "
    "kept while Allow all users is on.",
    (Field("autofix_allow_all", "Allow all users"),
     Field("allowed_autofix_telegram_ids", "Auto-fix list", "users"),
     Field("autofix_add_new_linked",
           "Add new Linked users to the Auto-fix list"),
     stepper("daily_autofix_limit", "Per-user daily limit", 1),
     Field("daily_autofix_unlimited", "Unlimited"),
     Field("autofix_blocklist_on_repeat", "Auto-fix blocklists on a repeat")))

# The Auto-fix list's field: the Share view in the bot edits the same list.
AUTOFIX_LIST = next(f for f in AUTOFIX.fields if f.kind == "users")

TICKETS = Page(
    "tickets", "Tickets", "🎫",
    "Applies to Tickets filed through Usher. The Auto-close age must be "
    "greater than the Follow-up delay.",
    (Field("ticket_followups_enabled", "Follow up on open Tickets"),
     stepper("followup_delay_days", "Follow-up delay (days)", 1),
     stepper("autoclose_days", "Auto-close age (days)", 1)))

# The settings that say a connection is set up: its address and its key,
# the same two the panel's status and the bot's clients go by.
BAZARR_SETUP = ("bazarr_url", "bazarr_api_key")
TAUTULLI_SETUP = ("tautulli_url", "tautulli_api_key")
SABNZBD_SETUP = ("sabnzbd_url", "sabnzbd_api_key")

# Only the options that hold no key or address, in the panel's order. Each
# shows while its connection is set up.
CONNECTIONS = Page(
    "connections", "Connections", "🔌",
    "Each option shows only while its connection is set up. Auto-bump "
    "priority applies once per download. Force starts the download even if "
    "the queue is paused.",
    (Field("bazarr_fetch_subtitles", "Fetch subtitles for tracked titles",
           needs=BAZARR_SETUP),
     stepper("bazarr_searches_per_pass", "Searches per pass", 5,
             needs=BAZARR_SETUP),
     stepper("inactive_share_days", "Inactive Share after (days)", 10,
             needs=TAUTULLI_SETUP),
     Field("sabnzbd_boost", "Auto-bump priority", "cycler",
           choices=tuple(zip(SABNZBD_BOOST_CHOICES,
                             ("Off", "High priority", "Force"))),
           needs=SABNZBD_SETUP)))

# The panel's pages that are built here, in the panel's order (its
# Connections group, then "What Usher does"). Later pages join this list.
PAGES: tuple[Page, ...] = (CONNECTIONS, MESSAGES, ALARMS, RETRIES, AUTOFIX,
                           TICKETS)


def _page(key: str) -> Optional[Page]:
    return next((p for p in PAGES if p.key == key), None)


def _shown(page: Page, cfg) -> tuple[Field, ...]:
    """The page's fields that show: a field that needs a connection shows
    only while every setting it needs holds a value."""
    return tuple(f for f in page.fields
                 if all(getattr(cfg, key) for key in f.needs))


def _data(*parts: str) -> str:
    return ":".join((ADMIN_SETTINGS, *parts))


def _target(field: Field, current: int, direction: int) -> int:
    """The value a stepper button offers: one step from `current`. Going
    down, a step past the bottom offers the bottom itself (when the value is
    above it). Otherwise it offers current plus or minus one step, even when
    that is outside the range (down from the bottom, up from the top or above
    it). The card then refuses a value outside the range."""
    target = current + direction * field.step
    if direction < 0 and target < field.min < current:
        return field.min
    return target


def _field_row(page: Page, field: Field, cfg,
               admin_id: Optional[int] = None) -> list[InlineKeyboardButton]:
    if field.kind == "toggle":
        on = getattr(cfg, field.key)
        text = f"{mark(on)} {field.label}"
        offered = "0" if on else "1"
        return [InlineKeyboardButton(
            text, callback_data=_data(page.key, field.key, offered))]
    if field.kind == "stepper":
        current = getattr(cfg, field.key)
        return [InlineKeyboardButton(
                    f"{sign} {field.step}{field.unit}",
                    callback_data=_data(page.key, field.key,
                                        str(_target(field, current, d))))
                for sign, d in (("➖", -1), ("➕", 1))]
    if field.kind == "users":
        return [InlineKeyboardButton(
            f"👥 {field.label} "
            f"({len([i for i in getattr(cfg, field.key) if i != admin_id])})",
            callback_data=_data(page.key, field.key, "p0"))]
    if field.kind == "cycler":
        values = [value for value, _name in field.choices]
        current = getattr(cfg, field.key)
        names = dict(field.choices)
        following = (values.index(current) + 1) % len(values)
        return [InlineKeyboardButton(
            f"🔁 {field.label}: {names[current]}",
            callback_data=_data(page.key, field.key, str(following)))]
    if field.kind == "zone":
        return [InlineKeyboardButton(f"🕒 {field.label}",
                                     callback_data=ZONE_CARD)]
    raise ValueError(field.kind)


def _changed(field: Field, raw: str) -> tuple[object, str]:
    """(value, refusal): the value a tap on `field` sets, the one its card
    offered (`raw`), or None when the tap carries none; the refusal is the
    reason when the value is not a whole number in the field's range (a toggle
    never refuses), else empty."""
    if field.kind == "toggle":
        return {"1": True, "0": False}.get(raw), ""
    if field.kind == "stepper":
        if not raw:
            return None, ""
        return whole_number_in_range(raw, field.range_label, field.min,
                                     field.max)
    if field.kind == "cycler":
        if raw.isdigit() and int(raw) < len(field.choices):
            return field.choices[int(raw)][0], ""
        return None, ""
    if field.kind == "zone":
        return None, ""  # its card saves, not a tap on the page
    raise ValueError(field.kind)


def _ages_refusal(field: Field, value: int, cfg) -> str:
    """The reason when `value` for a Tickets age would leave the Auto-close
    age at or below the Follow-up delay (the other age as saved), else empty.
    Any other field never refuses here."""
    if field.key == "followup_delay_days":
        return ticket_ages_error(value, cfg.autoclose_days)
    if field.key == "autoclose_days":
        return ticket_ages_error(cfg.followup_delay_days, value)
    return ""


def list_after_tap(current: list[int], linked: list[int], verb: str,
                   number: int) -> Optional[list[int]]:
    """The users list after an add (a) or remove (r) of Telegram ID `number`:
    a adds an ID that is a Linked user and not on the list, r takes off an ID
    that is on the list. None when the tap changes nothing (any other verb, an
    add of an ID already on the list or not Linked, a remove of an ID not on
    the list). The picker and a Share card both use this rule."""
    if verb == "a" and number in linked and number not in current:
        return current + [number]
    if verb == "r" and number in current:
        return [i for i in current if i != number]
    return None


def _picker_tap(field: Field, raw: str, cfg, users: list,
                admin_id: Optional[int] = None
                ) -> tuple[Optional[list[int]], int]:
    """(ids to save, page to draw): ids is the list a tap on a users field's
    picker sets, None when it changes nothing (a name already on the list or
    not Linked, a name not on the list to remove, a page tap, or a clear tap
    when every listed ID is a Linked user or the Admin id). A clear tap (c)
    removes every listed ID that is neither a Linked user nor the Admin id
    and keeps the rest. The page is the one holding the tapped name when it is a Linked
    user, the one asked for on a p or c tap, and page 0 for an a or r tap of
    an id that is not Linked, or a tap that is none of these."""
    current = list(getattr(cfg, field.key))
    linked = [tg for tg, _seerr, _name in users]
    verb, digits = raw[:1], raw[1:]
    number = int(digits) if digits.isdigit() else 0
    ids = list_after_tap(current, linked, verb, number)
    if verb == "c":
        # The clear tap keeps an Admin id already stored.
        kept = [i for i in current if i in linked or i == admin_id]
        ids = kept if len(kept) < len(current) else None
    if verb in ("a", "r") and number in linked:
        return ids, linked.index(number) // PICKER_PER_PAGE
    return ids, number if verb in ("p", "c") else 0


def render_picker(page: Page, field: Field, cfg, users: list,
                  number: int, admin_id: Optional[int] = None
                  ) -> tuple[str, InlineKeyboardMarkup]:
    """One page of Linked users by name, each a button that adds or removes
    it from the field's list, with Prev/Next and a way back to the page."""
    pages = max(1, -(-len(users) // PICKER_PER_PAGE))
    number = min(max(number, 0), pages - 1)
    chosen = set(getattr(cfg, field.key)) - {admin_id}
    away = len(chosen.difference(tg for tg, _seerr, _name in users))
    chunk = users[number * PICKER_PER_PAGE:(number + 1) * PICKER_PER_PAGE]
    buttons = [InlineKeyboardButton(
        f"{mark(tg in chosen)} {linked_user_label(seerr_id, name)}",
        callback_data=_data(page.key, field.key,
                            f"{'r' if tg in chosen else 'a'}{tg}"))
        for tg, seerr_id, name in chunk]
    rows = hub_rows(buttons)
    nav = []
    if number > 0:
        nav.append(InlineKeyboardButton(
            "◀️ Prev", callback_data=_data(page.key, field.key, f"p{number - 1}")))
    if number < pages - 1:
        nav.append(InlineKeyboardButton(
            "Next ▶️", callback_data=_data(page.key, field.key, f"p{number + 1}")))
    if nav:
        rows.append(nav)
    if away:
        rows.append([InlineKeyboardButton(
            f"🧹 Remove {away} no longer Linked",
            callback_data=_data(page.key, field.key, f"c{number}"))])
    rows.append([InlineKeyboardButton(f"⬅️ {page.title}",
                                      callback_data=_data(page.key))])
    text = f"👥 <b>{field.label}</b>\n"
    if not users:
        text += "No one has linked their Plex account yet."
    else:
        text += "Tap a name to add or remove it."
        if pages > 1:
            text += f" (page {number + 1} of {pages})"
    if away:
        text += f"\n{away} on the list are no longer Linked users."
    return text, InlineKeyboardMarkup(rows)


def _panel_link(cfg, link: bool) -> str:
    """The admin panel's address, or "" when it is not set or `link` is off."""
    return public_base_url(cfg.usher_public_url) if link else ""


def _panel_row(base: str) -> list[InlineKeyboardButton]:
    """The row holding the button that opens the admin panel at `base`."""
    return [InlineKeyboardButton("🌐 Open admin panel", url=f"{base}/admin")]


def render_menu(cfg, link: bool = True) -> tuple[str, InlineKeyboardMarkup]:
    rows = hub_rows([InlineKeyboardButton(f"{p.icon} {p.title}",
                                          callback_data=_data(p.key))
                     for p in PAGES])
    base = _panel_link(cfg, link)
    text = "⚙️ <b>Settings</b>\nPick a page."
    if base:
        rows.append(_panel_row(base))
        text += (" Keys, addresses and connection setup are only in the "
                 "admin panel.")
    rows.append([back_button(ADMIN_HUB)])
    return text, InlineKeyboardMarkup(rows)


def render_page(page: Page, cfg, link: bool = True,
                admin_id: Optional[int] = None
                ) -> tuple[str, InlineKeyboardMarkup]:
    """The page's card. A page whose fields all need a connection that is not
    set up says so instead of its note, with the panel link when `link` and
    the Usher admin page address allow it."""
    fields = _shown(page, cfg)
    rows = [_field_row(page, field, cfg, admin_id) for field in fields]
    if fields:
        lines = [f"{page.icon} <b>{page.title}</b>", page.note]
    else:
        lines = [f"{page.icon} <b>{page.title}</b>", NONE_SET_UP]
        base = _panel_link(cfg, link)
        if base:
            rows.append(_panel_row(base))
    lines += [f"{field.label}: {getattr(cfg, field.key)}{field.unit}"
              for field in fields if field.kind == "stepper"]
    lines += [f"{field.label}: {RESTART_NOTE}"
              for field in fields if field.restart]
    rows.append([InlineKeyboardButton("⬅️ Settings",
                                      callback_data=ADMIN_SETTINGS)])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def settings_card(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """The Settings button (adst), a page button and every tap on a page."""
    if await refuse_outside_admin_dm(update, ctx):
        return
    q = update.callback_query
    if q.data.split(":")[1:2] == [ZONE_KEY]:
        await zone_card(update, ctx)
        return
    store = ctx.bot_data["settings_store"]
    _, key, name, raw = (q.data.split(":") + ["", "", ""])[:4]
    page = _page(key)
    field = (next((f for f in _shown(page, store.settings) if f.key == name),
                  None) if page else None)
    admin_id = ctx.bot_data.get("admin_id")
    picker = None  # (users, page number) when the tap is on a users field
    if field and field.kind == "users":
        # The Admin is always allowed, so the picker never lists them.
        users = [u for u in await ctx.bot_data["store"].list_linked_users()
                 if u[0] != admin_id]
        value, number = _picker_tap(field, raw, store.settings, users,
                                    admin_id)
        picker = (users, number)
    else:
        value, refusal = _changed(field, raw) if field else (None, "")
        if value is not None and field.kind == "stepper" and not refusal:
            refusal = _ages_refusal(field, value, store.settings)
        if refusal:
            await q.answer(refusal, show_alert=True)
            return
    if value is not None:
        if not await save_setting(q, store, field.key, value, "Settings card",
                                  bot_data=ctx.bot_data):
            return
    try:
        await q.answer()
    except TelegramError as exc:
        # A late answer raises; the redraw must still go out.
        logger.debug("callback answer failed", exc_info=exc)
    cfg = store.settings  # read after the save, not before it
    if picker:
        text, markup = render_picker(page, field, cfg, *picker, admin_id)
    elif page:
        text, markup = render_page(page, cfg, admin_id=admin_id)
    else:
        text, markup = render_menu(cfg)
    sent = await edit_or_send(q, text, parse_mode="HTML", reply_markup=markup)
    if sent is None and not picker and not (page and _shown(page, cfg)):
        # Telegram can reject the panel link on the menu or on a page with
        # no option to show (a localhost address): draw it again without it.
        text, markup = (render_page(page, cfg, link=False,
                                    admin_id=admin_id) if page
                        else render_menu(cfg, link=False))
        sent = await edit_or_send(q, text, parse_mode="HTML",
                                  reply_markup=markup)
    record_btn(ctx.application, update.effective_user.id, sent)
