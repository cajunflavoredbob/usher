"""The panel's Settings overview and its topic pages: three lists of rows, one
page per topic with its own save route, old tab links that redirect, and no
em dash in any page. Driven through the HTTP routes, as the other panel tests
are."""
from __future__ import annotations

import re

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import conn_status
import procutil
import webui

SECRET = b"0123456789abcdef0123456789abcdef"
_SESSION = webui._make_session_cookie(SECRET, "admin")
CSRF = webui.generate_csrf_token(SECRET, _SESSION.rsplit(".", 1)[-1])
EM_DASH = chr(0x2014)

TOPIC_PAGES = ("telegram", "seerr", "plex", "radarr", "sonarr", "bazarr",
               "tautulli", "sabnzbd", "messages", "alarms", "retries", "autofix",
               "tickets", "password", "backup")
# One save route per page that has a form to save (Password and Backup post
# their own actions).
SAVE_ROUTES = {
    "seerr": {"seerr_url": "http://192.0.2.10:5056"},
    "plex": {"plex_server_url": "http://192.0.2.10:32400"},
    "tautulli": {"tautulli_url": "http://192.0.2.10:8181",
                 "inactive_share_days": "60"},
    "sabnzbd": {"sabnzbd_url": "http://192.0.2.10:8080"},
    "telegram": {"telegram_bot_token": "123:abc",
                 "admin_telegram_id": "4242"},
    "messages": {"daily_hour": "6"},
    "alarms": {"low_disk_percent": "20"},
    "retries": {"auto_retry_tries": "2"},
    "radarr": {"radarr_url": "http://192.0.2.10:7878"},
    "sonarr": {"sonarr_url": "http://192.0.2.10:8989"},
    "bazarr": {"bazarr_url": "http://192.0.2.10:6767",
               "bazarr_searches_per_pass": "20"},
    "autofix": {"daily_autofix_limit": "5"},
    "tickets": {"followup_delay_days": "2", "autoclose_days": "9"},
}


@pytest.fixture(autouse=True)
def _reset_flag():
    procutil.reset_restart_pending()
    yield
    procutil.reset_restart_pending()


class _LinkedUsers:
    """The panel's user store: one Linked user, as list_linked_users gives."""

    async def list_linked_users(self):
        return [(111, 5, "Ana")]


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
    s.seerr_url = "http://192.0.2.10:5056"
    s.seerr_api_key = "seerr-key"
    store.save()
    app = web.Application()
    webui.attach_webui(
        app, settings_store=store, session_secret=SECRET, data_dir=tmp_path,
        settings_path=settings_path, db_path=tmp_path / "mappings.sqlite",
        user_store=_LinkedUsers())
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


# The overview

async def test_the_overview_lists_every_topic_in_three_lists(client):
    r = await _get(client, "/admin")
    html = await r.text()
    assert r.status == 200
    assert "<h1>Settings</h1>" in html
    labels = re.findall(r'class="group-label">([^<]+)<', html)
    assert labels == ["Connections", "What Usher does", "Account"]
    for page in TOPIC_PAGES:
        assert f'<a class="row" data-key="{page}" href="./admin/{page}">' in html
    # No tab strip remains.
    assert "tab-labels" not in html and 'type="radio"' not in html


async def test_the_overview_rows_follow_their_lists(client):
    html = await (await _get(client, "/admin")).text()
    lists = re.findall(r'<div class="list">(.*?)</div></section>', html, re.S)
    hrefs = [re.findall(r'href="\./admin/(\w+)"', chunk) for chunk in lists]
    assert hrefs == [["telegram", "seerr", "plex", "radarr", "sonarr",
                      "bazarr", "tautulli", "sabnzbd"],
                     ["messages", "alarms", "retries", "autofix", "tickets"],
                     ["password", "backup"]]


async def test_connection_rows_say_set_up_or_not_and_seerr_and_the_bot_are_required(client):
    s = client.store.settings
    s.plex_server_url, s.plex_server_token = "http://192.0.2.10:32400", "t"
    html = await (await _get(client, "/admin")).text()
    row = {k: re.search(rf'<a class="row" data-key="{k}" href="./admin/{k}">(.*?)</a>',
                        html, re.S).group(1) for k in TOPIC_PAGES}
    assert "Required" in row["seerr"] and "Not tested yet" in row["seerr"]
    assert "Required" in row["telegram"] and "Not tested yet" in row["telegram"]
    assert "Required" not in row["plex"] and "Not tested yet" in row["plex"]
    assert "Not set up" in row["tautulli"]
    assert "Not set up" in row["sabnzbd"]
    # Status is a word as well as a colour.
    assert 'class="dot"' in row["plex"]


