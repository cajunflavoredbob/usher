"""/invite, /uninvite and the Admin Hub's Invite and Shares: admin-only
Plex server provisioning from the bot. The commands and the Hub's Invite,
Shares, Share view and Remove buttons answer only to the Admin in a DM; the
invite's later buttons follow that gated entry, and the confirm card's
Remove and Keep check Admin only.

/invite (or the Hub's Invite) shares the Plex server with an email or Plex
username, with a library checklist (all libraries pre-selected; the same
multi-select idiom as the request flow's season picker). Seerr picks the new
user up on their first Plex sign-in, so no Seerr-side call is needed here.
An invite started from the Hub ends with a back button to it.

The Hub's Shares lists every Share, 8 per page; tapping one shows its view,
whose Remove revokes it (or cancels a pending invite) after an explicit
confirmation. A Share view also sets, changes or clears the Share's Expiry
(the Share expiry table; the Invite's confirm card picks one too), and the
Shares list marks each Share that has one. /uninvite <text> lands on the
same view, or on the matching Shares as buttons.

All of these reuse the admin's own /link Plex token: this surface only exists in
the bot, and the admin can't meaningfully operate it unlinked anyway. All
mutations require an explicit confirm tap; every listing shown is fetched
live from plex.tv."""
from __future__ import annotations

import html
import logging
import time
from datetime import tzinfo
from typing import Awaitable, Callable, NamedTuple, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

from http_util import (NotFoundAPIError, PermanentAPIError,
                       user_friendly_message)
from plex import PlexClient, PlexShare
from store import UserStore
from tautulli import match_share_user

from bot.access_asks import AskClose, Closing, close_access_ask, share_state
from bot.admin_hub import ADMIN_HUB, refuse_outside_admin_dm
from bot.callback_prefixes import (
    ACCESS_APPROVE,
    ADMIN_INACTIVE,
    ADMIN_INVITE,
    ADMIN_SHARES,
    INV_ALL,
    INV_CANCEL,
    INV_DONE,
    INV_EXPIRY,
    INV_GO,
    INV_LIB,
    SHARE_AUTOFIX,
    SHARE_EXPIRY,
    SHARE_MATCHES,
    SHARE_REMOVE,
    SHARE_VIEW,
    UNINV_GO,
    UNINV_KEEP,
)
from bot.hub import (back_button, end_flow, end_markup, hub_origin,
                     set_hub_origin)
from bot.shared import (
    INV_CONFIRM,
    INV_EMAIL,
    INV_LIBS,
    day_count,
    begin_submit,
    edit_or_send,
    end_submit,
    flow_step_is_stale,
    claim_draft,
    zone_of,
    force_end_flow_conversations,
    owns_draft,
    record_btn,
    refuse_replaced_draft,
    send_typing,
    submit_in_flight,
    timeout_is_live,
)
from telegram.error import TelegramError

from bot.settings_admin import AUTOFIX_LIST, list_after_tap
from bot.settings_save import mark, save_setting
from bot.share_expiry import EXPIRY_DAYS, expires_at_text, expiry_date_text
from const import INVITE_FLOW_TIMEOUT_S

logger = logging.getLogger("usher")

_STALE_INVITE_TOAST = "That invite menu is stale: /invite to start over."

# inv_version is deliberately NOT here: the stale-menu guard depends on the
# counter surviving every reset (same lesson as rq_search_version).
_INV_KEYS = ("inv_email", "inv_sections", "inv_selected", "inv_machine",
             "inv_server_name", "inv_submitting", "inv_access_ask",
             "inv_expiry_days", "inv_chat", "inv_chat_draft")
# The chat that owns the invite draft (bot.shared.owns_draft). The flow is
# Admin and DM only, so this is the DM; a step checks it like /issue and
# /request do.
_OWNER_KEY = "inv_chat"
REPLACED_TEXT = ("That invite was replaced by one you started in another "
                 "chat. /invite to start again.")


def _looks_like_email(s: str) -> bool:
    """Plex accepts an email or a Plex username; the loose shape check only
    guards obvious paste accidents."""
    return 3 <= len(s) <= 254 and " " not in s


def _current_version(ctx: ContextTypes.DEFAULT_TYPE) -> int:
    return ctx.user_data.get("inv_version") or 0


_NOT_LINKED = ("I need your Plex sign-in for this: run /link first. Sharing "
               "changes are made from YOUR Plex account.")


_EMAIL_PROMPT = ("Who am I inviting? Reply with their email (or Plex "
                 "username), or /cancel.")


def _email_cancel_markup(ctx: ContextTypes.DEFAULT_TYPE) -> InlineKeyboardMarkup:
    """The 🛑 Cancel button under the email prompt, stamped with the current
    invite version like the later steps' Cancel."""
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        "🛑 Cancel", callback_data=f"{INV_CANCEL}:{_current_version(ctx)}")]])


def _admin_origin(ctx: ContextTypes.DEFAULT_TYPE) -> Optional[str]:
    """ADMIN_HUB when the running invite was started from the Admin Hub. Any
    other Hub's mark counts as none."""
    return ADMIN_HUB if hub_origin(ctx) == ADMIN_HUB else None


async def _admin_gate(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                      hub: Optional[str] = None) -> Optional[str]:
    """Admin + DM + linked. Returns the admin's Plex token or None (after
    messaging the user). The link refusal carries `hub`'s back button."""
    if await refuse_outside_admin_dm(update, ctx):
        return None
    store: UserStore = ctx.bot_data["store"]
    link = await store.get(update.effective_user.id)
    if link is None or not link.plex_token:
        await end_flow(update, ctx, _NOT_LINKED, hub)
        return None
    return link.plex_token


async def _invite_expect_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Contact cards, photos, and voice notes can't be read here."""
    await update.effective_message.reply_text(
        "I can only read text here: type the email or username, or /cancel.")
    return INV_EMAIL


async def _invite_timeout(update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if not timeout_is_live(ctx, update, "invite"):
        return ConversationHandler.END
    hub = _admin_origin(ctx)
    for key in _INV_KEYS:
        ctx.user_data.pop(key, None)
    try:
        if update is not None and update.effective_chat is not None:
            if hub is None:
                await ctx.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text="⏱️ The /invite flow timed out. Start again with /invite.",
                )
            else:
                sent = await ctx.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text="⏱️ The invite timed out.",
                    reply_markup=end_markup(hub, ADMIN_INVITE),
                )
                record_btn(ctx.application, update.effective_user.id, sent)
    except Exception as exc:
        logger.debug("invite-timeout notice failed (non-fatal)", exc_info=exc)
    return ConversationHandler.END


def _invite_conversation() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[
            CommandHandler("invite", invite_start),
            CallbackQueryHandler(invite_hub_start, pattern=fr"^{ADMIN_INVITE}$"),
            # Approve on an Access ask DM: the same flow with the ask's
            # email filled in, starting at the Library picker.
            CallbackQueryHandler(invite_access_start,
                                 pattern=fr"^{ACCESS_APPROVE}:\d+$"),
        ],
        states={
            INV_EMAIL: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, invite_email),
                MessageHandler(~filters.COMMAND, _invite_expect_text),
            ],
            INV_LIBS: [
                CallbackQueryHandler(invite_toggle_lib, pattern=fr"^{INV_LIB}:"),
                CallbackQueryHandler(invite_select_all, pattern=fr"^{INV_ALL}:"),
                CallbackQueryHandler(invite_libs_done, pattern=fr"^{INV_DONE}:"),
            ],
            INV_CONFIRM: [
                CallbackQueryHandler(invite_expiry, pattern=fr"^{INV_EXPIRY}:"),
                CallbackQueryHandler(invite_send, pattern=fr"^{INV_GO}:"),
            ],
            ConversationHandler.TIMEOUT: [TypeHandler(Update, _invite_timeout)],
        },
        fallbacks=[
            CommandHandler("cancel", invite_cancel),
            # Version-suffixed (invx:<v>); a stale card's Cancel toasts
            # instead of killing the active invite.
            CallbackQueryHandler(invite_cancel, pattern=fr"^{INV_CANCEL}:"),
        ],
        per_user=True,
        per_chat=True,
        allow_reentry=True,
        name="invite",
        persistent=False,
        conversation_timeout=INVITE_FLOW_TIMEOUT_S,
    )


