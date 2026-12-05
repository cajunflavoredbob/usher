"""The overview's Test all button: POST /admin/test/all runs the Test of every
set-up connection at once, with the saved URL and key, and answers with each
result in the overview's order. Each Test keeps its own deadline, so one
service that never answers does not hold up the others."""
from __future__ import annotations

import asyncio
import json
import re
import time

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import conn_status
import webui

SECRET = b"0123456789abcdef0123456789abcdef"
_SESSION = webui._make_session_cookie(SECRET, "admin")
CSRF = webui.generate_csrf_token(SECRET, _SESSION.rsplit(".", 1)[-1])
COOKIES = {webui.SESSION_COOKIE: _SESSION, "usher_csrf": CSRF}

RADARR = ("http://192.0.2.10:7878", "r" * 32)
SONARR = ("http://192.0.2.10:8989", "s" * 32)
SABNZBD = ("http://192.0.2.10:8080", "n" * 32)


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.delenv("USHER_WEBHOOK_SECRET", raising=False)
    settings_path = tmp_path / "settings.json"
    store = webui.SettingsStore(settings_path)
    s = store.settings
    s.admin.username = "admin"
    s.admin.password_hash = "x"
    s.radarr_url, s.radarr_api_key = RADARR
    s.sonarr_url, s.sonarr_api_key = SONARR
    s.sabnzbd_url, s.sabnzbd_api_key = SABNZBD
    store.save()
    app = web.Application()
    webui.attach_webui(app, settings_store=store, session_secret=SECRET,
                       data_dir=tmp_path, settings_path=settings_path,
                       db_path=tmp_path / "mappings.sqlite")
    async with TestClient(TestServer(app)) as c:
        c.store = store  # type: ignore[attr-defined]
        c.settings_path = settings_path  # type: ignore[attr-defined]
        yield c


async def _test_all(c, csrf=CSRF):
    r = await c.post("/admin/test/all", data={"csrf_token": csrf},
                     cookies=COOKIES)
    return r.status, json.loads(await r.text())


def _fake_pings(monkeypatch, outcomes):
    """Stand in for _ping_connection: outcomes maps a key to (ok, detail),
    or to an awaitable factory for a ping that takes a while."""
    calls = []

    async def ping(key, url, secret):
        calls.append((key, url, secret))
        out = outcomes[key]
        if callable(out):
            return await out()
        return out

    monkeypatch.setattr(webui, "_ping_connection", ping)
    return calls


async def test_test_all_rejects_a_bad_csrf_token(client, monkeypatch):
    calls = _fake_pings(monkeypatch, {})
    status, body = await _test_all(client, csrf="wrong")
    assert status == 403
    assert body["ok"] is False
    assert calls == []


async def test_test_all_tests_each_set_up_connection_with_its_saved_values(
        client, monkeypatch):
    calls = _fake_pings(monkeypatch, {
        "radarr": (True, "Connected (Radarr v5)"),
        "sonarr": (False, "Sonarr rejected the API key."),
        "sabnzbd": (True, "Connected (SABnzbd 4)"),
    })
    status, body = await _test_all(client)
    assert status == 200
    assert sorted(calls) == sorted([("radarr", *RADARR), ("sonarr", *SONARR),
                                    ("sabnzbd", *SABNZBD)])
    by_key = {r["key"]: r for r in body["results"]}
    assert by_key["radarr"]["ok"] is True
    assert by_key["radarr"]["detail"] == "Connected (Radarr v5)"
    assert by_key["radarr"]["title"] == "Radarr"
    assert by_key["sonarr"]["ok"] is False
    assert by_key["sonarr"]["detail"] == "Sonarr rejected the API key."


async def test_test_all_lists_every_connection_in_overview_order_and_skips_the_unset(
        client, monkeypatch):
    _fake_pings(monkeypatch, {"radarr": (True, "a"), "sonarr": (True, "b"),
                              "sabnzbd": (True, "c")})
    _, body = await _test_all(client)
    assert [r["key"] for r in body["results"]] == list(conn_status.CONNECTIONS)
    # The Telegram bot heads the Connections list, as on the overview.
    assert [r["key"] for r in body["results"]][:2] == ["telegram", "seerr"]
    by_key = {r["key"]: r for r in body["results"]}
    for key in ("telegram", "seerr"):
        assert by_key[key]["ok"] is None
    # Each says what its row says.
    assert by_key["telegram"]["detail"] == "Bot token needed."
    assert by_key["seerr"]["detail"] == "Not set up."


async def test_test_all_runs_the_tests_at_the_same_time(client, monkeypatch):
    # Each ping waits until all three have started: run one at a time and
    # the first never finishes, so the pass would hit the test's timeout.
    started = 0
    all_started = asyncio.Event()

    def waits_for_the_others(detail):
        async def run():
            nonlocal started
            started += 1
            if started == 3:
                all_started.set()
            await all_started.wait()
            return True, detail
        return run

    _fake_pings(monkeypatch, {k: waits_for_the_others(k)
                              for k in ("radarr", "sonarr", "sabnzbd")})
    status, body = await asyncio.wait_for(_test_all(client), 5)
    assert status == 200
    assert all(r["ok"] for r in body["results"] if r["ok"] is not None)


