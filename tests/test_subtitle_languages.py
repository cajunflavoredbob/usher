"""Subtitle languages: the store table, the Account Hub's Subtitles button and
card, and the warning Test Bazarr gives for a language no longer enabled."""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import hub, subtitles
from bot.callback_prefixes import (ACCOUNT_SUBTITLES, SUBTITLE_NONE,
                                   SUBTITLE_PAGE, SUBTITLE_TOGGLE)
from bot.link_flow import render_account
from bot.subtitles import (account_subtitles, subtitle_toggle,
                           subtitles_page)
from bazarr import collect_warnings
from store import UserStore

from tests._handler_harness import make_ctx, make_link, make_update
from tests.test_bazarr_client import _client, _healthy


@pytest.fixture(autouse=True)
def _restore_hubs(monkeypatch):
    monkeypatch.setattr(hub, "HUBS", dict(hub.HUBS))


def _lang(code, name=None, enabled=True):
    return {"name": name or code.upper(), "code2": code, "code3": code + "x",
            "enabled": enabled}


EN, FR, DE = _lang("en", "English"), _lang("fr", "French"), _lang("de", "German")


async def _link(store, telegram_id):
    await store.link_with_plex(
        telegram_id=telegram_id, seerr_id=telegram_id, seerr_display="U",
        plex_token="tok", plex_uuid=f"u{telegram_id}",
        plex_username=f"p{telegram_id}")


def _ctx(store, languages=None, *, unreadable=False, configured=True):
    ctx = make_ctx(admin_id=999)
    ctx.bot_data["store"] = store
    ctx.bot_data["settings_store"].settings.bazarr_fetch_subtitles = True
    if configured:
        bazarr = SimpleNamespace(get_languages=AsyncMock())
        if unreadable:
            bazarr.get_languages.side_effect = RuntimeError("down")
        else:
            bazarr.get_languages.return_value = languages or []
        ctx.bot_data["bazarr"] = bazarr
    return ctx


def _buttons(upd):
    markup = upd.callback_query.edits[-1]["reply_markup"]
    return [[(b.text, b.callback_data) for b in row]
            for row in markup.inline_keyboard]


def _flat(upd):
    return [pair for row in _buttons(upd) for pair in row]


def _labels(upd):
    return [t for t, _ in _flat(upd)]


def _text(upd):
    return upd.callback_query.edits[-1]["text"]


async def _open(ctx, user_id=1, data=ACCOUNT_SUBTITLES):
    upd = make_update(callback_data=data, user_id=user_id)
    await (account_subtitles if data == ACCOUNT_SUBTITLES
           else subtitles_page)(upd, ctx)
    return upd


async def _toggle(ctx, code, user_id=1):
    upd = make_update(callback_data=f"{SUBTITLE_TOGGLE}:{code}",
                      user_id=user_id)
    await subtitle_toggle(upd, ctx)
    return upd


# --- store ---------------------------------------------------------------

async def test_store_keeps_each_chosen_language_once_in_the_order_chosen(fresh_store):
    await _link(fresh_store, 1)
    await _link(fresh_store, 2)
    assert await fresh_store.list_subtitle_languages(1) == []
    assert await fresh_store.add_subtitle_language(1, "fr") is True
    assert await fresh_store.add_subtitle_language(1, "en") is True
    assert await fresh_store.add_subtitle_language(1, "fr") is False
    assert await fresh_store.list_subtitle_languages(1) == ["fr", "en"]
    assert await fresh_store.list_subtitle_languages(2) == []


async def test_store_removes_one_language_and_reports_whether_it_was_there(fresh_store):
    await _link(fresh_store, 1)
    await _link(fresh_store, 2)
    await fresh_store.add_subtitle_language(1, "fr")
    await fresh_store.add_subtitle_language(1, "en")
    assert await fresh_store.remove_subtitle_language(1, "fr") is True
    assert await fresh_store.remove_subtitle_language(1, "fr") is False
    assert await fresh_store.list_subtitle_languages(1) == ["en"]


