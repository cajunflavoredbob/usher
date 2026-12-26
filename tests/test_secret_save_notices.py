"""A refused Save names the typed secrets and ticked Remove boxes it did not
save, a Save that leaves a connection Not set up says so, a typed key beats a
ticked Remove box, and the Seerr page's banner and README's step 1 put the URL
before Generate, and the banner, the page's secret note and README's step 1
put the first Save after Generate after the paste."""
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
        "Saved. Not set up: the Radarr connection needs both a Radarr URL "
        "and a Radarr API Key, so nothing was Tested.")


async def test_plex_save_without_a_token_names_the_plex_token(client):
    r = await _post(client, "/admin/plex", {
        "plex_server_url": "http://192.0.2.10:32400",
        "plex_server_token": ""})
    assert r.status == 200
    assert _flash(await r.text()) == (
        "Saved. Not set up: the Plex connection needs both a Plex server "
        "address and a Plex token, so nothing was Tested.")


async def test_refused_save_names_no_remove_box_the_page_lacks(client):
    r = await _post(client, "/admin/seerr", {
        "seerr_url": "http://192.0.2.10:5056",
        "seerr_public_url": "seerr.example.com",
        "seerr_api_key": "", "clear_seerr_api_key": "on"})
    html = await r.text()
    assert r.status == 400
    assert _flash(html).startswith("Seerr Public URL: ")
    assert "tick again" not in _flash(html)


async def test_refused_bot_token_is_called_refused_not_type_again(client):
    r = await _post(client, "/admin/telegram", {
        "telegram_bot_token": "BAD token", "admin_telegram_id": "4242"})
    html = await r.text()
    assert r.status == 400
    assert _flash(html) == (
        "That bot token contains spaces or unusual characters. "
        "Refused, not saved: Bot Token.")
    assert "BAD token" not in html


async def test_typed_key_wins_over_a_ticked_remove_box(client):
    r = await _post(client, "/admin/radarr", {
        "radarr_url": "http://192.0.2.10:7878",
        "radarr_api_key": "NEW-radarr-key", "clear_radarr_api_key": "on"})
    assert r.status == 200
    assert client.store.settings.radarr_api_key == "NEW-radarr-key"
    assert _flash(await r.text()) == "Saved. Test passed."


def _url_then_paste_then_save(text: str, url: str | None, generate: str,
                              copy: str, paste: str, save: str) -> bool:
    """The URL before Generate (not checked when url is None), then Copy, then
    paste, and the first Save after Generate only after the paste."""
    g = text.find(generate)
    if g < 0 or (url is not None and not 0 <= text.find(url) < g):
        return False
    c = text.find(copy, g + len(generate))
    p = text.find(paste, c) if c >= 0 else -1
    s = text.find(save, g)
    return c >= 0 and p >= 0 and s > p


async def _seerr_page(client) -> str:
    client.store.settings.webhook_pending = True
    r = await client.get("/admin/seerr",
                         cookies={webui.SESSION_COOKIE: _SESSION,
                                  "usher_csrf": CSRF})
    return _text(await r.text())


def _readme_step1() -> str:
    readme = README.read_text(encoding="utf-8")
    step1 = readme[readme.index("1. In `/admin`, open the **Seerr** page"):]
    return step1[:step1.index("\n")]


async def test_seerr_page_webhook_steps_paste_into_seerr_before_save(client):
    page = await _seerr_page(client)
    start = page.index("The Seerr webhook is not set up yet.")
    banner = page[start:page.index("Seerr sends events to", start)]
    assert _url_then_paste_then_save(
        banner, "URL", "Generate", "Copy", "paste", "Save"), banner
    note = page[page.index("The saved secret is never shown again"):]
    note = note[:note.index("Test webhook")]
    assert _url_then_paste_then_save(
        note, None, "Generate", "Copy", "paste", "Save"), note
    step1 = _readme_step1()
    assert _url_then_paste_then_save(
        step1, "copy the webhook URL", "**Generate**", "**Copy**",
        "paste it into Seerr", "**Save**"), step1


async def test_seerr_page_and_readme_say_what_to_do_after_a_refused_save(
        client):
    line = ("If the page refuses the Save with an error line, paste the "
            "secret back in (or Generate a new one and paste that into Seerr "
            "too), fix what the error names and Save again.")
    assert line in await _seerr_page(client)
    assert line in _readme_step1()


async def test_arr_test_button_tests_the_typed_key_over_a_ticked_box(
        client, monkeypatch):
    pinged = []

    async def recording_ping(key, url, secret):
        pinged.append((key, url, secret))
        return True, "ok"

    monkeypatch.setattr(webui, "_ping_connection", recording_ping)
    r = await _post(client, "/admin/test/radarr", {
        "radarr_url": "http://192.0.2.10:7878",
        "radarr_api_key": "TYPED-radarr-key", "clear_radarr_api_key": "on"})
    assert (await r.json())["ok"] is True
    assert pinged == [("radarr", "http://192.0.2.10:7878",
                       "TYPED-radarr-key")]


async def test_posted_webhook_secret_is_saved_and_not_echoed(client):
    r = await _post(client, "/admin/seerr", {
        "seerr_url": "http://192.0.2.10:5056",
        "webhook_secret": "GENERATED-and-copied"})
    assert r.status == 200
    assert client.store.settings.webhook_secret == "GENERATED-and-copied"
    assert "GENERATED-and-copied" not in await r.text()
