"""Remembered connection Tests and the status they feed: recorded on a Test
and on a save, kept across a reload and in backups, stale when the URL or key
changed, shown on the overview with a failure banner, and the Relies on labels
on the Auto-fix page. Driven through the HTTP routes, as the other panel tests
are."""
from __future__ import annotations

import io
import json
import re
import time
import zipfile

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import conn_status
import webui

SECRET = b"0123456789abcdef0123456789abcdef"
_SESSION = webui._make_session_cookie(SECRET, "admin")
CSRF = webui.generate_csrf_token(SECRET, _SESSION.rsplit(".", 1)[-1])
KEY = "very-secret-key-123"
URL = "http://192.0.2.10:7878"


class _Fake:
    """Stand-in for a service client. outcome is a version or an exception."""
    outcome: object = "1.0"
    built = 0

    def __init__(self, *a, **k):
        type(self).built += 1

    async def ping(self):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    async def close(self):
        pass


def _fake(outcome):
    return type("Fake", (_Fake,), {"outcome": outcome, "built": 0})


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.delenv("USHER_WEBHOOK_SECRET", raising=False)
    settings_path = tmp_path / "settings.json"
    store = webui.SettingsStore(settings_path)
    store.settings.admin.username = "admin"
    store.settings.admin.password_hash = "x"
    store.save()
    app = web.Application()
    webui.attach_webui(
        app, settings_store=store, session_secret=SECRET, data_dir=tmp_path,
        settings_path=settings_path, db_path=tmp_path / "mappings.sqlite")
    async with TestClient(TestServer(app)) as c:
        c.store = store  # type: ignore[attr-defined]
        c.path = settings_path  # type: ignore[attr-defined]
        yield c


def _cookies():
    return {webui.SESSION_COOKIE: _SESSION, "usher_csrf": CSRF}


async def _get(client, path):
    return await client.get(path, cookies=_cookies(), allow_redirects=False)


async def _post(client, path, fields):
    return await client.post(path, data={"csrf_token": CSRF, **fields},
                             cookies=_cookies(), allow_redirects=False)


def _row(html, key):
    return re.search(rf'<a class="row" data-key="{key}" href="./admin/{key}">(.*?)</a>',
                     html, re.S).group(1)


def _text(fragment):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment)).strip()


def _set_radarr(client, **kw):
    s = client.store.settings
    s.radarr_url, s.radarr_api_key = URL, KEY
    for k, v in kw.items():
        setattr(s, k, v)


def _remember(client, key, *, ok, url, secret, detail="d", source="admin",
              at=None):
    assert conn_status.record(
        client.store.settings.test_results, key, url=url, secret=secret,
        ok=ok, detail=detail, source=source,
        now=time.time() if at is None else at)


def _save_pair(client, key, url, secret):
    """The connection as saved, so a Test of the same values is a Test of
    what is saved."""
    s = client.store.settings
    url_field, key_field = webui._CONN_FIELDS[key]
    setattr(s, url_field, url)
    setattr(s, key_field, secret)


# Recorded on a Test

async def test_pressing_test_remembers_a_pass(client, monkeypatch):
    monkeypatch.setattr(webui, "RadarrClient", _fake("5.1"))
    _save_pair(client, "radarr", URL, KEY)
    r = await _post(client, "/admin/test/radarr",
                    {"radarr_url": URL, "radarr_api_key": KEY})
    assert (await r.json())["ok"] is True
    got = client.store.settings.test_results["radarr"]
    assert got["ok"] is True and got["source"] == "admin"
    assert "Radarr v5.1" in got["detail"]
    assert abs(got["at"] - time.time()) < 60


async def test_pressing_test_remembers_a_failure(client, monkeypatch):
    monkeypatch.setattr(webui, "SonarrClient", _fake(RuntimeError("boom")))
    _save_pair(client, "sonarr", "http://192.0.2.11:8989", KEY)
    await _post(client, "/admin/test/sonarr",
                {"sonarr_url": "http://192.0.2.11:8989", "sonarr_api_key": KEY})
    assert client.store.settings.test_results["sonarr"]["ok"] is False


