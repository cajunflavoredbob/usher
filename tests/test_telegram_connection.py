"""The Telegram bot as a connection: its row sits in the Connections list and
shows the remembered Test result, its Test (Telegram's getMe with the bot
token) is remembered when it tested the saved token, and Test all and the
daily check test it too. Telegram is never reached: getMe answers from a
stand-in transport. Driven through the HTTP routes, as the other panel tests
are."""
from __future__ import annotations

import asyncio
import json
import re
import time

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import conn_status
import webui
from bot import connection_check_job as job

SECRET = b"0123456789abcdef0123456789abcdef"
_SESSION = webui._make_session_cookie(SECRET, "admin")
CSRF = webui.generate_csrf_token(SECRET, _SESSION.rsplit(".", 1)[-1])
TOKEN = "123456:ABC-xyz_secret"
API = "https://api.telegram.org"


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.delenv("USHER_WEBHOOK_SECRET", raising=False)
    settings_path = tmp_path / "settings.json"
    store = webui.SettingsStore(settings_path)
    s = store.settings
    s.admin.username = "admin"
    s.admin.password_hash = "x"
    s.telegram_bot_token = TOKEN
    s.admin_telegram_id = 4242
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


def _get_me(monkeypatch, *, ok=True, status=200, username="usher_bot",
            description="Unauthorized", raises=None):
    """Answer getMe from a stand-in transport and log each URL asked for."""
    seen = []
    real = httpx.AsyncClient

    def handler(request):
        seen.append(str(request.url))
        if raises is not None:
            raise raises
        if ok:
            return httpx.Response(200, json={
                "ok": True, "result": {"username": username}})
        return httpx.Response(status, json={
            "ok": False, "description": description})

    def make(*a, **k):
        k["transport"] = httpx.MockTransport(handler)
        return real(*a, **k)

    monkeypatch.setattr(webui.httpx, "AsyncClient", make)
    return seen


# Its Test

async def test_pressing_test_with_the_saved_token_remembers_a_pass(
        client, monkeypatch):
    seen = _get_me(monkeypatch)
    r = await _post(client, "/admin/test/telegram", {"telegram_bot_token": ""})
    body = await r.json()
    assert body == {"ok": True, "detail": "Connected as @usher_bot"}
    assert seen == [f"{API}/bot{TOKEN}/getMe"]
    got = client.store.settings.test_results["telegram"]
    assert got["ok"] is True and got["source"] == "admin"
    assert got["detail"] == "Connected as @usher_bot"
    # Remembered in the settings file, not only in memory.
    saved = json.loads(client.path.read_text())["test_results"]
    assert saved["telegram"]["ok"] is True


async def test_pressing_test_remembers_a_failure_with_telegrams_reason(
        client, monkeypatch):
    _get_me(monkeypatch, ok=False, status=401, description="Unauthorized")
    r = await _post(client, "/admin/test/telegram", {"telegram_bot_token": ""})
    assert await r.json() == {"ok": False, "detail": "Unauthorized"}
    got = client.store.settings.test_results["telegram"]
    assert got["ok"] is False and got["detail"] == "Unauthorized"


async def test_a_test_of_a_typed_token_not_saved_yet_remembers_nothing(
        client, monkeypatch):
    seen = _get_me(monkeypatch)
    r = await _post(client, "/admin/test/telegram",
                    {"telegram_bot_token": "999:typed-not-saved"})
    assert (await r.json())["ok"] is True
    assert seen == [f"{API}/bot999:typed-not-saved/getMe"]
    assert "telegram" not in client.store.settings.test_results


async def test_the_bot_token_is_in_no_shown_or_stored_detail(
        client, monkeypatch):
    quoted = TOKEN.replace(":", "%3A")
    err = httpx.ConnectError(
        f"failed {API}/bot{TOKEN}/getMe and {API}/bot{quoted}/getMe")
    _get_me(monkeypatch, raises=err)
    monkeypatch.setattr(webui, "user_friendly_message",
                        lambda e, admin=False: str(e))
    r = await _post(client, "/admin/test/telegram", {"telegram_bot_token": ""})
    shown = (await r.json())["detail"]
    stored = client.store.settings.test_results["telegram"]["detail"]
    for detail in (shown, stored):
        assert TOKEN not in detail and quoted not in detail
        assert "ABC-xyz" not in detail
    assert shown.startswith("failed ")
    # The settings file holds the token once: the saved bot token field.
    assert client.path.read_text().count(TOKEN) == 1


