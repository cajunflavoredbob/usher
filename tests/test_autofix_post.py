"""Tests for /admin/autofix POST: allow-all + unlimited flag parsing, the
retention of the underlying Auto-fix list / daily-limit values, and the name
picker (who is added, removed or kept on a save)."""
from __future__ import annotations

import re

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import webui

SECRET = b"0123456789abcdef0123456789abcdef"
# Signed AND session-bound since 0.13.0. Pin one admin session cookie so its
# signature is stable, and bind the CSRF token to it.
_SESSION = webui._make_session_cookie(SECRET, "admin")
CSRF = webui.generate_csrf_token(SECRET, _SESSION.rsplit(".", 1)[-1])


class _Linked:
    """The panel's user store: the Linked users list_linked_users gives, or
    a failure when `broken`."""

    def __init__(self):
        self.users = [(1000, 20, "Ana"), (1001, 21, ""), (1002, 22, "Ben")]
        self.broken = False

    async def list_linked_users(self):
        if self.broken:
            raise RuntimeError("database is locked")
        return list(self.users)


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.delenv("USHER_WEBHOOK_SECRET", raising=False)
    settings_path = tmp_path / "settings.json"
    store = webui.SettingsStore(settings_path)
    store.settings.admin.username = "admin"
    store.settings.admin.password_hash = "x"
    store.save()

    linked = _Linked()
    app = web.Application()
    webui.attach_webui(
        app,
        settings_store=store,
        session_secret=SECRET,
        data_dir=tmp_path,
        settings_path=settings_path,
        db_path=tmp_path / "mappings.sqlite",
        user_store=linked,
    )
    async with TestClient(TestServer(app)) as c:
        c.store = store  # type: ignore[attr-defined]
        c.linked = linked  # type: ignore[attr-defined]
        yield c


def _cookies():
    return {
        webui.SESSION_COOKIE: _SESSION,
        "usher_csrf": CSRF,
    }


async def _post(c, fields):
    data = {"csrf_token": CSRF, "daily_autofix_limit": "3", **fields}
    return await c.post("/admin/autofix", data=data, cookies=_cookies())


SHOWN = ("1000", "1001", "1002")


async def _page(c):
    return await (await c.get("/admin/autofix", cookies=_cookies())).text()


def _box(html, tg):
    """The checkbox of a person on the page, or None."""
    return re.search(rf'<input type="checkbox" name="autofix_ids" '
                     rf'value="{tg}"[^>]*>', html)


async def test_allow_all_checked_sets_flag_and_a_save_with_the_same_ticks_leaves_the_list_unchanged(client):
    client.store.settings.allowed_autofix_telegram_ids = [1000, 1002]
    r = await _post(client, {"autofix_allow_all": "on", "autofix_shown": SHOWN,
                             "autofix_ids": ["1000", "1002"]})
    assert r.status == 200
    s = client.store.settings
    assert s.autofix_allow_all is True
    assert s.allowed_autofix_telegram_ids == [1000, 1002]  # retained


async def test_allow_all_unchecked_clears_flag_and_a_save_with_the_same_ticks_leaves_the_list_unchanged(client):
    client.store.settings.autofix_allow_all = True
    client.store.settings.allowed_autofix_telegram_ids = [1001]
    r = await _post(client, {"autofix_shown": SHOWN, "autofix_ids": "1001"})
    assert r.status == 200
    s = client.store.settings
    assert s.autofix_allow_all is False
    assert s.allowed_autofix_telegram_ids == [1001]


async def test_the_page_lists_linked_users_by_name_with_the_bots_fallback(client):
    html = await _page(client)
    assert "Ana" in html and "Ben" in html
    assert "User 21" in html  # no display name: the bot picker's fallback
    assert "1001" not in re.sub(r'value="1001"', "", html)  # no raw ID shown
    assert 'name="allowed_autofix_telegram_ids"' not in html
    assert 'type="text" id="allowed-ids"' not in html


async def test_a_ticked_name_is_on_the_list_and_an_unticked_one_is_not(client):
    client.store.settings.allowed_autofix_telegram_ids = [1002]
    html = await _page(client)
    assert "checked" in _box(html, 1002).group(0)
    assert "checked" not in _box(html, 1000).group(0)


async def test_saving_ticked_names_stores_their_telegram_ids(client):
    r = await _post(client, {"autofix_shown": SHOWN,
                             "autofix_ids": ["1002", "1000"]})
    assert r.status == 200
    assert client.store.settings.allowed_autofix_telegram_ids == [1002, 1000]


