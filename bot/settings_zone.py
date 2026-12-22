"""The Admin's Time zone card in /admin Settings, Messages to Users. It names
the zone in use and where it comes from, clears the saved zone ("Same as the
container") and, after a tap on "Type a city", reads the Admin's next text in
their DM as a city or zone name (a conversation, ended by a save, /cancel or a
timeout). One match is saved at once; several come back as buttons.

The setting is `time_zone`, the one the panel edits, saved through
bot.settings_save. zone_start, zone_text and zone_cancel run the
Admin-and-DM gate first, and zone_card and zone_leave are reached through
settings_card, which runs it."""
from __future__ import annotations

import html
import logging
import re

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import (CallbackQueryHandler, CommandHandler, ContextTypes,
                          ConversationHandler, MessageHandler, TypeHandler,
                          filters)

import local_time
from bot.admin_hub import refuse_outside_admin_dm
from bot.callback_prefixes import ADMIN_SETTINGS
from bot.settings_save import save_setting
from bot.shared import (ZONE_TEXT, edit_or_send, force_end_flow_conversations,
                        record_btn, timeout_is_live)
from const import ZONE_FLOW_TIMEOUT_S

logger = logging.getLogger("usher")

ZONE_KEY = "zone"                       # the card's page key in callback data
ZONE_FLOW_NAME = "time_zone"            # its name in bot_data["conversations"]
CARD = f"{ADMIN_SETTINGS}:{ZONE_KEY}"
TYPE = f"{CARD}:type:1"
CLEAR = f"{CARD}:clear:1"
BACK = f"{ADMIN_SETTINGS}:messages"
MAX_BUTTONS = 8
MAX_ECHO = 40                           # typed characters echoed back
ZONE_ADST = re.compile(fr"^{ADMIN_SETTINGS}(:|$)")

NOTE = ("The Digest hour, the days in Coming this week and the dates Usher "
        "shows use this zone. A change applies right away.")
PROMPT = ("⌨️ Which city or zone? Type a name such as Chicago or "
          "Europe/London, or /cancel.")


def _pick(index: int) -> str:
    return f"{CARD}:pick:{index}"


def render_zone_card(cfg) -> tuple[str, InlineKeyboardMarkup]:
    text = (f"🕒 <b>Time zone</b>\n"
            f"{html.escape(local_time.zone_note(cfg.time_zone), quote=False)}\n"
            f"{NOTE}")
    rows = [[InlineKeyboardButton("⌨️ Type a city", callback_data=TYPE)]]
    if cfg.time_zone.strip():
        rows.append([InlineKeyboardButton("Same as the container",
                                          callback_data=CLEAR)])
    rows.append([InlineKeyboardButton("⬅️ Messages to Users",
                                      callback_data=BACK)])
    return text, InlineKeyboardMarkup(rows)


def _card_back() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        "⬅️ Time zone", callback_data=CARD)]])


