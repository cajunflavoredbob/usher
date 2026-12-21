"""The /help guide: what a Linked user, an unlinked User and the Admin read for
a given server state, the command menu's descriptions and the Admin Hub's text.
The service-name and Follow-word scans (tests/test_no_service_names.py,
tests/test_no_follow_words.py) cover every string the guide is built from."""
from __future__ import annotations

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.admin_hub import render_admin_hub
from bot.help import build_help
from tests._handler_harness import make_ctx, make_link, make_update

ADMIN_ID = 999
USER_ID = 42
SUBSCRIBE = ("For a movie, once when it arrives. For a show, when it arrives "
             "and about each new episode after")


def _ctx(*, linked=True, subtitles=False, stats=False, digest=False,
         coming_soon=False, autofix=False, allow_all=False, admin_id=ADMIN_ID):
    ctx = make_ctx(admin_id=admin_id,
                   link=make_link(telegram_id=USER_ID) if linked else None)
    cfg = ctx.bot_data["settings_store"].settings
    cfg.digest_enabled = digest
    cfg.coming_soon_enabled = coming_soon
    ctx.bot_data["bazarr"] = object() if subtitles else None
    ctx.bot_data["tautulli"] = object() if stats else None
    ctx.bot_data["autofix_allow_all"] = allow_all
    ctx.bot_data["allowlist"] = {admin_id} | ({USER_ID} if autofix else set())
    return ctx


async def _help(ctx, user_id=USER_ID, **kw):
    return await build_help(ctx, user_id, **kw)


async def test_linked_user_text_covers_each_hub_in_plain_words():
    text = await _help(_ctx())
    assert (text.index("(/request)") < text.index("(/discover)")
            < text.index("(/tickets)") < text.index("(/account)"))
    assert "Ask for a movie or show" in text
    for name in ("My requests", "Trending", "Coming this week"):
        assert name in text
    assert "Report a problem with a movie or show" in text
    assert "Your Plex link and Notifications" in text
    assert "Link your Plex account first" not in text
    assert "/admin" not in text


async def test_subscribe_is_explained_with_the_movie_once_show_each_episode_rule():
    text = await _help(_ctx())
    assert f"Tap Subscribe on a title to hear about it. {SUBSCRIBE}." in text


async def test_old_typed_command_lines_are_gone():
    text = await _help(_ctx())
    assert "still work when typed" not in text
    assert not re.search(r"^\s*/\w+ - ", text, re.M)
    assert "link or unlink" not in text


async def test_unlinked_user_is_told_to_link_first():
    text = await _help(_ctx(linked=False))
    assert text.startswith("Link your Plex account first")
    assert "/account" in text.split("\n\n")[0]


async def test_auto_fix_named_only_for_a_user_who_can_use_it():
    assert "Auto-fix" not in await _help(_ctx())
    assert "Auto-fix" in await _help(_ctx(autofix=True))
    assert "Auto-fix" in await _help(_ctx(allow_all=True))


async def test_ask_the_admin_named_only_for_a_user_who_can_use_auto_fix():
    # A User who can reach Auto-fix is the one offered Ask the Admin.
    assert "Ask the Admin" in await _help(_ctx(autofix=True))
    assert "Ask the Admin" in await _help(_ctx(allow_all=True))
    # A User who cannot, the Admin, and a server with no download manager
    # never see it.
    assert "Ask the Admin" not in await _help(_ctx())
    assert "Ask the Admin" not in await _help(_ctx(), ADMIN_ID, status="x")
    no_manager = _ctx(autofix=True)
    no_manager.bot_data["radarr"] = None
    no_manager.bot_data["sonarr"] = None
    assert "Ask the Admin" not in await _help(no_manager)
    text = await _help(_ctx(autofix=True))
    assert ("If a fix brings back the same file or does not help, you can "
            "Ask the Admin.") in text


async def test_a_store_error_skips_the_link_first_line(monkeypatch, caplog):
    import bot.help as help_mod
    monkeypatch.setattr(help_mod, "is_linked",
                        AsyncMock(side_effect=RuntimeError("store down")))
    with caplog.at_level("WARNING", logger="usher"):
        text = await _help(_ctx(linked=False))
    assert "Link your Plex account first" not in text
    assert "(/request)" in text and "(/account)" in text
    assert any("Link" in r.getMessage() for r in caplog.records)


async def test_subtitles_named_only_with_the_subtitle_service():
    assert "Subtitles" not in await _help(_ctx())
    assert "Subtitles" in await _help(_ctx(subtitles=True))


async def test_watch_stats_name_my_stats_and_automatic_subscriptions():
    off = await _help(_ctx())
    assert "My stats" not in off and "Automatic subscriptions" not in off
    on = await _help(_ctx(stats=True))
    assert "My stats" in on and "Automatic subscriptions" in on


async def test_digest_and_coming_soon_each_get_a_line_only_when_on():
    off = await _help(_ctx())
    assert "Digest" not in off and "Coming soon" not in off
    digest = await _help(_ctx(digest=True))
    assert "The Digest lists" in digest and "Coming soon" not in digest
    soon = await _help(_ctx(coming_soon=True))
    assert "Coming soon lists" in soon and "Digest" not in soon
    both = await _help(_ctx(digest=True, coming_soon=True))
    assert "Subscriptions, the Digest, and Coming soon" in both
    assert "Notifications (Subscriptions)" in off
    assert "Notifications (Subscriptions and the Digest)" in digest
    assert "Notifications (Subscriptions and Coming soon)" in soon


