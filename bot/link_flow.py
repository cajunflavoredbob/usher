"""Plex /link flow + /unlink command, and the Account Hub (/account) with its
Link and Unlink buttons."""
from __future__ import annotations

import asyncio
import html
import logging
import secrets
from typing import Optional

from telegram import (
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    TypeHandler,
)

from http_util import user_friendly_message
from procutil import restart_pending
from plex import PlexClient
from seerr import SeerrClient, plex_sign_in_rejected
from store import UserStore

from bot.access_asks import (forget_sign_in, offer_markup, remember_sign_in,
                             share_state)
from bot.auto_retry import is_admin_chat
from bot.callback_prefixes import (
    ACCOUNT_LINK,
    ACCOUNT_NOTICES,
    ACCOUNT_SUBTITLES,
    ACCOUNT_UNLINK,
    ACCOUNT_UNLINK_GO,
    ACCOUNT_UNLINK_KEEP,
    HUB_RETRY,
    LINK_AGAIN,
    LINK_CONSENT,
    LINK_HELP,
    LINK_PLATFORM,
    RELINK,
)
from bot.hub import (
    HubView,
    back_button,
    end_flow,
    end_markup,
    HUBS,
    hub_origin,
    message_hub,
    register_hub,
    send_hub,
    set_hub_origin,
    try_again_button,
)
from bot.settings_save import refresh_autofix
from bot.shared import (
    AWAIT_LINK_CONSENT,
    AWAIT_PLATFORM_CHOICE,
    edit_or_send,
    flow_step_is_stale,
    require_seerr,
    record_btn,
    run_relink_resume,
    track_flow_generation,
    timeout_is_live,
    user_in_conversation,
)
from const import (
    LINK_FLOW_TIMEOUT_S,
    PLEX_POLL_FAILURE_WARN_THRESHOLD,
    PLEX_POLL_INTERVAL_S,
    PLEX_POLL_MAX_BACKOFF_S,
    PLEX_STRONG_PIN_MAX_ITERS,
    PLEX_WEAK_PIN_MAX_ITERS,
)

logger = logging.getLogger("usher")

async def _link_timeout(update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Conversation_timeout handler. Clears link_active_loop so an abandoned
    link flow doesn't keep an orphaned poll alive in user_data."""
    if not timeout_is_live(ctx, update, "link"):
        return ConversationHandler.END
    ctx.user_data.pop("link_active_loop", None)
    ctx.user_data.pop(LINK_RETRY_KEY, None)
    set_hub_origin(ctx, None)
    return ConversationHandler.END


def _link_conversation() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[
            CommandHandler("link", cmd_link),
            # Account Hub buttons: Link, and Try again after a PIN failure.
            CallbackQueryHandler(account_link, pattern=fr"^{ACCOUNT_LINK}$"),
            # Try again after a typed /link's failed sign-in
            CallbackQueryHandler(link_again, pattern=fr"^{LINK_AGAIN}$"),
            CallbackQueryHandler(
                hub_retry_linkplat,
                pattern=fr"^{HUB_RETRY}:linkplat:(desktop|mobile)$"),
            # Revoked-token recovery button (bot.shared.prompt_plex_relink)
            CallbackQueryHandler(cmd_relink, pattern=fr"^{RELINK}$"),
            # Cancel under a sign-in step whose conversation has ended
            # (the code-entry fallback's message).
            CallbackQueryHandler(link_cancel, pattern=fr"^{LINK_CONSENT}:no$"),
        ],
        states={
            AWAIT_LINK_CONSENT: [CallbackQueryHandler(cmd_link_consent, pattern=fr"^{LINK_CONSENT}:")],
            AWAIT_PLATFORM_CHOICE: [CallbackQueryHandler(cmd_link_platform, pattern=fr"^{LINK_PLATFORM}:")],
            # TypeHandler, not MessageHandler(filters.ALL): PTB's message filters
            # reject callback-query updates, so a MessageHandler TIMEOUT
            # never fires when the flow was abandoned at a button step.
            ConversationHandler.TIMEOUT: [TypeHandler(Update, _link_timeout)],
        },
        fallbacks=[
            CommandHandler("cancel", link_cancel),
            # Cancel under the platform and sign-in steps.
            CallbackQueryHandler(link_cancel, pattern=fr"^{LINK_CONSENT}:no$"),
        ],
        per_user=True,
        per_chat=True,
        allow_reentry=True,
        name="link",
        persistent=False,
        conversation_timeout=LINK_FLOW_TIMEOUT_S,  # 30 min covers the 28-min strong-PIN window
    )