@pytest.mark.parametrize("key,patch,fields", [
    ("seerr", ("webui", "SeerrClient"),
     {"seerr_url": URL, "seerr_api_key": KEY}),
    ("tautulli", ("tautulli", "TautulliClient"),
     {"tautulli_url": URL, "tautulli_api_key": KEY}),
    ("sabnzbd", ("sabnzbd", "SabnzbdClient"),
     {"sabnzbd_url": URL, "sabnzbd_api_key": KEY}),
])
async def test_every_connection_test_is_remembered(client, monkeypatch, key,
                                                   patch, fields):
    import importlib
    monkeypatch.setattr(importlib.import_module(patch[0]), patch[1],
                        _fake("2.0"))
    _save_pair(client, key, fields[f"{key}_url"], fields[f"{key}_api_key"])
    await _post(client, f"/admin/test/{key}", fields)
    assert client.store.settings.test_results[key]["ok"] is True


async def test_plex_test_is_remembered(client, monkeypatch):
    async def ping(url, token):
        return True, "Connected to Home. Libraries: Movies"
    monkeypatch.setattr(webui, "_ping_plex", ping)
    _save_pair(client, "plex", URL, KEY)
    await _post(client, "/admin/test/plex",
                {"plex_server_url": URL, "plex_server_token": KEY})
    assert client.store.settings.test_results["plex"]["ok"] is True


async def test_a_test_with_no_url_records_nothing(client, monkeypatch):
    fake = _fake("1")
    monkeypatch.setattr(webui, "RadarrClient", fake)
    r = await _post(client, "/admin/test/radarr",
                    {"radarr_url": "", "radarr_api_key": KEY})
    assert (await r.json())["ok"] is False
    assert client.store.settings.test_results == {}
    assert fake.built == 0


# Survives a restart and rides in backups

async def test_results_survive_reloading_the_store(client):
    _set_radarr(client)
    _remember(client, "radarr", ok=True, url=URL, secret=KEY)
    client.store.save()
    reloaded = webui.SettingsStore(client.path)
    assert reloaded.settings.test_results["radarr"]["ok"] is True
    assert webui._status_radarr(reloaded.settings).text == "OK"


async def test_results_are_in_a_backup(client):
    _remember(client, "radarr", ok=True, url=URL, secret=KEY)
    client.store.save()
    r = await _post(client, "/admin/backup", {"unencrypted_ok": "1"})
    assert r.status == 200
    with zipfile.ZipFile(io.BytesIO(await r.read())) as zf:
        data = json.loads(zf.read("settings.json"))
    assert data["test_results"]["radarr"]["ok"] is True


def test_an_install_with_no_results_loads_cleanly(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"seerr_url": "http://x"}))
    s = webui.SettingsStore(path).settings
    assert s.test_results == {}
    assert webui._status_radarr(s).text == "Not set up"


def test_junk_results_are_dropped_on_load(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"test_results": {
        "radarr": {"ok": "yes"}, "nope": {"ok": True, "at": 1,
                                          "fingerprint": "f"},
        "sonarr": ["x"], "plex": {"ok": True, "at": 5, "fingerprint": "f",
                                  "detail": "fine", "source": "daily"}}}))
    results = webui.SettingsStore(path).settings.test_results
    assert set(results) == {"plex"} and results["plex"]["source"] == "daily"


