"""First-time setup as a 3-step wizard (ticket 120): steps on one form that
still posts once, a Seerr Test before the restart that keeps every setup
guard, and the Seerr webhook shown as not set up until it is set."""
from __future__ import annotations

import re

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import auth_util
import webui

SECRET = b"0123456789abcdef0123456789abcdef"
TEST_URL = "/admin/setup/test-seerr"


async def _make_client(tmp_path, monkeypatch, *, seeded_key=False):
    monkeypatch.delenv("USHER_WEBHOOK_SECRET", raising=False)
    path = tmp_path / "settings.json"
    store = webui.SettingsStore(path)
    if seeded_key:
        store.settings.seerr_api_key = "seeded-key"
        store.settings.seerr_url = "http://192.0.2.10:5056"
    app = web.Application()
    webui.attach_webui(
        app, settings_store=store, session_secret=SECRET, data_dir=tmp_path,
        settings_path=path, db_path=tmp_path / "m.sqlite", http_port=8765)
    c = TestClient(TestServer(app))
    await c.start_server()
    c.settings_store = store
    return c


@pytest.fixture
async def client(tmp_path, monkeypatch):
    c = await _make_client(tmp_path, monkeypatch)
    yield c
    await c.close()


async def _page_and_data(c, **over):
    html = await (await c.get("/admin/setup")).text()
    csrf = re.search(r'name="%s" value="([^"]+)"' % webui.CSRF_FORM_FIELD,
                     html).group(1)
    token = (c.server.app["data_dir"] / auth_util.SETUP_TOKEN_FILE).read_text().strip()
    data = {webui.CSRF_FORM_FIELD: csrf, "setup_token": token,
            "seerr_url": "http://192.0.2.10:5056", "seerr_api_key": "typed-key"}
    data.update(over)
    return html, data, csrf


class FakeSeerr:
    calls: list = []
    fail: Exception | None = None

    def __init__(self, url, key):
        FakeSeerr.calls.append((url, key))

    async def ping(self):
        if FakeSeerr.fail:
            raise FakeSeerr.fail
        return "9.9"

    async def close(self):
        pass


@pytest.fixture(autouse=True)
def fake_seerr(monkeypatch):
    FakeSeerr.calls = []
    FakeSeerr.fail = None
    monkeypatch.setattr(webui, "SeerrClient", FakeSeerr)


# The page

async def test_page_has_three_steps_and_one_form(client):
    html, _, _ = await _page_and_data(client)
    assert html.count("<form") == 1
    assert html.count('class="wiz-step') == 3
    assert "Step 1 of 3" in html
    for name in ("Panel account", "Telegram bot", "Seerr"):
        assert name in html
    assert html.count('class="wiz-seg') == 3
    assert 'action="../admin/setup"' in html and 'method="POST"' in html


async def test_every_field_is_in_the_page_without_script(client):
    html, _, _ = await _page_and_data(client)
    for name in ("setup_token", "username", "password", "confirm",
                 "telegram_bot_token", "admin_telegram_id", "seerr_url",
                 "seerr_api_key"):
        assert f'name="{name}"' in html
    # Without JavaScript the steps are only hidden by the script's own class.
    assert "wiz-on" in html
    assert ".wiz-on .wiz-step" in html
    # The setup token sits in the first step.
    first = html.split('data-step="2"')[0]
    assert 'name="setup_token"' in first and 'name="username"' in first


async def test_page_has_the_test_button_and_the_finish_button(client):
    html, _, _ = await _page_and_data(client)
    assert TEST_URL in html
    assert 'id="wiz-test"' in html
    assert 'type="submit"' in html


# The Seerr Test

async def test_test_passes_and_never_saves(client):
    _, data, csrf = await _page_and_data(client)
    r = await client.post(TEST_URL, data=data, cookies={"usher_csrf": csrf})
    assert r.status == 200
    body = await r.json()
    assert body["ok"] is True and "9.9" in body["detail"]
    assert FakeSeerr.calls == [("http://192.0.2.10:5056", "typed-key")]
    assert not client.settings_store.settings.admin.is_set()
    assert client.settings_store.settings.seerr_api_key == ""


async def test_test_reports_a_failure(client):
    FakeSeerr.fail = RuntimeError("boom")
    _, data, csrf = await _page_and_data(client)
    r = await client.post(TEST_URL, data=data, cookies={"usher_csrf": csrf})
    body = await r.json()
    assert r.status == 200 and body["ok"] is False and body["detail"]


