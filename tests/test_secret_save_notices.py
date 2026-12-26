"""A refused Save says which typed secrets were not saved, a Save that leaves
a connection Not set up says so, a typed key beats a ticked Remove box, and
the Seerr page gives its webhook steps in an order that works."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import webui

SECRET = b"0123456789abcdef0123456789abcdef"
_SESSION = webui._make_session_cookie(SECRET, "admin")
CSRF = webui.generate_csrf_token(SECRET, _SESSION.rsplit(".", 1)[-1])
README = Path(__file__).resolve().parent.parent / "README.md"

# The save-time Test runs, against the fake ping in the fixture.
pytestmark = pytest.mark.real_test_on_save


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.delenv("USHER_WEBHOOK_SECRET", raising=False)

    async def fake_ping(key, url, secret):
        return True, "ok"

    monkeypatch.setattr(webui, "_ping_connection", fake_ping)
    path = tmp_path / "settings.json"
    store = webui.SettingsStore(path)
    st = store.settings
    st.admin.username = "admin"
    st.admin.password_hash = "x"
    st.admin_telegram_id = 4242
    st.seerr_url = "http://192.0.2.10:5056"
    st.seerr_api_key = "STORED-seerr-key"
    st.webhook_secret = "STORED-webhook-secret"
    st.radarr_url = "http://192.0.2.10:7878"
    st.radarr_api_key = "STORED-radarr-key"
    store.save()
    app = web.Application()
    webui.attach_webui(app, settings_store=store, session_secret=SECRET,
                       data_dir=tmp_path, settings_path=path,
                       db_path=tmp_path / "m.sqlite", http_port=8765)
    async with TestClient(TestServer(app)) as c:
        c.store = store
        yield c


async def _post(c, path, fields):
    return await c.post(path, data={"csrf_token": CSRF, **fields},
                        cookies={webui.SESSION_COOKIE: _SESSION,
                                 "usher_csrf": CSRF})


def _text(html: str) -> str:
    """The page with tags stripped and whitespace squeezed."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def _flash(html: str) -> str:
    """The Save's result line by the Save button."""
    return " ".join(re.findall(
        r'class="saved-marker (?:ok|err)">\S+ ([^<]*)<', html))


async def test_refused_seerr_save_names_the_typed_webhook_secret_and_api_key(
        client):
    r = await _post(client, "/admin/seerr", {
        "seerr_url": "http://192.0.2.10:5056",
        "seerr_public_url": "seerr.example.com",
        "seerr_api_key": "TYPED-seerr-key",
        "webhook_secret": "TYPED-webhook-secret"})
    html = await r.text()
    assert r.status == 400
    assert _flash(html).startswith("Seerr Public URL: ")
    assert _flash(html).endswith(
        " Not saved, type again: Seerr API Key and Webhook Secret.")
    assert "TYPED-seerr-key" not in html
    assert "TYPED-webhook-secret" not in html
    s = client.store.settings
    assert s.webhook_secret == "STORED-webhook-secret"
    assert s.seerr_api_key == "STORED-seerr-key"


async def test_refused_save_with_blank_secret_boxes_names_none(client):
    r = await _post(client, "/admin/seerr", {
        "seerr_url": "http://192.0.2.10:5056",
        "seerr_public_url": "seerr.example.com",
        "seerr_api_key": "", "webhook_secret": "  "})
    html = await r.text()
    assert r.status == 400
    assert "type again" not in html


async def test_refused_save_names_a_ticked_remove_box(client):
    r = await _post(client, "/admin/radarr", {
        "radarr_url": "radarr.example.com", "radarr_api_key": "",
        "clear_radarr_api_key": "on"})
    html = await r.text()
    assert r.status == 400
    assert _flash(html).startswith("Radarr URL: ")
    assert _flash(html).endswith(
        " Not saved, tick again: Remove the saved key for Radarr API Key.")
    assert client.store.settings.radarr_api_key == "STORED-radarr-key"


async def test_save_that_removes_the_key_says_not_set_up(client):
    r = await _post(client, "/admin/radarr", {
        "radarr_url": "http://192.0.2.10:7878", "radarr_api_key": "",
        "clear_radarr_api_key": "on"})
    assert r.status == 200
    assert client.store.settings.radarr_api_key == ""
    assert _flash(await r.text()) == (
        "Saved. Not set up: it needs both an address and a key, "
        "so nothing was Tested.")


async def test_typed_key_wins_over_a_ticked_remove_box(client):
    r = await _post(client, "/admin/radarr", {
        "radarr_url": "http://192.0.2.10:7878",
        "radarr_api_key": "NEW-radarr-key", "clear_radarr_api_key": "on"})
    assert r.status == 200
    assert client.store.settings.radarr_api_key == "NEW-radarr-key"
    assert _flash(await r.text()) == "Saved. Test passed."


def _in_order(text: str, words: list[str]) -> bool:
    at = 0
    for word in words:
        at = text.find(word, at)
        if at < 0:
            return False
        at += len(word)
    return True


async def test_seerr_page_webhook_steps_copy_before_save_then_paste(client):
    client.store.settings.webhook_pending = True
    r = await client.get("/admin/seerr",
                         cookies={webui.SESSION_COOKIE: _SESSION,
                                  "usher_csrf": CSRF})
    page = _text(await r.text())
    steps = ["Generate", "Copy", "Save", "paste"]
    start = page.index("The Seerr webhook is not set up yet.")
    banner = page[start:page.index("Seerr sends events to", start)]
    assert _in_order(banner, steps), banner
    note = page[page.index("The saved secret is never shown again"):]
    note = note[:note.index("Test webhook")]
    assert _in_order(note, steps), note
    readme = README.read_text(encoding="utf-8")
    step1 = readme[readme.index("1. In `/admin`, open the **Seerr** page"):]
    step1 = step1[:step1.index("\n")]
    assert _in_order(step1, ["**Generate**", "**Copy**", "**Save**"])
    assert "paste the secret" in readme[readme.index(step1):]


async def test_generated_secret_saved_is_the_one_usher_holds(client):
    r = await _post(client, "/admin/seerr", {
        "seerr_url": "http://192.0.2.10:5056",
        "webhook_secret": "GENERATED-and-copied"})
    assert r.status == 200
    assert client.store.settings.webhook_secret == "GENERATED-and-copied"
    assert "GENERATED-and-copied" not in await r.text()
