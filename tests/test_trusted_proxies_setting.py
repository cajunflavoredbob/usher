"""The Trusted Proxies setting (#147): seeded from TRUSTED_PROXIES once, then
owned by the panel's Password page, applied at once without a restart."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import auth_util
import webui
from settings import Settings, SettingsStore

SECRET = b"0123456789abcdef0123456789abcdef"
_SESSION = webui._make_session_cookie(SECRET, "admin")
CSRF = webui.generate_csrf_token(SECRET, _SESSION.rsplit(".", 1)[-1])
COOKIES = {webui.SESSION_COOKIE: _SESSION, "usher_csrf": CSRF}


@pytest.fixture(autouse=True)
def _quiet_env(monkeypatch):
    for var in ("USHER_WEBHOOK_SECRET", "TELEGRAM_BOT_TOKEN",
                "ADMIN_TELEGRAM_ID", "TRUSTED_PROXIES"):
        monkeypatch.delenv(var, raising=False)


# --- seeding -------------------------------------------------------------

def test_fresh_install_without_the_variable_starts_blank(tmp_path: Path):
    store = SettingsStore(tmp_path / "settings.json")
    assert store.settings.trusted_proxies == ""
    assert json.loads((tmp_path / "settings.json").read_text())[
        "trusted_proxies"] == ""


def test_fresh_install_seeds_the_setting_from_the_variable(tmp_path, monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXIES", "192.0.2.10, 198.51.100.0/24")
    store = SettingsStore(tmp_path / "settings.json")
    assert store.settings.trusted_proxies == "192.0.2.10, 198.51.100.0/24"


def test_older_settings_file_without_the_key_is_filled_once_and_saved(
        tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"webhook_secret": "w", "telegram_bot_token": "t"}))
    monkeypatch.setenv("TRUSTED_PROXIES", "192.0.2.10")
    assert SettingsStore(path).settings.trusted_proxies == "192.0.2.10"
    assert json.loads(path.read_text())["trusted_proxies"] == "192.0.2.10"
    # The value is saved, so a later change of the variable is ignored.
    monkeypatch.setenv("TRUSTED_PROXIES", "198.51.100.7")
    assert SettingsStore(path).settings.trusted_proxies == "192.0.2.10"


def test_older_settings_file_without_the_key_and_no_variable_gets_blank(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"webhook_secret": "w"}))
    assert SettingsStore(path).settings.trusted_proxies == ""
    assert json.loads(path.read_text())["trusted_proxies"] == ""


def test_saved_value_wins_over_the_variable(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"webhook_secret": "w",
                                "trusted_proxies": "203.0.113.0/24"}))
    monkeypatch.setenv("TRUSTED_PROXIES", "192.0.2.10")
    assert SettingsStore(path).settings.trusted_proxies == "203.0.113.0/24"


def test_saved_blank_stays_blank_when_the_variable_is_set(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"webhook_secret": "w", "trusted_proxies": ""}))
    monkeypatch.setenv("TRUSTED_PROXIES", "192.0.2.10")
    assert SettingsStore(path).settings.trusted_proxies == ""


def test_invalid_entries_in_the_variable_are_logged_and_not_stored(
        tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("TRUSTED_PROXIES", "192.0.2.10, bogus, 198.51.100.0/24")
    with caplog.at_level(logging.WARNING, logger="usher.settings"):
        store = SettingsStore(tmp_path / "settings.json")
    assert store.settings.trusted_proxies == "192.0.2.10, 198.51.100.0/24"
    assert any("'bogus'" in r.getMessage() for r in caplog.records)


def test_setting_round_trips_through_to_dict():
    s = Settings(trusted_proxies="192.0.2.10")
    assert Settings.from_dict(s.to_dict()).trusted_proxies == "192.0.2.10"


def test_parse_trusted_proxies_skips_and_logs_invalid_entries(caplog):
    with caplog.at_level(logging.WARNING, logger="usher.auth"):
        nets = auth_util.parse_trusted_proxies("192.0.2.1, nope")
    assert [str(n) for n in nets] == ["192.0.2.1/32"]
    assert any("'nope'" in r.getMessage() and "Trusted Proxies" in r.getMessage()
               for r in caplog.records)


def test_a_settings_file_with_an_invalid_entry_logs_it_at_build_and_keeps_valid_ones(
        tmp_path, caplog):
    from unittest.mock import MagicMock
    import bot.app as app_mod

    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"webhook_secret": "w",
                                "trusted_proxies": "192.0.2.10, bogus"}))
    store = SettingsStore(path)
    store.settings.telegram_bot_token = "123:abc"
    store.settings.admin_telegram_id = 1
    with caplog.at_level(logging.WARNING, logger="usher.auth"):
        app = app_mod._build_app(store, b"secret", MagicMock(), MagicMock(),
                                 Path("."), path, ":memory:", 8080, "127.0.0.1")
    assert any("'bogus'" in r.getMessage() for r in caplog.records)
    assert [str(n) for n in app.bot_data["trusted_proxies"]] == ["192.0.2.10/32"]


def test_build_app_gives_the_bot_the_saved_setting(monkeypatch):
    from unittest.mock import MagicMock
    import bot.app as app_mod

    monkeypatch.setattr(app_mod, "_build_clients_from_settings", lambda app: None)
    settings = MagicMock()
    settings.settings.telegram_bot_token = "123:abc"
    settings.settings.admin_telegram_id = 1
    settings.settings.trusted_proxies = "192.0.2.10, 198.51.100.0/24"
    app = app_mod._build_app(settings, b"secret", MagicMock(), MagicMock(),
                             Path("."), Path("settings.json"), ":memory:",
                             8080, "127.0.0.1")
    assert [str(n) for n in app.bot_data["trusted_proxies"]] == [
        "192.0.2.10/32", "198.51.100.0/24"]


# --- the panel -----------------------------------------------------------

@pytest.fixture
async def panel(tmp_path):
    settings_path = tmp_path / "settings.json"
    store = SettingsStore(settings_path)
    store.settings.admin.username = "admin"
    store.settings.admin.password_hash = "x"
    store.save()
    shared = []  # stands in for bot_data["trusted_proxies"]
    app = web.Application()
    webui.attach_webui(
        app, settings_store=store, session_secret=SECRET, data_dir=tmp_path,
        settings_path=settings_path, db_path=tmp_path / "mappings.sqlite",
        trusted_proxies=shared)
    async with TestClient(TestServer(app)) as client:
        yield SimpleNamespace(client=client, store=store, app=app,
                              shared=shared, path=settings_path)


async def _save(panel, value, **extra):
    return await panel.client.post(
        "/admin/trusted-proxies",
        data={"csrf_token": CSRF, "trusted_proxies": value, **extra},
        cookies=COOKIES)


async def test_the_password_page_shows_the_field_and_its_help(panel):
    r = await panel.client.get("/admin/password", cookies=COOKIES)
    html = await r.text()
    assert 'name="trusted_proxies"' in html
    assert "behind a TLS reverse proxy" in html
    assert "Blank means forwarded headers are ignored" in html


async def test_a_valid_save_is_stored_and_applied_at_once(panel):
    r = await _save(panel, " 192.0.2.10 ,198.51.100.0/24, ")
    assert r.status == 200
    assert "Saved." in await r.text()
    assert panel.store.settings.trusted_proxies == "192.0.2.10, 198.51.100.0/24"
    assert json.loads(panel.path.read_text())["trusted_proxies"] == (
        "192.0.2.10, 198.51.100.0/24")
    # The list the request checks and the bot share was updated in place.
    assert panel.app["trusted_proxies"] is panel.shared
    assert [str(n) for n in panel.shared] == ["192.0.2.10/32", "198.51.100.0/24"]
    req = SimpleNamespace(remote="192.0.2.10", scheme="http", app=panel.app,
                          headers={"X-Forwarded-For": "203.0.113.9"})
    assert auth_util.client_ip(req) == "203.0.113.9"


async def test_the_session_keeps_working_after_a_save(panel):
    await _save(panel, "192.0.2.10")
    r = await panel.client.get("/admin/password", cookies=COOKIES,
                               allow_redirects=False)
    assert r.status == 200


async def test_a_blank_save_is_valid_and_clears_the_list(panel):
    await _save(panel, "192.0.2.10")
    r = await _save(panel, "")
    assert r.status == 200
    assert panel.store.settings.trusted_proxies == ""
    assert panel.shared == []


async def test_an_invalid_save_names_the_entries_saves_nothing_and_keeps_the_text(panel):
    await _save(panel, "192.0.2.10")
    r = await _save(panel, "198.51.100.0/24, bogus, 300.1.1.1")
    html = await r.text()
    assert r.status == 400
    assert "Not a valid IP or CIDR: bogus, 300.1.1.1." in html
    assert 'value="198.51.100.0/24, bogus, 300.1.1.1"' in html
    assert panel.store.settings.trusted_proxies == "192.0.2.10"
    assert json.loads(panel.path.read_text())["trusted_proxies"] == "192.0.2.10"
    assert [str(n) for n in panel.shared] == ["192.0.2.10/32"]


async def test_the_typed_text_is_escaped_in_the_error_page(panel):
    r = await _save(panel, '"><script>alert(1)</script>')
    html = await r.text()
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


async def test_a_save_without_the_csrf_token_is_refused(panel):
    r = await panel.client.post(
        "/admin/trusted-proxies", data={"trusted_proxies": "192.0.2.10"},
        cookies=COOKIES)
    assert r.status == 403
    assert panel.store.settings.trusted_proxies == ""


async def test_a_save_without_signing_in_goes_to_the_login_page(panel):
    r = await panel.client.post(
        "/admin/trusted-proxies",
        data={"csrf_token": CSRF, "trusted_proxies": "192.0.2.10"},
        allow_redirects=False)
    assert r.status == 302
    assert "/admin/login" in r.headers["Location"]
    assert panel.store.settings.trusted_proxies == ""


async def test_a_failed_write_still_leaves_the_live_list_matching_the_setting(
        panel, monkeypatch):
    def boom(self, *a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(SettingsStore, "_write_unlocked", boom)
    await _save(panel, "192.0.2.10")
    assert panel.store.settings.trusted_proxies == "192.0.2.10"
    assert panel.shared == list(auth_util.parse_trusted_proxies(
        panel.store.settings.trusted_proxies))
