"""The Telegram settings split into four pages: Telegram bot, Messages to
Users, Alarms and Failed requests. Each saves only its own fields, keeps
today's validation, and only the Telegram bot page can restart Usher. Driven
through the HTTP routes, as the other panel tests are."""
from __future__ import annotations

import re

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import procutil
import webui

SECRET = b"0123456789abcdef0123456789abcdef"
_SESSION = webui._make_session_cookie(SECRET, "admin")
CSRF = webui.generate_csrf_token(SECRET, _SESSION.rsplit(".", 1)[-1])

PAGES = ("telegram", "messages", "alarms", "retries")
OWN = {
    "telegram": {"telegram_bot_token", "admin_telegram_id",
                 "usher_public_url"},
    "messages": {*webui._DIGEST_FLAGS, "daily_hour", "weekly_hour",
                 "monthly_hour", "weekly_day", "monthly_when",
                 *webui._NOTIFY_FLAGS},
    "alarms": {"alarm_health", "alarm_disk", "alarm_plex", "alarm_stuck",
               "low_disk_percent", "low_disk_gb"},
    "retries": {"auto_retry_failed", "auto_retry_tries"},
}
# A valid post for each page that changes every one of its own fields.
CHANGES = {
    "telegram": {"telegram_bot_token": "222:other",
                 "admin_telegram_id": "9999",
                 "usher_public_url": "https://usher.example.com"},
    "messages": {"daily_hour": "6"},   # every checkbox left off
    "alarms": {"low_disk_percent": "20", "low_disk_gb": "50"},
    "retries": {"auto_retry_tries": "2"},
}


@pytest.fixture(autouse=True)
def _reset_flag():
    procutil.reset_restart_pending()
    yield
    procutil.reset_restart_pending()


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.delenv("USHER_WEBHOOK_SECRET", raising=False)
    settings_path = tmp_path / "settings.json"
    store = webui.SettingsStore(settings_path)
    s = store.settings
    s.admin.username = "admin"
    s.admin.password_hash = "x"
    s.telegram_bot_token = "111:stored"
    s.admin_telegram_id = 4242
    store.save()
    app = web.Application()
    webui.attach_webui(
        app, settings_store=store, session_secret=SECRET, data_dir=tmp_path,
        settings_path=settings_path, db_path=tmp_path / "mappings.sqlite")
    async with TestClient(TestServer(app)) as c:
        c.store = store  # type: ignore[attr-defined]
        yield c


def _cookies():
    return {webui.SESSION_COOKIE: _SESSION, "usher_csrf": CSRF}


async def _get(client, path):
    return await client.get(path, cookies=_cookies(), allow_redirects=False)


async def _post(client, path, fields, csrf=CSRF):
    return await client.post(path, data={"csrf_token": csrf, **fields},
                             cookies=_cookies(), allow_redirects=False)


def _row(html, key):
    return re.search(rf'<a class="row" data-key="{key}" href="./admin/{key}">(.*?)</a>',
                     html, re.S).group(1)


# Each page saves only its own fields

@pytest.mark.parametrize("page", PAGES)
async def test_a_page_save_changes_only_its_own_fields(client, page):
    s = client.store.settings
    # Distinctive saved values everywhere, so a stray write shows.
    s.low_disk_percent, s.low_disk_gb, s.daily_hour = 7, 33, 5
    s.auto_retry_tries, s.auto_retry_failed = 4, False
    s.alarm_plex = s.alarm_stuck = False
    s.tg_notify_follows = False
    s.digest_enabled = False
    s.usher_public_url = "https://old.example.com"
    before = {k: v for k, v in s.to_dict().items() if k != "admin"}
    r = await _post(client, f"/admin/{page}", CHANGES[page])
    assert r.status == 200
    after = {k: v for k, v in client.store.settings.to_dict().items()
             if k != "admin"}
    changed = {k for k in after if after[k] != before[k]}
    assert changed, "the save changed nothing"
    assert changed <= OWN[page], changed - OWN[page]