async def test_unticking_a_listed_name_takes_it_off_the_list(client):
    client.store.settings.allowed_autofix_telegram_ids = [1000, 1001]
    await _post(client, {"autofix_shown": SHOWN, "autofix_ids": "1001"})
    assert client.store.settings.allowed_autofix_telegram_ids == [1001]


async def test_an_id_that_is_not_linked_and_not_listed_is_not_added(client):
    client.store.settings.allowed_autofix_telegram_ids = [1000]
    await _post(client, {"autofix_shown": SHOWN,
                         "autofix_ids": ["1000", "555", "abc"]})
    assert client.store.settings.allowed_autofix_telegram_ids == [1000]


async def test_a_no_longer_linked_id_is_shown_as_such_and_stays_until_unticked(
        client):
    client.store.settings.allowed_autofix_telegram_ids = [1000, 777]
    html = await _page(client)
    assert "777 (no longer Linked)" in html
    assert "checked" in _box(html, 777).group(0)
    await _post(client, {"autofix_shown": SHOWN + ("777",),
                         "autofix_ids": ["1000", "777"]})
    assert client.store.settings.allowed_autofix_telegram_ids == [1000, 777]
    await _post(client, {"autofix_shown": SHOWN + ("777",),
                         "autofix_ids": "1000"})
    assert client.store.settings.allowed_autofix_telegram_ids == [1000]


async def test_a_save_keeps_a_listed_id_the_page_did_not_show(client):
    # 888 is on the list but not among the posted shown ids.
    client.store.settings.allowed_autofix_telegram_ids = [1000, 888]
    await _post(client, {"autofix_shown": SHOWN, "autofix_ids": "1002"})
    assert client.store.settings.allowed_autofix_telegram_ids == [888, 1002]


async def test_with_no_linked_users_the_page_says_so_and_saves(client):
    client.linked.users = []
    client.store.settings.allowed_autofix_telegram_ids = [9]
    html = await _page(client)
    assert "No one has linked their Plex account yet." in html
    r = await _post(client, {"daily_autofix_limit": "4"})
    assert r.status == 200
    assert client.store.settings.daily_autofix_limit == 4
    assert client.store.settings.allowed_autofix_telegram_ids == [9]


async def test_when_the_linked_users_cannot_be_read_the_list_is_kept(client):
    client.linked.broken = True
    client.store.settings.allowed_autofix_telegram_ids = [1000]
    assert "Could not read the Linked users." in await _page(client)
    r = await _post(client, {"daily_autofix_limit": "4"})
    assert r.status == 200
    assert client.store.settings.allowed_autofix_telegram_ids == [1000]
    # A save that unticks a listed id and ticks another changes nothing.
    await _post(client, {"autofix_shown": SHOWN, "autofix_ids": "1002"})
    assert client.store.settings.allowed_autofix_telegram_ids == [1000]


async def test_a_posted_superscript_digit_saves_without_error(client):
    client.store.settings.allowed_autofix_telegram_ids = [1000]
    r = await _post(client, {"autofix_shown": SHOWN + ("²",),
                             "autofix_ids": ["1000", "²"]})
    assert r.status == 200
    assert client.store.settings.allowed_autofix_telegram_ids == [1000]


async def test_a_listed_negative_id_that_is_shown_and_unticked_is_removed(client):
    client.store.settings.allowed_autofix_telegram_ids = [1000, -5]
    await _post(client, {"autofix_shown": SHOWN + ("-5",),
                         "autofix_ids": "1000"})
    assert client.store.settings.allowed_autofix_telegram_ids == [1000]


async def test_unlimited_checked_sets_flag_and_retains_limit(client):
    r = await _post(client, {
        "daily_autofix_limit": "9",
        "daily_autofix_unlimited": "on",
    })
    assert r.status == 200
    s = client.store.settings
    assert s.daily_autofix_unlimited is True
    assert s.daily_autofix_limit == 9  # retained


async def test_unlimited_with_blank_limit_does_not_error(client):
    client.store.settings.daily_autofix_limit = 5
    r = await _post(client, {
        "daily_autofix_limit": "",
        "daily_autofix_unlimited": "on",
    })
    assert r.status == 200
    s = client.store.settings
    assert s.daily_autofix_unlimited is True
    assert s.daily_autofix_limit == 5  # prior value kept, not an error


async def test_invalid_limit_without_unlimited_is_400(client):
    r = await _post(client, {"daily_autofix_limit": "abc"})
    assert r.status == 400
    assert client.store.settings.daily_autofix_unlimited is False


async def test_a_limit_of_zero_without_unlimited_is_400_and_changes_nothing(client):
    client.store.settings.daily_autofix_limit = 5
    r = await _post(client, {"daily_autofix_limit": "0"})
    assert r.status == 400
    assert client.store.settings.daily_autofix_limit == 5