async def test_no_secret_or_address_is_stored_in_the_detail(client, monkeypatch):
    err = RuntimeError(f"bad {KEY} at http://user:pw@192.0.2.10:7878/api?k={KEY}")
    monkeypatch.setattr(webui, "user_friendly_message", lambda e, admin=False: str(e))
    monkeypatch.setattr(webui, "RadarrClient", _fake(err))
    _save_pair(client, "radarr", URL, KEY)
    await _post(client, "/admin/test/radarr",
                {"radarr_url": URL, "radarr_api_key": KEY})
    client.store.save()
    text = client.path.read_text()
    detail = client.store.settings.test_results["radarr"]["detail"]
    assert KEY not in detail and "user:pw" not in detail
    assert "http" not in detail
    assert conn_status.redact("radarr.lan:7878/api?k=abc") == "[address]"
    assert conn_status.redact("bad a%2Fb%2Bcdef", "a/b+cdef") == "bad ***"
    # A very short secret is left alone rather than mangling the words.
    assert conn_status.redact("a bad answer", "a") == "a bad answer"
    assert text.count(KEY) == 1   # the saved key field only, never the result


@pytest.mark.parametrize("raw, want", [
    ("no route to 192.0.2.10", "no route to [address]"),
    ("cannot resolve radarr.home.lan", "cannot resolve [address]"),
    ("refused by [fd00::1]:8080/api", "refused by [address]"),
    ("refused by [fd00::1]", "refused by [address]"),
    ("refused by fd00::1", "refused by [address]"),
    ("refused by 2001:db8::7", "refused by [address]"),
    ("Could not reach 192.0.2.10.", "Could not reach [address]."),
    ("dns fail for ::ffff:192.0.2.1", "dns fail for [address]"),
])
def test_bare_addresses_are_taken_out(raw, want):
    assert conn_status.redact(raw) == want


def test_a_passed_tests_line_keeps_dotted_names():
    results = {}
    line = "Connected to home.server. Libraries: Movies, TV.Shows, 4K.Movies"
    conn_status.record(results, "plex", url=URL, secret=KEY, ok=True,
                       detail=line)
    assert results["plex"]["detail"] == line
    assert conn_status.clean(results)["plex"]["detail"] == line


def test_a_long_unbroken_token_is_redacted_quickly():
    start = time.monotonic()
    conn_status.redact("a" * 5000 + " " + "1" * 5000 + " " + "a." * 2500)
    assert time.monotonic() - start < 1


@pytest.mark.parametrize("text", [
    "Connected (Seerr v2.7.3)",
    "Connected (SABnzbd 4.3.2)",
    "Connected (Radarr v5.14.0.9383)",
    "HTTP 503 at 08:12:30",
    "Connected to the Plex server. Libraries: Movies, TV Shows",
    "[address]",
])
def test_redaction_leaves_versions_times_and_plain_text_alone(text):
    assert conn_status.redact(text) == text


# Recorded on a save

@pytest.mark.real_test_on_save
async def test_saving_a_connection_runs_its_test_and_remembers_it(client, monkeypatch):
    monkeypatch.setattr(webui, "RadarrClient", _fake("5.2"))
    r = await _post(client, "/admin/radarr",
                    {"radarr_url": URL, "radarr_api_key": KEY})
    html = await r.text()
    assert "Test passed" in html
    assert client.store.settings.test_results["radarr"]["ok"] is True
    # In the same write: a reload still has it.
    assert webui.SettingsStore(client.path).settings.test_results["radarr"]["ok"]


@pytest.mark.real_test_on_save
async def test_a_failed_test_on_save_still_saves_and_says_so(client, monkeypatch):
    monkeypatch.setattr(webui, "SonarrClient", _fake(RuntimeError("down")))
    r = await _post(client, "/admin/sonarr",
                    {"sonarr_url": "http://192.0.2.11:8989", "sonarr_api_key": KEY})
    html = await r.text()
    assert client.store.settings.sonarr_url == "http://192.0.2.11:8989"
    assert "Saved, but the Test failed" in html
    assert client.store.settings.test_results["sonarr"]["ok"] is False


