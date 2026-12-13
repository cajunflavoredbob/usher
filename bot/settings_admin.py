"""The Admin Hub's Settings menu and its pages. The menu lists the panel's
"What Usher does" pages in the panel's names and order, only the ones built
here, with a link to the panel for keys and connection setup, there only when
the Usher admin page address is set. A page is a
list of fields; this module draws a page's card and handles a tap on any of
its fields, so a page is data, not handler code. Admin-only and DM-only
through the Admin gate, edited in place, each page ending with "⬅️ Settings"
and the menu with "⬅️ Admin".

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
from bot.shared import edit_or_send, record_btn
from settings import WHOLE_NUMBER_LIMITS, public_base_url, whole_number_in_range

logger = logging.getLogger("usher")

# adst (the menu), adst:<page> (a page) or adst:<page>:<field>:<value> (a tap
# on one of its fields, carrying the value the card offered: 1 or 0 for a
# toggle, a whole number for a stepper, with a minus sign when the step goes
# below zero).
PATTERN = re.compile(
    rf"^{ADMIN_SETTINGS}(:[a-z_0-9]+(:[a-z_0-9]+(:-?[0-9]+)?)?)?$")

# The kinds of field a page can hold. A new kind adds its name here, its
# button to _field_row and its change to _changed.
KINDS = ("toggle", "stepper")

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

    def __post_init__(self):
        if self.kind not in KINDS:
            raise ValueError(f"unknown field kind {self.kind!r}")


def stepper(key: str, label: str, step: int, unit: str = "") -> Field:
    """A stepper held to the panel's whole-number limits for `key`."""
    name, low, high = WHOLE_NUMBER_LIMITS[key]
    return Field(key, label, "stepper", min=low, max=high, step=step,
                 range_label=name, unit=unit)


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
     Field("tg_notify_follows", "New-episode pings")))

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

# The panel's "What Usher does" pages that are built here, in the panel's
# order. Later pages join this list.
PAGES: tuple[Page, ...] = (MESSAGES, ALARMS, RETRIES)


def _page(key: str) -> Optional[Page]:
    return next((p for p in PAGES if p.key == key), None)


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


def _field_row(page: Page, field: Field, cfg) -> list[InlineKeyboardButton]:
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
    raise ValueError(field.kind)


def render_menu(cfg, link: bool = True) -> tuple[str, InlineKeyboardMarkup]:
    rows = hub_rows([InlineKeyboardButton(f"{p.icon} {p.title}",
                                          callback_data=_data(p.key))
                     for p in PAGES])
    base = public_base_url(cfg.usher_public_url) if link else ""
    text = "⚙️ <b>Settings</b>\nPick a page."
    if base:
        rows.append([InlineKeyboardButton("🌐 Open admin panel",
                                          url=f"{base}/admin")])
        text += (" Keys, addresses and connection setup are only in the "
                 "admin panel.")
    rows.append([back_button(ADMIN_HUB)])
    return text, InlineKeyboardMarkup(rows)


def render_page(page: Page, cfg) -> tuple[str, InlineKeyboardMarkup]:
    lines = [f"{page.icon} <b>{page.title}</b>", page.note]
    lines += [f"{field.label}: {getattr(cfg, field.key)}{field.unit}"
              for field in page.fields if field.kind == "stepper"]
    lines += [f"{field.label}: {RESTART_NOTE}"
              for field in page.fields if field.restart]
    rows = [_field_row(page, field, cfg) for field in page.fields]
    rows.append([InlineKeyboardButton("⬅️ Settings",
                                      callback_data=ADMIN_SETTINGS)])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def settings_card(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """The Settings button (adst), a page button and every tap on a page."""
    if await refuse_outside_admin_dm(update, ctx):
        return
    q = update.callback_query
    store = ctx.bot_data["settings_store"]
    _, key, name, raw = (q.data.split(":") + ["", "", ""])[:4]
    page = _page(key)
    field = next((f for f in page.fields if f.key == name), None) if page else None
    value, refusal = _changed(field, raw) if field else (None, "")
    if refusal:
        await q.answer(refusal, show_alert=True)
        return
    if value is not None:
        if not await save_setting(q, store, field.key, value, "Settings card"):
            return
    try:
        await q.answer()
    except TelegramError as exc:
        # A late answer raises; the redraw must still go out.
        logger.debug("callback answer failed", exc_info=exc)
    cfg = store.settings  # read after the save, not before it
    text, markup = render_page(page, cfg) if page else render_menu(cfg)
    sent = await edit_or_send(q, text, parse_mode="HTML", reply_markup=markup)
    if sent is None and not page:
        # Telegram can reject the menu's link (a localhost address): draw
        # the menu again without it.
        text, markup = render_menu(cfg, link=False)
        sent = await edit_or_send(q, text, parse_mode="HTML",
                                  reply_markup=markup)
    record_btn(ctx.application, update.effective_user.id, sent)