def test_redaction_takes_out_a_bot_token_in_every_form():
    token = "123456:ABC-xyz"
    line = f"bot{token}/getMe, bot123456%3AABC-xyz/getMe, {token}"
    assert conn_status.redact(line, token, addresses=False) == (
        "bot***/getMe, bot***/getMe, ***")


# Its row on the overview

def _remember(client, *, ok, token=TOKEN, detail="d", source="admin"):
    assert conn_status.record(
        client.store.settings.test_results, "telegram", url=API,
        secret=token, ok=ok, detail=detail, source=source, now=time.time())


async def test_the_row_is_a_required_connection_not_a_feature(client):
    html = await (await _get(client, "/admin")).text()
    lists = re.findall(r'<h2 class="group-label">([^<]+)</h2>'
                       r'<div class="list">(.*?)</div></section>', html, re.S)
    where = [label for label, chunk in lists if 'href="./admin/telegram"' in chunk]
    assert where == ["Connections"]
    assert "Required" in _row(html, "telegram")


async def test_the_row_reads_not_tested_yet_then_the_remembered_result(client):
    html = await (await _get(client, "/admin")).text()
    assert _text(_row(html, "telegram")).endswith("Not tested yet")
    _remember(client, ok=True)
    html = await (await _get(client, "/admin")).text()
    assert re.search(r"OK tested today \d\d:\d\d$", _text(_row(html, "telegram")))
    _remember(client, ok=False, source="daily")
    html = await (await _get(client, "/admin")).text()
    assert re.search(r"Failed tested by Usher today \d\d:\d\d$",
                     _text(_row(html, "telegram")))


async def test_a_changed_token_reads_not_tested_since_the_change(client):
    _remember(client, ok=True)
    client.store.settings.telegram_bot_token = "654321:changed"
    html = await (await _get(client, "/admin")).text()
    assert "Not tested since the change" in _row(html, "telegram")


async def test_a_failed_bot_test_raises_its_own_banner(client):
    _remember(client, ok=False, detail="Unauthorized")
    html = await (await _get(client, "/admin")).text()
    banner = re.search(r'<div class="banner-bad".*?</a></div>', html, re.S).group(0)
    text = _text(banner)
    assert "Telegram bot failed its last test. Unauthorized" in text
    assert "The bot may not answer Users or send you messages." in text
    assert 'href="./admin/telegram"' in banner


@pytest.mark.parametrize("token,admin_id,want", [
    ("", 4242, "Bot token needed"),
    (TOKEN, 0, "Admin Telegram User ID needed"),
])
async def test_a_missing_token_or_admin_is_a_warning_never_a_failure(
        client, token, admin_id, want):
    _remember(client, ok=False)
    s = client.store.settings
    s.telegram_bot_token, s.admin_telegram_id = token, admin_id
    html = await (await _get(client, "/admin")).text()
    row = _row(html, "telegram")
    assert want in row and "st-warning" in row
    assert "Failed" not in row
    assert 'class="banner-bad"' not in html.split("</style>")[1]


def test_a_settings_file_with_no_telegram_result_loads_fine(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({
        "telegram_bot_token": TOKEN, "admin_telegram_id": 4242,
        "test_results": {"plex": {"ok": True, "at": 5, "fingerprint": "f",
                                  "detail": "fine", "source": "admin"}}}))
    s = webui.SettingsStore(path).settings
    assert "telegram" not in s.test_results
    assert webui._topic_status("telegram", s).text == "Not tested yet"


# Test all and the daily check

async def test_test_all_tests_the_bot_and_refreshes_its_row(client, monkeypatch):
    seen = _get_me(monkeypatch)
    r = await _post(client, "/admin/test/all", {})
    body = await r.json()
    first = body["results"][0]
    assert (first["key"], first["title"], first["ok"], first["detail"]) == (
        "telegram", "Telegram bot", True, "Connected as @usher_bot")
    assert "st-ok" in first["status_html"]
    assert seen == [f"{API}/bot{TOKEN}/getMe"]
    saved = json.loads(client.path.read_text())["test_results"]
    assert saved["telegram"]["ok"] is True


