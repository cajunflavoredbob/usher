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

from bot.digest import is_linked
from bot.notifications import (auto_subscribe_live, coming_soon_live,
                               digest_live, subscriptions_live)

_REQUESTS = (
    "🎬 <b>Requests</b> (/request)\n"
    "Ask for a movie or show, see My requests, browse Trending and see "
    "what is Coming this week.{stats} Tap Subscribe on a title to hear about "
    "it. For a movie, once when it arrives. For a show, when it arrives and "
    "about each new episode after.")
_TICKETS = (
    "🎫 <b>Tickets</b> (/tickets)\n"
    "Report a problem with a movie or show and check how your report is "
    "going.{autofix} If a fix does not help, you can Ask the Admin to try a "
    "different version.")
_DIGEST_LINE = ("The Digest lists the new movies and shows added to the "
                "server.")
_COMING_SOON_LINE = ("Coming soon lists the titles others have asked for "
                     "that are not here yet.")
_UNLINKED = ("Link your Plex account first: open /account and tap Link. "
             "Then your requests and tickets are made as you.")


def can_autofix(bot_data, user_id: int) -> bool:
    """True when this User may use Auto-fix: the Admin, anyone while Allow all
    users is on, or a User on the Auto-fix list, and the server has a download
    manager for a movie or a show."""
    if bot_data.get("radarr") is None and bot_data.get("sonarr") is None:
        return False
    return (user_id == bot_data.get("admin_id")
            or bool(bot_data.get("autofix_allow_all"))
            or user_id in (bot_data.get("allowlist") or ()))


def _account_paragraph(bot_data) -> str:
    parts = []
    if subscriptions_live(bot_data):
        parts.append("Subscriptions")
    if digest_live(bot_data):
        parts.append("the Digest")
    if coming_soon_live(bot_data):
        parts.append("Coming soon")
    if len(parts) > 1:
        parts[-1] = "and " + parts[-1]
    notif = "Notifications"
    if parts:
        notif += f" ({', '.join(parts) if len(parts) > 2 else ' '.join(parts)})"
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
    downloads = (" Downloads shows and controls the download queue."
                 if bot_data.get("sabnzbd") else "")
    return (
        "🛠 <b>Admin</b> (/admin, in a DM)\n"
        "Invite someone to Plex, see and remove Shares, check Status (with "
        "Now playing), send a Broadcast to every Linked user, set the "
        f"Digests and change Settings.{downloads}\n"
        "The other Hubs have more for you: Request for someone in Requests, "
        "the Fix menu on a Ticket, and Access asks, which arrive as a "
        "message with Approve and Ignore.")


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
    if is_admin:
        if in_group:
            blocks.append("DM me /status for the connection status.")
        elif status is not None:
            blocks.append("<b>Connection status:</b>\n" + status)
    elif not await is_linked(ctx, user_id):
        blocks.append(_UNLINKED)
    stats = (" My stats, on the Trending list, shows what you have watched."
             if bot_data.get("tautulli") is not None else "")
    autofix = (" On some problems you can fix it yourself with Auto-fix."
               if can_autofix(bot_data, user_id) else "")
    blocks.append(_REQUESTS.format(stats=stats))
    blocks.append(_TICKETS.format(autofix=autofix))
    blocks.append(_account_paragraph(bot_data))
    if is_admin:
        blocks.append(_admin_paragraph(bot_data))
    return "\n\n".join(blocks)