async def zone_card(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """A tap on the card: open it, pick a zone offered as a button or clear
    the saved zone. The caller (settings_card) has run the gate."""
    q = update.callback_query
    store = ctx.bot_data["settings_store"]
    parts = q.data.split(":")
    verb = parts[2] if len(parts) > 2 else ""
    raw = parts[3] if len(parts) > 3 else ""
    value = None
    if verb == "clear":
        value = ""
    elif verb == "pick" and raw.isdigit():
        names = local_time.zone_names()
        if int(raw) < len(names):
            value = local_time.canonical_zone(names[int(raw)])
    if value is not None:
        if not await save_setting(q, store, "time_zone", value, "Time zone card",
                                  bot_data=ctx.bot_data):
            return
    try:
        await q.answer()
    except TelegramError as exc:
        logger.debug("callback answer failed", exc_info=exc)
    text, markup = render_zone_card(store.settings)
    sent = await edit_or_send(q, text, parse_mode="HTML", reply_markup=markup)
    record_btn(ctx.application, update.effective_user.id, sent)


async def zone_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """"Type a city": ask for the name and wait for the text."""
    if await refuse_outside_admin_dm(update, ctx):
        return ConversationHandler.END
    q = update.callback_query
    await q.answer()
    force_end_flow_conversations(ctx, update)
    sent = await edit_or_send(q, PROMPT, reply_markup=_card_back())
    record_btn(ctx.application, update.effective_user.id, sent)
    return ZONE_TEXT


async def _expect_text(update: Update,
                       ctx: ContextTypes.DEFAULT_TYPE) -> int:
    await update.effective_message.reply_text(
        "I can only read text: type a city or zone name, or /cancel.")
    return ZONE_TEXT


class _Toast:
    """Stands in for a tap when a save has no button to answer: the refusal
    toast becomes a reply."""

    def __init__(self, message):
        self._message = message

    async def answer(self, text: str, show_alert: bool = False) -> None:
        await self._message.reply_text(text)


async def zone_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """The typed text: one zone is saved, several are offered, none is said."""
    if await refuse_outside_admin_dm(update, ctx):
        return ConversationHandler.END
    message = update.effective_message
    typed = (message.text or "").strip()
    found = local_time.find_zones(typed)
    if not found:
        shown_text = typed if len(typed) <= MAX_ECHO else typed[:MAX_ECHO] + "…"
        sent = await message.reply_text(
            f"No zone matches “{shown_text}”. Type another city or zone name, "
            "or /cancel.", reply_markup=_card_back())
        record_btn(ctx.application, update.effective_user.id, sent)
        return ZONE_TEXT
    if len(found) == 1:
        store = ctx.bot_data["settings_store"]
        if not await save_setting(_Toast(message), store, "time_zone",
                                  found[0], "Time zone card",
                                  bot_data=ctx.bot_data):
            return ZONE_TEXT
        text, markup = render_zone_card(store.settings)
        sent = await message.reply_text(text, parse_mode="HTML",
                                        reply_markup=markup)
        record_btn(ctx.application, update.effective_user.id, sent)
        return ConversationHandler.END
    names = local_time.zone_names()
    shown = found[:MAX_BUTTONS]
    text = f"{len(found)} zones match. Tap one:"
    if len(found) > len(shown):
        text = (f"{len(found)} zones match, so here are the first "
                f"{len(shown)}. Type a longer name to narrow it down, "
                "or tap one:")
    rows = [[InlineKeyboardButton(name, callback_data=_pick(names.index(name)))]
            for name in shown]
    rows.append([InlineKeyboardButton("⬅️ Time zone", callback_data=CARD)])
    sent = await message.reply_text(text, reply_markup=InlineKeyboardMarkup(rows))
    record_btn(ctx.application, update.effective_user.id, sent)
    return ZONE_TEXT


async def zone_leave(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """A tap on any Settings button while typing: it does what it does and
    the typing ends."""
    from bot.settings_admin import settings_card  # settings_admin imports this module
    await settings_card(update, ctx)
    return ConversationHandler.END


async def zone_end_on_other_tap(update: Update,
                                ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """TypeHandler before the handlers (group -3, bot/app.py): a tap whose
    data does not start with the Settings prefix (adst) ends the typing, and
    the tap then runs as it would anyway. Taps on Settings buttons are ended
    by zone_leave."""
    q = update.callback_query
    if q is None or ZONE_ADST.match(q.data or ""):
        return
    conv = ctx.application.bot_data.get("conversations", {}).get(ZONE_FLOW_NAME)
    if conv is None:
        return
    try:
        key = conv._get_key(update)
    except Exception:
        return
    if key in conv._conversations:
        conv._update_state(ConversationHandler.END, key)


async def zone_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if await refuse_outside_admin_dm(update, ctx):
        return ConversationHandler.END
    sent = await update.effective_message.reply_text(
        "Cancelled. The time zone was not changed.",
        reply_markup=_card_back())
    record_btn(ctx.application, update.effective_user.id, sent)
    return ConversationHandler.END


async def _timeout(update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if not timeout_is_live(ctx, update, ZONE_FLOW_NAME):
        return ConversationHandler.END
    try:
        if update is not None and update.effective_chat is not None:
            sent = await ctx.bot.send_message(
                chat_id=update.effective_chat.id,
                text="⏱️ Typing a city timed out. The time zone was not "
                     "changed.",
                reply_markup=_card_back())
            record_btn(ctx.application, update.effective_user.id, sent)
    except Exception as exc:
        logger.debug("time-zone timeout notice failed (non-fatal)",
                     exc_info=exc)
    return ConversationHandler.END


def _zone_conversation() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(zone_start, pattern=f"^{TYPE}$")],
        states={
            ZONE_TEXT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, zone_text),
                MessageHandler(~filters.COMMAND, _expect_text),
                CallbackQueryHandler(zone_leave,
                                     pattern=fr"^{ADMIN_SETTINGS}(:|$)"),
            ],
            ConversationHandler.TIMEOUT: [TypeHandler(Update, _timeout)],
        },
        fallbacks=[CommandHandler("cancel", zone_cancel)],
        per_user=True,
        per_chat=True,
        allow_reentry=True,
        name=ZONE_FLOW_NAME,
        persistent=False,
        conversation_timeout=ZONE_FLOW_TIMEOUT_S,
    )