def _row_status(html, key):
    """The status block of one overview row."""
    row = re.search(rf'<a class="row" data-key="{key}" href="./admin/{key}">(.*?)</a>', html, re.S)
    return re.search(r'<span class="row-status [^"]*">.*</span>(?=<span class="chev")',
                     row.group(1), re.S).group(0)


async def test_a_rows_dot_shares_a_line_with_its_word_and_the_when_line_sits_below(
        client):
    s = client.store.settings
    url, key = webui._connection_pair(s, "seerr")
    conn_status.record(s.test_results, "seerr", url=url, secret=key, ok=True,
                       detail="Connected", source="daily")
    html = await (await _get(client, "/admin")).text()
    status = _row_status(html, "seerr")
    line = re.fullmatch(
        r'<span class="row-status st-ok">'
        r'<span class="row-st-line"><span class="dot" aria-hidden="true"></span>'
        r'<span class="row-st-word">OK</span></span>'
        r'<span class="row-when">(tested by Usher [^<]+)</span></span>', status)
    assert line, status


async def test_a_row_with_no_when_line_still_keeps_its_dot_beside_the_word(client):
    html = await (await _get(client, "/admin")).text()
    assert _row_status(html, "sabnzbd") == (
        '<span class="row-status st-notset"><span class="row-st-line">'
        '<span class="dot" aria-hidden="true"></span>'
        '<span class="row-st-word">Not set up</span></span></span>')


async def test_a_seerr_row_without_a_key_reads_not_set_up(client):
    client.store.settings.seerr_api_key = ""
    html = await (await _get(client, "/admin")).text()
    seerr = re.search(r'<a class="row" data-key="seerr" href="./admin/seerr">(.*?)</a>',
                      html, re.S).group(1)
    assert "Not set up" in seerr and "Required" in seerr


async def test_feature_rows_show_a_short_summary(client):
    s = client.store.settings
    s.radarr_url, s.radarr_api_key = "http://192.0.2.10:7878", "k"
    client.store.settings.digest_enabled = True
    html = await (await _get(client, "/admin")).text()
    tg = re.search(r'<a class="row" data-key="messages" href="./admin/messages">(.*?)</a>',
                   html, re.S).group(1)
    af = re.search(r'<a class="row" data-key="autofix" href="./admin/autofix">(.*?)</a>',
                   html, re.S).group(1)
    assert "11 of 11 on" in tg
    assert "Movies only" in af
    tk = re.search(r'<a class="row" data-key="tickets" href="./admin/tickets">(.*?)</a>',
                   html, re.S).group(1)
    assert "Follow up after 3 days" in tk
    s.ticket_followups_enabled = False
    html = await (await _get(client, "/admin")).text()
    assert "Follow-ups off" in html
    s.ticket_followups_enabled = True
    s.tg_notify_requester = False
    s.sonarr_url, s.sonarr_api_key = "http://192.0.2.10:8989", "k"
    html = await (await _get(client, "/admin")).text()
    assert "10 of 11 on" in html
    assert "Movies and episodes" in html


async def test_rows_are_large_keyboard_targets_with_a_visible_focus_ring(client):
    html = await (await _get(client, "/admin")).text()
    # Each row is one link, so it takes a tap and the keyboard.
    assert len(re.findall(r'<a class="row"', html)) == len(TOPIC_PAGES)
    css = webui.CSS
    assert re.search(r"\.row \{[^}]*min-height: 6\d?px", css)
    assert re.search(r"\.row:focus-visible[^{]*\{[^}]*outline: 3px", css)
    # On phones the description hides and the status stays.
    assert re.search(r"@media \(max-width: 640px\)[^@]*\.row-desc \{ display: none",
                     css, re.S)


# Old tab links