def _cancel_row() -> list[InlineKeyboardButton]:
    """The 🛑 Cancel row under the platform and sign-in steps (the consent
    step's own Cancel callback)."""
    return [InlineKeyboardButton("🛑 Cancel", callback_data=f"{LINK_CONSENT}:no")]


def _platform_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💻 Desktop", callback_data=f"{LINK_PLATFORM}:desktop"),
         InlineKeyboardButton("📱 iOS / Android", callback_data=f"{LINK_PLATFORM}:mobile")],
        _cancel_row(),
    ])


def _consent_prompt() -> tuple[str, InlineKeyboardMarkup]:
    rows = [[
        InlineKeyboardButton("✅ Yes, continue", callback_data=f"{LINK_CONSENT}:yes"),
        InlineKeyboardButton("🛑 Cancel", callback_data=f"{LINK_CONSENT}:no"),
    ]]
    return (
        "Sign in with Plex so your requests and tickets are tagged as you.\n\n"
        "You can use /unlink anytime to remove access.\n\n"
        "Continue?",
        InlineKeyboardMarkup(rows),
    )


async def cmd_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    # A typed /link is never a Hub flow, even if a Hub left its mark behind.
    set_hub_origin(ctx, None)
    msg = update.effective_message
    if msg.chat.type != ChatType.PRIVATE:
        await msg.reply_text("Please DM me to link your account.")
        return ConversationHandler.END
    if await require_seerr(update, ctx) is None:
        return ConversationHandler.END
    text, markup = _consent_prompt()
    # Record with the button gate, or it rejects every tap as stale for any
    # user who already has recorded button messages (e.g. ticket DMs).
    sent = await msg.reply_text(text, reply_markup=markup)
    record_btn(ctx.application, update.effective_user.id, sent)
    return AWAIT_LINK_CONSENT


async def account_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Account Hub 'Link' tap: the same consent step as /link, edited into
    the Hub message, with the Hub recorded as this flow's origin."""
    q = update.callback_query
    await q.answer()
    if update.effective_message.chat.type != ChatType.PRIVATE:
        sent = await edit_or_send(q, "Please DM me to link your account.",
                                  reply_markup=end_markup("account"))
        record_btn(ctx.application, update.effective_user.id, sent)
        return ConversationHandler.END
    if await require_seerr(update, ctx, reply_markup=end_markup("account")) is None:
        return ConversationHandler.END
    set_hub_origin(ctx, "account")
    text, markup = _consent_prompt()
    sent = await edit_or_send(q, text, reply_markup=markup)
    record_btn(ctx.application, update.effective_user.id, sent)
    return AWAIT_LINK_CONSENT


