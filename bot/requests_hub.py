"""The Requests Hub (/request with no title): New request and My requests,
plus Request for someone for the Admin only. See ADR 0009 and the Hub entry
in GLOSSARY.md.

Holds only the Hub's render function and registration. Each button's handler
lives in the module that owns its flow, and each of those modules imports
REQUESTS_HUB from here, which registers the Hub as a side effect."""
from __future__ import annotations

from telegram import InlineKeyboardButton

from bot.callback_prefixes import (
    REQUESTS_BEHALF,
    REQUESTS_MINE,
    REQUESTS_NEW,
)
from bot.hub import HubView, register_hub
from bot.shared import admin_view

REQUESTS_HUB = "requests"


async def render_requests_hub(update, ctx) -> HubView:
    user = getattr(update, "effective_user", None)
    is_admin = user is not None and admin_view(update, ctx)
    buttons = [
        InlineKeyboardButton("➕ New request", callback_data=REQUESTS_NEW),
        InlineKeyboardButton("📥 All requests" if is_admin else "📥 My requests",
                             callback_data=REQUESTS_MINE),
    ]
    text = ("🎬 <b>Requests</b>\nAsk for a movie or show, or check on "
            + ("every User's requests." if is_admin else "your requests."))
    if is_admin:
        buttons.append(InlineKeyboardButton("👥 Request for someone",
                                            callback_data=REQUESTS_BEHALF))
        text += " As the Admin you can also request for a Linked user."
    return HubView(text=text, buttons=buttons)


register_hub(REQUESTS_HUB, "Requests", render_requests_hub)