async def invite_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    set_hub_origin(ctx, None)
    ctx.user_data.pop("inv_access_ask", None)
    token = await _admin_gate(update, ctx)
    if token is None:
        return ConversationHandler.END
    claim_draft(ctx, update, _OWNER_KEY)
    arg = " ".join(ctx.args or ()).strip()
    if arg:
        return await _accept_email(update, ctx, arg)
    sent = await update.effective_message.reply_text(
        _EMAIL_PROMPT, reply_markup=_email_cancel_markup(ctx))
    record_btn(ctx.application, update.effective_user.id, sent)
    return INV_EMAIL


async def invite_hub_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Admin Hub "Invite": the /invite email prompt, edited into the tapped
    Hub message. Same gate as typed /invite; its link refusal carries the
    back button."""
    if await refuse_outside_admin_dm(update, ctx):
        return ConversationHandler.END
    q = update.callback_query
    await q.answer()
    force_end_flow_conversations(ctx, update)
    set_hub_origin(ctx, ADMIN_HUB)
    ctx.user_data.pop("inv_access_ask", None)
    if await _admin_gate(update, ctx, ADMIN_HUB) is None:
        return ConversationHandler.END
    claim_draft(ctx, update, _OWNER_KEY, hub=ADMIN_HUB)
    sent = await edit_or_send(q, _EMAIL_PROMPT,
                              reply_markup=_email_cancel_markup(ctx))
    record_btn(ctx.application, update.effective_user.id, sent)
    return INV_EMAIL


async def invite_access_start(update: Update,
                              ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Approve on an Access ask DM: enter the invite flow with the ask's
    email filled in, straight at the Library picker. Admin and DM only. The
    picker is a new reply, so the DM is left as it is; cancelling leaves the
    ask open. With a pending Invite
    or accepted Share already listed, the ask is closed instead and the
    person messaged."""
    if await refuse_outside_admin_dm(update, ctx):
        return ConversationHandler.END
    q = update.callback_query
    try:
        ask_id = int(q.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await q.answer()
        return ConversationHandler.END
    store: UserStore = ctx.bot_data["store"]
    ask = await store.get_access_ask(ask_id)
    if ask is None or ask.status != "open":
        await q.answer("That ask was already handled.", show_alert=True)
        return ConversationHandler.END
    await q.answer()
    force_end_flow_conversations(ctx, update)
    set_hub_origin(ctx, None)
    _clear(ctx)
    link = await store.get(update.effective_user.id)
    if link is None or not link.plex_token:
        await q.message.reply_text(_NOT_LINKED)
        return ConversationHandler.END
    who = ask.plex_email or ask.plex_username
    if not who:
        await q.message.reply_text(
            "That ask has no Plex email or username: /invite them by hand.")
        return ConversationHandler.END
    state = await share_state(ctx, ask.plex_email, ask.plex_username)
    if state == "pending":
        result = await close_access_ask(ctx, ask.id, _HAS_INVITE)
        problem = {
            AskClose.UNREACHED: ("I closed the ask, but couldn't message "
                                 "them: tell them to accept the Invite in "
                                 "Plex, then /link."),
            AskClose.HANDLED: "That ask was already handled.",
            AskClose.FAILED: _NOT_CLOSED,
        }.get(result)
        if problem:
            await q.message.reply_text(problem)
        return ConversationHandler.END
    if state == "accepted":
        result = await close_access_ask(ctx, ask.id, _HAS_ACCESS)
        await q.message.reply_text(_has_access_line(who, result))
        return ConversationHandler.END
    ctx.user_data["inv_access_ask"] = ask.id
    claim_draft(ctx, update, _OWNER_KEY)
    return await _accept_email(update, ctx, who)


async def invite_email(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if not owns_draft(ctx, update, _OWNER_KEY):
        return await refuse_replaced_draft(update, REPLACED_TEXT, ctx,
                                           _OWNER_KEY)
    return await _accept_email(update, ctx,
                               update.effective_message.text.strip())


async def _accept_email(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                        email: str) -> int:
    if not _looks_like_email(email):
        await update.effective_message.reply_text(
            "That doesn't look like an email or username. Try again, or /cancel.")
        return INV_EMAIL
    ctx.user_data["inv_email"] = email
    # An Approve starts on the Access ask DM: failures must reply, not edit
    # the DM and lose its text and buttons.
    edit = "inv_access_ask" not in ctx.user_data
    await send_typing(update, ctx)
    store: UserStore = ctx.bot_data["store"]
    link = await store.get(update.effective_user.id)
    plex: PlexClient = ctx.bot_data["plex"]
    try:
        machine_id, server_name = await plex.get_owned_server(link.plex_token)
        sections = await plex.get_library_sections(link.plex_token, machine_id)
    except LookupError:
        await end_flow(update, ctx,
                       "Your linked Plex account doesn't own a server: sharing needs "
                       "the server owner's account. /link with the owner account first.",
                       _admin_origin(ctx), edit=edit)
        _clear(ctx)
        return ConversationHandler.END
    except Exception as exc:
        logger.exception("plex server/section lookup failed")
        await end_flow(update, ctx,
                       f"Couldn't read your Plex server. {user_friendly_message(exc, admin=True)}",
                       _admin_origin(ctx), ADMIN_INVITE, edit=edit)
        _clear(ctx)
        return ConversationHandler.END
    if not sections:
        await end_flow(update, ctx,
                       "Your Plex server reports no libraries; nothing to share.",
                       _admin_origin(ctx), edit=edit)
        _clear(ctx)
        return ConversationHandler.END
    ctx.user_data["inv_machine"] = machine_id
    ctx.user_data["inv_server_name"] = server_name
    ctx.user_data["inv_sections"] = sections
    ctx.user_data["inv_selected"] = {s.id for s in sections}
    version = _current_version(ctx) + 1
    ctx.user_data["inv_version"] = version
    sent = await update.effective_message.reply_text(
        f"Inviting <b>{html.escape(email)}</b> to "
        f"<b>{html.escape(server_name)}</b>.\n\n"
        "Which libraries? All are selected: tap to exclude, then ▶️ Done.",
        reply_markup=_lib_keyboard(sections, ctx.user_data["inv_selected"],
                                   version),
        parse_mode="HTML",
    )
    record_btn(ctx.application, update.effective_user.id, sent)
    return INV_LIBS


_TYPE_EMOJI = {"movie": "🎬", "show": "📺", "artist": "🎵", "photo": "🖼"}


def _lib_keyboard(sections: list, selected: set,
                  version: int) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for s in sections:
        mark = "☑ " if s.id in selected else ""
        emoji = _TYPE_EMOJI.get(s.type, "📁")
        row.append(InlineKeyboardButton(
            f"{mark}{emoji} {s.title}",
            callback_data=f"{INV_LIB}:{version}:{s.id}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([
        InlineKeyboardButton("📦 Select all", callback_data=f"{INV_ALL}:{version}"),
        InlineKeyboardButton("▶️ Done", callback_data=f"{INV_DONE}:{version}"),
    ])
    rows.append([InlineKeyboardButton(
        "🛑 Cancel", callback_data=f"{INV_CANCEL}:{version}")])
    return InlineKeyboardMarkup(rows)


def _stale(ctx, version: int) -> bool:
    return version != _current_version(ctx)


async def invite_toggle_lib(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    try:
        _, version_s, sid_s = q.data.split(":")
        version, sid = int(version_s), int(sid_s)
    except (ValueError, IndexError):
        await q.answer()
        return INV_LIBS
    if _stale(ctx, version):
        await q.answer(_STALE_INVITE_TOAST,
                       show_alert=True)
        return INV_LIBS
    selected: set = ctx.user_data.get("inv_selected") or set()
    if sid in selected:
        selected.discard(sid)
    else:
        selected.add(sid)
    ctx.user_data["inv_selected"] = selected
    await q.answer()
    try:
        await q.edit_message_reply_markup(_lib_keyboard(
            ctx.user_data["inv_sections"], selected, version))
    except Exception as exc:
        logger.debug("invite keyboard edit failed (non-fatal)", exc_info=exc)
    return INV_LIBS


async def invite_select_all(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    try:
        version = int(q.data.split(":")[1])
    except (ValueError, IndexError):
        await q.answer()
        return INV_LIBS
    if _stale(ctx, version):
        await q.answer(_STALE_INVITE_TOAST,
                       show_alert=True)
        return INV_LIBS
    sections = ctx.user_data.get("inv_sections") or []
    ctx.user_data["inv_selected"] = {s.id for s in sections}
    await q.answer("All libraries selected")
    try:
        await q.edit_message_reply_markup(_lib_keyboard(
            sections, ctx.user_data["inv_selected"], version))
    except Exception as exc:
        logger.debug("invite keyboard edit failed (non-fatal)", exc_info=exc)
    return INV_LIBS


async def invite_libs_done(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    try:
        version = int(q.data.split(":")[1])
    except (ValueError, IndexError):
        await q.answer()
        return INV_LIBS
    if _stale(ctx, version):
        await q.answer(_STALE_INVITE_TOAST,
                       show_alert=True)
        return INV_LIBS
    selected: set = ctx.user_data.get("inv_selected") or set()
    if not selected:
        await q.answer("Pick at least one library.", show_alert=True)
        return INV_LIBS
    await q.answer()
    ctx.user_data["inv_expiry_days"] = 0
    sent = await q.edit_message_text(
        _invite_confirm_text(ctx),
        reply_markup=_invite_confirm_markup(ctx, version),
        parse_mode="HTML",
    )
    record_btn(ctx.application, update.effective_user.id, sent)
    return INV_CONFIRM


def _invite_confirm_text(ctx: ContextTypes.DEFAULT_TYPE) -> str:
    selected: set = ctx.user_data.get("inv_selected") or set()
    sections = ctx.user_data.get("inv_sections") or []
    titles = [s.title for s in sections if s.id in selected]
    email = ctx.user_data.get("inv_email", "?")
    days = ctx.user_data.get("inv_expiry_days") or 0
    expiry = (f"Ends on {expiry_date_text(expires_at_text(days), zone_of(ctx.bot_data))}.\n"
              if days else "")
    return (
        f"Invite <b>{html.escape(email)}</b> to "
        f"<b>{html.escape(ctx.user_data.get('inv_server_name', 'Plex'))}</b> "
        f"with {len(titles)} librar{'y' if len(titles) == 1 else 'ies'}:\n"
        f"{html.escape(', '.join(titles))}\n{expiry}\n"
        "Plex will email them an invite from your account.")


def _invite_confirm_markup(ctx: ContextTypes.DEFAULT_TYPE,
                           version: int) -> InlineKeyboardMarkup:
    chosen = ctx.user_data.get("inv_expiry_days") or 0
    picks = [(0, "Never")] + [(d, f"{d} days") for d in EXPIRY_DAYS]
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(("☑ " if d == chosen else "") + label,
                              callback_data=f"{INV_EXPIRY}:{version}:{d}")
         for d, label in picks],
        [InlineKeyboardButton("✅ Send invite",
                              callback_data=f"{INV_GO}:{version}"),
         InlineKeyboardButton("🛑 Cancel",
                              callback_data=f"{INV_CANCEL}:{version}")],
    ])


async def invite_expiry(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """The confirm card's Expiry row (invex:<version>:<days>): remembers the
    choice and redraws the card. 0 is Never."""
    q = update.callback_query
    try:
        _, version_s, days_s = q.data.split(":")
        version, days = int(version_s), int(days_s)
    except (ValueError, IndexError):
        await q.answer()
        return INV_CONFIRM
    if _stale(ctx, version):
        await q.answer(_STALE_INVITE_TOAST, show_alert=True)
        return INV_CONFIRM
    if days != 0 and days not in EXPIRY_DAYS:
        await q.answer()
        return INV_CONFIRM
    await q.answer()
    ctx.user_data["inv_expiry_days"] = days
    try:
        await q.edit_message_text(
            _invite_confirm_text(ctx),
            reply_markup=_invite_confirm_markup(ctx, version),
            parse_mode="HTML")
    except Exception as exc:
        logger.debug("invite expiry edit failed (non-fatal)", exc_info=exc)
    return INV_CONFIRM


async def invite_send(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    try:
        version = int(q.data.split(":")[1])
    except (ValueError, IndexError):
        await q.answer()
        return ConversationHandler.END
    if not owns_draft(ctx, update, _OWNER_KEY):
        return await refuse_replaced_draft(update, REPLACED_TEXT, ctx,
                                           _OWNER_KEY)
    if _stale(ctx, version):
        await q.answer(_STALE_INVITE_TOAST,
                       show_alert=True)
        return INV_CONFIRM
    # Everything the send needs, read before its first await: a newer invite
    # started while this one waits on Plex (an Access ask Approve, a typed
    # /invite) rewrites these keys, and its ask, expiry and draft are not ours.
    draft = {
        "email": ctx.user_data.get("inv_email"),
        "machine": ctx.user_data.get("inv_machine"),
        "selected": set(ctx.user_data.get("inv_selected") or ()),
        "hub": _admin_origin(ctx),
        "ask_id": ctx.user_data.get("inv_access_ask"),
        "days": ctx.user_data.get("inv_expiry_days") or 0,
    }
    # The marker holds the identity of this invite's draft (owner chat plus a
    # per-draft id), not the user's flow generation, which a command in
    # another chat bumps between two taps: it blocks only this invite's double
    # tap, and a newer invite has a draft of its own and is not blocked. It is
    # set before the first await, so a Cancel tapped while this answers finds
    # the send running.
    marker = begin_submit(ctx, "inv_submitting", _OWNER_KEY)
    if marker is None:
        await q.answer()
        return ConversationHandler.END
    try:
        await q.answer()
        return await _invite_send_inner(update, ctx, **draft)
    finally:
        # Only our own marker: a newer invite's send may have replaced it.
        end_submit(ctx, "inv_submitting", marker)


async def _invite_send_inner(update: Update, ctx: ContextTypes.DEFAULT_TYPE, *,
                             email: Optional[str], machine: Optional[str],
                             selected: set, hub: Optional[str],
                             ask_id: Optional[int], days: int) -> int:
    """The send itself, acting only on the draft invite_send read before its
    first await."""
    if not (email and machine and selected):
        await end_flow(update, ctx, "Lost the invite draft.", hub, ADMIN_INVITE,
                       typed_text="Lost the invite draft. /invite to start over.")
        _clear_finished(ctx)
        return ConversationHandler.END
    store: UserStore = ctx.bot_data["store"]
    link = await store.get(update.effective_user.id)
    if link is None or not link.plex_token:
        await end_flow(update, ctx, "Your /link is no longer usable; /link first.",
                       hub, typed_text=("Your /link is no longer usable. /link "
                                    "then /invite again."))
        _clear_finished(ctx)
        return ConversationHandler.END
    q = update.callback_query
    try:
        await q.edit_message_text(
            f"Sending invite to <b>{html.escape(email)}</b>…",
            parse_mode="HTML")
    except Exception:
        logger.debug("invite working-state edit failed (non-fatal)",
                     exc_info=True)
    await send_typing(update, ctx)
    plex: PlexClient = ctx.bot_data["plex"]
    try:
        await plex.invite_to_server(link.plex_token, machine, email,
                                    sorted(selected))
    except Exception as exc:
        logger.exception("plex invite failed")
        if _is_already_sharing(exc):
            retry: Optional[str] = None  # a refusal a retry can't fix
            text = (f"{email} already has a Share on your server, pending or "
                    "accepted. Run /uninvite for that address. If /uninvite "
                    "doesn't list it, remove the pending Invite in the Plex "
                    "web app's sharing settings, then invite again.")
            if ask_id is not None:
                text = await _finish_shared_ask(ctx, ask_id, email) or text
        else:
            retry = ADMIN_INVITE
            text = f"Couldn't send the invite. {user_friendly_message(exc, admin=True)}"
        await end_flow(update, ctx, text, hub, retry)
        _clear_finished(ctx)
        return ConversationHandler.END

    if ask_id is not None:
        await close_access_ask(ctx, ask_id)
    lib_word = "library" if len(selected) == 1 else "libraries"
    note = ""
    if days:
        note = await _store_new_expiry(ctx, link.plex_token, machine, email,
                                       days)
    await end_flow(update, ctx,
                   f"📨 Invite sent to <b>{html.escape(email)}</b> "
                   f"({len(selected)} {lib_word}).\n"
                   "They'll get an email from Plex; once they accept and sign in, "
                   "Seerr picks them up and /link works for them." + note,
                   hub, parse_mode="HTML")
    _clear_finished(ctx)
    return ConversationHandler.END


_TELL_THEM_TO_ACCEPT = ("⚠️ Closed, but I couldn't message them: tell them to "
                        "accept the Invite in Plex, then /link.")
_HAS_INVITE = Closing(
    dm=("✅ The Admin says you already have an Invite to the Plex server. "
        "Accept it in Plex (check your email), then /link again."),
    outcome="✅ Told them to accept the Invite they already have.",
    unreached=_TELL_THEM_TO_ACCEPT)
_HAS_ACCESS = Closing(
    dm=("✅ The Admin answered your ask: you already have access to the Plex "
        "server. /link again."),
    outcome="✅ Closed: they already have access.",
    unreached=("⚠️ Closed, but I couldn't message them: they already have "
               "access, so tell them to /link again."))
_PLEX_REFUSED = Closing(
    dm=("✅ The Admin answered your ask: you already have an Invite or access "
        "to the Plex server. If Plex emailed you an Invite, accept it first, "
        "then /link again."),
    outcome="✅ Closed: Plex says they already have a Share.",
    unreached=("⚠️ Closed, but I couldn't message them: if Plex emailed them "
               "an Invite, they need to accept it, then /link."))
_NOT_CLOSED = "I couldn't close the ask. Tap its button again."


def _has_access_line(who: str, result: AskClose) -> str:
    """The Admin's line for an ask whose Share turned out accepted."""
    tail = {
        AskClose.TOLD: " I closed the ask and told them to /link again.",
        AskClose.UNREACHED: (" I closed the ask, but couldn't message them: "
                             "tell them to /link again."),
        AskClose.HANDLED: "",
        AskClose.FAILED: f" {_NOT_CLOSED}",
    }[result]
    return f"{who} already has access to your server.{tail}"


async def _finish_shared_ask(ctx: ContextTypes.DEFAULT_TYPE, ask_id: int,
                             email: str) -> Optional[str]:
    """Plex refused an ask's Invite as already shared: close the ask and
    message the person. Returns the Admin's line, or None when the ask row
    is gone, or when no accepted Share is listed and the ask was no longer
    open."""
    store: UserStore = ctx.bot_data["store"]
    refused = f"{email} already has a Share or a pending Invite on your server."
    try:
        ask = await store.get_access_ask(ask_id)
    except Exception:
        logger.exception("couldn't read access ask %s", ask_id)
        return f"{refused} {_NOT_CLOSED}"
    if ask is None:
        return None
    if await share_state(ctx, ask.plex_email, ask.plex_username) == "accepted":
        return _has_access_line(
            email, await close_access_ask(ctx, ask_id, _HAS_ACCESS))
    result = await close_access_ask(ctx, ask_id, _PLEX_REFUSED)
    if result is AskClose.HANDLED:
        return None
    if result is AskClose.FAILED:
        return f"{refused} {_NOT_CLOSED}"
    told = ("I closed the ask and told them to accept an Invite Plex emailed "
            "them." if result is AskClose.TOLD else
            "I closed the ask, but couldn't message them: tell them to "
            "accept an Invite Plex emailed them.")
    return (f"{refused} {told} If they can't find the email, remove the Invite "
            "(/uninvite, or the Plex web app's sharing settings), then /invite "
            "again and pick its libraries and end date.")


async def _store_new_expiry(ctx: ContextTypes.DEFAULT_TYPE, token: str,
                            machine: str, who: str, days: int) -> str:
    """Store an Expiry against the Share a just-sent Invite created: found by
    a fresh Share listing, matched on the typed email or username. Returns
    the line to add to the success message; a failure to find or store it
    says so, since the Invite itself already went out."""
    plex: PlexClient = ctx.bot_data["plex"]
    store: UserStore = ctx.bot_data["store"]
    want = who.strip().lower()
    try:
        shares = await plex.list_shares(token, machine)
        match = next((s for s in shares
                      if want in (s.email.lower(), s.username.lower())), None)
        if match is None:
            raise LookupError("new Share not in the listing")
        expires_at = expires_at_text(days)
        await store.set_share_expiry(match.id, match.email, match.username,
                                     expires_at)
    except Exception:
        logger.exception("storing the new Share's expiry failed")
        return ("\n⚠️ I couldn't set the expiry: open the Share in Shares "
                "and tap Set expiry.")
    return f"\n⏳ Ends on {expiry_date_text(expires_at, zone_of(ctx.bot_data))}."


def _is_already_sharing(exc: Exception) -> bool:
    """Plex answers 400 "You're already sharing this server" when the address
    already holds a Share, including a pending one it no longer lists."""
    return (isinstance(exc, PermanentAPIError) and exc.status_code == 400
            and "already sharing" in exc.user_message.lower())


def _clear(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    for key in _INV_KEYS:
        ctx.user_data.pop(key, None)


def _clear_finished(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """The end of a send: clear the draft unless a newer invite started while
    it ran (the user's flows were force-ended). That invite owns these keys
    now, and wiping them would lose its email, ask and expiry."""
    if not flow_step_is_stale(ctx):
        _clear(ctx)


async def invite_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q:
        try:
            version = int(q.data.split(":")[1])
        except (ValueError, IndexError):
            version = None
        if version is not None and version != _current_version(ctx):
            # Cancel on a superseded card must not end the ACTIVE invite.
            await q.answer(_STALE_INVITE_TOAST, show_alert=True)
            return None
    if submit_in_flight(ctx, "inv_submitting", _OWNER_KEY):
        # A Cancel while the invite is being sent: the send completes, so do
        # not say it was cancelled.
        text = "Already sending. The invite can't be cancelled now."
        if q is not None:
            await q.answer(text, show_alert=True)
        else:
            await update.effective_message.reply_text(text)
        # END, not None: None would make PTB arm a fresh timeout that the
        # submit's own END never removes, and it would fire after the send.
        return ConversationHandler.END
    if q:
        await q.answer("Cancelled")
    await end_flow(update, ctx, "Cancelled.", _admin_origin(ctx),
                   typed_text="Cancelled. /invite to start over.")
    # A running send's marker is its own: it pops it when it finishes.
    submitting = ctx.user_data.get("inv_submitting")
    _clear(ctx)
    if submitting is not None:
        ctx.user_data["inv_submitting"] = submitting
    return ConversationHandler.END


# Shares: the Admin Hub's list, one Share's view, and its removal
#
# Not a conversation: every step fetches the listing live from plex.tv and
# carries what it needs in its callback. The one exception is the search text
# of a typed /uninvite, kept in user_data so its match pages can refilter.

SHARES_PER_PAGE = 8
_NO_SERVER = ("Your linked Plex account doesn't own a server: sharing needs "
              "the server owner's account.")
# user_data key holding the search text of the last typed /uninvite.
_SHARE_QUERY_KEY = "share_query"


def _who(share: PlexShare) -> str:
    return share.email or share.username or f"Share {share.id}"


def _share_label(share: PlexShare) -> str:
    who = _who(share)
    return who if share.accepted else f"⏳ {who} (pending)"


def _expiry_labels(shares, expiries, zone: Optional[tzinfo] = None) -> dict:
    """Share id -> button text for the Shares that have an Expiry."""
    by_id = {e.share_id: e for e in expiries}
    return {s.id: (f"{_share_label(s)} ⏳ "
                   f"{expiry_date_text(by_id[s.id].expires_at, zone)}")
            for s in shares if s.id in by_id}


class _AutofixState(NamedTuple):
    """A linked Share's Auto-fix state on its card: the Telegram ID the card
    shows, whether it is on the Auto-fix list, and whether Allow all users is
    on."""
    telegram_id: int
    on_list: bool
    allow_all: bool


def _share_view(share: PlexShare,
                expires_at: Optional[str] = None,
                zone: Optional[tzinfo] = None,
                autofix: Optional[_AutofixState] = None
                ) -> tuple[str, InlineKeyboardMarkup]:
    """`autofix` is None when the person has no Link, else their Auto-fix
    state."""
    lines = [f"👤 <b>{html.escape(_who(share))}</b>"]
    if share.email and share.username:
        lines.append(f"Plex username: {html.escape(share.username)}")
    lines.append("Accepted." if share.accepted
                 else "Pending Invite, not accepted yet.")
    if share.libraries:
        lines.append(f"Libraries: {html.escape(', '.join(share.libraries))}")
    elif share.all_libraries:
        lines.append("Libraries: all")
    if expires_at:
        lines.append(f"⏳ Ends on {expiry_date_text(expires_at, zone)}.")
    rows = []
    if autofix is None:
        lines.append("Auto-fix: they have not linked yet.")
    else:
        on = autofix.on_list
        lines.append("Auto-fix: " + ("on" if on else "off"))
        if autofix.allow_all:
            lines.append("Everyone can Auto-fix while Allow all users is on.")
        rows.append([InlineKeyboardButton(
            f"{mark(on)} Auto-fix",
            callback_data=(f"{SHARE_AUTOFIX}:{share.id}:{'r' if on else 'a'}"
                           f":{autofix.telegram_id}"))])
    return "\n".join(lines), InlineKeyboardMarkup(rows + [
        [InlineKeyboardButton("⏳ Set expiry",
                              callback_data=f"{SHARE_EXPIRY}:{share.id}")],
        [InlineKeyboardButton("🗑 Remove",
                              callback_data=f"{SHARE_REMOVE}:{share.id}")],
        [InlineKeyboardButton("⬅️ Shares", callback_data=f"{ADMIN_SHARES}:0")],
    ])


def removal_prompt(share: PlexShare) -> tuple[str, str]:
    """The confirm question for removing a Share, and the flag (a accepted,
    p pending) the confirm's Remove button carries. The Share view's confirm
    and the expiry reminder's Remove now share this text."""
    who = _who(share)
    if share.accepted:
        state = "accepted share"
        consequence = ("They lose the server immediately; Seerr and their "
                       "/link die with their Plex access.")
    else:
        state = "PENDING invite"
        consequence = "The invite will be cancelled before they accept it."
    flag = "a" if share.accepted else "p"
    return (f"Remove <b>{html.escape(who)}</b>'s access ({state})?\n"
            f"{consequence}"), flag


def _confirm_card(share: PlexShare) -> tuple[str, InlineKeyboardMarkup]:
    text, flag = removal_prompt(share)
    return (
        text,
        InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Remove",
                                 callback_data=f"{UNINV_GO}:{share.id}:{flag}"),
            InlineKeyboardButton("🛑 Keep", callback_data=UNINV_KEEP),
        ]]),
    )


def _sorted_shares(shares) -> list[PlexShare]:
    return sorted(shares, key=lambda s: _who(s).lower())


def _share_page(shares, page: int, nav_prefix: str, header: str,
                labels: Optional[dict] = None, lead_rows=(),
                back_rows=None) -> tuple[str, InlineKeyboardMarkup]:
    """One page of Share buttons with Prev/Next (`nav_prefix:<page>`) and
    "⬅️ Admin"; `header` gets "Page N of M." when there is more than one.
    `labels` maps a Share id to its button text, `lead_rows` go above the
    Share buttons and `back_rows` replace the "⬅️ Admin" row."""
    pages = -(-len(shares) // SHARES_PER_PAGE)
    page = min(max(page, 0), pages - 1)
    start = page * SHARES_PER_PAGE
    rows = [list(r) for r in lead_rows]
    rows += [[InlineKeyboardButton(
        (labels or {}).get(s.id) or _share_label(s),
        callback_data=f"{SHARE_VIEW}:{s.id}")]
        for s in shares[start:start + SHARES_PER_PAGE]]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(
            "◀️ Prev", callback_data=f"{nav_prefix}:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(
            "Next ▶️", callback_data=f"{nav_prefix}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows += back_rows if back_rows is not None else [[back_button(ADMIN_HUB)]]
    if pages > 1:
        header += f"\nPage {page + 1} of {pages}."
    return header, InlineKeyboardMarkup(rows)


def _matching(shares, query: str) -> list[PlexShare]:
    return _sorted_shares(
        s for s in shares
        if query in s.email.lower() or query in s.username.lower())


def _matches_header(count: int, query: str) -> str:
    return (f'{count} Shares match "{html.escape(query)}". '
            "Tap one to see it or remove it.")


def _page_of(data: str) -> int:
    try:
        return int(data.split(":")[1])
    except (ValueError, IndexError):
        return 0


async def _edit_recorded(update, ctx, text: str,
                         markup: InlineKeyboardMarkup) -> None:
    sent = await edit_or_send(update.callback_query, text,
                              reply_markup=markup, parse_mode="HTML")
    record_btn(ctx.application, update.effective_user.id, sent)


async def _reply_recorded(update, ctx, text: str,
                          markup: InlineKeyboardMarkup) -> None:
    sent = await update.effective_message.reply_text(
        text, reply_markup=markup, parse_mode="HTML")
    record_btn(ctx.application, update.effective_user.id, sent)


async def _load_shares(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                       retry: str) -> Optional[list[PlexShare]]:
    """The owned server's Shares, sorted by shown name, for a Shares button.
    On a refusal or failure, edits the tapped message into it (back button,
    plus Try again with `retry` on a failure) and returns None."""
    store: UserStore = ctx.bot_data["store"]
    link = await store.get(update.effective_user.id)
    if link is None or not link.plex_token:
        await end_flow(update, ctx, _NOT_LINKED, ADMIN_HUB)
        return None
    await send_typing(update, ctx)
    plex: PlexClient = ctx.bot_data["plex"]
    try:
        machine_id, _ = await plex.get_owned_server(link.plex_token)
        shares = await plex.list_shares(link.plex_token, machine_id)
    except LookupError:
        await end_flow(update, ctx, _NO_SERVER, ADMIN_HUB)
        return None
    except Exception as exc:
        logger.exception("share listing failed")
        await end_flow(update, ctx,
                       f"Couldn't list Shares. {user_friendly_message(exc, admin=True)}",
                       ADMIN_HUB, retry)
        return None
    return _sorted_shares(shares)


async def admin_shares(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin Hub "Shares" and its Prev/Next (adms:<page>): one page of Share
    buttons, edited into the tapped message."""
    if await refuse_outside_admin_dm(update, ctx):
        return
    q = update.callback_query
    await q.answer()
    force_end_flow_conversations(ctx, update)
    shares = await _load_shares(update, ctx, q.data)
    if shares is None:
        return
    if not shares:
        await end_flow(update, ctx,
                       "👥 <b>Shares</b>\nNo one has a Share on your server yet.",
                       ADMIN_HUB, parse_mode="HTML")
        return
    store: UserStore = ctx.bot_data["store"]
    labels = _expiry_labels(shares, await store.list_share_expiries(),
                            zone_of(ctx.bot_data))
    lead = ([[InlineKeyboardButton("💤 Inactive",
                                   callback_data=f"{ADMIN_INACTIVE}:0")]]
            if ctx.bot_data.get("tautulli") else [])
    await _edit_recorded(update, ctx, *_share_page(
        shares, _page_of(q.data), ADMIN_SHARES,
        f"👥 <b>Shares</b> ({len(shares)})\nTap one to see it or remove it.",
        labels=labels, lead_rows=lead))


def _last_seen_s(row: Optional[dict]) -> Optional[float]:
    """A Tautulli users-table row's `last_seen` as epoch seconds, or None
    when the person never watched (or there is no row)."""
    try:
        seen = float((row or {}).get("last_seen"))
    except (TypeError, ValueError):
        return None
    return seen if seen > 0 else None


def _inactive_label(share: PlexShare, seen: Optional[float],
                    now: float) -> str:
    who = _share_label(share)
    if seen is None:
        return f"{who}: never watched"
    days = max(int((now - seen) // 86400), 0)
    return f"{who}: last watched {day_count(days)} ago"


async def admin_inactive(update: Update,
                         ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """The Shares list's "💤 Inactive" and its Prev/Next (admn:<page>): the
    Shares whose Tautulli last_seen is `inactive_share_days` or more days ago,
    or empty, longest-idle first. Each row opens the usual Share view."""
    if await refuse_outside_admin_dm(update, ctx):
        return
    q = update.callback_query
    await q.answer()
    force_end_flow_conversations(ctx, update)
    tau = ctx.bot_data.get("tautulli")
    if tau is None:
        await end_flow(update, ctx, "Tautulli isn't linked.", ADMIN_HUB)
        return
    shares = await _load_shares(update, ctx, q.data)
    if shares is None:
        return
    try:
        rows = await tau.get_users_table()
    except Exception as exc:
        logger.exception("Tautulli get_users_table failed")
        await end_flow(update, ctx,
                       f"Couldn't ask Tautulli. {user_friendly_message(exc, admin=True)}",
                       ADMIN_HUB, q.data)
        return
    days = ctx.bot_data["settings_store"].settings.inactive_share_days
    now = time.time()
    seen = {s.id: _last_seen_s(match_share_user(rows, s.email, s.username))
            for s in shares}
    idle = sorted((s for s in shares
                   if seen[s.id] is None or now - seen[s.id] >= days * 86400),
                  key=lambda s: (seen[s.id] is not None, seen[s.id] or 0,
                                 _who(s).lower()))
    shares_back = [InlineKeyboardButton("⬅️ Shares",
                                        callback_data=f"{ADMIN_SHARES}:0")]
    if not idle:
        await _edit_recorded(update, ctx, f"💤 <b>Inactive</b>\nEvery Share "
                             f"has watched something in the last {day_count(days)}.",
                             InlineKeyboardMarkup([shares_back]))
        return
    await _edit_recorded(update, ctx, *_share_page(
        idle, _page_of(q.data), ADMIN_INACTIVE,
        f"💤 <b>Inactive</b> ({len(idle)})\nNothing watched for {day_count(days)} "
        "or more. Tap one to see it or remove it.",
        labels={s.id: _inactive_label(s, seen[s.id], now) for s in idle},
        back_rows=[shares_back, [back_button(ADMIN_HUB)]]))


async def share_matches(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Prev/Next of a typed /uninvite's matches (shq:<page>): refilters the
    live listing with the search text kept in user_data."""
    if await refuse_outside_admin_dm(update, ctx):
        return
    q = update.callback_query
    await q.answer()
    query = ctx.user_data.get(_SHARE_QUERY_KEY)
    if not query:
        await end_flow(update, ctx, "That search expired. Type /uninvite again.",
                       ADMIN_HUB)
        return
    shares = await _load_shares(update, ctx, q.data)
    if shares is None:
        return
    matches = _matching(shares, query)
    if not matches:
        await end_flow(update, ctx,
                       f'No share matches "{html.escape(query)}" any more.',
                       ADMIN_HUB, parse_mode="HTML")
        return
    store: UserStore = ctx.bot_data["store"]
    await _edit_recorded(update, ctx, *_share_page(
        matches, _page_of(q.data), SHARE_MATCHES,
        _matches_header(len(matches), query),
        labels=_expiry_labels(matches, await store.list_share_expiries(),
                              zone_of(ctx.bot_data))))


async def _tapped_share(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                        answer: bool = True) -> Optional[PlexShare]:
    """Gate, answer and look up the Share a shv:/shrm:/shex:<id> tap names.
    Ends the step itself (and returns None) when refused, failed or gone; a
    gone Share is forgotten like any other (forget_gone_share). With `answer`
    off, the tap is answered here only when no Share is returned, and the
    caller answers it when one is (for a caller that may answer with an
    alert)."""
    if await refuse_outside_admin_dm(update, ctx):
        return None
    q = update.callback_query
    if answer:
        await q.answer()
    share = await _find_tapped_share(update, ctx)
    if share is None and not answer:
        await _answer_quietly(q)
    return share


async def _find_tapped_share(update: Update, ctx: ContextTypes.DEFAULT_TYPE
                             ) -> Optional[PlexShare]:
    """The Share the tap names. None when the tap's id is not a number, or
    after ending the step when the Shares can't be listed or the Share is
    gone."""
    q = update.callback_query
    try:
        share_id = int(q.data.split(":")[1])
    except (ValueError, IndexError):
        return None
    shares = await _load_shares(update, ctx, q.data)
    if shares is None:
        return None
    for share in shares:
        if share.id == share_id:
            return share
    await forget_gone_share(ctx.bot_data["store"], share_id, None, shares)
    await end_flow(update, ctx,
                   "That Share is gone. It may have been removed elsewhere.",
                   ADMIN_HUB)
    return None


async def share_view(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """A Share button (shv:<id>): who, pending or accepted, its Libraries,
    with Remove and "⬅️ Shares"."""
    share = await _tapped_share(update, ctx)
    if share is not None:
        await _edit_recorded(update, ctx, *await _share_view_for(ctx, share))


async def _link_of(store: UserStore, share: PlexShare):
    """The Link whose Plex username is the Share's, or None (no username or
    no match)."""
    return (await store.find_by_plex_username(share.username)
            if share.username else None)


async def _share_view_for(ctx: ContextTypes.DEFAULT_TYPE, share: PlexShare
                          ) -> tuple[str, InlineKeyboardMarkup]:
    store: UserStore = ctx.bot_data["store"]
    row = await store.get_share_expiry(share.id)
    link = await _link_of(store, share)
    cfg = ctx.bot_data["settings_store"].settings
    autofix = (None if link is None else
               _AutofixState(link.telegram_id,
                             link.telegram_id in cfg.allowed_autofix_telegram_ids,
                             cfg.autofix_allow_all))
    return _share_view(share, row.expires_at if row else None,
                       zone_of(ctx.bot_data), autofix)


async def share_autofix(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """A Share view's Auto-fix button (shaf:<id>:<a|r>:<telegram id>): a adds
    the Telegram ID the card showed to the Auto-fix list, r takes it off. The
    letter is the action the card offered, so a tap on a card that has gone
    stale cannot flip the list the other way, and the list changes only while
    the Share's Link still has that Telegram ID. The Share's view is then
    drawn again. A refused tap or a gone Share ends as _tapped_share says; a
    failed save ends with only its alert."""
    share = await _tapped_share(update, ctx, answer=False)
    if share is None:
        return
    q = update.callback_query
    store: UserStore = ctx.bot_data["store"]
    settings_store = ctx.bot_data["settings_store"]
    link = await _link_of(store, share)
    parts = q.data.split(":")
    verb = parts[2] if len(parts) > 2 else ""
    shown = parts[3] if len(parts) > 3 else ""
    if (link is not None and verb in ("a", "r")
            and shown == str(link.telegram_id)):
        ids = list_after_tap(
            list(settings_store.settings.allowed_autofix_telegram_ids),
            [tg for tg, _seerr, _name in await store.list_linked_users()],
            verb, link.telegram_id)
        # The failed-save alert is this tap's one answer.
        if ids is not None and not await save_setting(
                q, settings_store, AUTOFIX_LIST.key, ids, "Share card",
                bot_data=ctx.bot_data):
            return
    await _answer_quietly(q)
    await _edit_recorded(update, ctx, *await _share_view_for(ctx, share))


async def _answer_quietly(q) -> None:
    """Answer the tap, leaving it as it is when Telegram refuses (a late or a
    second answer raises)."""
    try:
        await q.answer()
    except TelegramError as exc:
        logger.debug("callback answer failed", exc_info=exc)


async def share_expiry(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """A Share view's Set expiry (shex:<id>) shows the choices; a choice
    (shex:<id>:<days>) stores the Expiry, and 0 clears it. A Share that is gone ends
    as _tapped_share says. Otherwise a choice of 0 or one of EXPIRY_DAYS draws the Share's view again; any other choice
    changes nothing and draws nothing."""
    share = await _tapped_share(update, ctx)
    if share is None:
        return
    store: UserStore = ctx.bot_data["store"]
    parts = update.callback_query.data.split(":")
    if len(parts) < 3:
        await _edit_recorded(update, ctx,
                             *await _expiry_picker(store, share,
                                                  zone_of(ctx.bot_data)))
        return
    try:
        days = int(parts[2])
    except ValueError:
        return
    if days == 0:
        await store.clear_share_expiry(share.id)
    elif days in EXPIRY_DAYS:
        await store.set_share_expiry(share.id, share.email, share.username,
                                     expires_at_text(days))
    else:
        return
    await _edit_recorded(update, ctx, *await _share_view_for(ctx, share))


async def _expiry_picker(store: UserStore, share: PlexShare,
                         zone: Optional[tzinfo] = None
                         ) -> tuple[str, InlineKeyboardMarkup]:
    row = await store.get_share_expiry(share.id)
    now = (f"Now ends on {expiry_date_text(row.expires_at, zone)}." if row
           else "No expiry set.")
    sid = share.id
    rows = [[InlineKeyboardButton(f"{d} days",
                                  callback_data=f"{SHARE_EXPIRY}:{sid}:{d}")
             for d in EXPIRY_DAYS]]
    if row:
        rows.append([InlineKeyboardButton(
            "Clear expiry", callback_data=f"{SHARE_EXPIRY}:{sid}:0")])
    rows.append([InlineKeyboardButton(
        "⬅️ Back", callback_data=f"{SHARE_VIEW}:{sid}")])
    return (f"⏳ <b>Expiry for {html.escape(_who(share))}</b>\n{now}\n"
            "Pick how long from today.", InlineKeyboardMarkup(rows))


async def share_remove(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """A Share view's Remove (shrm:<id>): the confirm card."""
    share = await _tapped_share(update, ctx)
    if share is not None:
        await _edit_recorded(update, ctx, *_confirm_card(share))


async def cmd_uninvite(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    token = await _admin_gate(update, ctx)
    if token is None:
        return
    query = " ".join(ctx.args or ()).strip().lower()
    if not query:
        await update.effective_message.reply_text(
            "Usage: /uninvite <email or username> - removes their access "
            "(or cancels a pending invite).")
        return
    await send_typing(update, ctx)
    plex: PlexClient = ctx.bot_data["plex"]
    try:
        machine_id, _ = await plex.get_owned_server(token)
        shares = await plex.list_shares(token, machine_id)
    except LookupError:
        await update.effective_message.reply_text(_NO_SERVER)
        return
    except Exception as exc:
        logger.exception("share listing failed")
        await update.effective_message.reply_text(
            f"Couldn't list shares. {user_friendly_message(exc, admin=True)}")
        return
    matches = _matching(shares, query)
    if not matches:
        await update.effective_message.reply_text(
            f'No share matches "{query}". Nothing changed.')
        return
    if len(matches) == 1:
        await _reply_recorded(update, ctx,
                              *await _share_view_for(ctx, matches[0]))
        return
    ctx.user_data[_SHARE_QUERY_KEY] = query
    store: UserStore = ctx.bot_data["store"]
    await _reply_recorded(update, ctx, *_share_page(
        matches, 0, SHARE_MATCHES, _matches_header(len(matches), query),
        labels=_expiry_labels(matches, await store.list_share_expiries(),
                              zone_of(ctx.bot_data))))


async def _read_shares(plex: PlexClient, token: str
                       ) -> Optional[list[PlexShare]]:
    """The owned server's Shares for a removal, or None when Plex could not
    list them."""
    try:
        machine_id, _ = await plex.get_owned_server(token)
        return await plex.list_shares(token, machine_id)
    except Exception:
        logger.debug("share listing for a removal failed", exc_info=True)
        return None


async def _holder_username(store: UserStore,
                           shares: Optional[list[PlexShare]],
                           share_id: int) -> str:
    """The Plex username of an accepted Share's holder, read before the Share
    goes: from the Share listing, else the Expiry row's stored username.
    Empty when neither names one (a pending Invite has no username)."""
    for share in shares or ():
        if share.id == share_id:
            return (share.username or "") if share.accepted else ""
    row = await store.get_share_expiry(share_id)
    return (row.username or "") if row is not None else ""


async def remove_share_and_forget(
        store: UserStore, plex: PlexClient, token: str, share_id: int, *,
        still_due: Optional[Callable[[], Awaitable[bool]]] = None
) -> Optional[bool]:
    """The one Share removal: revoke the Share (or cancel a pending Invite),
    drop its Expiry row, and unlink the holder (their /link dies with their
    Plex access, so Follow pings, Subscription notices and the Digest stop).
    The holder is the Link whose Plex username matches the Share's, the same
    match the expiry reminder uses; no match leaves every Link as it is, and
    so does a Share listing that still names that username on another Share
    (see _unlink_holder). Returns True when Plex already had no such Share
    (the row is dropped then too); any other failure is raised with the row
    kept. `still_due` (the Expiry job's) is awaited right before the removal:
    False leaves everything as it is and returns None. Used by /uninvite,
    the Share view and the Expiry job."""
    shares = await _read_shares(plex, token)
    holder = await _holder_username(store, shares, share_id)
    if still_due is not None and not await still_due():
        return None
    try:
        await plex.remove_share(token, share_id)
    except NotFoundAPIError:
        if shares is None:
            shares = await _read_shares(plex, token)
        await forget_gone_share(store, share_id, holder, shares)
        return True
    await store.clear_share_expiry(share_id)
    if shares is None:
        shares = await _read_shares(plex, token)
    await _unlink_holder(store, holder, share_id, shares)
    return False


async def forget_gone_share(store: UserStore, share_id: int,
                            holder: Optional[str],
                            shares: Optional[list[PlexShare]]) -> None:
    """A Share Plex no longer has: drop its Expiry row and unlink the holder,
    exactly as a removal does (so not while `shares` names that username on
    another Share). `holder` is the Plex username read before the Share
    went; None reads the Expiry row's stored username before the row is
    dropped. `shares` is the listing read in the same operation, None when
    it could not be read. Every "already gone" path calls this."""
    if holder is None:
        row = await store.get_share_expiry(share_id)
        holder = (row.username or "") if row is not None else ""
    await store.clear_share_expiry(share_id)
    await _unlink_holder(store, holder, share_id, shares)


def _shared_elsewhere(shares: list[PlexShare], holder: str,
                      share_id: int) -> bool:
    """Whether a Share other than `share_id` carries the `holder` username
    (case-insensitive, like the unlink itself)."""
    name = holder.lower()
    return any(s.id != share_id and (s.username or "").lower() == name
               for s in shares)


async def _unlink_holder(store: UserStore, holder: str, share_id: int,
                         shares: Optional[list[PlexShare]]) -> None:
    """Unlink `holder` after Share `share_id` went, unless the listing read
    in the same operation still names that username on any other Share (a
    re-share in Plex web, a second Share). With no listing to check, the
    Link stays: an unlink is only done on proof the access is gone."""
    if not holder:
        return
    if shares is None:
        logger.warning("Kept the Link(s) of share %s's holder: the Share "
                       "listing could not be read to check for another "
                       "Share", share_id)
        return
    if _shared_elsewhere(shares, holder, share_id):
        logger.info("Kept the Link(s) of share %s's holder: another Share "
                    "has the same Plex username", share_id)
        return
    try:
        ids = await store.unlink_plex_username(holder)
    except Exception:
        logger.exception("unlinking the holder of share %s failed", share_id)
        return
    if ids:
        logger.info("Unlinked %d Link(s) after removing share %s",
                    len(ids), share_id)


async def uninvite_go(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if update.effective_user.id != ctx.bot_data.get("admin_id"):
        await q.answer("Admin only.", show_alert=True)
        return
    try:
        parts = q.data.split(":")
        share_id = int(parts[1])
        was_pending = len(parts) > 2 and parts[2] == "p"
    except (ValueError, IndexError):
        await q.answer()
        return
    await q.answer()
    # Double-tap guard: the second tap lands before the first edit strips
    # the keyboard; without this it would 404 and overwrite the success
    # message with a failure.
    # Kept per Share (share id -> the card's message id), not per person: a
    # Remove or Keep on another Share's card is not blocked by this one.
    running = ctx.user_data.setdefault("uninv_submitting", {})
    if share_id in running:
        return
    running[share_id] = getattr(q.message, "message_id", None)
    try:
        # A working state, without the keyboard: Keep and a second Remove
        # have nothing to press while Plex is called.
        await edit_or_send(q, "⏳ Removing...")
        await _uninvite_go_inner(update, ctx, share_id, was_pending)
    finally:
        running.pop(share_id, None)
        if not running:
            ctx.user_data.pop("uninv_submitting", None)


async def _uninvite_go_inner(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                             share_id: int, was_pending: bool) -> None:
    """Every end carries "⬅️ Admin"; a failure adds Try again, which re-sends
    the already confirmed removal."""
    q = update.callback_query
    store: UserStore = ctx.bot_data["store"]
    link = await store.get(update.effective_user.id)
    if link is None or not link.plex_token:
        await end_flow(update, ctx, "Your /link is no longer usable; /link first.",
                       ADMIN_HUB)
        return
    plex: PlexClient = ctx.bot_data["plex"]
    try:
        already_gone = await remove_share_and_forget(
            store, plex, link.plex_token, share_id)
    except Exception as exc:
        logger.exception("share removal failed")
        await end_flow(update, ctx,
                       f"Couldn't remove the share. {user_friendly_message(exc, admin=True)}",
                       ADMIN_HUB, q.data)
        return
    if already_gone:
        # Already gone (removed elsewhere, or a racing duplicate tap):
        # the desired end state holds, so report it as done.
        await end_flow(update, ctx, "✅ Already removed.", ADMIN_HUB)
        return
    await end_flow(update, ctx, "✅ Invite cancelled." if was_pending
                   else "✅ Access removed.", ADMIN_HUB)


async def uninvite_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """The confirm card's Keep button (its own prefix, so it can never
    collide with the invite conversation's cancel). Admin-gated: the
    handler edits whatever message the callback references."""
    q = update.callback_query
    if update.effective_user.id != ctx.bot_data.get("admin_id"):
        await q.answer("Admin only.", show_alert=True)
        return
    message_id = getattr(q.message, "message_id", None)
    if message_id is not None and message_id in (
            ctx.user_data.get("uninv_submitting") or {}).values():
        # A Remove is running on this card: it completes, so do not say
        # nothing changed.
        await q.answer("Removing now. It can't be cancelled.", show_alert=True)
        return
    await q.answer("Cancelled")
    await end_flow(update, ctx, "Cancelled, nothing changed.", ADMIN_HUB)
