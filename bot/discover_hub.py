"""The Discover Hub (/discover with no title): Search, Trending, Coming this
week and My subscriptions. See ADR 0009 and the Hub entry in GLOSSARY.md.

Holds only the Hub's render function and registration. Each button's handler
lives in the module that owns its flow, and each of those modules imports
DISCOVER_HUB from here, which registers the Hub as a side effect."""
from __future__ import annotations

from telegram import InlineKeyboardButton

from bot.callback_prefixes import (
    DISCOVER_SEARCH,
    DISCOVER_SUBS,
    DISCOVER_TRENDING,
    DISCOVER_WEEK,
)
from bot.digest import is_linked
from bot.hub import HubView, register_hub
from bot.notifications import subscriptions_live

DISCOVER_HUB = "discover"


async def render_discover_hub(update, ctx) -> HubView:
    buttons = [
        InlineKeyboardButton("🔎 Search", callback_data=DISCOVER_SEARCH),
        InlineKeyboardButton("🔥 Trending", callback_data=DISCOVER_TRENDING),
        InlineKeyboardButton("🗓 Coming this week",
                             callback_data=DISCOVER_WEEK),
    ]
    text = ("🔎 <b>Discover</b>\nSearch for a movie or show, browse what's "
            "trending or coming this week, and open a title to Subscribe to it.")
    user = getattr(update, "effective_user", None)
    if (subscriptions_live(ctx.bot_data) and user is not None
            and await is_linked(ctx, user.id)):
        buttons.append(InlineKeyboardButton("🔔 My subscriptions",
                                            callback_data=DISCOVER_SUBS))
        text += " My subscriptions lists what you already Subscribe to."
    return HubView(text=text, buttons=buttons)


register_hub(DISCOVER_HUB, "Discover", render_discover_hub)