@pytest.mark.parametrize("tab,page", [
    ("telegram", "telegram"), ("seerr", "seerr"), ("webhook", "seerr"),
    ("autofix", "autofix"), ("sabnzbd", "sabnzbd"), ("tautulli", "tautulli"),
    ("plex", "plex"), ("account", "password"),
])
async def test_old_tab_links_redirect_to_the_new_page(client, tab, page):
    r = await _get(client, f"/admin?tab={tab}")
    assert r.status == 302
    assert r.headers["Location"] == f"./admin/{page}"


async def test_an_unknown_tab_opens_the_overview(client):
    r = await _get(client, "/admin?tab=nonsense")
    assert r.status == 200 and "<h1>Settings</h1>" in await r.text()


# Topic pages

@pytest.mark.parametrize("page", TOPIC_PAGES)
async def test_each_page_has_a_back_link_and_its_heading(client, page):
    r = await _get(client, f"/admin/{page}")
    html = await r.text()
    assert r.status == 200
    assert '<a class="back" href="../admin">' in html
    assert "Back to Settings" in html
    assert webui.TOPIC_BY_KEY[page].title in re.search(
        r"<h1>(.*?)</h1>", html).group(1)


@pytest.mark.parametrize("page", TOPIC_PAGES)
async def test_pages_need_a_sign_in(client, page):
    r = await client.get(f"/admin/{page}", allow_redirects=False)
    assert r.status == 302 and r.headers["Location"] == "../admin/login"


@pytest.mark.parametrize("page", SAVE_ROUTES)
async def test_save_routes_need_a_sign_in_and_a_csrf_token(client, page):
    r = await client.post(f"/admin/{page}", data=SAVE_ROUTES[page],
                          allow_redirects=False)
    assert r.status == 302 and r.headers["Location"] == "../admin/login"
    bad = await _post(client, f"/admin/{page}", SAVE_ROUTES[page],
                      csrf="forged")
    assert bad.status == 403


async def test_the_seerr_page_holds_the_webhook_and_both_tests(client):
    html = await (await _get(client, "/admin/seerr")).text()
    assert 'name="seerr_url"' in html and 'name="seerr_api_key"' in html
    assert 'name="webhook_secret"' in html
    assert "/webhook/seerr" in html
    for helper in ("wh-show", "wh-generate", "wh-copy"):
        assert f'id="{helper}"' in html
    assert 'data-test="seerr"' in html and 'data-test="webhook"' in html
    assert 'id="newplex-banner"' in html
    assert html.count(">Save</button>") == 1


async def test_the_old_webhook_save_route_is_gone(client):
    r = await _post(client, "/admin/webhook", {"webhook_secret": "x"})
    assert r.status == 404


async def test_the_telegram_and_autofix_pages_still_hold_today_fields(client):
    for page, names in (
            ("telegram", ("telegram_bot_token", "usher_public_url")),
            ("messages", ("tg_notify_issues", "daily_hour")),
            ("alarms", ("alarm_disk", "alarm_stuck", "low_disk_gb")),
            ("retries", ("auto_retry_failed", "auto_retry_tries"))):
        html = await (await _get(client, f"/admin/{page}")).text()
        for name in names:
            assert f'name="{name}"' in html
    af = await (await _get(client, "/admin/autofix")).text()
    for name in ("autofix_allow_all", "autofix_ids",
                 "daily_autofix_unlimited", "daily_autofix_limit",
                 "autofix_blocklist_on_repeat", "autofix_add_new_linked"):
        assert f'name="{name}"' in af
    for name in ("radarr_url", "sonarr_api_key", "autoclose_days"):
        assert f'name="{name}"' not in af


@pytest.mark.parametrize("page,key", [("radarr", "Radarr"), ("sonarr", "Sonarr")])
async def test_each_arr_page_holds_its_own_url_key_test_and_save(client, page, key):
    html = await (await _get(client, f"/admin/{page}")).text()
    assert f'name="{page}_url"' in html and f'name="{page}_api_key"' in html
    assert f'data-test="{page}"' in html
    assert html.count(">Save</button>") == 1
    other = "sonarr" if page == "radarr" else "radarr"
    assert f'name="{other}_url"' not in html