async def test_digest_with_every_slot_off_is_not_named():
    ctx = _ctx(digest=True, coming_soon=True)
    cfg = ctx.bot_data["settings_store"].settings
    cfg.daily_on = cfg.weekly_on = cfg.monthly_on = False
    text = await _help(ctx)
    assert "Digest" not in text and "Coming soon" not in text


async def test_admin_dm_has_status_block_and_admin_paragraph():
    ctx = _ctx(autofix=False, stats=True)
    text = await _help(ctx, ADMIN_ID, status="STATUSBLOCK")
    assert text.startswith("<b>Connection status:</b>\nSTATUSBLOCK")
    for word in ("Invite", "Shares", "Status", "Now playing", "Broadcast",
                 "Digests", "Settings", "Request for someone", "Fix menu",
                 "Access asks"):
        assert word in text
    assert "Downloads" not in text
    # The Admin fixes from the Fix menu on a Ticket, not with Auto-fix.
    assert "Auto-fix" not in text
    assert ("see every Ticket. Open one and tap Fix to fix it yourself."
            ) in text
    assert "check how your report is going" not in text
    # The Admin is not told to link first.
    assert "Link your Plex account first" not in text


async def test_admin_now_playing_named_only_with_watch_stats():
    assert "Now playing" not in await _help(_ctx(), ADMIN_ID, status="x")


async def test_admin_downloads_named_only_with_the_downloader():
    ctx = _ctx()
    ctx.bot_data["sabnzbd"] = None
    assert "Downloads" not in await _help(ctx, ADMIN_ID, status="x")
    ctx.bot_data["sabnzbd"] = object()
    assert "Downloads" in await _help(ctx, ADMIN_ID, status="x")


async def test_admin_in_a_group_gets_the_status_pointer_not_the_block():
    text = await _help(_ctx(), ADMIN_ID, in_group=True, status="STATUSBLOCK")
    assert text.startswith("DM me /status for the connection status.")
    assert "STATUSBLOCK" not in text and "Connection status" not in text
    assert "Broadcast" in text


async def test_a_user_never_gets_the_admin_paragraph_or_status():
    text = await _help(_ctx(), USER_ID, status="STATUSBLOCK")
    assert "STATUSBLOCK" not in text and "Broadcast" not in text


# --- /help and /start use the builder ------------------------------------------

async def test_start_is_a_greeting_then_the_same_guide_as_help():
    import bot.app as app_mod
    ctx = _ctx()
    start = make_update(text="/start", user_id=USER_ID)
    await app_mod.cmd_start(start, ctx)
    helped = make_update(text="/help", user_id=USER_ID)
    await app_mod.cmd_help(helped, ctx)
    start_text = start.effective_message.reply_calls[0]["text"]
    help_text = helped.effective_message.reply_calls[0]["text"]
    assert start_text.startswith("Hi! I take movie/TV requests")
    assert start_text.endswith(help_text)
    assert not help_text.startswith("Hi!")
    assert start.effective_message.reply_calls[0]["parse_mode"] == "HTML"


async def test_admin_start_in_a_dm_checks_connections_once(monkeypatch):
    import bot.app as app_mod
    check = AsyncMock(return_value={})
    monkeypatch.setattr(app_mod, "_check_connections", check)
    monkeypatch.setattr(app_mod, "format_status", lambda s: "STATUSBLOCK")
    upd = make_update(text="/start", user_id=ADMIN_ID)
    await app_mod.cmd_start(upd, _ctx())
    assert "STATUSBLOCK" in upd.effective_message.reply_calls[0]["text"]
    check.assert_awaited_once()


# --- the command menu and the Admin Hub ----------------------------------------

def test_menu_descriptions_for_request_account_help_and_admin_match_the_hubs_and_stay_short():
    from bot.app import _ADMIN_BOT_COMMANDS
    menu = dict(_ADMIN_BOT_COMMANDS)
    assert "link or unlink" not in menu["account"]
    assert "settings" in menu["account"]
    assert "status" not in menu["help"]
    assert "Digests" in menu["admin"] and "settings" in menu["admin"]
    assert "Seerr" not in menu["request"]
    assert "ask for" in menu["request"]
    assert "trending" not in menu["request"]
    assert "this week" in menu["discover"] and "Subscribe" in menu["discover"]
    for desc in menu.values():
        assert 0 < len(desc) < 256


async def test_admin_hub_text_names_every_button_it_shows():
    for sab in (None, object()):
        ctx = make_ctx(admin_id=ADMIN_ID)
        ctx.bot_data["sabnzbd"] = sab
        view = await render_admin_hub(SimpleNamespace(), ctx)
        assert len(view.buttons) == (7 if sab else 6)
        for button in view.buttons:
            label = re.sub(r"^\W+", "", button.text)
            assert label in view.text, label


async def test_auto_fix_is_not_named_without_a_download_manager():
    ctx = _ctx(autofix=True)
    ctx.bot_data["radarr"] = None
    ctx.bot_data["sonarr"] = None
    assert "Auto-fix" not in await _help(ctx)


async def test_admin_hub_text_leaves_out_downloads_without_the_downloader():
    ctx = make_ctx(admin_id=ADMIN_ID)
    ctx.bot_data["sabnzbd"] = None
    view = await render_admin_hub(SimpleNamespace(), ctx)
    assert "Downloads" not in view.text


async def test_help_says_subscribe_belongs_to_discover_and_requests_does_not_mention_it():
    text = await _help(_ctx())
    requests, discover = text.index("(/request)"), text.index("(/discover)")
    tickets = text.index("(/tickets)")
    assert "Subscribe" not in text[requests:discover]
    assert "Search for a movie or show" in text[discover:tickets]
    assert "Subscribe" in text[discover:tickets]