@pytest.mark.real_test_on_save
async def test_saving_an_empty_url_runs_no_test_and_drops_the_old_result(client, monkeypatch):
    _set_radarr(client)
    _remember(client, "radarr", ok=False, url=URL, secret=KEY)
    fake = _fake("1")
    monkeypatch.setattr(webui, "RadarrClient", fake)
    r = await _post(client, "/admin/radarr", {"radarr_url": "", "radarr_api_key": ""})
    assert r.status == 200 and fake.built == 0
    assert "radarr" not in client.store.settings.test_results


@pytest.mark.real_test_on_save
@pytest.mark.parametrize("page,cls,fields", [
    ("seerr", "SeerrClient", {"seerr_url": URL, "seerr_api_key": KEY}),
    ("radarr", "RadarrClient", {"radarr_url": URL, "radarr_api_key": KEY}),
])
async def test_saving_remembers_who_ran_it_as_the_admin(client, monkeypatch, page, cls, fields):
    monkeypatch.setattr(webui, cls, _fake("1"))
    await _post(client, f"/admin/{page}", fields)
    assert client.store.settings.test_results[page]["source"] == "admin"


# What the overview reads

async def test_rows_read_ok_failed_not_tested_and_not_set_up(client):
    s = client.store.settings
    s.radarr_url, s.radarr_api_key = URL, KEY
    s.sonarr_url, s.sonarr_api_key = "http://192.0.2.11:8989", KEY
    s.plex_server_url, s.plex_server_token = "http://192.0.2.12:32400", KEY
    _remember(client, "radarr", ok=True, url=URL, secret=KEY,
              at=time.time() - 3 * 86400)
    _remember(client, "sonarr", ok=False, url="http://192.0.2.11:8989",
              secret=KEY)
    html = await (await _get(client, "/admin")).text()
    assert "OK tested 3 days ago" in _text(_row(html, "radarr"))
    assert re.search(r"Failed tested today \d\d:\d\d", _text(_row(html, "sonarr")))
    assert "Not tested yet" in _row(html, "plex")
    assert "Not set up" in _row(html, "tautulli")
    # A word and a dot or ring, never colour alone.
    assert 'class="dot"' in _row(html, "radarr")


async def test_a_changed_url_or_key_reads_not_tested_since_the_change(client):
    _set_radarr(client)
    _remember(client, "radarr", ok=True, url=URL, secret=KEY)
    s = client.store.settings
    s.radarr_url = "http://192.0.2.99:7878"
    html = await (await _get(client, "/admin")).text()
    assert "Not tested since the change" in _row(html, "radarr")
    s.radarr_url, s.radarr_api_key = URL, "another-key"
    html = await (await _get(client, "/admin")).text()
    assert "Not tested since the change" in _row(html, "radarr")


async def test_a_test_of_unsaved_values_leaves_the_saved_result_alone(client, monkeypatch):
    _set_radarr(client)
    _remember(client, "radarr", ok=True, url=URL, secret=KEY)
    monkeypatch.setattr(webui, "RadarrClient", _fake(RuntimeError("down")))
    r = await _post(client, "/admin/test/radarr",
                    {"radarr_url": "http://192.0.2.50:7878", "radarr_api_key": KEY})
    assert (await r.json())["ok"] is False
    html = await (await _get(client, "/admin")).text()
    assert "OK" in _text(_row(html, "radarr"))
    assert "failed its last test" not in html


def test_a_daily_check_result_says_so():
    now = time.time()
    item = {"at": int(now), "source": "daily"}
    assert conn_status.when_text(item, now).startswith("tested by Usher today ")
    assert conn_status.when_text({**item, "source": "admin"}, now).startswith("tested today ")
    assert conn_status.when_text({**item, "source": "admin", "at": int(now) - 86400}, now).startswith("tested yesterday")


