"""The help guide shown by /help and, after its greeting, by /start.

One paragraph each for Requests, Tickets and Account in Users' words, naming
the features inside them and leaving out whatever this server has off or not
connected, plus one for the Admin Hub when the viewer is the Admin. The old
typed-command lines are gone from the text; every typed command still works
(ADR 0009). See the Hub, Subscription, Digest and Coming soon entries in
GLOSSARY.md.

build_help reads the server state from bot_data (the watch stats and subtitle
connections, the Digest and Coming soon switches, Auto-fix eligibility,
the downloader) and the viewer from the Link store, and returns HTML."""
from __future__ import annotations

import logging

from bot.admin_hub import admin_button_sentence
from bot.digest import is_linked
from bot.notifications import (auto_subscribe_live, coming_soon_live,
                               digest_live, subscriptions_live)
from bot.shared import follow_pings_off, subscription_dms_off

logger = logging.getLogger("usher")

_REQUESTS = (
    "🎬 <b>Requests</b> (/request)\n"
    "Ask for a movie or show and see My requests.")
_DISCOVER = (
    "🔎 <b>Discover</b> (/discover)\n"
    "Search for a movie or show, browse Trending and see what is Coming "
    "this week.{stats} Tap a title to open its page.{subscribe}")


def _subscribe_text(bot_data) -> str:
    """What Subscribe does on this server, from the Admin's two notices read
    now: the arrival DM and the new-episode pings. Empty when both are off."""
    if not subscriptions_live(bot_data):
        return ""
    if follow_pings_off(bot_data):
        return " Tap Subscribe on a title to hear about it. Once when it arrives."
    if subscription_dms_off(bot_data):
        return " Tap Subscribe on a show to hear about each new episode."
    return (" Tap Subscribe on a title to hear about it. For a movie, once "
            "when it arrives. For a show, when it arrives and about each new "
            "episode after.")


_TICKETS = (
    "🎫 <b>Tickets</b> (/tickets)\n"
    "Report a problem with a movie or show and check how your report is "
    "going.{autofix}")
_AUTOFIX_LINE = " On some problems you can fix it yourself with Auto-fix."
_ADMIN_TICKETS = (
    "🎫 <b>Tickets</b> (/tickets)\n"
    "Report a problem with a movie or show and see every Ticket. Open one "
    "and tap Fix to fix it yourself.")
_ASK_ADMIN_LINE = (" If a fix brings back the same file or does not help, "
                   "you can Ask the Admin.")
_DIGEST_LINE = ("The Digest lists the new movies and shows added to the "
                "server.")
_COMING_SOON_LINE = ("Coming soon lists the titles others have asked for "
                     "that are not here yet.")
_UNLINKED = ("Link your Plex account first: open /account and tap Link. "
             "Then your requests and tickets are made as you.")


_UNLINKED_BROKEN = ("Your Plex link can't be used anymore. Open /account, tap "
                    "Unlink, then tap Link to sign in again.")


async def _link_row_exists(ctx, user_id: int) -> bool:
    """True when a Link row is stored although is_linked reads it as not
    Linked (its token can't be decrypted, or it holds none): /account offers
    only Unlink for it."""
    try:
        return await ctx.bot_data["store"].get(user_id) is not None
    except Exception:
        return False


def can_autofix(bot_data, user_id: int) -> bool:
    """True when this User may use Auto-fix: anyone while Allow all users is
    on, or a User on the Auto-fix list, and the server has a download manager
    for a movie or a show. The Admin fixes from the Fix menu, not Auto-fix."""
    if bot_data.get("radarr") is None and bot_data.get("sonarr") is None:
        return False
    if user_id == bot_data.get("admin_id"):
        return False
    return (bool(bot_data.get("autofix_allow_all"))
            or user_id in (bot_data.get("allowlist") or ()))


def _join_names(parts: list[str]) -> str:
    """"A", "A and B", "A, B, and C"."""
    if len(parts) < 3:
        return " and ".join(parts)
    return ", ".join(parts[:-1]) + ", and " + parts[-1]


def _account_paragraph(bot_data, linked: bool) -> str:
    if not linked:
        # Notifications refuses an unlinked person: leave it out.
        return "👤 <b>Account</b> (/account)\nYour Plex link."
    parts = []
    if subscriptions_live(bot_data):
        parts.append("Subscriptions")
    if digest_live(bot_data):
        parts.append("the Digest")
    if coming_soon_live(bot_data):
        parts.append("Coming soon")
    notif = "Notifications"
    if parts:
        notif += f" ({_join_names(parts)})"
    text = f"👤 <b>Account</b> (/account)\nYour Plex link and {notif}."
    if bot_data.get("bazarr") is not None:
        text += " Subtitles sets the languages you want."
    if auto_subscribe_live(bot_data) and subscriptions_live(bot_data):
        text += (" Automatic subscriptions, on the Subscriptions page, "
                 "subscribes you to the shows you keep watching.")
    if digest_live(bot_data):
        text += f" {_DIGEST_LINE}"
    if coming_soon_live(bot_data):
        text += f" {_COMING_SOON_LINE}"
    return text


def _admin_paragraph(bot_data) -> str:
    return (
        "🛠 <b>Admin</b> (/admin, in a DM)\n"
        f"{admin_button_sentence(bot_data)}\n"
        "The other Hubs have more for you: Request for someone in Requests, "
        "the Fix menu on a Ticket, and Access asks, which arrive as a "
        "message with Approve (or Tell them to accept) and Ignore.")


async def build_help(ctx, user_id: int, *, in_group: bool = False,
                     status: str | None = None) -> str:
    """The guide for one viewer, as HTML.

    The Admin also gets the Admin paragraph: in a DM with `status` (the
    connection status block, ready to show) first, in a group a pointer at
    /status instead. A User who is not Linked, the Admin aside, is told to
    link first."""
    bot_data = ctx.bot_data
    is_admin = user_id == bot_data.get("admin_id")
    blocks = []
    try:
        linked = await is_linked(ctx, user_id)
    except Exception:
        logger.warning("Help could not read the Link for user %s; "
                       "skipping the link first line", user_id,
                       exc_info=True)
        linked = True
    if is_admin:
        if in_group:
            blocks.append("DM me /status for the connection status.")
        elif status is not None:
            blocks.append("<b>Connection status:</b>\n" + status)
    elif not linked:
        blocks.append(_UNLINKED_BROKEN if await _link_row_exists(ctx, user_id)
                      else _UNLINKED)
    stats = (" My stats, on the Trending list, shows what you have watched."
             if bot_data.get("tautulli") is not None else "")
    autofix = ""
    if can_autofix(bot_data, user_id):
        autofix = _AUTOFIX_LINE + _ASK_ADMIN_LINE
    blocks.append(_REQUESTS)
    blocks.append(_DISCOVER.format(stats=stats, subscribe=_subscribe_text(bot_data)))
    blocks.append(_ADMIN_TICKETS if is_admin
                  else _TICKETS.format(autofix=autofix))
    blocks.append(_account_paragraph(bot_data, linked))
    if is_admin:
        blocks.append(_admin_paragraph(bot_data))
    return "\n\n".join(blocks)