async def test_store_lists_every_chosen_language_once_across_users(fresh_store):
    await _link(fresh_store, 1)
    await _link(fresh_store, 2)
    await fresh_store.add_subtitle_language(1, "fr")
    await fresh_store.add_subtitle_language(2, "fr")
    await fresh_store.add_subtitle_language(2, "en")
    assert await fresh_store.list_chosen_subtitle_languages() == ["en", "fr"]


async def test_unlink_removes_the_users_subtitle_language_rows(fresh_store):
    await _link(fresh_store, 1)
    await _link(fresh_store, 2)
    await fresh_store.add_subtitle_language(1, "en")
    await fresh_store.add_subtitle_language(1, "fr")
    await fresh_store.add_subtitle_language(2, "en")
    await fresh_store.unlink(1)
    assert await fresh_store.list_subtitle_languages(1) == []
    assert await fresh_store.list_subtitle_languages(2) == ["en"]


async def test_unlinking_by_plex_username_removes_their_rows_too(fresh_store):
    await _link(fresh_store, 1)
    await fresh_store.add_subtitle_language(1, "en")
    await fresh_store.unlink_plex_username("p1")
    assert await fresh_store.list_subtitle_languages(1) == []


async def test_add_for_a_user_who_is_not_linked_stores_nothing(fresh_store):
    assert await fresh_store.add_subtitle_language(9, "en") is False
    assert await fresh_store.list_subtitle_languages(9) == []
    await _link(fresh_store, 9)
    await fresh_store.unlink(9)
    assert await fresh_store.add_subtitle_language(9, "en") is False
    assert await fresh_store.list_chosen_subtitle_languages() == []


async def test_a_database_without_the_table_upgrades_and_keeps_its_rows(
        tmp_db_path, fresh_token_crypto):
    with sqlite3.connect(tmp_db_path) as c:
        c.execute("CREATE TABLE user_prefs (telegram_id INTEGER PRIMARY KEY, "
                  "digest INTEGER NOT NULL DEFAULT 0, "
                  "auto_follow INTEGER NOT NULL DEFAULT 1)")
        c.execute("INSERT INTO user_prefs (telegram_id, digest) VALUES (7, 1)")
        c.execute("PRAGMA user_version = 6")
    store = UserStore(tmp_db_path, crypto=fresh_token_crypto)
    assert (await store.get_prefs(7))["digest_weekly"] is True
    await _link(store, 7)
    await store.add_subtitle_language(7, "en")
    assert await store.list_subtitle_languages(7) == ["en"]


# --- the Account Hub button ----------------------------------------------

async def test_account_hub_shows_subtitles_beside_notifications_and_unlink_when_bazarr_is_set_up():
    ctx = make_ctx(link=make_link(telegram_id=1))
    ctx.bot_data["bazarr"] = object()
    view = await render_account(make_update(text="/account", user_id=1), ctx)
    assert [(b.text, b.callback_data) for b in view.buttons] == [
        ("🔔 Notifications", "accnt"), ("💬 Subtitles", ACCOUNT_SUBTITLES),
        ("🔓 Unlink", "accul")]


async def test_account_hub_has_no_subtitles_button_without_bazarr():
    ctx = make_ctx(link=make_link(telegram_id=1))
    ctx.bot_data["bazarr"] = None
    view = await render_account(make_update(text="/account", user_id=1), ctx)
    assert ACCOUNT_SUBTITLES not in [b.callback_data for b in view.buttons]


async def test_account_hub_has_no_subtitles_button_when_not_linked():
    ctx = make_ctx(link=None)
    ctx.bot_data["bazarr"] = object()
    view = await render_account(make_update(text="/account", user_id=1), ctx)
    assert ACCOUNT_SUBTITLES not in [b.callback_data for b in view.buttons]