async def link_again(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Try again on a typed /link's failed sign-in: the consent step again,
    edited into the tapped message, with no Hub origin."""
    q = update.callback_query
    await q.answer()
    if await _refuse_non_private(update):
        return ConversationHandler.END
    set_hub_origin(ctx, None)
    if await require_seerr(update, ctx) is None:
        return ConversationHandler.END
    text, markup = _consent_prompt()
    sent = await edit_or_send(q, text, reply_markup=markup)
    record_btn(ctx.application, update.effective_user.id, sent)
    return AWAIT_LINK_CONSENT


async def _refuse_non_private(update: Update) -> bool:
    """True (after replying) when the tap came from a group: the Plex sign-in
    URL or PIN code must never be shown where another member can use it."""
    if update.effective_chat.type == ChatType.PRIVATE:
        return False
    await update.effective_message.reply_text("Please DM me to link your account.")
    return True


async def cmd_relink(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """'Sign in to Plex again' tap (revoked-token recovery): drop straight
    into the platform-choice step. The consent step
    is skipped -- tapping the recovery button IS the consent."""
    q = update.callback_query
    await q.answer()
    if await _refuse_non_private(update):
        return ConversationHandler.END
    set_hub_origin(ctx, None)
    if await require_seerr(update, ctx) is None:
        return ConversationHandler.END
    # The old link stays until _finalize_link stores the new one: Seerr's
    # "Unable to authenticate." also comes back for plex.tv outages, and
    # unlinking here would strand a working user on a transient failure.
    kb = _platform_keyboard()
    sent = await q.edit_message_text(
        "🔓 Your old Plex sign-in is no longer valid.\n\n"
        "Now let's get you signed back in. Where are you using Telegram?",
        reply_markup=kb,
    )
    record_btn(ctx.application, update.effective_user.id, sent)
    return AWAIT_PLATFORM_CHOICE


async def cmd_link_consent(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    choice = q.data.split(":")[1]
    if choice == "no":
        ctx.user_data.pop("relink_resume", None)
        await end_flow(update, ctx, "Cancelled.", hub_origin(ctx),
                       typed_text="Cancelled. /link to try again later.")
        return ConversationHandler.END
    kb = _platform_keyboard()
    sent = await q.edit_message_text(
        "Where are you using Telegram?",
        reply_markup=kb,
    )
    record_btn(ctx.application, update.effective_user.id, sent)
    return AWAIT_PLATFORM_CHOICE


LINK_RETRY_KEY = "link_retry_ok"
RESTARTING_TEXT = "Usher is restarting. Run /link again in a minute."


def _restarting(ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    """True when _poll_with_cancel gave up because a restart is scheduled."""
    return restart_pending() or bool(ctx.application.bot_data.get("shutting_down"))


async def _poll_with_cancel(plex: PlexClient, pin_id: int, max_iters: int,
                            ctx: ContextTypes.DEFAULT_TYPE, loop_id: str,
                            chat_id: Optional[int] = None) -> Optional[str]:
    """Poll Plex until a token is returned, this loop is superseded by a newer
    one (link_active_loop changes), or max_iters is exhausted. The loop_id
    pattern is race-free: a new loop overwrites link_active_loop, and any
    older loops bail on their next check. No reset is needed.

    On consecutive failures (Plex API down), backs off from 3s -> 6s -> 12s
    and DMs the user once after 5 in a row so they don't think the bot is
    silently broken.
    """
    consecutive_failures = 0
    warned_user = False
    for _ in range(max_iters):
        if ctx.user_data.get("link_active_loop") != loop_id:
            return None
        # A scheduled restart must not wait out the poll (PTB's stop() waits
        # for in-flight update tasks).
        if _restarting(ctx):
            return None
        sleep_s = min(
            PLEX_POLL_MAX_BACKOFF_S,
            PLEX_POLL_INTERVAL_S * (2 ** min(consecutive_failures, 2)),
        )
        await asyncio.sleep(sleep_s)
        try:
            token = await plex.poll_pin(pin_id)
            consecutive_failures = 0
            if token:
                if ctx.user_data.get("link_active_loop") != loop_id:
                    return None
                return token
        except Exception:
            consecutive_failures += 1
            logger.exception("poll_pin failed (will retry; %d in a row)",
                             consecutive_failures)
            if (consecutive_failures == PLEX_POLL_FAILURE_WARN_THRESHOLD
                    and not warned_user and chat_id is not None):
                warned_user = True
                try:
                    await ctx.bot.send_message(
                        chat_id=chat_id,
                        text=("⚠️ Plex's API isn't responding right now. Still trying, "
                              "I'll let you know if a token comes through. If you've "
                              "already approved in Plex, sit tight."),
                    )
                except Exception as exc:
                    logger.exception("couldn't send Plex-down warning to %s", chat_id, exc_info=exc)
    return None


def _end_kwargs(hub: Optional[str], retry: Optional[str] = None) -> dict:
    """send_message kwargs for a message that ends a flow: the Hub's end
    markup, or nothing for a typed flow."""
    return {} if hub is None else {"reply_markup": end_markup(hub, retry)}


async def _add_to_autofix_list(ctx: ContextTypes.DEFAULT_TYPE,
                               tg_id: int) -> None:
    """With "Add new Linked users to the Auto-fix list" on, put a new Link's
    Telegram ID on the Auto-fix list unless it is already there. A save that
    raises is logged. A save that raises or returns False puts the list back,
    unless the Admin changed it meanwhile; the Link itself stands."""
    settings_store = ctx.bot_data["settings_store"]
    cfg = settings_store.settings
    if (not cfg.autofix_add_new_linked or _is_admin(ctx, tg_id)
            or tg_id in cfg.allowed_autofix_telegram_ids):
        return
    before = cfg.allowed_autofix_telegram_ids
    mine = [*before, tg_id]
    cfg.allowed_autofix_telegram_ids = mine
    try:
        saved = await settings_store.save_async()
    except Exception:
        logger.exception("Adding %s to the Auto-fix list: saving failed", tg_id)
        saved = None
    if (not saved and cfg.allowed_autofix_telegram_ids is mine
            and mine == [*before, tg_id]):
        cfg.allowed_autofix_telegram_ids = before
    if saved:
        refresh_autofix(ctx.bot_data)


def _is_admin(ctx: ContextTypes.DEFAULT_TYPE, tg_id: int) -> bool:
    return is_admin_chat(ctx.bot_data.get("admin_id"), tg_id)


async def _refused_invite_state(ctx: ContextTypes.DEFAULT_TYPE, tg_id: int,
                                auth_token: str) -> Optional[str]:
    """What the refusal can say about an Invite: "pending" (one is listed, not
    accepted), "answered" (this person's Access ask for this Plex account was
    closed as approved and no accepted Share is listed) or None. None too
    when the account or the ask can't be read."""
    try:
        account = await ctx.bot_data["plex"].get_account(auth_token)
        state = await share_state(ctx, account.email, account.username)
        if state in ("pending", "accepted"):
            return "pending" if state == "pending" else None
        ask = await ctx.bot_data["store"].get_access_ask_for(tg_id)
    except Exception as exc:
        logger.info("refused sign-in: Invite state not read: %s", exc)
        return None
    if ask is None or ask.status != "approved":
        return None
    same = any(mine and mine.lower() == (asked or "").lower()
               for mine, asked in ((account.email, ask.plex_email),
                                   (account.username, ask.plex_username)))
    return "answered" if same else None


def _try_again_markup(hub: Optional[str], retry: str) -> InlineKeyboardMarkup:
    """Try again (plus the Hub's back button when started from a Hub)."""
    if hub is not None:
        return end_markup(hub, retry)
    return InlineKeyboardMarkup([[try_again_button(retry)]])


async def _finalize_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                         auth_token: str, *, hub: Optional[str] = None) -> None:
    """Shared post-auth path: Seerr login + persist link + success/failure reply."""
    plex: PlexClient = ctx.bot_data["plex"]
    seerr: SeerrClient = ctx.bot_data["seerr"]
    store: UserStore = ctx.bot_data["store"]
    chat_id = update.effective_chat.id
    tg_id = update.effective_user.id

    try:
        seerr_id, display = await seerr.login_with_plex(auth_token)
    except Exception as exc:
        logger.exception("seerr login_with_plex failed")
        is_admin = _is_admin(ctx, tg_id)
        retry = ACCOUNT_LINK if hub else LINK_AGAIN
        if not plex_sign_in_rejected(exc):
            # An outage, not a refusal: nothing about sharing, no ask.
            forget_sign_in(ctx)
            if is_admin:
                text = ("✓ Plex authorized you, but the request system didn't "
                        f"answer the sign-in. {user_friendly_message(exc, admin=True)}")
            else:
                text = ("✓ Plex authorized you, but the request service isn't "
                        "responding right now. Try again in a minute.")
            markup = _try_again_markup(hub, retry)
        elif is_admin:
            # The Admin never asks themself for access.
            forget_sign_in(ctx)
            text = ("✓ Plex authorized you, but the request system didn't "
                    "accept the sign-in. Check its connection in Usher, or "
                    "sign in with the Plex account that owns this server.")
            markup = _try_again_markup(hub, retry)
        elif (invite := await _refused_invite_state(
                ctx, tg_id, auth_token)) == "pending":
            forget_sign_in(ctx)
            text = ("✓ Plex authorized you, but you haven't accepted your "
                    "Invite to this server yet.\n\n"
                    "Accept it in Plex first (check your email), then tap "
                    "Try again.")
            markup = _try_again_markup(hub, retry)
        else:
            # Keep the fresh sign-in in memory so "Ask for access" can read
            # the person's Plex username and email if they tap and confirm.
            remember_sign_in(ctx, auth_token, hub)
            if invite == "answered":
                detail = ("The Admin already answered your ask. If Plex "
                          "emailed you an Invite, accept it first, then /link "
                          "again. If you can't find it, ask for access again.")
            else:
                detail = ("If Plex emailed you an Invite, accept it first, "
                          "then /link again. If not, your Plex account "
                          "probably isn't shared on this server yet. Ask the "
                          "admin to invite you.")
            text = ("✓ Plex authorized you, but this server didn't accept "
                    f"the sign-in.\n\n{detail}")
            markup = offer_markup(hub, ACCOUNT_LINK if hub else None)
        sent = await ctx.bot.send_message(chat_id=chat_id, text=text,
                                          reply_markup=markup)
        record_btn(ctx.application, tg_id, sent)
        return

    forget_sign_in(ctx)
    try:
        plex_user = await plex.get_user(auth_token)
    except Exception:
        logger.exception("plex get_user failed")
        plex_user = None

    if plex_user is None:
        # The Seerr display name is not a Plex username; storing it would let
        # a Share removal by username unlink the wrong person. Store none
        # (link_with_plex then keeps a re-link's stored username and uuid).
        logger.warning("Linking %s without a Plex username: plex.tv user "
                       "lookup failed", tg_id)
    # Read before the write: only a Link that did not exist counts as new.
    try:
        is_new_link = await store.get(tg_id) is None
    except Exception:
        logger.exception("Reading the Link of %s failed; adding nobody to "
                         "the Auto-fix list", tg_id)
        is_new_link = False
    await store.link_with_plex(
        telegram_id=tg_id,
        seerr_id=seerr_id,
        seerr_display=display,
        plex_token=auth_token,
        plex_uuid=plex_user.uuid if plex_user else "",
        plex_username=plex_user.username if plex_user else "",
        plex_account_id=plex_user.id if plex_user else None,
    )
    if is_new_link:
        await _add_to_autofix_list(ctx, tg_id)

    # HTML + escape: a Plex display name containing `_` or `*` makes
    # Telegram reject the Markdown send. The link is ALREADY STORED at this
    # point -- a lost message here left the user assuming failure and
    # retrying.
    sent = await ctx.bot.send_message(
        chat_id=chat_id,
        text=(
            f"✅ Linked as <b>{html.escape(display)}</b>.\n\n"
            "You can now /request, /requests, /issue and /tickets."
        ),
        parse_mode="HTML",
        **_end_kwargs(hub),
    )
    if hub is not None:
        record_btn(ctx.application, tg_id, sent)

    # If a revoked token interrupted an action (Ticket submit, close, comment),
    # pick it back up now that the fresh token is stored.
    await run_relink_resume(update, ctx)


