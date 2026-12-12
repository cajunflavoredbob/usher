"""The intro a user's first Digest (and, later, first Coming soon) opens with.

It is built from what the caller passes in, so each message type supplies its
own title, one-line description and schedule lines. Whether a user has seen it
is kept per user and feature in the store (intro_seen); the caller marks it
seen only after the message that carried it went out."""
from __future__ import annotations

import html

from telegram import InlineKeyboardButton

from bot.callback_prefixes import NOTIFY_OPEN


def intro_text(title: str, what: str, schedule_lines: list[str]) -> str:
    """The intro's HTML: a heading, what the message is, the schedule lines
    the Admin offers, and where to change it."""
    parts = [f"👋 <b>{html.escape(title)}</b>", html.escape(what)]
    if schedule_lines:
        parts.append("\n".join(html.escape(line) for line in schedule_lines))
    parts.append("Change this any time in /account → Notifications.")
    return "\n\n".join(parts) + "\n\n"


def settings_button() -> InlineKeyboardButton:
    """The one button an intro carries: it opens the user's Notifications
    menu in a new message, so the message it sits on stays."""
    return InlineKeyboardButton("⚙️ Notification settings",
                                callback_data=NOTIFY_OPEN)
