"""The Plex server connection: settings round trip, the bot building and
dropping its client on start and settings reload, and the panel's save and
Test."""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import webui
from bot import app as app_mod
from http_util import PermanentAPIError, TransientAPIError
from plex_server import PlexServerClient
from settings import Settings

URL = "http://192.0.2.10:32400"


def test_settings_default_empty_and_round_trip():
    s = Settings()
    assert s.plex_server_url == "" and s.plex_server_token == ""
    s.plex_server_url = URL
    s.plex_server_token = "tok"
    s2 = Settings.from_dict(s.to_dict())
    assert (s2.plex_server_url, s2.plex_server_token) == (URL, "tok")


async def test_rebuild_makes_client_when_both_set_and_drops_it_when_cleared():
    s = Settings(plex_server_url=URL, plex_server_token="tok")
    data = {k: None for k in ("seerr", "radarr", "sonarr", "sabnzbd",
                              "tautulli", "plex_server")}
    app = SimpleNamespace(bot_data=data)
    app.bot_data.update(admin_id=1, settings_store=SimpleNamespace(settings=s))
    app_mod._build_clients_from_settings(app)
    assert isinstance(app.bot_data["plex_server"], PlexServerClient)
    await app.bot_data["plex_server"].close()
    s.plex_server_token = ""
    app_mod._build_clients_from_settings(app)
    assert app.bot_data["plex_server"] is None


def test_no_plex_fields_means_no_client():
    data = {k: None for k in ("seerr", "radarr", "sonarr", "sabnzbd",
                              "tautulli", "plex_server")}
    app = SimpleNamespace(bot_data=data)
    app.bot_data.update(admin_id=1,
                        settings_store=SimpleNamespace(settings=Settings()))
    app_mod._build_clients_from_settings(app)
    assert app.bot_data["plex_server"] is None


# --- the panel ----------------------------------------------------------------

SECRET = b"0123456789abcdef0123456789abcdef"
_SESSION = webui._make_session_cookie(SECRET, "admin")
CSRF = webui.generate_csrf_token(SECRET, _SESSION.rsplit(".", 1)[-1])


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.delenv("USHER_WEBHOOK_SECRET", raising=False)
    path = tmp_path / "settings.json"
    store = webui.SettingsStore(path)
    store.settings.admin.username = "admin"
    store.settings.admin.password_hash = "x"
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


async def test_save_stores_address_and_token(client):
    r = await _post(client, "/admin/plex",
                    {"plex_server_url": URL + "/", "plex_server_token": "tok"})
    assert r.status == 200
    st = client.store.settings
    assert st.plex_server_url == URL + "/"
    assert st.plex_server_token == "tok"


async def test_save_refuses_a_bad_address(client):
    r = await _post(client, "/admin/plex",
                    {"plex_server_url": "ftp://nope", "plex_server_token": "t"})
    assert r.status == 400
    assert client.store.settings.plex_server_url == ""


async def test_panel_has_a_plex_page_with_a_test_button(client):
    html = await (await client.get("/admin/plex", cookies={
        webui.SESSION_COOKIE: _SESSION, "usher_csrf": CSRF})).text()
    assert 'data-test="plex"' in html
    assert 'name="plex_server_token"' in html


class _Server:
    libs = [{"key": "1", "title": "Movies"}, {"key": "2", "title": "TV"}]
    exc = None

    def __init__(self, url, token, *a, **k):
        _Server.seen = (url, token)

    async def get_server_name(self, retries=3):
        if _Server.exc:
            raise _Server.exc
        return "Home Plex"

    async def get_libraries(self, retries=3):
        return _Server.libs

    async def close(self):
        pass


async def _test(client, monkeypatch, exc=None, **fields):
    import plex_server
    monkeypatch.setattr(plex_server, "PlexServerClient", _Server)
    _Server.exc = exc
    r = await _post(client, "/admin/test/plex", fields)
    return json.loads(await r.text())


async def test_test_reports_server_name_and_libraries(client, monkeypatch):
    body = await _test(client, monkeypatch, plex_server_url=URL,
                       plex_server_token="typed")
    assert body["ok"] is True
    assert "Home Plex" in body["detail"]
    assert "Movies" in body["detail"] and "TV" in body["detail"]
    assert _Server.seen == (URL, "typed")


async def test_test_with_blank_token_uses_the_stored_one(client, monkeypatch):
    client.store.settings.plex_server_url = URL
    client.store.settings.plex_server_token = "STORED"
    body = await _test(client, monkeypatch, plex_server_url=URL,
                       plex_server_token="")
    assert body["ok"] is True
    assert _Server.seen == (URL, "STORED")


async def test_test_refuses_stored_token_for_a_changed_address(
        client, monkeypatch):
    client.store.settings.plex_server_url = URL
    client.store.settings.plex_server_token = "STORED"
    _Server.seen = None
    body = await _test(client, monkeypatch,
                       plex_server_url="http://198.51.100.7:32400",
                       plex_server_token="")
    assert body["ok"] is False
    assert "type the key again" in body["detail"].lower()
    assert _Server.seen is None


async def test_test_says_the_token_was_rejected(client, monkeypatch):
    body = await _test(
        client, monkeypatch,
        exc=PermanentAPIError("HTTP 401", status_code=401, service="Plex"),
        plex_server_url=URL, plex_server_token="bad")
    assert body["ok"] is False
    assert "rejected the token" in body["detail"]


async def test_test_says_the_server_is_unreachable(client, monkeypatch):
    for exc in (TransientAPIError("down", service="Plex"),
                httpx.ConnectError("refused")):
        body = await _test(client, monkeypatch, exc=exc,
                           plex_server_url=URL, plex_server_token="t")
        assert body["ok"] is False
        assert "Could not reach the Plex server" in body["detail"]


async def test_test_tells_a_wrong_address_from_an_unreachable_one(
        client, monkeypatch):
    body = await _test(
        client, monkeypatch,
        exc=PermanentAPIError("x", status_code=404, service="Plex"),
        plex_server_url=URL, plex_server_token="t")
    assert "answered, but not at that address" in body["detail"]
    body = await _test(
        client, monkeypatch,
        exc=TransientAPIError("bad gateway", status_code=502, service="Plex"),
        plex_server_url=URL, plex_server_token="t")
    assert "Could not reach" not in body["detail"]


async def test_test_needs_both_fields(client, monkeypatch):
    body = await _test(client, monkeypatch, plex_server_url=URL,
                       plex_server_token="")
    assert body["ok"] is False
    assert "required" in body["detail"].lower()