async def cmd_link_platform(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Handles the platform-choice tap: issues a strong PIN and starts polling."""
    q = update.callback_query
    await q.answer()
    platform = q.data.split(":")[1]  # "desktop" or "mobile"
    return await _start_plex_auth(update, ctx, platform)


async def hub_retry_linkplat(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """'Try again' after a strong-PIN failure or timeout in a flow started from
    the Account Hub: re-run the PIN step for the same platform."""
    q = update.callback_query
    await q.answer()
    if await _refuse_non_private(update):
        return ConversationHandler.END
    platform = q.data.split(":")[2]
    set_hub_origin(ctx, "account")
    return await _start_plex_auth(update, ctx, platform)


async def _start_plex_auth(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                           platform: str) -> int:
    """Issue a strong PIN for `platform` ("desktop" or "mobile") and poll."""
    q = update.callback_query
    hub = hub_origin(ctx)
    retry = f"{HUB_RETRY}:linkplat:{platform}"
    plex: PlexClient = ctx.bot_data["plex"]
    try:
        pin = await plex.request_pin(strong=True)
    except Exception as exc:
        logger.exception("plex request_pin failed")
        if flow_step_is_stale(ctx):
            return ConversationHandler.END  # the user has moved on
        await end_flow(update, ctx,
                       "Couldn't start Plex auth. " + user_friendly_message(
                           exc, admin=_is_admin(ctx, update.effective_user.id)),
                       hub, retry)
        return ConversationHandler.END

    if flow_step_is_stale(ctx):
        return ConversationHandler.END  # a newer command ended this flow
    loop_id = secrets.token_hex(8)
    ctx.user_data["link_active_loop"] = loop_id
    ctx.user_data.pop(LINK_RETRY_KEY, None)

    if platform == "desktop":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🌐 Open Plex authorization", url=pin.auth_url)],
            [InlineKeyboardButton("❌ Having trouble?", callback_data=LINK_HELP)],
            _cancel_row(),
        ])
        text = "Authorize Usher in Plex:\n\nSign in and tap Allow."
    else:  # mobile
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📋 Copy auth link",
                                  copy_text=CopyTextButton(text=pin.auth_url))],
            [InlineKeyboardButton("❌ Didn't work?", callback_data=LINK_HELP)],
            _cancel_row(),
        ])
        text = "Tap to copy the auth link, then paste it into a browser."

    sent = await q.edit_message_text(text, reply_markup=kb)
    # Re-record so the "Having trouble?" / "Didn't work?" fallback button
    # stays in the newest slot of the gate's history through the long
    # (up-to-28-min) auth wait.
    record_btn(ctx.application, update.effective_user.id, sent)

    # Strong PIN window: under the 30-min lifetime; see const.py.
    auth_token = await _poll_with_cancel(plex, pin.id,
                                         max_iters=PLEX_STRONG_PIN_MAX_ITERS,
                                         ctx=ctx, loop_id=loop_id,
                                         chat_id=update.effective_chat.id)
    if auth_token is None:
        if ctx.user_data.get("link_active_loop") != loop_id:
            # A newer loop (didnt_work fallback) has taken ownership; exit silently
            return ConversationHandler.END
        # Ours and over: leave no stale "live flow" mark for Didn't work?.
        ctx.user_data.pop("link_active_loop", None)
        if _restarting(ctx):
            await end_flow(update, ctx, RESTARTING_TEXT, hub, retry,
                           typed_text=RESTARTING_TEXT)
            return ConversationHandler.END
        await end_flow(update, ctx, "⏱️ Plex auth timed out.", hub, retry,
                       typed_text="⏱️ Plex auth timed out. /link to try again.")
        return ConversationHandler.END

    if ctx.user_data.get("link_active_loop") == loop_id:
        ctx.user_data.pop("link_active_loop", None)
    await _finalize_link(update, ctx, auth_token, hub=hub)
    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except TelegramError as exc:
        logger.debug("edit_message_reply_markup failed", exc_info=exc)
    return ConversationHandler.END


@track_flow_generation
async def cmd_link_didnt_work(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles 'Having trouble?' / 'Didn't work?' button. Fires OUTSIDE the
    conversation so it can interrupt an in-progress poll. Issues a weak PIN
    and starts a fresh poll loop."""
    q = update.callback_query
    if await _refuse_non_private(update):
        await q.answer()
        return
    # Live flow, or the Try again offered by this user's own weak-PIN timeout
    # (single use; a stray tap with neither marker is refused).
    # The marker holds the Hub whose timeout message carries that Try again.
    retry_hub = ctx.user_data.pop(LINK_RETRY_KEY, None)
    retry_ok = retry_hub is not None and retry_hub == hub_origin(ctx)
    if not ctx.user_data.get("link_active_loop") and not retry_ok:
        await q.answer("That sign-in has ended. Use /link to start again.")
        return
    await q.answer()
    hub = hub_origin(ctx)

    plex: PlexClient = ctx.bot_data["plex"]
    try:
        pin = await plex.request_pin(strong=False)
    except Exception as exc:
        logger.exception("plex request_pin failed (fallback)")
        if flow_step_is_stale(ctx):
            return  # the user has moved on
        text = "Couldn't get a fresh code. " + user_friendly_message(
            exc, admin=_is_admin(ctx, update.effective_user.id))
        if hub is not None:
            # This message offers Try again too; let that tap through.
            ctx.user_data[LINK_RETRY_KEY] = hub
        await end_flow(update, ctx, text, hub, LINK_HELP)
        return

    # Claim a new loop ID -- any prior poll will see this and exit on its
    # next check. No race because there's no reset-after-set sequence.
    if flow_step_is_stale(ctx):
        return  # a newer command ended this flow
    loop_id = secrets.token_hex(8)
    ctx.user_data["link_active_loop"] = loop_id

    code = pin.code.upper()
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("📋 Copy plex.tv/link",
                             copy_text=CopyTextButton(text="https://plex.tv/link")),
    ], _cancel_row()])
    # Tell the user to tap the copy button. Don't mention plex.tv/link in the
    # body text -- Telegram would auto-link it AND show a preview card. The
    # trailing line gives breathing room above the inline button.
    sent = await q.edit_message_text(
        f"Enter this code in the page from the button below:\n\n"
        f"*{code}*\n\n"
        f"Code expires in 15 minutes.",
        reply_markup=kb,
        parse_mode="Markdown",
        disable_web_page_preview=True,
    )
    record_btn(ctx.application, update.effective_user.id, sent)

    # Weak PIN window: under the 15-min lifetime; see const.py.
    auth_token = await _poll_with_cancel(plex, pin.id,
                                         max_iters=PLEX_WEAK_PIN_MAX_ITERS,
                                         ctx=ctx, loop_id=loop_id,
                                         chat_id=update.effective_chat.id)
    if auth_token is None:
        if ctx.user_data.get("link_active_loop") != loop_id:
            return  # superseded by another loop
        # Clear the loop key explicitly so the parent /link conversation
        # doesn't think it's still polling.
        ctx.user_data.pop("link_active_loop", None)
        if _restarting(ctx):
            await end_flow(update, ctx, RESTARTING_TEXT, hub, None,
                           typed_text=RESTARTING_TEXT)
            return
        # The Try again below is this user's own: let it past the live-flow
        # check. Only a Hub message carries that button (typed flows get none).
        if hub is not None:
            ctx.user_data[LINK_RETRY_KEY] = hub
        await end_flow(update, ctx, "⏱️ Plex auth timed out.", hub, LINK_HELP,
                       typed_text="⏱️ Plex auth timed out. /link to try again.")
        return

    await _finalize_link(update, ctx, auth_token, hub=hub)
    # Successful link -- clear the loop key so a later /link is a fresh start.
    ctx.user_data.pop("link_active_loop", None)
    ctx.user_data.pop(LINK_RETRY_KEY, None)
    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except TelegramError as exc:
        logger.debug("edit_message_reply_markup failed", exc_info=exc)


