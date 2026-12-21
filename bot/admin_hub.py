"""The Admin Hub (/admin): Invite, Shares, Status, Broadcast, Digests and
Settings, for the Admin in a DM only. See ADR 0009 and the Hub, Share, Invite
and Uninvite entries in GLOSSARY.md.

Holds the Hub's render function, its registration, /admin itself and the
Admin-and-DM gate that the Admin commands and the Hub's Invite, Shares,
Status, Broadcast, Digests, Settings and Downloads buttons run first (the
Share confirm card's Remove and Keep check Admin only). The button handlers live in the modules
that own their flows (bot.invite_flow for Invite and Shares, bot.app for
Status, bot.broadcast for Broadcast, bot.digest_admin for Digests,
bot.settings_admin for Settings, bot.downloads for the Downloads button shown
when SABnzbd is linked), and each imports ADMIN_HUB from here, which registers
the Hub as a side effect."""
from __future__ import annotations

from telegram import InlineKeyboardButton

from bot.callback_prefixes import (ADMIN_DIGESTS, ADMIN_INVITE, ADMIN_SETTINGS,
                                   ADMIN_SHARES, ADMIN_STATUS, BROADCAST_START,
                                   DOWNLOADS_VIEW)
from bot.hub import HubView, register_hub, send_hub

ADMIN_HUB = "admin"


def admin_button_sentence(bot_data) -> str:
    """One sentence naming what the Admin Hub's buttons do, for the hub's own
    text and the /help guide. Downloads shows only with the downloader and
    Now playing only with the watch stats connection."""
    downloads = (" Downloads shows and controls the download queue."
                 if bot_data.get("sabnzbd") else "")
    playing = " (with Now playing)" if bot_data.get("tautulli") is not None else ""
    return ("Invite someone to Plex, see and remove Shares, check Status"
            f"{playing}, send a Broadcast to every Linked user, set "
            f"the Digests and change Settings.{downloads}")


async def render_admin_hub(update, ctx) -> HubView:
    buttons = [
        InlineKeyboardButton("📨 Invite", callback_data=ADMIN_INVITE),
        InlineKeyboardButton("👥 Shares", callback_data=f"{ADMIN_SHARES}:0"),
        InlineKeyboardButton("📶 Status", callback_data=ADMIN_STATUS),
        InlineKeyboardButton("📣 Broadcast", callback_data=BROADCAST_START),
        InlineKeyboardButton("📰 Digests", callback_data=ADMIN_DIGESTS),
        InlineKeyboardButton("⚙️ Settings", callback_data=ADMIN_SETTINGS),
    ]
    if ctx.bot_data.get("sabnzbd"):
        buttons.append(InlineKeyboardButton("⏯ Downloads",
                                            callback_data=DOWNLOADS_VIEW))
    return HubView(
        text=f"🛠 <b>Admin</b>\n{admin_button_sentence(ctx.bot_data)}",
        buttons=buttons,
    )


register_hub(ADMIN_HUB, "Admin", render_admin_hub, admin_only=True)


async def refuse_outside_admin_dm(update, ctx) -> bool:
    """Refuse anyone but the Admin ("Admin only.") and the Admin outside a
    private chat ("DM me /admin"). A command gets the refusal as a reply, a
    button tap as a toast. Returns True when it refused."""
    if update.effective_user.id != ctx.bot_data.get("admin_id"):
        text = "Admin only."
    elif update.effective_chat.type != "private":
        text = "DM me /admin"
    else:
        return False
    q = update.callback_query
    if q is not None:
        await q.answer(text, show_alert=True)
    else:
        await update.effective_message.reply_text(text)
    return True


async def cmd_admin(update, ctx) -> None:
    if await refuse_outside_admin_dm(update, ctx):
        return
    await send_hub(update, ctx, ADMIN_HUB)