@pytest.mark.parametrize("page", PAGES)
async def test_a_page_save_never_clears_a_checkbox_on_another_page(client, page):
    s = client.store.settings
    for flag in (*webui._NOTIFY_FLAGS, *webui._DIGEST_FLAGS, "alarm_health",
                 "alarm_disk", "alarm_plex", "alarm_stuck",
                 "auto_retry_failed"):
        setattr(s, flag, True)
    r = await _post(client, f"/admin/{page}", CHANGES[page])
    assert r.status == 200
    s = client.store.settings
    for other in PAGES:
        if other == page:
            continue
        for field in OWN[other]:
            if isinstance(getattr(s, field), bool):
                assert getattr(s, field) is True, (page, field)


# Messages to Users

async def test_the_messages_page_saves_every_digest_field(client):
    r = await _post(client, "/admin/messages", {
        "tg_notify_issues": "on", "digest_enabled": "on", "daily_on": "on",
        "daily_hour": "8", "weekly_day": "2", "weekly_hour": "9",
        "monthly_when": "end", "monthly_hour": "10"})
    assert r.status == 200
    s = client.store.settings
    assert s.tg_notify_issues is True and s.tg_notify_follows is False
    assert (s.digest_enabled, s.coming_soon_enabled) == (True, False)
    assert (s.daily_on, s.weekly_on, s.monthly_on) == (True, False, False)
    assert (s.daily_hour, s.weekly_day, s.weekly_hour) == (8, 2, 9)
    assert (s.monthly_when, s.monthly_hour) == ("end", 10)


@pytest.mark.parametrize("field,label", [
    ("daily_hour", "Daily hour"), ("weekly_hour", "Weekly hour"),
    ("monthly_hour", "Monthly hour")])
@pytest.mark.parametrize("bad", ["24", "-1", "x"])
async def test_the_messages_page_refuses_a_bad_hour(client, field, label, bad):
    r = await _post(client, "/admin/messages", {field: bad})
    assert r.status == 400
    assert f"{label} must be a whole number from 0 to 23." in await r.text()
    assert getattr(client.store.settings, field) == 18


@pytest.mark.parametrize("field,bad", [("weekly_day", "7"),
                                       ("weekly_day", "x"),
                                       ("monthly_when", "last")])
async def test_the_messages_page_refuses_a_bad_day(client, field, bad):
    before = getattr(client.store.settings, field)
    r = await _post(client, "/admin/messages", {field: bad})
    assert r.status == 400
    assert getattr(client.store.settings, field) == before


async def test_the_messages_page_names_the_monthly_choices_as_the_panel_does(client):
    r = await _post(client, "/admin/messages", {"monthly_when": "last"})
    assert r.status == 400
    assert "Monthly day must be Start, Middle or End." in await r.text()


async def test_a_bad_messages_save_keeps_what_was_typed(client):
    r = await _post(client, "/admin/messages", {
        "tg_notify_issues": "on", "daily_hour": "99"})
    html = await r.text()
    assert r.status == 400
    assert 'name="daily_hour" value="99"' in html
    assert 'name="tg_notify_issues" checked' in html
    assert 'name="tg_notify_follows" checked' not in html


async def test_a_missing_hour_keeps_the_saved_hour(client):
    client.store.settings.daily_hour = 5
    r = await _post(client, "/admin/messages", {"tg_notify_issues": "on"})
    assert r.status == 200 and client.store.settings.daily_hour == 5


async def test_the_messages_page_shows_every_digest_field(client):
    s = client.store.settings
    s.weekly_day, s.monthly_when, s.weekly_hour = 3, "middle", 7
    html = await (await _get(client, "/admin/messages")).text()
    for name in ("digest_enabled", "coming_soon_enabled", "daily_on",
                 "weekly_on", "monthly_on"):
        assert f'name="{name}" checked' in html
    assert 'name="daily_hour" value="18"' in html
    assert 'name="weekly_hour" value="7"' in html
    assert 'name="monthly_hour" value="18"' in html
    assert '<option value="3" selected>Thursday</option>' in html
    assert '<option value="middle" selected>Middle (the 15th)</option>' in html