def _link_flow_running(ctx, update) -> bool:
    """True while this user's sign-in is open: the /link conversation, or a
    PIN poll that outlived it (the code-entry step)."""
    return (user_in_conversation(ctx, update, "link")
            or bool(ctx.user_data.get("link_active_loop")))


async def link_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """/cancel or the 🛑 Cancel button under a sign-in step. Ends the
    conversation and, with a Hub origin, offers the way back to it. A
    stale button (no sign-in running) only edits its own message to
    Cancelled., with the back button that message already carries."""
    q = update.callback_query
    if q is not None and not _link_flow_running(ctx, update):
        # A stale button: tidy its own message and leave other flows' state.
        await q.answer("Cancelled")
        back = message_hub(q.message, HUBS)
        extra = {"reply_markup": end_markup(back)} if back else {}
        await edit_or_send(q, "Cancelled.", **extra)
        return ConversationHandler.END
    # Drop the loop key so an in-flight PIN poll exits on its next check;
    # otherwise it kept polling for up to 28 minutes and a late success or
    # timeout DM landed after "Cancelled".
    ctx.user_data.pop("link_active_loop", None)
    ctx.user_data.pop(LINK_RETRY_KEY, None)
    # Abandoning the sign-in drops the action it would have resumed.
    ctx.user_data.pop("relink_resume", None)
    if q is not None:
        await q.answer("Cancelled")
    await end_flow(update, ctx, "Cancelled.", hub_origin(ctx),
                   typed_text="Cancelled. /link to try again later.")
    return ConversationHandler.END