# --- the card ------------------------------------------------------------

async def test_card_explains_itself_and_offers_each_enabled_language(fresh_store):
    await _link(fresh_store, 1)
    ctx = _ctx(fresh_store, [EN, FR, _lang("xx", "Off", enabled=False)])
    upd = await _open(ctx)
    assert ("I'll look for subtitles in these languages for what you "
            "request or subscribe to, on titles that are set up for "
            "subtitles.") in _text(upd)
    assert _flat(upd) == [
        ("English", f"{SUBTITLE_TOGGLE}:en"),
        ("French", f"{SUBTITLE_TOGGLE}:fr"),
        ("⬅️ Account", "hubo:account")]


async def test_card_promises_no_fetch_while_the_fetch_switch_is_off(fresh_store):
    await _link(fresh_store, 1)
    ctx = _ctx(fresh_store, [EN])
    ctx.bot_data["settings_store"].settings.bazarr_fetch_subtitles = False
    text = _text(await _open(ctx))
    assert "Choose the subtitle languages you want." in text
    assert "look for" not in text and "fetch" not in text.lower()
    ctx.bot_data["settings_store"].settings.bazarr_fetch_subtitles = True
    assert "I'll look for subtitles" in _text(await _open(ctx))


async def test_card_promises_no_fetch_when_the_settings_cannot_be_read(fresh_store):
    await _link(fresh_store, 1)
    ctx = _ctx(fresh_store, [EN])
    ctx.bot_data["settings_store"] = SimpleNamespace()
    assert "look for" not in _text(await _open(ctx))
    del ctx.bot_data["settings_store"]
    assert "look for" not in _text(await _open(ctx))


async def test_tapping_a_language_adds_it_and_tapping_again_removes_it(fresh_store):
    await _link(fresh_store, 1)
    ctx = _ctx(fresh_store, [EN, FR])
    upd = await _toggle(ctx, "fr")
    assert await fresh_store.list_subtitle_languages(1) == ["fr"]
    assert ("✅ French", f"{SUBTITLE_TOGGLE}:fr") in _flat(upd)
    upd = await _toggle(ctx, "fr")
    assert await fresh_store.list_subtitle_languages(1) == []
    assert ("French", f"{SUBTITLE_TOGGLE}:fr") in _flat(upd)


async def test_two_languages_can_be_chosen_and_both_are_stored(fresh_store):
    await _link(fresh_store, 1)
    ctx = _ctx(fresh_store, [EN, FR, DE])
    await _toggle(ctx, "en")
    upd = await _toggle(ctx, "de")
    assert await fresh_store.list_subtitle_languages(1) == ["en", "de"]
    ticked = [t for t in _labels(upd) if t.startswith("✅")]
    assert ticked == ["✅ English", "✅ German"]


async def test_current_picks_are_listed_first(fresh_store):
    await _link(fresh_store, 1)
    await fresh_store.add_subtitle_language(1, "de")
    ctx = _ctx(fresh_store, [EN, FR, DE])
    upd = await _open(ctx)
    assert _labels(upd)[:3] == ["✅ German", "English", "French"]


async def test_a_pick_bazarr_no_longer_enables_stays_listed_and_removable(fresh_store):
    await _link(fresh_store, 1)
    await fresh_store.add_subtitle_language(1, "zz")
    ctx = _ctx(fresh_store, [EN])
    upd = await _open(ctx)
    assert _flat(upd)[0] == ("✅ zz (not offered now)", f"{SUBTITLE_TOGGLE}:zz")
    await _toggle(ctx, "zz")
    assert await fresh_store.list_subtitle_languages(1) == []


async def test_a_language_bazarr_does_not_offer_cannot_be_added(fresh_store):
    await _link(fresh_store, 1)
    ctx = _ctx(fresh_store, [EN, _lang("xx", "Off", enabled=False)])
    await _toggle(ctx, "xx")
    await _toggle(ctx, "qq")
    assert await fresh_store.list_subtitle_languages(1) == []


