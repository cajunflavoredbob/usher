"""The Admin Hub's Digests card: the Digest and Coming soon switches and the
Daily, Weekly and Monthly slots (each with its own switch and hour, Weekly
with a day, Monthly with start, middle or end). Admin-only and DM-only
through the Admin gate, edited in place, ending with "⬅️ Admin".

Every tap changes the one setting it names in the live settings the panel
edits, saves at once, and redraws the card. A save that fails, or that a
restore froze, is undone in memory and the Admin is told in a toast."""
from __future__ import annotations

import logging
import re

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from bot.admin_hub import ADMIN_HUB, refuse_outside_admin_dm
from bot.callback_prefixes import ADMIN_DIGESTS
from bot.digest import SLOTS, schedule_line, slot_on, weekday_words
from bot.hub import back_button
from bot.shared import edit_or_send, record_btn, zone_of
from local_time import now_local
from settings import MONTHLY_WHEN

logger = logging.getLogger("usher")

# admd (the Hub button), admd:<setting> (a switch or a cycler) or
# admd:<setting>:<-1|1> (an hour step).
PATTERN = re.compile(rf"^{ADMIN_DIGESTS}(:[a-z_]+(:-?1)?)?$")

SWITCHES = {"digest_enabled": "Digest", "coming_soon_enabled": "Coming soon"}
SLOT_SWITCHES = {slot: f"{slot}_on" for slot in SLOTS}
HOURS = tuple(f"{slot}_hour" for slot in SLOTS)
_MONTHLY_BUTTON = {"start": "the 1st", "middle": "the 15th",
                   "end": "the last day"}
NOT_SAVED = "Usher is restarting; your change was not saved."
SAVE_FAILED = "Couldn't save that. Try again."


def _mark(on: bool) -> str:
    return "✅" if on else "⬜"


def render_text(cfg, zone) -> str:
    lines = ["📰 <b>Digests</b>"]
    for slot in SLOTS:
        line = schedule_line(cfg, slot, zone)
        lines.append(line if slot_on(cfg, slot) else f"{line} (off)")
    if now_local(zone).tzname() == "UTC":
        lines.append("\nTimes are in UTC. Change the time zone in the panel.")
    return "\n".join(lines)


def _button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, callback_data=f"{ADMIN_DIGESTS}:{data}")


def render_markup(cfg) -> InlineKeyboardMarkup:
    def hours(slot: str) -> list[InlineKeyboardButton]:
        return [_button("⬅️ Earlier", f"{slot}_hour:-1"),
                _button("Later ➡️", f"{slot}_hour:1")]

    def switch(slot: str) -> InlineKeyboardButton:
        return _button(f"{_mark(slot_on(cfg, slot))} {slot.capitalize()}",
                       f"{slot}_on")

    return InlineKeyboardMarkup([
        [_button(f"{_mark(getattr(cfg, name))} {label}", name)
         for name, label in SWITCHES.items()],
        [switch("daily")], hours("daily"),
        [switch("weekly"),
         _button(f"📅 {weekday_words(cfg.weekly_day)}", "weekly_day")],
        hours("weekly"),
        [switch("monthly"),
         _button(f"📅 {_MONTHLY_BUTTON[cfg.monthly_when]}", "monthly_when")],
        hours("monthly"),
        [back_button(ADMIN_HUB)],
    ])


def _changed(cfg, name: str, step: str) -> dict:
    """The new value for the one setting a tap names, as {name: value}, or {}
    when the tap names nothing this card sets."""
    if name in SWITCHES or name in SLOT_SWITCHES.values():
        return {name: not getattr(cfg, name)}
    if name in HOURS and step in ("-1", "1"):
        return {name: (getattr(cfg, name) + int(step)) % 24}
    if name == "weekly_day":
        return {name: (cfg.weekly_day + 1) % 7}
    if name == "monthly_when":
        at = MONTHLY_WHEN.index(cfg.monthly_when)
        return {name: MONTHLY_WHEN[(at + 1) % len(MONTHLY_WHEN)]}
    return {}


async def digests_card(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """The Digests button (admd) and every tap on its card."""
    if await refuse_outside_admin_dm(update, ctx):
        return
    q = update.callback_query
    store = ctx.bot_data["settings_store"]
    cfg = store.settings
    _, name, step = (q.data.split(":") + ["", ""])[:3]
    new = _changed(cfg, name, step)
    if new:
        old = {k: getattr(cfg, k) for k in new}
        for k, v in new.items():
            setattr(cfg, k, v)
        try:
            saved = await store.save_async()
        except Exception:
            logger.exception("Digests card: saving the settings failed")
            saved = None
        if not saved:
            for k, v in old.items():
                setattr(cfg, k, v)
            await q.answer(NOT_SAVED if saved is False else SAVE_FAILED,
                           show_alert=True)
            return
    await q.answer()
    sent = await edit_or_send(q, render_text(cfg, zone_of(ctx.bot_data)),
                              parse_mode="HTML", reply_markup=render_markup(cfg))
    record_btn(ctx.application, update.effective_user.id, sent)