async def test_blocklist_on_repeat_is_off_by_default_and_saves_when_checked(client):
    assert client.store.settings.autofix_blocklist_on_repeat is False
    r = await _post(client, {"autofix_blocklist_on_repeat": "on"})
    assert r.status == 200
    assert client.store.settings.autofix_blocklist_on_repeat is True
    r = await _post(client, {})
    assert client.store.settings.autofix_blocklist_on_repeat is False


async def test_the_page_renders_the_switch_with_its_three_risks(client):
    client.store.settings.autofix_blocklist_on_repeat = True
    r = await client.get("/admin/autofix", cookies=_cookies())
    body = await r.text()
    box = re.search(r'<input[^>]*name="autofix_blocklist_on_repeat"[^>]*>', body)
    assert box and "checked" in box.group(0)
    client.store.settings.autofix_blocklist_on_repeat = False
    off = await (await client.get("/admin/autofix", cookies=_cookies())).text()
    box = re.search(r'<input[^>]*name="autofix_blocklist_on_repeat"[^>]*>', off)
    assert box and "checked" not in box.group(0)
    assert "Auto-fix blocklists on a repeat" in body
    assert "good release can be blocklisted when the download client was at fault" in body
    assert "only available release can be removed" in body
    assert "blocklist grows" in body


async def test_the_add_new_linked_users_box_is_off_by_default_and_saves_on_and_off(client):
    html = await _page(client)
    assert "Add new Linked users to the Auto-fix list" in html
    box = re.search(r'<input type="checkbox"[^>]*name="autofix_add_new_linked"[^>]*>',
                    html).group(0)
    assert "checked" not in box
    await _post(client, {"autofix_add_new_linked": "on"})
    assert client.store.settings.autofix_add_new_linked is True
    box = re.search(r'<input type="checkbox"[^>]*name="autofix_add_new_linked"[^>]*>',
                    await _page(client)).group(0)
    assert "checked" in box
    await _post(client, {})
    assert client.store.settings.autofix_add_new_linked is False


async def test_turning_the_add_new_linked_users_box_on_leaves_the_list_as_it_is(client):
    client.store.settings.allowed_autofix_telegram_ids = [1000]
    await _post(client, {"autofix_add_new_linked": "on",
                         "autofix_shown": SHOWN, "autofix_ids": "1000"})
    assert client.store.settings.allowed_autofix_telegram_ids == [1000]


async def test_the_repeats_note_names_every_repeat_that_blocklists_and_the_one_that_does_not(client):
    body = await (await client.get("/admin/autofix", cookies=_cookies())).text()
    assert "what looks like the same release, or an Audio Ticket's file that still lacks the original language" in body
    assert "A missing Subtitles language never triggers it" in body
    assert "Admin Fixes never trigger it" in body


async def test_the_auto_fix_page_lede_matches_what_each_ticket_type_gets(client):
    body = await (await client.get("/admin/autofix", cookies=_cookies())).text()
    assert "On a Video or Audio Ticket, Radarr or Sonarr deletes the file" in body
    assert "an Audio Ticket also blocklists the release it can identify" in body
    assert "a Subtitles Ticket for one episode or a movie gets a subtitle fix that leaves the video alone" in body
    assert "A Subtitles Ticket for one episode or a movie, without Bazarr, still gets the delete-and-search" in body


async def test_the_page_leaves_the_admin_out_even_when_their_id_is_on_the_list(client):
    client.store.settings.admin_telegram_id = 1000
    client.store.settings.allowed_autofix_telegram_ids = [1000, 1002]
    html = await _page(client)
    assert _box(html, 1000) is None and "Ana" not in html
    assert "1000 (no longer Linked)" not in html
    assert _box(html, 1002) is not None


async def test_a_save_keeps_a_stored_admin_id_and_never_adds_the_admin(client):
    client.store.settings.admin_telegram_id = 1000
    client.store.settings.allowed_autofix_telegram_ids = [1000]
    await _post(client, {"autofix_shown": ("1001", "1002"),
                         "autofix_ids": "1002"})
    assert client.store.settings.allowed_autofix_telegram_ids == [1000, 1002]
    client.store.settings.allowed_autofix_telegram_ids = []
    await _post(client, {"autofix_shown": ("1000",), "autofix_ids": "1000"})
    assert client.store.settings.allowed_autofix_telegram_ids == []
    client.store.settings.allowed_autofix_telegram_ids = [1000]
    await _post(client, {"autofix_shown": ("1000",)})  # forged untick
    assert client.store.settings.allowed_autofix_telegram_ids == [1000]
