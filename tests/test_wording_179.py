"""#179: wrong or stale wording across the bot."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot import link_flow
from bot.access_asks import _PREVIEW
from bot.admin_hub import admin_button_sentence
from bot.callback_prefixes import LINK_HELP
from bot.help import build_help
from bot.settings_admin import AUTOFIX
from bot.ticket_flow import _fixes_today
from bot.webhook_handlers import _MEDIA_EVENTS
from tests._handler_harness import make_ctx, make_link, make_update

ARRIVAL_ONLY = " Tap Subscribe on a title to hear about it. Once when it arrives."
EPISODES_ONLY = (" Tap Subscribe on a show to hear about each new episode.")
BOTH = (" Tap Subscribe on a title to hear about it. For a movie, once when "
        "it arrives. For a show, when it arrives and about each new episode "
        "after.")


def test_link_consent_covers_requests_and_tickets():
    text, _ = link_flow._consent_prompt()
    assert "requests and tickets" in text
    assert "tickets you submit" not in text


async def test_link_success_names_requests_as_well_as_tickets():
    ctx = make_ctx()
    ctx.bot_data["seerr"].login_with_plex = AsyncMock(return_value=(7, "User1"))
    ctx.bot_data["plex"].get_user = AsyncMock(
        return_value=SimpleNamespace(uuid="u", username="user1plex", id=None))
    ctx.bot_data["store"].link_with_plex = AsyncMock()
    await link_flow._finalize_link(make_update(callback_data=LINK_HELP), ctx, "tok")
    text = ctx.bot.send_message.call_args.kwargs["text"]
    assert "/request" in text and "/requests" in text
    assert "/issue" in text and "/tickets" in text


def test_daily_limit_text_agrees_with_the_number():
    assert _fixes_today(1) == "1 auto-fix today"
    assert _fixes_today(3) == "3 auto-fixes today"


def test_pending_request_dm_does_not_send_the_admin_to_seerr():
    text = _MEDIA_EVENTS["MEDIA_PENDING"][1]
    assert "Seerr" not in text and "approve it in" not in text


def test_admin_hub_names_now_playing_only_with_watch_stats():
    on = admin_button_sentence({"tautulli": object()})
    off = admin_button_sentence({"tautulli": None})
    assert "check Status (with Now playing)," in on
    assert "Now playing" not in off and "check Status," in off


def test_autofix_note_says_what_each_ticket_type_gets():
    note = AUTOFIX.note
    assert "Video Ticket" in note and "Audio Ticket" in note
    assert "blocklists" in note
    assert ("On a Subtitles Ticket for one episode or a movie, it fixes the "
            "subtitles and leaves the video alone when the subtitle service "
            "is connected, and deletes the file and searches otherwise."
            ) in note
    assert "On a Video, Audio or Subtitles Ticket" not in note


def test_access_preview_says_the_admin_sees_the_username():
    assert "@username" in _PREVIEW


def _help_ctx(*, dms=True, pings=True, link="ok"):
    ctx = make_ctx(link=None)
    cfg = ctx.bot_data["settings_store"].settings
    cfg.tg_notify_subscriptions = dms
    cfg.tg_notify_follows = pings
    ctx.bot_data["store"].get = AsyncMock(return_value=link)
    return ctx


async def test_help_subscribe_line_follows_the_two_notice_switches():
    link = make_link(telegram_id=42)

    async def text(**kw):
        return await build_help(_help_ctx(link=link, **kw), 42)

    assert BOTH in await text()
    only_arrival = await text(pings=False)
    assert ARRIVAL_ONLY in only_arrival
    assert "each new episode" not in only_arrival
    only_episodes = await text(dms=False)
    assert EPISODES_ONLY in only_episodes
    assert "when it arrives" not in only_episodes
    assert "Subscribe" not in await text(dms=False, pings=False)


async def test_help_and_account_agree_for_an_undecryptable_link():
    broken = make_link(telegram_id=42, decrypt_failed=True)
    text = await build_help(_help_ctx(link=broken), 42)
    assert "open /account and tap Link" not in text
    assert "tap Unlink, then tap Link" in text
    view = await link_flow.render_account(make_update(user_id=42),
                                          _help_ctx(link=broken))
    assert [b.text for b in view.buttons] == ["🔓 Unlink"]
    plain = await build_help(_help_ctx(link=None), 42)
    assert "open /account and tap Link" in plain


async def test_help_and_account_agree_for_a_legacy_link_with_no_token():
    legacy = make_link(telegram_id=42, plex_token="")
    text = await build_help(_help_ctx(link=legacy), 42)
    assert "open /account and tap Link" not in text
    assert "tap Unlink, then tap Link" in text
    view = await link_flow.render_account(make_update(user_id=42),
                                          _help_ctx(link=legacy))
    assert "Unlink" in [b.text.split(" ", 1)[-1] for b in view.buttons]