async def test_test_needs_url_and_key(client):
    _, data, csrf = await _page_and_data(client, seerr_api_key="")
    r = await client.post(TEST_URL, data=data, cookies={"usher_csrf": csrf})
    body = await r.json()
    assert body["ok"] is False and "required" in body["detail"]
    assert FakeSeerr.calls == []


async def test_test_refuses_a_bad_csrf_token(client):
    _, data, csrf = await _page_and_data(client)
    data[webui.CSRF_FORM_FIELD] = "wrong"
    r = await client.post(TEST_URL, data=data, cookies={"usher_csrf": csrf})
    assert r.status == 403
    assert FakeSeerr.calls == []


async def test_test_refuses_a_wrong_setup_token(client):
    _, data, csrf = await _page_and_data(client, setup_token="not-the-token")
    r = await client.post(TEST_URL, data=data, cookies={"usher_csrf": csrf})
    assert r.status == 403
    assert (await r.json())["ok"] is False
    assert FakeSeerr.calls == []


async def test_test_refuses_a_missing_setup_token(client):
    _, data, csrf = await _page_and_data(client)
    del data["setup_token"]
    r = await client.post(TEST_URL, data=data, cookies={"usher_csrf": csrf})
    assert r.status == 403
    assert FakeSeerr.calls == []


async def test_test_is_closed_once_an_admin_exists(client):
    _, data, csrf = await _page_and_data(client)
    s = client.settings_store.settings
    s.admin.username = "admin"
    s.admin.password_hash = "x"
    r = await client.post(TEST_URL, data=data, cookies={"usher_csrf": csrf},
                          allow_redirects=False)
    assert r.status == 302 and r.headers["Location"] == "../../admin/login"
    assert FakeSeerr.calls == []


async def test_test_does_not_send_a_stored_key_to_a_new_url(tmp_path, monkeypatch):
    c = await _make_client(tmp_path, monkeypatch, seeded_key=True)
    try:
        _, data, csrf = await _page_and_data(
            c, seerr_url="http://192.0.2.99:5056", seerr_api_key="")
        r = await c.post(TEST_URL, data=data, cookies={"usher_csrf": csrf})
        body = await r.json()
        assert body["ok"] is False
        assert FakeSeerr.calls == []
    finally:
        await c.close()


async def test_test_refuses_a_file_part(client):
    _, data, csrf = await _page_and_data(client)
    form = aiohttp.FormData()
    for k, v in data.items():
        if k != "seerr_api_key":
            form.add_field(k, v)
    form.add_field("seerr_api_key", b"x", filename="k.bin",
                   content_type="application/octet-stream")
    r = await client.post(TEST_URL, data=form, cookies={"usher_csrf": csrf})
    assert r.status == 400
    assert FakeSeerr.calls == []


# Finishing

async def test_setup_still_posts_once_and_ends_in_a_restart(client):
    _, data, csrf = await _page_and_data(client)
    data.update(username="admin", password="longenoughpw",
                confirm="longenoughpw",
                telegram_bot_token="123456:abcdefghijklmnopqrstuvwxyz",
                admin_telegram_id="42")
    r = await client.post("/admin/setup", data=data,
                          cookies={"usher_csrf": csrf})
    assert r.status == 200
    assert "restarting" in (await r.text()).lower()
    assert client.settings_store.settings.admin.is_set()


# The webhook after setup

async def test_overview_says_the_webhook_is_not_set_up_after_setup(client):
    _, data, csrf = await _page_and_data(client)
    data.update(username="admin", password="longenoughpw",
                confirm="longenoughpw",
                telegram_bot_token="123456:abcdefghijklmnopqrstuvwxyz",
                admin_telegram_id="42")
    await client.post("/admin/setup", data=data, cookies={"usher_csrf": csrf})
    s = client.settings_store.settings
    assert s.webhook_pending is True
    st = webui._status_seerr(s)
    assert (st.text, st.level) == (
        "Not tested yet, webhook not set up", "warning")
    # Survives a reload from disk.
    reloaded = webui.SettingsStore(client.settings_store.path)
    assert reloaded.settings.webhook_pending is True


async def test_an_existing_install_does_not_show_a_webhook_warning(client):
    s = client.settings_store.settings
    s.seerr_url, s.seerr_api_key = "http://192.0.2.10:5056", "k"
    assert s.webhook_pending is False
    st = webui._status_seerr(s)
    assert (st.text, st.level) == ("Not tested yet", "set")