def test_the_daily_check_source_is_kept():
    results: dict = {}
    assert conn_status.record(results, "plex", url="http://x", secret="k",
                              ok=True, detail="fine", source="daily")
    assert results["plex"]["source"] == "daily"
    assert not conn_status.record(results, "plex", url="http://x", secret="k",
                                  ok=True, detail="fine", source="robot")


async def test_the_seerr_row_combines_the_webhook_note_with_its_test(client):
    s = client.store.settings
    s.seerr_url, s.seerr_api_key = URL, KEY
    s.webhook_pending = True
    _remember(client, "seerr", ok=True, url=URL, secret=KEY)
    st = webui._status_seerr(s)
    assert (st.text, st.level) == ("OK, webhook not set up", "warning")
    _remember(client, "seerr", ok=False, url=URL, secret=KEY)
    st = webui._status_seerr(s)
    assert (st.text, st.level) == ("Failed", "failed")


# The failure banner

async def test_no_banner_when_nothing_failed(client):
    _set_radarr(client)
    _remember(client, "radarr", ok=True, url=URL, secret=KEY)
    html = await (await _get(client, "/admin")).text()
    assert 'class="banner-bad"' not in html.split("</style>")[1]


async def test_a_failed_connection_raises_a_banner_with_a_button(client):
    s = client.store.settings
    s.sonarr_url, s.sonarr_api_key = "http://192.0.2.11:8989", KEY
    _remember(client, "sonarr", ok=False, url="http://192.0.2.11:8989",
              secret=KEY, detail="Sonarr rejected the key.")
    html = await (await _get(client, "/admin")).text()
    banner = re.search(r'<div class="banner-bad".*?</a></div>', html, re.S).group(0)
    text = _text(banner)
    assert "Sonarr failed its last test." in text
    assert "Sonarr rejected the key." in text
    assert "Auto-fix cannot fix episodes." in text
    assert 'href="./admin/sonarr"' in banner and "Fix Sonarr" in banner
    # The banner sits under the lede, above the lists.
    page = html.split("</style>")[1]
    assert (page.index("lede") < page.index('class="banner-bad"')
            < page.index("group-label"))


async def test_a_failed_daily_check_raises_the_banner_too(client):
    s = client.store.settings
    s.sonarr_url, s.sonarr_api_key = "http://192.0.2.11:8989", KEY
    _remember(client, "sonarr", ok=False, url="http://192.0.2.11:8989",
              secret=KEY, source="daily")
    html = await (await _get(client, "/admin")).text()
    assert "Sonarr failed its last test." in _text(
        re.search(r'<div class="banner-bad".*?</a></div>', html, re.S).group(0))
    assert "tested by Usher today" in _text(_row(html, "sonarr"))


@pytest.mark.parametrize("make_stale", ["url", "key", "cleared"])
async def test_only_a_current_failure_raises_a_banner(client, make_stale):
    _set_radarr(client)
    _remember(client, "radarr", ok=False, url=URL, secret=KEY)
    s = client.store.settings
    if make_stale == "url":
        s.radarr_url = "http://192.0.2.99:7878"
    elif make_stale == "key":
        s.radarr_api_key = "other"
    else:
        s.radarr_url = ""
    html = await (await _get(client, "/admin")).text()
    assert 'class="banner-bad"' not in html.split("</style>")[1]
    if make_stale == "cleared":
        assert "Not set up" in _row(html, "radarr")
    else:
        assert "Not tested since the change" in _row(html, "radarr")


async def test_the_overview_never_runs_a_test(client, monkeypatch):
    s = client.store.settings
    s.seerr_url, s.seerr_api_key = URL, KEY
    _set_radarr(client)
    fakes = [_fake("1"), _fake("1")]
    monkeypatch.setattr(webui, "SeerrClient", fakes[0])
    monkeypatch.setattr(webui, "RadarrClient", fakes[1])
    async def boom(*a, **k):
        raise AssertionError("the overview ran a Test")
    monkeypatch.setattr(webui, "_ping_connection", boom)
    r = await _get(client, "/admin")
    assert r.status == 200
    assert fakes[0].built == 0 and fakes[1].built == 0


