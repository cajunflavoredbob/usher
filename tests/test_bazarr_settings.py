"""The Bazarr settings: round trip through settings.json, the secret key, the
save route and the app building a client only when URL and key are set."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import webui
from bazarr import BazarrClient
from bot import app as app_mod
from settings import Settings, SettingsStore

SECRET = b"0123456789abcdef0123456789abcdef"
_SESSION = webui._make_session_cookie(SECRET, "admin")
CSRF = webui.generate_csrf_token(SECRET, _SESSION.rsplit(".", 1)[-1])


def test_new_settings_have_the_agreed_defaults():
    s = Settings()
    assert s.bazarr_url == "" and s.bazarr_api_key == ""
    assert s.bazarr_fetch_subtitles is True
    assert s.bazarr_searches_per_pass == 20


def test_an_old_settings_file_loads_with_the_defaults():
    s = Settings.from_dict({"seerr_url": "http://seerr.test"})
    assert s.bazarr_fetch_subtitles is True
    assert s.bazarr_searches_per_pass == 20


def test_the_bazarr_settings_round_trip_through_settings_json(tmp_path):
    path = tmp_path / "settings.json"
    store = SettingsStore(path)
    s = store.settings
    s.bazarr_url, s.bazarr_api_key = "http://bazarr.test", "bk"
    s.bazarr_fetch_subtitles, s.bazarr_searches_per_pass = False, 7
    store.save()
    assert json.loads(path.read_text())["bazarr_searches_per_pass"] == 7
    loaded = SettingsStore(path).settings
    assert (loaded.bazarr_url, loaded.bazarr_api_key) == ("http://bazarr.test", "bk")
    assert loaded.bazarr_fetch_subtitles is False
    assert loaded.bazarr_searches_per_pass == 7


@pytest.mark.parametrize("bad", [0, -3, "x", None])
def test_a_bad_searches_value_falls_back_to_the_default(bad):
    assert Settings.from_dict(
        {"bazarr_searches_per_pass": bad}).bazarr_searches_per_pass == 20


# --- the app ------------------------------------------------------------------

def _app(settings):
    data = {k: None for k in ("seerr", "radarr", "sonarr", "bazarr", "sabnzbd",
                              "tautulli", "plex_server")}
    app = SimpleNamespace(bot_data=data)
    app.bot_data.update(admin_id=1,
                        settings_store=SimpleNamespace(settings=settings))
    return app


async def test_the_client_is_built_only_when_url_and_key_are_set():
    s = Settings(bazarr_url="http://bazarr.test", bazarr_api_key="bk")
    app = _app(s)
    app_mod._build_clients_from_settings(app)
    assert isinstance(app.bot_data["bazarr"], BazarrClient)
    await app.bot_data["bazarr"].close()
    s.bazarr_api_key = ""
    app_mod._build_clients_from_settings(app)
    assert app.bot_data["bazarr"] is None
    s.bazarr_url, s.bazarr_api_key = "", "bk"
    app_mod._build_clients_from_settings(app)
    assert app.bot_data["bazarr"] is None


def test_no_bazarr_settings_means_no_client():
    app = _app(Settings())
    app_mod._build_clients_from_settings(app)
    assert app.bot_data["bazarr"] is None


# --- the panel ------------------------------------------------------------------

@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.delenv("USHER_WEBHOOK_SECRET", raising=False)
    path = tmp_path / "settings.json"
    store = SettingsStore(path)
    store.settings.admin.username = "admin"
    store.settings.admin.password_hash = "x"
    store.settings.bazarr_url = "http://bazarr.test"
    store.settings.bazarr_api_key = "STORED-bazarr-key"
    store.save()
    app = web.Application()
    webui.attach_webui(app, settings_store=store, session_secret=SECRET,
                       data_dir=tmp_path, settings_path=path,
                       db_path=tmp_path / "m.sqlite", http_port=8765)
    async with TestClient(TestServer(app)) as c:
        c.store = store
        yield c


def _cookies():
    return {webui.SESSION_COOKIE: _SESSION, "usher_csrf": CSRF}


async def _save(c, **fields):
    return await c.post("/admin/bazarr", data={"csrf_token": CSRF, **fields},
                        cookies=_cookies())


async def test_the_page_never_renders_the_stored_key(client):
    r = await client.get("/admin/bazarr", cookies=_cookies())
    html = await r.text()
    assert r.status == 200
    assert "STORED-bazarr-key" not in html
    assert 'name="bazarr_fetch_subtitles"' in html
    assert 'name="bazarr_searches_per_pass"' in html
    assert 'data-test="bazarr"' in html


async def test_a_save_stores_all_the_fields(client):
    r = await _save(client, bazarr_url="http://bazarr.test:6767",
                    bazarr_api_key="NEW-KEY", bazarr_searches_per_pass="35")
    assert r.status == 200
    s = client.store.settings
    assert s.bazarr_url == "http://bazarr.test:6767"
    assert s.bazarr_api_key == "NEW-KEY"
    assert s.bazarr_searches_per_pass == 35
    # The unchecked box is off.
    assert s.bazarr_fetch_subtitles is False
    assert "NEW-KEY" not in await r.text()


async def test_a_checked_box_turns_the_fetch_on_and_a_blank_key_keeps_the_stored_one(client):
    client.store.settings.bazarr_fetch_subtitles = False
    r = await _save(client, bazarr_url="http://bazarr.test",
                    bazarr_api_key="", bazarr_fetch_subtitles="on",
                    bazarr_searches_per_pass="20")
    assert r.status == 200
    assert client.store.settings.bazarr_fetch_subtitles is True
    assert client.store.settings.bazarr_api_key == "STORED-bazarr-key"


@pytest.mark.parametrize("bad", ["0", "-1", "abc", "501", "1.5"])
async def test_a_bad_searches_value_is_refused(client, bad):
    r = await _save(client, bazarr_url="http://bazarr.test",
                    bazarr_searches_per_pass=bad)
    assert r.status == 400
    assert client.store.settings.bazarr_searches_per_pass == 20


async def test_a_bad_url_is_refused(client):
    r = await _save(client, bazarr_url="ftp://x", bazarr_searches_per_pass="20")
    assert r.status == 400
    assert client.store.settings.bazarr_url == "http://bazarr.test"


async def test_a_save_without_the_csrf_token_is_refused(client):
    r = await client.post("/admin/bazarr", data={"bazarr_url": "http://b.test"},
                          cookies=_cookies())
    assert r.status == 403