async def test_unreadable_bazarr_says_so_and_shows_only_current_picks_removable(fresh_store):
    await _link(fresh_store, 1)
    await fresh_store.add_subtitle_language(1, "en")
    await fresh_store.add_subtitle_language(1, "fr")
    ctx = _ctx(fresh_store, unreadable=True)
    upd = await _open(ctx)
    assert "couldn't load the list of languages" in _text(upd)
    assert _flat(upd) == [("✅ en", f"{SUBTITLE_TOGGLE}:en"),
                          ("✅ fr", f"{SUBTITLE_TOGGLE}:fr"),
                          ("🚫 None", SUBTITLE_NONE),
                          ("⬅️ Account", "hubo:account")]
    upd = await _toggle(ctx, "en")
    assert await fresh_store.list_subtitle_languages(1) == ["fr"]
    assert "couldn't load the list of languages" in _text(upd)
    await _toggle(ctx, "qq")  # nothing new can be added while unreadable
    assert await fresh_store.list_subtitle_languages(1) == ["fr"]


async def test_unreadable_bazarr_with_no_picks_shows_only_the_back_button(fresh_store):
    await _link(fresh_store, 1)
    upd = await _open(_ctx(fresh_store, unreadable=True))
    assert _flat(upd) == [("⬅️ Account", "hubo:account")]
    assert "couldn't load the list of languages just now. Try again" in _text(upd)
    assert "current picks" not in _text(upd)


async def test_more_languages_than_fit_page_with_picks_on_the_first_page(
        fresh_store, monkeypatch):
    monkeypatch.setattr(subtitles, "SUBTITLE_PAGE_SIZE", 3)
    await _link(fresh_store, 1)
    codes = ["a1", "a2", "a3", "a4", "a5", "a6", "a7"]
    await fresh_store.add_subtitle_language(1, "a7")
    ctx = _ctx(fresh_store, [_lang(c, c.upper()) for c in codes])
    first = await _open(ctx)
    labels = _labels(first)
    assert labels[:3] == ["✅ A7", "A1", "A2"]
    assert ("Next ➡️", f"{SUBTITLE_PAGE}:1") in _flat(first)
    assert not any(t.startswith("⬅️ Prev") for t in labels)
    second = await _open(ctx, data=f"{SUBTITLE_PAGE}:1")
    assert _labels(second)[:3] == ["A3", "A4", "A5"]
    assert ("⬅️ Prev", f"{SUBTITLE_PAGE}:0") in _flat(second)
    last = await _open(ctx, data=f"{SUBTITLE_PAGE}:2")
    assert _labels(last)[:1] == ["A6"]
    assert not any(t.startswith("Next") for t in _labels(last))


async def test_the_first_page_grows_to_hold_every_pick(fresh_store, monkeypatch):
    monkeypatch.setattr(subtitles, "SUBTITLE_PAGE_SIZE", 2)
    await _link(fresh_store, 1)
    for c in ("a1", "a2", "a3"):
        await fresh_store.add_subtitle_language(1, c)
    ctx = _ctx(fresh_store, [_lang(c, c.upper())
                             for c in ("a1", "a2", "a3", "a4")])
    upd = await _open(ctx)
    assert _labels(upd)[:3] == ["✅ A1", "✅ A2", "✅ A3"]


async def test_a_toggle_redraws_the_card_with_the_new_pick_first(fresh_store, monkeypatch):
    monkeypatch.setattr(subtitles, "SUBTITLE_PAGE_SIZE", 2)
    await _link(fresh_store, 1)
    ctx = _ctx(fresh_store, [_lang(c, c.upper()) for c in ("a1", "a2", "a3")])
    upd = await _toggle(ctx, "a3")
    assert _labels(upd)[0] == "✅ A3"