# Auto-fix: status and Relies on labels

async def test_the_autofix_row_names_a_failed_connection(client):
    s = client.store.settings
    s.radarr_url, s.radarr_api_key = URL, KEY
    s.sonarr_url, s.sonarr_api_key = "http://192.0.2.11:8989", KEY
    _remember(client, "radarr", ok=True, url=URL, secret=KEY)
    _remember(client, "sonarr", ok=False, url="http://192.0.2.11:8989", secret=KEY)
    html = await (await _get(client, "/admin")).text()
    assert "Movies only, Sonarr failed" in _row(html, "autofix")
    _remember(client, "radarr", ok=False, url=URL, secret=KEY)
    html = await (await _get(client, "/admin")).text()
    assert "Radarr and Sonarr failed" in _row(html, "autofix")


async def test_the_autofix_page_shows_relies_on_labels_and_a_note(client):
    s = client.store.settings
    s.radarr_url, s.radarr_api_key = URL, KEY
    s.sonarr_url, s.sonarr_api_key = "http://192.0.2.11:8989", KEY
    _remember(client, "radarr", ok=True, url=URL, secret=KEY)
    _remember(client, "sonarr", ok=False, url="http://192.0.2.11:8989", secret=KEY)
    html = await (await _get(client, "/admin/autofix")).text()
    assert "Relies on" in html
    pills = re.findall(r'<a class="pill".*?</a>', html, re.S)
    assert [_text(p) for p in pills] == ["Radarr: OK", "Sonarr: Failed"]
    note = re.search(r'<div class="relies-note">.*?</div>', html, re.S).group(0)
    assert 'href="../admin/sonarr"' in note and "Sonarr failed its last test" in note


async def test_the_autofix_label_for_a_service_not_set_up_has_no_note(client):
    html = await (await _get(client, "/admin/autofix")).text()
    assert "Radarr: Not set up" in _text(html)
    assert "relies-note" not in html.split("</style>")[1]


@pytest.mark.parametrize("page", ["tickets", "alarms", "retries", "messages",
                                  "telegram", "radarr", "plex", "password"])
async def test_relies_on_labels_appear_only_where_the_code_depends_on_a_service(client, page):
    html = await (await _get(client, f"/admin/{page}")).text()
    assert "Relies on" not in html.split("</style>")[1]


@pytest.mark.parametrize("url,secret", [("", "k"), ("  ", "k"), ("http://x", "")])
def test_a_connection_with_no_url_or_key_is_never_recorded(url, secret):
    results: dict = {}
    assert not conn_status.record(results, "radarr", url=url, secret=secret,
                                  ok=False, detail="required")
    assert results == {}


async def test_a_stale_failed_result_for_an_empty_url_reads_not_set_up(client):
    s = client.store.settings
    _remember(client, "radarr", ok=False, url=URL, secret=KEY)
    s.radarr_url, s.radarr_api_key = "", KEY
    st = webui._status_radarr(s)
    assert (st.text, st.level) == ("Not set up", "notset")


@pytest.mark.real_test_on_save
async def test_a_failed_test_on_save_and_a_reload_error_both_show(client, monkeypatch):
    monkeypatch.setattr(webui, "SonarrClient", _fake(RuntimeError("down")))

    async def broken_reload():
        raise RuntimeError("reload broke")
    client.app["on_settings_changed"] = broken_reload
    r = await _post(client, "/admin/sonarr",
                    {"sonarr_url": "http://192.0.2.11:8989", "sonarr_api_key": KEY})
    html = await r.text()
    assert "hot reload failed" in html and "the Test failed" in html


def test_an_unknown_connection_has_no_client():
    with pytest.raises(ValueError):
        webui._make_client("nope", URL, KEY)