async def test_the_old_digest_notification_class_is_not_on_the_page(client):
    html = await (await _get(client, "/admin/messages")).text()
    assert "tg_notify_digest" not in html
    assert "Digest DMs" not in html


# Alarms

async def test_the_alarms_page_saves_every_switch_and_both_limits(client):
    r = await _post(client, "/admin/alarms", {
        "alarm_disk": "on", "alarm_stuck": "on",
        "low_disk_percent": "15", "low_disk_gb": "100"})
    assert r.status == 200
    s = client.store.settings
    assert (s.alarm_health, s.alarm_disk, s.alarm_plex, s.alarm_stuck) \
        == (False, True, False, True)
    assert (s.low_disk_percent, s.low_disk_gb) == (15, 100)


async def test_the_stuck_alarm_lives_on_the_alarms_page_only(client):
    alarms = await (await _get(client, "/admin/alarms")).text()
    assert 'name="alarm_stuck"' in alarms
    for page in ("telegram", "messages", "retries"):
        html = await (await _get(client, f"/admin/{page}")).text()
        assert "alarm_stuck" not in html


@pytest.mark.parametrize("field,bad", [("low_disk_percent", "101"),
                                       ("low_disk_percent", "x"),
                                       ("low_disk_gb", "-1")])
async def test_the_alarms_page_refuses_bad_limits(client, field, bad):
    r = await _post(client, "/admin/alarms", {field: bad})
    assert r.status == 400
    assert client.store.settings.low_disk_percent == 10
    assert client.store.settings.low_disk_gb == 0


# Failed requests

async def test_the_retries_page_saves_the_switch_and_the_tries(client):
    r = await _post(client, "/admin/retries", {"auto_retry_tries": "5"})
    assert r.status == 200
    s = client.store.settings
    assert (s.auto_retry_failed, s.auto_retry_tries) == (False, 5)
    await _post(client, "/admin/retries",
                {"auto_retry_failed": "on", "auto_retry_tries": "2"})
    assert client.store.settings.auto_retry_failed is True


@pytest.mark.parametrize("bad", ["0", "6", "x"])
async def test_the_retries_page_refuses_bad_tries(client, bad):
    r = await _post(client, "/admin/retries", {"auto_retry_tries": bad})
    assert r.status == 400
    assert "Number of tries must be a whole number from 1 to 5." \
        in await r.text()
    assert client.store.settings.auto_retry_tries == 3


# Telegram bot, and the only restart

async def test_the_telegram_page_keeps_its_validation(client):
    r = await _post(client, "/admin/telegram", {
        "telegram_bot_token": "111:stored", "admin_telegram_id": "1",
        "usher_public_url": "ftp://x"})
    assert r.status == 400 and "Usher Admin UI URL:" in await r.text()
    r = await _post(client, "/admin/telegram", {
        "telegram_bot_token": "111:stored", "admin_telegram_id": "0"})
    assert r.status == 400
    assert "Admin Telegram User ID must be a positive integer." \
        in await r.text()


async def test_only_the_telegram_page_restarts_usher(client):
    for page in ("messages", "alarms", "retries"):
        r = await _post(client, f"/admin/{page}", CHANGES[page])
        assert "restarting" not in await r.text(), page
        s = client.store.settings
        assert (s.telegram_bot_token, s.admin_telegram_id) == ("111:stored", 4242)
    r = await _post(client, "/admin/telegram", CHANGES["telegram"])
    assert "restarting" in await r.text()
    r = await _post(client, "/admin/telegram", {
        "telegram_bot_token": "", "admin_telegram_id": "9999"})
    assert "restarting" not in await r.text()