async def test_a_toggle_from_a_user_who_is_no_longer_linked_changes_nothing(fresh_store):
    ctx = _ctx(fresh_store, [EN])
    upd = await _toggle(ctx, "en", user_id=5)
    assert await fresh_store.list_subtitle_languages(5) == []
    assert "Link your Plex account first." in _text(upd)
    # and a removal does not either
    with fresh_store._conn() as c:
        c.execute("INSERT INTO subtitle_languages (telegram_id, code2) "
                  "VALUES (5, 'en')")
    await _toggle(ctx, "en", user_id=5)
    assert await fresh_store.list_subtitle_languages(5) == ["en"]


async def test_the_card_without_bazarr_says_it_is_not_available(fresh_store):
    await _link(fresh_store, 1)
    ctx = _ctx(fresh_store, configured=False)
    upd = await _open(ctx)
    assert "aren't available" in _text(upd)
    await _toggle(ctx, "en")
    assert await fresh_store.list_subtitle_languages(1) == []


async def test_the_card_text_names_no_backend_service(fresh_store):
    import re
    from tests.test_no_service_names import SERVICE_NAME
    await _link(fresh_store, 1)
    await fresh_store.add_subtitle_language(1, "zz")
    for ctx in (_ctx(fresh_store, [EN]), _ctx(fresh_store, unreadable=True),
                _ctx(fresh_store, configured=False)):
        upd = await _open(ctx)
        shown = _text(upd) + " ".join(_labels(upd))
        assert not re.search(SERVICE_NAME, shown), shown


async def test_a_stale_card_can_still_remove_a_pick_when_bazarr_is_not_set_up(fresh_store):
    await _link(fresh_store, 1)
    await fresh_store.add_subtitle_language(1, "en")
    ctx = _ctx(fresh_store, configured=False)
    await _toggle(ctx, "en")
    assert await fresh_store.list_subtitle_languages(1) == []


async def test_a_pick_bazarr_no_longer_lists_at_all_still_explains_itself(fresh_store):
    await _link(fresh_store, 1)
    await fresh_store.add_subtitle_language(1, "zz")
    upd = await _open(_ctx(fresh_store, []))
    assert _flat(upd)[0][0] == "✅ zz (not offered now)"
    assert "(not offered now) is no longer available" in _text(upd)


async def test_a_language_code_the_button_route_cannot_match_is_not_offered(fresh_store):
    import re
    from bot.callback_prefixes import SUBTITLE_CODE_PATTERN
    await _link(fresh_store, 1)
    bad = [_lang("a.b", "Dot"), _lang("x" * 13, "Long"), _lang("x" * 70, "Huge")]
    upd = await _open(_ctx(fresh_store, [EN] + bad))
    assert _labels(upd) == ["English", "⬅️ Account"]
    for _, data in _flat(upd)[:-1]:
        assert re.fullmatch(f"{SUBTITLE_TOGGLE}:{SUBTITLE_CODE_PATTERN}", data)


async def test_a_user_can_hold_at_most_twenty_languages(fresh_store):
    await _link(fresh_store, 1)
    codes = [f"l{i:02d}" for i in range(21)]
    ctx = _ctx(fresh_store, [_lang(c, c.upper()) for c in codes])
    for c in codes[:20]:
        await _toggle(ctx, c)
    upd = await _toggle(ctx, codes[20])
    assert len(await fresh_store.list_subtitle_languages(1)) == 20
    assert upd.callback_query.answers[-1][0] == "You can choose up to 20 languages."
    upd = await _toggle(ctx, codes[0])  # a removal still works at the cap
    assert len(await fresh_store.list_subtitle_languages(1)) == 19
    assert len(_flat(upd)) <= 100