_NOT_LINKED_TEXT = "You weren't linked."


async def _do_unlink(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> str:
    """Unlink the user and return the reply text. Called from
    account_unlink_go."""
    store: UserStore = ctx.bot_data["store"]
    # A voluntary unlink is an intent to abandon whatever was interrupted;
    # only the recovery-button path (cmd_relink) keeps the resume marker.
    ctx.user_data.pop("relink_resume", None)
    removed = await store.unlink(update.effective_user.id)
    if removed:
        return (
            "🔓 Unlinked. I've removed your Plex token from my storage.\n\n"
            "For extra safety, you can also remove 'Usher' from your Plex "
            "authorized devices at app.plex.tv → Settings → Authorized Devices."
        )
    return _NOT_LINKED_TEXT


# What each line needs the Admin's Link for: Invite and Shares and /uninvite
# stop at invite_flow._admin_gate or its own link check, the Share expiry job
# skips removal without a token, and Report a problem asks for a Link.
_ADMIN_UNLINK_LINE = (
    "\n\nWhile unlinked, Invite, Shares, /uninvite and Report a problem ask "
    "you to /link first, and the Share expiry job can't remove Shares that "
    "are due."
)


def _unlink_confirm_text(ctx: ContextTypes.DEFAULT_TYPE, user_id: int) -> str:
    text = (
        "Unlink your Plex account?\n"
        "Your Link and your Subtitle languages will be removed. To get back "
        "you sign in with Plex again."
    )
    if user_id == ctx.bot_data.get("admin_id"):
        text += _ADMIN_UNLINK_LINE
    return text


def _unlink_yes_button() -> InlineKeyboardButton:
    return InlineKeyboardButton("✅ Unlink", callback_data=ACCOUNT_UNLINK_GO)


async def cmd_unlink(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Typed /unlink: ask first. In a group the gate's owner check lets only
    the person the confirm replies to, or failing that the person it was
    recorded for with record_btn, tap Yes or Keep."""
    store: UserStore = ctx.bot_data["store"]
    user_id = update.effective_user.id
    if await store.get(user_id) is None:
        await update.effective_message.reply_text(_NOT_LINKED_TEXT)
        return
    sent = await update.effective_message.reply_text(
        _unlink_confirm_text(ctx, user_id),
        reply_markup=InlineKeyboardMarkup([[
            _unlink_yes_button(),
            InlineKeyboardButton("🛑 Keep", callback_data=ACCOUNT_UNLINK_KEEP),
        ]]),
    )
    record_btn(ctx.application, user_id, sent)


async def account_unlink_keep(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """A typed /unlink confirm's Keep: nothing is removed."""
    q = update.callback_query
    await q.answer("Cancelled")
    await edit_or_send(q, "Cancelled, nothing changed.")


# Account Hub (/account)

async def render_account(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> HubView:
    store: UserStore = ctx.bot_data["store"]
    link = await store.get(update.effective_user.id)
    if link is None:
        return HubView(
            "Not linked. Link your Plex account so your requests and tickets "
            "are tagged as you.",
            [InlineKeyboardButton("🔗 Link", callback_data=ACCOUNT_LINK)],
        )
    name = link.seerr_display or link.plex_username or ""
    if link.plex_token_decrypt_failed:
        # Stored but undecryptable (the encryption key changed): every
        # action would refuse, so say so instead of "Linked as".
        return HubView(
            f"⚠️ Your Link as <b>{html.escape(name)}</b> can't be decrypted "
            "anymore, so I can't act as you. Unlink, then Link again.",
            [InlineKeyboardButton("🔓 Unlink", callback_data=ACCOUNT_UNLINK)],
        )
    buttons = [InlineKeyboardButton("🔔 Notifications", callback_data=ACCOUNT_NOTICES)]
    if ctx.bot_data.get("bazarr") is not None:
        buttons.append(InlineKeyboardButton(
            "💬 Subtitles", callback_data=ACCOUNT_SUBTITLES))
    buttons.append(InlineKeyboardButton("🔓 Unlink", callback_data=ACCOUNT_UNLINK))
    return HubView(f"🔗 Linked as <b>{html.escape(name)}</b>.", buttons)


register_hub("account", "Account", render_account)


async def cmd_account(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await send_hub(update, ctx, "account")


async def account_unlink(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Account Hub 'Unlink' tap: the confirm, edited into the same message.
    Nothing is removed until the yes. An Unlink button from before this
    change, still inside the button gate's window, opens the confirm too."""
    q = update.callback_query
    await q.answer()
    user_id = update.effective_user.id
    store: UserStore = ctx.bot_data["store"]
    if await store.get(user_id) is None:
        text, markup = _NOT_LINKED_TEXT, end_markup("account")
    else:
        text = _unlink_confirm_text(ctx, user_id)
        markup = InlineKeyboardMarkup(
            [[_unlink_yes_button(), back_button("account")]])
    sent = await edit_or_send(q, text, reply_markup=markup)
    record_btn(ctx.application, user_id, sent)


async def account_unlink_go(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """The confirm's yes: unlink the tapper (never anyone else: the work
    keys on the tapper's id) and edit the result into the message. Already
    unlinked says so."""
    q = update.callback_query
    await q.answer()
    text = await _do_unlink(update, ctx)
    sent = await edit_or_send(q, text, reply_markup=end_markup("account"))
    record_btn(ctx.application, update.effective_user.id, sent)