async def test_a_service_that_never_answers_does_not_hold_up_the_rest(
        client, monkeypatch):
    class Hangs:
        def __init__(self, *a, **k):
            pass

        async def ping(self):
            await asyncio.sleep(3600)

        async def close(self):
            pass

    class Answers(Hangs):
        async def ping(self):
            return "9.9"

    import sabnzbd
    monkeypatch.setattr(webui, "RadarrClient", Hangs)
    monkeypatch.setattr(webui, "SonarrClient", Answers)
    monkeypatch.setattr(sabnzbd, "SabnzbdClient", Hangs)
    monkeypatch.setattr(webui, "PING_DEADLINE_S", 0.3)
    t0 = time.monotonic()
    _, body = await asyncio.wait_for(_test_all(client), 5)
    # Two hung services at 0.3 s each run side by side, not one after another.
    assert time.monotonic() - t0 < 0.55
    by_key = {r["key"]: r for r in body["results"]}
    assert by_key["sonarr"]["ok"] is True
    assert by_key["radarr"]["ok"] is False
    assert "did not answer within 0.3 seconds" in by_key["radarr"]["detail"]
    assert by_key["sabnzbd"]["ok"] is False


async def test_a_ping_that_raises_reads_as_failed_and_the_rest_still_report(
        client, monkeypatch):
    async def boom():
        raise RuntimeError("unexpected")

    _fake_pings(monkeypatch, {"radarr": boom, "sonarr": (True, "b"),
                              "sabnzbd": (True, "c")})
    status, body = await _test_all(client)
    assert status == 200
    by_key = {r["key"]: r for r in body["results"]}
    assert by_key["radarr"]["ok"] is False
    assert by_key["radarr"]["detail"]
    assert by_key["sonarr"]["ok"] is True


async def test_test_all_remembers_each_result_and_saves_them(client, monkeypatch):
    _fake_pings(monkeypatch, {"radarr": (True, "Connected"),
                              "sonarr": (False, "Rejected"),
                              "sabnzbd": (True, "Connected")})
    await _test_all(client)
    saved = json.loads(client.settings_path.read_text())["test_results"]
    assert saved["radarr"]["ok"] is True
    assert saved["radarr"]["source"] == "admin"
    assert saved["sonarr"]["ok"] is False
    assert "seerr" not in saved


async def test_each_result_carries_the_rows_new_status(client, monkeypatch):
    _fake_pings(monkeypatch, {"radarr": (True, "a"), "sonarr": (False, "b"),
                              "sabnzbd": (True, "c")})
    _, body = await _test_all(client)
    by_key = {r["key"]: r for r in body["results"]}
    assert "st-ok" in by_key["radarr"]["status_html"]
    assert "st-failed" in by_key["sonarr"]["status_html"]
    assert "Not set up" in by_key["seerr"]["status_html"]


async def test_a_row_refreshed_by_test_all_reads_as_the_overview_draws_it(
        client, monkeypatch):
    _fake_pings(monkeypatch, {"radarr": (True, "a"), "sonarr": (False, "b"),
                              "sabnzbd": (True, "c")})
    _, body = await _test_all(client)
    html = await (await client.get("/admin", cookies=COOKIES)).text()
    for r in body["results"]:
        row = re.search(rf'<a class="row" data-key="{r["key"]}" href="./admin/{r["key"]}">(.*?)</a>',
                        html, re.S).group(1)
        assert r["status_html"] + '<span class="chev"' in row
    radarr = next(r for r in body["results"] if r["key"] == "radarr")
    assert '<span class="row-st-line"><span class="dot"' in radarr["status_html"]


async def test_the_overview_has_a_test_all_button(client):
    r = await client.get("/admin", cookies=COOKIES)
    html = await r.text()
    assert 'id="test-all"' in html
    assert ">Test all<" in html
    assert 'id="test-all-results"' in html


async def test_test_all_sends_the_new_failure_banners(client, monkeypatch):
    _fake_pings(monkeypatch, {"radarr": (True, "a"), "sonarr": (False, "Down"),
                              "sabnzbd": (True, "c")})
    _, body = await _test_all(client)
    assert "Sonarr failed its last test." in body["banners_html"]
    assert "Radarr failed" not in body["banners_html"]


async def test_the_overview_holds_its_banners_in_one_box_test_all_can_replace(
        client):
    r = await client.get("/admin", cookies=COOKIES)
    assert 'id="failure-banners"' in await r.text()


async def test_a_saved_url_that_is_not_valid_fails_with_the_single_tests_words(
        client, monkeypatch):
    calls = _fake_pings(monkeypatch, {"radarr": (True, "a"),
                                      "sonarr": (True, "b"),
                                      "sabnzbd": (True, "c")})
    client.store.settings.sonarr_url = "http://host:abc"
    _, body = await _test_all(client)
    by_key = {r["key"]: r for r in body["results"]}
    assert by_key["sonarr"]["ok"] is False
    assert by_key["sonarr"]["detail"] == webui.validate_public_url(
        "http://host:abc")
    assert "sonarr" not in [c[0] for c in calls]


async def test_nothing_is_written_when_no_result_was_recorded(
        client, monkeypatch):
    # The URL changes while the Test runs, so its result is not recorded.
    async def changes_the_url():
        client.store.settings.radarr_url = "http://192.0.2.11:7878"
        return True, "a"

    s = client.store.settings
    s.sonarr_url = s.sabnzbd_url = ""
    _fake_pings(monkeypatch, {"radarr": changes_the_url})
    writes = []
    real = client.store.save_async

    async def counting():
        writes.append(1)
        return await real()

    monkeypatch.setattr(client.store, "save_async", counting)
    await _test_all(client)
    assert writes == []