async def test_the_split_pages_hold_the_right_fields(client):
    html = {p: await (await _get(client, f"/admin/{p}")).text()
            for p in PAGES}
    for page, fields in OWN.items():
        for other, text in html.items():
            for f in fields:
                if f in ("telegram_bot_token",):
                    continue   # a secret field renders as a masked input
                present = f'name="{f}"' in text
                assert present == (other == page), (page, other, f)


@pytest.mark.parametrize("page", PAGES)
async def test_a_split_page_save_needs_sign_in_and_a_csrf_token(client, page):
    r = await client.post(f"/admin/{page}", data={"csrf_token": CSRF},
                          allow_redirects=False)
    assert r.status in (302, 401, 403)
    r = await _post(client, f"/admin/{page}", CHANGES[page], csrf="bad")
    assert r.status == 403


async def test_the_old_telegram_tab_link_lands_on_the_telegram_bot_page(client):
    r = await _get(client, "/admin?tab=telegram")
    assert r.status == 302 and r.headers["Location"] == "./admin/telegram"


# Overview summaries

async def test_the_overview_counts_every_alarm_including_the_stuck_one(client):
    s = client.store.settings
    html = await (await _get(client, "/admin")).text()
    assert "4 of 4 on" in _row(html, "alarms")
    s.alarm_stuck = False
    html = await (await _get(client, "/admin")).text()
    assert "3 of 4 on" in _row(html, "alarms")
    s.alarm_health = s.alarm_disk = s.alarm_plex = False
    html = await (await _get(client, "/admin")).text()
    assert "0 of 4 on" in _row(html, "alarms")
    s.alarm_stuck = True
    html = await (await _get(client, "/admin")).text()
    assert "1 of 4 on" in _row(html, "alarms")


async def test_the_overview_counts_the_messages_switches(client):
    s = client.store.settings
    html = await (await _get(client, "/admin")).text()
    assert "11 of 11 on" in _row(html, "messages")
    s.tg_notify_requester = False
    html = await (await _get(client, "/admin")).text()
    assert "10 of 11 on" in _row(html, "messages")


@pytest.mark.parametrize("flag", ["digest_enabled", "coming_soon_enabled",
                                  "daily_on", "weekly_on", "monthly_on"])
async def test_the_messages_row_counts_each_digest_switch(client, flag):
    s = client.store.settings
    setattr(s, flag, False)
    html = await (await _get(client, "/admin")).text()
    assert "10 of 11 on" in _row(html, "messages")
    setattr(s, flag, True)
    html = await (await _get(client, "/admin")).text()
    assert "11 of 11 on" in _row(html, "messages")


async def test_the_failed_requests_row_summarises_the_retry_setting(client):
    s = client.store.settings
    s.auto_retry_failed, s.auto_retry_tries = True, 3
    html = await (await _get(client, "/admin")).text()
    assert "Up to 3 tries" in _row(html, "retries")
    s.auto_retry_tries = 1
    html = await (await _get(client, "/admin")).text()
    assert "Up to 1 try<" in _row(html, "retries") + "<"
    s.auto_retry_failed = False
    html = await (await _get(client, "/admin")).text()
    assert "Retries off" in _row(html, "retries")


async def test_the_telegram_bot_row_asks_for_a_missing_token_or_admin(client):
    s = client.store.settings
    html = await (await _get(client, "/admin")).text()
    assert "st-set" in _row(html, "telegram")
    s.admin_telegram_id = 0
    html = await (await _get(client, "/admin")).text()
    assert "Admin Telegram User ID needed" in _row(html, "telegram")
    s.telegram_bot_token = ""
    html = await (await _get(client, "/admin")).text()
    assert "Bot token needed" in _row(html, "telegram")


async def test_the_four_pages_have_overview_rows(client):
    html = await (await _get(client, "/admin")).text()
    for page in PAGES:
        assert f'<a class="row" data-key="{page}" href="./admin/{page}">' in html
