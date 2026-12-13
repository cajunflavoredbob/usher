"""The Admin Hub's Settings menu and its pages. The menu lists the panel's
"What Usher does" pages in the panel's names and order, only the ones built
here, with a link to the panel for keys and connection setup. A page is a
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
from bot.settings_save import save_setting
from bot.shared import edit_or_send, record_btn
from settings import public_base_url

logger = logging.getLogger("usher")

# adst (the menu), adst:<page> (a page) or adst:<page>:<field> (a tap on one
# of its fields).
PATTERN = re.compile(rf"^{ADMIN_SETTINGS}(:[a-z_0-9]+(:[a-z_0-9]+)?)?$")

# The kinds of field a page can hold. A new kind adds its name here, its
# button to _field_row and its change to _changed.
KINDS = ("toggle",)

RESTART_NOTE = "Changing this restarts Usher."


@dataclass(frozen=True)
class Field:
    key: str            # the setting it changes
    label: str          # as the panel words it
    kind: str = "toggle"
    restart: bool = False  # the panel says saving it restarts Usher

    def __post_init__(self):
        if self.kind not in KINDS:
            raise ValueError(f"unknown field kind {self.kind!r}")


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

# The panel's "What Usher does" pages that are built here, in the panel's
# order. Later pages join this list.
PAGES: tuple[Page, ...] = (MESSAGES,)


def _page(key: str) -> Optional[Page]:
    return next((p for p in PAGES if p.key == key), None)


def _data(*parts: str) -> str:
    return ":".join((ADMIN_SETTINGS, *parts))


def _mark(on: bool) -> str:
    return "✅" if on else "⬜"


def _field_row(page: Page, field: Field, cfg) -> list[InlineKeyboardButton]:
    if field.kind == "toggle":
        text = f"{_mark(getattr(cfg, field.key))} {field.label}"
        return [InlineKeyboardButton(text, callback_data=_data(page.key,
                                                               field.key))]
    raise ValueError(field.kind)


def _changed(field: Field, cfg) -> object:
    """The value a tap on `field` sets."""
    if field.kind == "toggle":
        return not getattr(cfg, field.key)
    raise ValueError(field.kind)


def render_menu(cfg) -> tuple[str, InlineKeyboardMarkup]:
    rows = hub_rows([InlineKeyboardButton(f"{p.icon} {p.title}",
                                          callback_data=_data(p.key))
                     for p in PAGES])
    base = public_base_url(cfg.usher_public_url)
    if base:
        rows.append([InlineKeyboardButton("🌐 Open admin panel",
                                          url=f"{base}/admin")])
    rows.append([back_button(ADMIN_HUB)])
    text = ("⚙️ <b>Settings</b>\nPick a page. Keys, addresses and connection "
            "setup are only in the admin panel.")
    return text, InlineKeyboardMarkup(rows)


def render_page(page: Page, cfg) -> tuple[str, InlineKeyboardMarkup]:
    lines = [f"{page.icon} <b>{page.title}</b>", page.note]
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
    cfg = store.settings
    _, key, name = (q.data.split(":") + ["", ""])[:3]
    page = _page(key)
    field = next((f for f in page.fields if f.key == name), None) if page else None
    if field:
        if not await save_setting(q, store, field.key, _changed(field, cfg),
                                  "Settings card"):
            return
    try:
        await q.answer()
    except TelegramError as exc:
        # A late answer raises; the redraw must still go out.
        logger.debug("callback answer failed", exc_info=exc)
    text, markup = render_page(page, cfg) if page else render_menu(cfg)
    sent = await edit_or_send(q, text, parse_mode="HTML", reply_markup=markup)
    record_btn(ctx.application, update.effective_user.id, sent)