async def test_the_tickets_page_holds_the_follow_up_fields(client):
    html = await (await _get(client, "/admin/tickets")).text()
    for name in ("ticket_followups_enabled", "followup_delay_days",
                 "autoclose_days", "followup_reminder_text"):
        assert f'name="{name}"' in html
    assert 'name="daily_autofix_limit"' not in html
    assert 'name="radarr_url"' not in html


async def test_the_backup_page_holds_the_download_and_restore_forms(client):
    html = await (await _get(client, "/admin/backup")).text()
    assert 'action="../admin/backup"' in html
    assert 'action="../admin/restore"' in html
    pw = await (await _get(client, "/admin/password")).text()
    assert 'action="../admin/password"' in pw


# Saving

@pytest.mark.parametrize("page", SAVE_ROUTES)
async def test_a_save_shows_the_saved_marker_on_its_own_page(client, page):
    r = await _post(client, f"/admin/{page}", SAVE_ROUTES[page])
    html = await r.text()
    assert r.status == 200
    assert '<span class="saved-marker ok">' in html
    assert '<a class="back" href="../admin">' in html
    assert webui.TOPIC_BY_KEY[page].title in re.search(
        r"<h1>(.*?)</h1>", html).group(1)


def _snapshot(s):
    d = s.to_dict()
    return {k: v for k, v in d.items() if k != "admin"}


@pytest.mark.parametrize("page", SAVE_ROUTES)
async def test_saving_one_page_never_changes_another_pages_fields(client, page):
    own = {
        "seerr": {"seerr_url", "seerr_api_key", "seerr_public_url",
                  "webhook_secret"},
        "plex": {"plex_server_url", "plex_server_token"},
        "tautulli": {"tautulli_url", "tautulli_api_key",
                     "inactive_share_days"},
        "sabnzbd": {"sabnzbd_url", "sabnzbd_api_key", "sabnzbd_boost"},
        "telegram": {
            "telegram_bot_token", "admin_telegram_id", "usher_public_url"},
        "messages": {"daily_hour", "weekly_hour", "monthly_hour",
                     "weekly_day", "monthly_when", "time_zone",
                     *webui._DIGEST_FLAGS, *webui._NOTIFY_FLAGS},
        "alarms": {"low_disk_percent", "low_disk_gb", *webui._ALARM_FLAGS},
        "retries": {"auto_retry_tries", "auto_retry_failed"},
        "radarr": {"radarr_url", "radarr_api_key"},
        "sonarr": {"sonarr_url", "sonarr_api_key"},
        "bazarr": {"bazarr_url", "bazarr_api_key", "bazarr_fetch_subtitles",
                   "bazarr_searches_per_pass"},
        "autofix": {
            "allowed_autofix_telegram_ids", "autofix_allow_all",
            "daily_autofix_limit", "daily_autofix_unlimited",
            "autofix_blocklist_on_repeat", "autofix_add_new_linked"},
        "tickets": {"ticket_followups_enabled", "followup_delay_days",
                    "autoclose_days", "followup_reminder_text"},
    }[page]
    s = client.store.settings
    # Give every other page's fields distinctive saved values.
    s.plex_server_token, s.tautulli_api_key = "plex-tok", "taut-key"
    s.sabnzbd_boost, s.inactive_share_days = "force", 33
    s.radarr_url, s.radarr_api_key = "http://192.0.2.10:7878", "rk"
    s.sonarr_url, s.sonarr_api_key = "http://192.0.2.10:8989", "sk"
    s.daily_autofix_limit, s.autofix_allow_all = 8, True
    s.low_disk_percent, s.daily_hour, s.followup_delay_days = 7, 5, 2
    s.autoclose_days, s.alarm_plex = 9, False
    before = _snapshot(s)
    r = await _post(client, f"/admin/{page}", SAVE_ROUTES[page])
    assert r.status == 200
    after = _snapshot(client.store.settings)
    changed = {k for k in after if after[k] != before[k]}
    assert changed <= own, changed - own


async def test_a_bad_save_keeps_what_the_admin_typed_and_says_what_is_wrong(client):
    r = await _post(client, "/admin/messages", {
        "daily_hour": "99", "tg_notify_issues": "on"})
    html = await r.text()
    assert r.status == 400
    assert "Daily hour must be a whole number from 0 to 23." in html
    assert 'name="daily_hour" value="99"' in html
    assert 'name="tg_notify_issues" checked' in html
    assert 'name="tg_notify_follows" checked' not in html
    # Nothing was saved.
    assert client.store.settings.daily_hour != 99