async def test_an_add_of_an_unavailable_language_or_unreadable_list_tells_the_user_why(fresh_store):
    import re
    from tests.test_no_service_names import SERVICE_NAME
    await _link(fresh_store, 1)
    upd = await _toggle(_ctx(fresh_store, [EN]), "qq")
    gone = upd.callback_query.answers[-1][0]
    assert gone == "That language isn't available now."
    upd = await _toggle(_ctx(fresh_store, unreadable=True), "en")
    down = upd.callback_query.answers[-1][0]
    assert down == "I couldn't load the languages just now. Try again soon."
    assert not re.search(SERVICE_NAME, gone + down)
    assert await fresh_store.list_subtitle_languages(1) == []


# --- Test Bazarr ---------------------------------------------------------

async def test_test_bazarr_warns_when_a_chosen_language_is_not_enabled():
    client = _client(_healthy(**{"/api/system/languages": [
        _lang("en", "English"), _lang("fr", "French", enabled=False)]}))
    warnings = await collect_warnings(client, ["en", "fr", "zz"])
    await client.close()
    assert warnings == [
        "A language a User chose is not enabled in Bazarr: French (fr).",
        "A language a User chose is not enabled in Bazarr: zz."]


async def test_test_bazarr_does_not_warn_when_every_chosen_language_is_enabled():
    client = _client(_healthy(**{"/api/system/languages": [_lang("en")]}))
    assert await collect_warnings(client, ["en"]) == []
    await client.close()


async def test_test_bazarr_does_not_read_languages_when_nobody_chose_one():
    seen = []
    client = _client(_healthy(), seen)
    assert await collect_warnings(client, []) == []
    await client.close()
    assert "/api/system/languages" not in [r.url.path for r in seen]


async def test_test_bazarr_says_when_it_could_not_read_the_languages():
    client = _client(_healthy())  # no /system/languages route: a 404
    assert await collect_warnings(client, ["en"]) == [
        "Could not read Bazarr's languages."]
    await client.close()


async def test_the_bazarr_test_lists_a_chosen_language_that_is_not_enabled(
        fresh_store, monkeypatch):
    import webui

    class Fake:
        async def ping(self):
            return "1.6.2"

        async def close(self):
            pass

        async def get_health(self):
            return []

        async def get_language_profiles(self):
            return [{"profileId": 1}]

        async def get_providers(self):
            return [{"name": "p", "status": "Good", "retry": "-"}]

        async def count_titles_without_profile(self, kind):
            return (0, 1)

        async def get_plex_refresh(self):
            return {"use_plex": True, "update_movies": True,
                    "update_series": True}

        async def get_languages(self):
            return [_lang("en", "English")]

    await _link(fresh_store, 1)
    await fresh_store.add_subtitle_language(1, "fr")
    monkeypatch.setattr(webui, "BazarrClient", lambda *a, **k: Fake())
    monkeypatch.setattr(webui, "_warning_user_store", fresh_store)
    ok, detail = await webui._ping_connection("bazarr", "http://b.test", "k")
    assert ok is True
    assert detail == ("Connected (Bazarr v1.6.2). Warnings: A language a User "
                      "chose is not enabled in Bazarr: fr.")
    monkeypatch.setattr(webui, "_warning_user_store", None)
    ok, detail = await webui._ping_connection("bazarr", "http://b.test", "k")
    assert detail == "Connected (Bazarr v1.6.2)"


async def test_a_toggle_whose_language_read_hangs_answers_within_the_deadline(
        fresh_store, monkeypatch):
    import asyncio
    await _link(fresh_store, 1)
    monkeypatch.setattr(subtitles, "CALL_DEADLINE_S", 0.05)
    ctx = _ctx(fresh_store, [EN])

    async def hang():
        await asyncio.sleep(30)
    ctx.bot_data["bazarr"].get_languages = hang
    upd = make_update(callback_data=f"{SUBTITLE_TOGGLE}:en", user_id=1)
    await asyncio.wait_for(subtitle_toggle(upd, ctx), 5)
    assert "couldn't load the languages" in upd.callback_query.answers[0][0]
    assert await fresh_store.list_subtitle_languages(1) == []