async def test_test_all_gives_a_failed_bot_its_own_banner(client, monkeypatch):
    _get_me(monkeypatch, ok=False, description="Unauthorized")
    body = await (await _post(client, "/admin/test/all", {})).json()
    first = body["results"][0]
    assert (first["ok"], first["detail"]) == (False, "Unauthorized")
    assert "Telegram bot failed its last test." in body["banners_html"]
    assert "The bot may not answer Users or send you messages." in body[
        "banners_html"]


async def test_test_all_skips_the_bot_with_no_token_in_the_words_of_its_row(
        client, monkeypatch):
    seen = _get_me(monkeypatch)
    client.store.settings.telegram_bot_token = ""
    body = await (await _post(client, "/admin/test/all", {})).json()
    first = body["results"][0]
    assert (first["key"], first["ok"], first["detail"]) == (
        "telegram", None, "Bot token needed.")
    assert "Bot token needed" in first["status_html"]
    assert seen == []


async def test_the_daily_check_tests_the_bot(tmp_path, monkeypatch):
    seen = _get_me(monkeypatch, username="daily_bot")
    store = webui.SettingsStore(tmp_path / "settings.json")
    store.settings.telegram_bot_token = TOKEN
    assert await job.run_pass(store) is True
    assert seen == [f"{API}/bot{TOKEN}/getMe"]
    item = store.settings.test_results["telegram"]
    assert item["source"] == "daily" and item["ok"] is True
    assert item["detail"] == "Connected as @daily_bot"


# Saving the page

@pytest.mark.real_test_on_save
async def test_saving_the_page_runs_the_bot_test_and_remembers_it(
        client, monkeypatch):
    seen = _get_me(monkeypatch)
    r = await _post(client, "/admin/telegram", {
        "telegram_bot_token": "", "admin_telegram_id": "4242"})
    html = await r.text()
    assert r.status == 200 and "Saved. Test passed." in html
    assert seen == [f"{API}/bot{TOKEN}/getMe"]
    # In the same write: a reload still has it.
    reloaded = webui.SettingsStore(client.path).settings
    assert reloaded.test_results["telegram"]["ok"] is True
    assert reloaded.test_results["telegram"]["source"] == "admin"


@pytest.mark.real_test_on_save
async def test_a_save_that_restarts_usher_remembers_the_new_tokens_test_first(
        client, monkeypatch):
    seen = _get_me(monkeypatch, ok=False, description="Unauthorized")
    order = []

    async def restart():
        # What the restart reads back: the new token's result is on disk.
        saved = json.loads(client.path.read_text())["test_results"]
        order.append(saved["telegram"]["ok"])
    client.app["on_settings_changed"] = restart
    r = await _post(client, "/admin/telegram", {
        "telegram_bot_token": "777:new-token", "admin_telegram_id": "4242"})
    html = await r.text()
    # The failure keeps the restart notice beside it.
    assert ("Saved, but the Test failed: Unauthorized. Container restarting "
            "in ~2s") in html
    assert seen == [f"{API}/bot777:new-token/getMe"]
    assert order == [False]


@pytest.mark.real_test_on_save
async def test_a_getme_that_never_answers_stops_the_save_at_the_deadline(
        client, monkeypatch):
    # A restarting save waits for its Test, so a Telegram that never
    # answers must not hold the save (and the restart) past the deadline.
    real = httpx.AsyncClient

    async def hangs(request):
        await asyncio.sleep(3600)

    def make(*a, **k):
        k["transport"] = httpx.MockTransport(hangs)
        return real(*a, **k)

    monkeypatch.setattr(webui.httpx, "AsyncClient", make)
    monkeypatch.setattr(webui, "PING_DEADLINE_S", 0.3)
    t0 = time.monotonic()
    r = await asyncio.wait_for(_post(client, "/admin/telegram", {
        "telegram_bot_token": "777:new-token", "admin_telegram_id": "4242"}), 5)
    html = await r.text()
    assert time.monotonic() - t0 < 2
    assert client.store.settings.telegram_bot_token == "777:new-token"
    assert ("Saved, but the Test failed: Telegram did not answer within 0.3 "
            "seconds.") in html
    assert "Container restarting" in html
    assert client.store.settings.test_results["telegram"]["ok"] is False