async def test_a_bad_seerr_save_keeps_typed_urls_but_never_echoes_secrets(client):
    r = await _post(client, "/admin/seerr", {
        "seerr_url": "ftp://typed.example", "seerr_api_key": "typed-secret",
        "seerr_public_url": "https://seerr.example.com"})
    html = await r.text()
    assert r.status == 400
    assert "Seerr URL:" in html
    assert 'value="ftp://typed.example"' in html
    assert 'value="https://seerr.example.com"' in html
    assert "typed-secret" not in html
    assert client.store.settings.seerr_url == "http://192.0.2.10:5056"


async def test_a_bad_autofix_save_keeps_the_typed_checkboxes_and_limit(client):
    r = await _post(client, "/admin/autofix", {
        "daily_autofix_limit": "abc", "autofix_blocklist_on_repeat": "on",
        "autofix_shown": "111", "autofix_ids": "111"})
    html = await r.text()
    assert r.status == 400
    assert "Per-user daily limit must be a whole number of 1 or more." in html
    assert 'name="daily_autofix_limit" value="abc"' in html
    assert re.search(r'name="autofix_blocklist_on_repeat"[^>]*checked', html)
    assert re.search(r'name="autofix_ids" value="111" checked', html)
    assert client.store.settings.allowed_autofix_telegram_ids == []


@pytest.mark.parametrize("page,label", [("radarr", "Radarr"),
                                        ("sonarr", "Sonarr")])
async def test_a_bad_arr_save_keeps_the_typed_url_and_saves_nothing(
        client, page, label):
    r = await _post(client, f"/admin/{page}", {
        f"{page}_url": "ftp://typed.example", f"{page}_api_key": "typed-secret"})
    html = await r.text()
    assert r.status == 400
    assert f"{label} URL:" in html
    assert f'name="{page}_url" value="ftp://typed.example"' in html
    assert "typed-secret" not in html
    assert getattr(client.store.settings, f"{page}_url") == ""
    assert getattr(client.store.settings, f"{page}_api_key") == ""


@pytest.mark.parametrize("page", ["radarr", "sonarr"])
async def test_an_arr_save_stores_its_url_and_key(client, page):
    r = await _post(client, f"/admin/{page}", {
        f"{page}_url": " http://192.0.2.10:7878 ", f"{page}_api_key": "new-key"})
    assert r.status == 200
    s = client.store.settings
    assert getattr(s, f"{page}_url") == "http://192.0.2.10:7878"
    assert getattr(s, f"{page}_api_key") == "new-key"


async def test_the_autofix_save_leaves_the_ticket_follow_up_fields_alone(client):
    s = client.store.settings
    s.followup_delay_days, s.autoclose_days = 2, 9
    s.ticket_followups_enabled = False
    r = await _post(client, "/admin/autofix", {"daily_autofix_limit": "4"})
    assert r.status == 200
    assert (s.followup_delay_days, s.autoclose_days,
            s.ticket_followups_enabled) == (2, 9, False)
    assert s.daily_autofix_limit == 4


async def test_the_tickets_save_stores_its_fields_and_keeps_the_rule(client):
    s = client.store.settings
    r = await _post(client, "/admin/tickets", {
        "followup_delay_days": "4", "autoclose_days": "10",
        "ticket_followups_enabled": "on"})
    assert r.status == 200
    assert (s.followup_delay_days, s.autoclose_days,
            s.ticket_followups_enabled) == (4, 10, True)
    r = await _post(client, "/admin/tickets", {
        "followup_delay_days": "6", "autoclose_days": "6"})
    html = await r.text()
    assert r.status == 400
    assert "Auto-close age must be greater than the Follow-up delay." in html
    assert 'name="followup_delay_days" value="6"' in html
    assert (s.followup_delay_days, s.autoclose_days) == (4, 10)


async def test_the_tickets_save_refuses_ages_with_the_shared_ages_rule(
        client, monkeypatch):
    monkeypatch.setattr(webui, "ticket_ages_error",
                        lambda delay, close: f"shared {delay} {close}")
    s = client.store.settings
    r = await _post(client, "/admin/tickets", {
        "followup_delay_days": "2", "autoclose_days": "9"})
    assert r.status == 400
    assert "shared 2 9" in await r.text()
    assert (s.followup_delay_days, s.autoclose_days) == (3, 7)


@pytest.mark.parametrize("which", ["radarr", "sonarr"])
async def test_the_arr_test_routes_need_a_sign_in_and_a_csrf_token(client, which):
    r = await client.post(f"/admin/test/{which}", data={},
                          allow_redirects=False)
    assert r.status == 302 and r.headers["Location"] == "../../admin/login"
    r = await client.post(f"/admin/test/{which}",
                          data={"csrf_token": "forged"},
                          cookies=_cookies(), allow_redirects=False)
    assert r.status == 403


async def test_the_webhook_secret_saves_with_the_seerr_page(client):
    r = await _post(client, "/admin/seerr", {
        "seerr_url": "http://192.0.2.10:5056", "webhook_secret": "fresh-one"})
    assert r.status == 200
    assert client.store.settings.webhook_secret == "fresh-one"


async def test_a_password_error_and_a_restore_error_land_on_their_own_pages(client):
    r = await _post(client, "/admin/password",
                    {"current": "nope", "new": "x" * 20, "confirm": "x" * 20})
    html = await r.text()
    assert r.status == 400
    assert "Current password is incorrect." in html
    assert 'action="../admin/password"' in html and "<h1>Password</h1>" in html
    r = await _post(client, "/admin/backup", {})
    html = await r.text()
    assert r.status == 400
    assert "<h1>Backup and restore</h1>" in html
    assert re.search(r'saved-marker err">[^<]*passphrase', html)


async def test_topic_pages_are_refused_while_a_restart_is_pending(client):
    procutil.mark_restart_pending()
    for path in ("/admin", "/admin/seerr", "/admin/telegram"):
        r = await _get(client, path)
        text = await r.text()
        assert r.status == 503, path
        assert "Usher is restarting" in text and "<form" not in text


# No em dash anywhere in a panel page

async def test_no_panel_page_contains_an_em_dash(client):
    pages = {"overview": await (await _get(client, "/admin")).text()}
    for page in TOPIC_PAGES:
        pages[page] = await (await _get(client, f"/admin/{page}")).text()
    pages["login"] = await (await client.get("/admin/login")).text()
    pages["restarting"] = webui._restarting_response().text
    admin = client.store.settings.admin
    saved = (admin.username, admin.password_hash)
    admin.username = admin.password_hash = ""
    pages["setup"] = await (await client.get("/admin/setup")).text()
    admin.username, admin.password_hash = saved
    for name, html in pages.items():
        assert EM_DASH not in html, name


@pytest.mark.parametrize("page,fields,typed", [
    ("tautulli", {"tautulli_url": "ftp://x.example", "inactive_share_days": "12"},
     'name="inactive_share_days" value="12"'),
    ("plex", {"plex_server_url": "ftp://x.example"},
     'name="plex_server_url" value="ftp://x.example"'),
    ("sabnzbd", {"sabnzbd_url": "ftp://x.example", "sabnzbd_boost": "force"},
     '<option value="force" selected>'),
])
async def test_a_bad_connection_save_keeps_what_the_admin_typed(
        client, page, fields, typed):
    r = await _post(client, f"/admin/{page}", fields)
    html = await r.text()
    assert r.status == 400
    assert typed in html


@pytest.mark.parametrize("bad", ["0", "-3", "x", "", "1.5"])
async def test_the_share_days_save_refuses_a_value_that_is_not_a_whole_number_of_1_or_more(
        client, bad):
    s = client.store.settings
    days = s.inactive_share_days
    r = await _post(client, "/admin/tautulli", {
        **SAVE_ROUTES["tautulli"], "inactive_share_days": bad})
    assert r.status == 400
    assert ("Inactive Share days must be a whole number of 1 or more."
            in await r.text())
    assert s.inactive_share_days == days


async def test_the_share_days_save_takes_a_number_the_shared_range_rule_takes(
        client):
    r = await _post(client, "/admin/tautulli", {
        **SAVE_ROUTES["tautulli"], "inactive_share_days": "90"})
    assert r.status == 200
    assert client.store.settings.inactive_share_days == 90
