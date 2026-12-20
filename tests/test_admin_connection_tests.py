"""Tests for the /admin/test/* connection-test endpoints in webui.py.

Exercises the real auth + CSRF path end to end (forged session + CSRF cookies)
and monkeypatches the outbound clients / httpx so no network is touched.
"""
from __future__ import annotations

import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import webui

SECRET = b"0123456789abcdef0123456789abcdef"
# Signed AND session-bound since 0.13.0. Pin one admin session cookie so its
# signature is stable, and bind the CSRF token to it.
_SESSION = webui._make_session_cookie(SECRET, "admin")
CSRF = webui.generate_csrf_token(SECRET, _SESSION.rsplit(".", 1)[-1])


# --- fakes ------------------------------------------------------------------

class _FakeResp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class _FakeHTTP:
    """Stand-in for httpx.AsyncClient as an async context manager."""

    def __init__(self, *, resp=None, exc=None):
        self._resp = resp
        self._exc = exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, **kw):
        if self._exc:
            raise self._exc
        return self._resp

    async def post(self, url, **kw):
        if self._exc:
            raise self._exc
        return self._resp


class _FakeArr:
    """Stand-in for a client with ping and close; _FakeBazarr builds on it."""

    def __init__(self, *a, version="9.9.9", exc=None, **kw):
        self._version = version
        self._exc = exc
        self.closed = False

    async def ping(self):
        if self._exc:
            raise self._exc
        return self._version

    async def close(self):
        self.closed = True


def _patch_httpx(monkeypatch, *, resp=None, exc=None):
    monkeypatch.setattr(webui.httpx, "AsyncClient",
                        lambda *a, **k: _FakeHTTP(resp=resp, exc=exc))


# --- app / client fixture ---------------------------------------------------

@pytest.fixture
async def client(tmp_path, monkeypatch):
    # Seed a settings store with an admin set (so auth_middleware lets us in)
    # and a known webhook secret.
    monkeypatch.delenv("USHER_WEBHOOK_SECRET", raising=False)
    settings_path = tmp_path / "settings.json"
    store = webui.SettingsStore(settings_path)
    store.settings.admin.username = "admin"
    store.settings.admin.password_hash = "x"  # is_set() only checks truthiness
    store.settings.webhook_secret = "saved-secret"
    store.save()

    app = web.Application()
    webui.attach_webui(
        app,
        settings_store=store,
        session_secret=SECRET,
        data_dir=tmp_path,
        settings_path=settings_path,
        db_path=tmp_path / "mappings.sqlite",
    )

    async with TestClient(TestServer(app)) as c:
        c.store = store  # type: ignore[attr-defined]
        yield c


def _auth_cookies():
    return {
        webui.SESSION_COOKIE: _SESSION,
        "usher_csrf": CSRF,
    }


async def _post(c, which, fields):
    data = dict(fields)
    data["csrf_token"] = CSRF
    return await c.post(f"/admin/test/{which}", data=data, cookies=_auth_cookies())


async def _body(resp):
    return json.loads(await resp.text())


# --- auth / csrf ------------------------------------------------------------

async def test_requires_login(client):
    # No session cookie -> middleware redirects to login (302).
    r = await client.post("/admin/test/seerr", data={"csrf_token": CSRF},
                          cookies={"usher_csrf": CSRF}, allow_redirects=False)
    assert r.status == 302


async def test_rejects_bad_csrf(client):
    r = await client.post("/admin/test/seerr",
                          data={"csrf_token": "wrong", "seerr_url": "http://x",
                                "seerr_api_key": "k"},
                          cookies=_auth_cookies())
    assert r.status == 403
    assert (await _body(r))["ok"] is False


# --- telegram ---------------------------------------------------------------

async def test_telegram_pass(client, monkeypatch):
    _patch_httpx(monkeypatch,
                 resp=_FakeResp(200, {"ok": True, "result": {"username": "mybot"}}))
    r = await _post(client, "telegram", {"telegram_bot_token": "123:abc"})
    body = await _body(r)
    assert body["ok"] is True
    assert "mybot" in body["detail"]


async def test_telegram_fail_bad_token(client, monkeypatch):
    _patch_httpx(monkeypatch,
                 resp=_FakeResp(401, {"ok": False, "description": "Unauthorized"}))
    r = await _post(client, "telegram", {"telegram_bot_token": "bad"})
    body = await _body(r)
    assert body["ok"] is False
    assert "Unauthorized" in body["detail"]


async def test_telegram_no_token(client):
    r = await _post(client, "telegram", {"telegram_bot_token": "  "})
    body = await _body(r)
    assert body["ok"] is False
    assert "No bot token" in body["detail"]


# --- seerr ------------------------------------------------------------------

async def test_seerr_pass(client, monkeypatch):
    monkeypatch.setattr(webui, "SeerrClient",
                        lambda *a, **k: _FakeArr(version="1.2.3"))
    r = await _post(client, "seerr",
                    {"seerr_url": "http://seerr", "seerr_api_key": "k"})
    body = await _body(r)
    assert body["ok"] is True
    assert "1.2.3" in body["detail"]


async def test_seerr_fail(client, monkeypatch):
    monkeypatch.setattr(webui, "SeerrClient",
                        lambda *a, **k: _FakeArr(exc=RuntimeError("boom")))
    r = await _post(client, "seerr",
                    {"seerr_url": "http://seerr", "seerr_api_key": "k"})
    assert (await _body(r))["ok"] is False


async def test_seerr_missing_fields(client):
    r = await _post(client, "seerr", {"seerr_url": "", "seerr_api_key": ""})
    body = await _body(r)
    assert body["ok"] is False
    assert "required" in body["detail"].lower()


# --- radarr and sonarr -----------------------------------------------------

@pytest.mark.parametrize("which,cls,label", [
    ("radarr", "RadarrClient", "Radarr"), ("sonarr", "SonarrClient", "Sonarr")])
async def test_arr_pass(client, monkeypatch, which, cls, label):
    monkeypatch.setattr(webui, cls, lambda *a, **k: _FakeArr(version="5.0"))
    r = await _post(client, which, {f"{which}_url": "http://r",
                                    f"{which}_api_key": "k"})
    body = await _body(r)
    assert body["ok"] is True
    assert f"{label} v5.0" in body["detail"]


@pytest.mark.parametrize("which,cls", [
    ("radarr", "RadarrClient"), ("sonarr", "SonarrClient")])
async def test_arr_fail(client, monkeypatch, which, cls):
    monkeypatch.setattr(webui, cls,
                        lambda *a, **k: _FakeArr(exc=RuntimeError("down")))
    r = await _post(client, which, {f"{which}_url": "http://r",
                                    f"{which}_api_key": "k"})
    assert (await _body(r))["ok"] is False


async def test_a_failing_sonarr_does_not_hide_a_working_radarr(client, monkeypatch):
    monkeypatch.setattr(webui, "RadarrClient",
                        lambda *a, **k: _FakeArr(version="5.0"))
    monkeypatch.setattr(webui, "SonarrClient",
                        lambda *a, **k: _FakeArr(exc=RuntimeError("down")))
    fields = {"radarr_url": "http://r", "radarr_api_key": "rk",
              "sonarr_url": "http://s", "sonarr_api_key": "sk"}
    assert (await _body(await _post(client, "radarr", fields)))["ok"] is True
    assert (await _body(await _post(client, "sonarr", fields)))["ok"] is False


@pytest.mark.parametrize("which,label", [("radarr", "Radarr"),
                                         ("sonarr", "Sonarr")])
async def test_arr_missing_fields(client, which, label):
    r = await _post(client, which, {f"{which}_url": "", f"{which}_api_key": ""})
    body = await _body(r)
    assert body["ok"] is False
    assert f"{label} URL and API key are required." in body["detail"]
    r = await _post(client, which,
                    {f"{which}_url": "http://r", f"{which}_api_key": ""})
    assert (await _body(r))["ok"] is False


async def test_the_combined_autofix_test_route_is_gone(client):
    r = await _post(client, "autofix", {"radarr_url": "http://r"})
    assert r.status == 404


# --- webhook ----------------------------------------------------------------

async def test_webhook_pass(client, monkeypatch):
    _patch_httpx(monkeypatch, resp=_FakeResp(200))
    r = await _post(client, "webhook", {})
    body = await _body(r)
    assert body["ok"] is True


async def test_webhook_401(client, monkeypatch):
    _patch_httpx(monkeypatch, resp=_FakeResp(401))
    r = await _post(client, "webhook", {})
    body = await _body(r)
    assert body["ok"] is False
    assert "401" in body["detail"]


async def test_webhook_no_saved_secret(client, monkeypatch):
    client.store.settings.webhook_secret = ""
    r = await _post(client, "webhook", {})
    body = await _body(r)
    assert body["ok"] is False
    assert "No saved secret" in body["detail"]


# --- bazarr -----------------------------------------------------------------

class _FakeBazarr(_FakeArr):
    """Bazarr stand-in: ping plus the reads the warnings come from."""

    def __init__(self, version="1.6.2", exc=None):
        super().__init__(version=version, exc=exc)

    async def get_health(self):
        return []

    async def get_language_profiles(self):
        return [{"profileId": 1}]

    async def get_providers(self):
        return [{"name": "p", "status": "Good", "retry": "-"}]

    async def count_titles_without_profile(self, kind):
        return (0, 1)

    async def get_plex_refresh(self):
        return {"use_plex": True, "update_movies": True,
                "update_series": True}


BAZARR_FIELDS = {"bazarr_url": "http://bazarr.test",
                 "bazarr_api_key": "bk"}


async def test_bazarr_pass_with_the_version_when_nothing_is_missing(client, monkeypatch):
    monkeypatch.setattr(webui, "BazarrClient", lambda *a, **k: _FakeBazarr())
    body = await _body(await _post(client, "bazarr", BAZARR_FIELDS))
    assert body["ok"] is True
    assert body["detail"] == "Connected (Bazarr v1.6.2)"


async def test_bazarr_pass_with_warnings_when_it_is_half_set_up(client, monkeypatch):
    class Half(_FakeBazarr):
        async def get_language_profiles(self):
            return []

        async def count_titles_without_profile(self, kind):
            return (2, 4)

    monkeypatch.setattr(webui, "BazarrClient", lambda *a, **k: Half())
    body = await _body(await _post(client, "bazarr", BAZARR_FIELDS))
    assert body["ok"] is True
    assert body["detail"].startswith("Connected (Bazarr v1.6.2). Warnings: ")
    assert "no language profiles" in body["detail"]
    assert "No language profile on 2 of 4 shows." in body["detail"]


async def test_bazarr_fails_when_unreachable_and_says_so(client, monkeypatch):
    from http_util import TransientAPIError
    monkeypatch.setattr(webui, "BazarrClient", lambda *a, **k: _FakeBazarr(
        exc=TransientAPIError("down", service="Bazarr")))
    body = await _body(await _post(client, "bazarr", BAZARR_FIELDS))
    assert body["ok"] is False
    assert "Bazarr isn't responding" in body["detail"]


async def test_bazarr_fails_when_the_key_is_rejected_and_says_so(client, monkeypatch):
    from http_util import PermanentAPIError
    monkeypatch.setattr(webui, "BazarrClient", lambda *a, **k: _FakeBazarr(
        exc=PermanentAPIError("HTTP 401", status_code=401, service="Bazarr")))
    body = await _body(await _post(client, "bazarr", BAZARR_FIELDS))
    assert body["ok"] is False
    assert "rejected the API key" in body["detail"]


async def test_bazarr_missing_fields(client):
    body = await _body(await _post(client, "bazarr", {"bazarr_url": "",
                                                      "bazarr_api_key": ""}))
    assert body["ok"] is False
    assert "Bazarr URL and API key are required." in body["detail"]


async def test_bazarr_test_refuses_the_stored_key_for_a_new_url(client, monkeypatch):
    s = client.store.settings
    s.bazarr_url, s.bazarr_api_key = "http://bazarr.test", "STORED"
    called = []
    monkeypatch.setattr(webui, "BazarrClient",
                        lambda *a, **k: called.append(1) or _FakeBazarr())
    body = await _body(await _post(client, "bazarr", {
        "bazarr_url": "http://elsewhere.test", "bazarr_api_key": ""}))
    assert body["ok"] is False
    assert "key" in body["detail"].lower() and not called


async def test_bazarr_test_rejects_a_missing_csrf_token(client):
    r = await client.post("/admin/test/bazarr", data=dict(BAZARR_FIELDS),
                          cookies=_auth_cookies())
    assert r.status == 403


async def test_a_bazarr_test_is_remembered_against_the_saved_settings(client, monkeypatch):
    s = client.store.settings
    s.bazarr_url, s.bazarr_api_key = "http://bazarr.test", "bk"
    monkeypatch.setattr(webui, "BazarrClient", lambda *a, **k: _FakeBazarr())
    await _post(client, "bazarr", BAZARR_FIELDS)
    assert s.test_results["bazarr"]["ok"] is True


async def test_a_slow_warnings_read_still_passes_with_a_note(client, monkeypatch):
    import asyncio
    monkeypatch.setattr(webui, "PING_DEADLINE_S", 0.3)
    monkeypatch.setattr(webui, "BAZARR_WARNINGS_DEADLINE_S", 0.1)

    class Slow(_FakeBazarr):
        async def get_health(self):
            await asyncio.sleep(5)
            return []

    monkeypatch.setattr(webui, "BazarrClient", lambda *a, **k: Slow())
    body = await _body(await _post(client, "bazarr", BAZARR_FIELDS))
    assert body["ok"] is True
    assert body["detail"].startswith("Connected (Bazarr v1.6.2)")
    assert "Could not read Bazarr's health in time." in body["detail"]
    assert "Could not read all of" not in body["detail"]


async def test_a_slow_movies_read_adds_its_own_note_and_the_other_reads_still_show(client, monkeypatch):
    import asyncio
    monkeypatch.setattr(webui, "BAZARR_WARNINGS_DEADLINE_S", 0.1)

    class SlowMovies(_FakeBazarr):
        async def count_titles_without_profile(self, kind):
            if kind == "movies":
                await asyncio.sleep(5)
            return (2, 9)

        async def get_providers(self):
            return []

    monkeypatch.setattr(webui, "BazarrClient", lambda *a, **k: SlowMovies())
    body = await _body(await _post(client, "bazarr", BAZARR_FIELDS))
    assert body["ok"] is True
    assert "Could not read Bazarr's movies list in time." in body["detail"]
    assert "No language profile on 2 of 9 shows." in body["detail"]
    assert "No subtitle providers are on in Bazarr." in body["detail"]


async def test_the_warnings_step_may_run_past_the_ping_deadline_without_failing_the_test(client, monkeypatch):
    import asyncio
    monkeypatch.setattr(webui, "PING_DEADLINE_S", 0.2)
    monkeypatch.setattr(webui, "BAZARR_WARNINGS_DEADLINE_S", 0.3)
    monkeypatch.setattr(webui, "BAZARR_WARNINGS_BACKSTOP_S", 0.3)

    async def late(client_, languages, deadline):
        await asyncio.sleep(0.55)
        return ["Late but there."]

    monkeypatch.setattr(webui, "bazarr_warnings", late)
    monkeypatch.setattr(webui, "BazarrClient", lambda *a, **k: _FakeBazarr())
    body = await _body(await _post(client, "bazarr", BAZARR_FIELDS))
    assert body["ok"] is True
    assert "Late but there." in body["detail"]


async def test_the_whole_warnings_step_has_a_backstop_past_the_per_read_wait(client, monkeypatch):
    import asyncio
    monkeypatch.setattr(webui, "BAZARR_WARNINGS_DEADLINE_S", 0.1)
    monkeypatch.setattr(webui, "BAZARR_WARNINGS_BACKSTOP_S", 0.1)

    async def stuck(client_, languages, deadline):
        await asyncio.sleep(5)

    monkeypatch.setattr(webui, "bazarr_warnings", stuck)
    monkeypatch.setattr(webui, "BazarrClient", lambda *a, **k: _FakeBazarr())
    body = await _body(await _post(client, "bazarr", BAZARR_FIELDS))
    assert body["ok"] is True
    assert "Could not read all of Bazarr's details in time." in body["detail"]


async def test_a_slow_user_store_read_costs_only_the_warnings_not_the_test(client, monkeypatch):
    import asyncio
    monkeypatch.setattr(webui, "PING_DEADLINE_S", 0.2)
    monkeypatch.setattr(webui, "BAZARR_WARNINGS_DEADLINE_S", 0.1)
    monkeypatch.setattr(webui, "BAZARR_WARNINGS_BACKSTOP_S", 0.1)

    async def slow_store():
        await asyncio.sleep(5)
        return []

    monkeypatch.setattr(webui, "_chosen_languages", slow_store)
    monkeypatch.setattr(webui, "BazarrClient", lambda *a, **k: _FakeBazarr())
    body = await _body(await _post(client, "bazarr", BAZARR_FIELDS))
    assert body["ok"] is True
    assert "Could not read all of Bazarr's details in time." in body["detail"]


@pytest.mark.parametrize("which,cls", [
    ("radarr", "RadarrClient"), ("sonarr", "SonarrClient"),
    ("bazarr", "BazarrClient")])
async def test_a_test_honours_remove_the_saved_key(client, monkeypatch, which, cls):
    s = client.store.settings
    setattr(s, f"{which}_url", "http://svc.test")
    setattr(s, f"{which}_api_key", "STORED")
    built = []
    monkeypatch.setattr(webui, cls,
                        lambda *a, **k: built.append(1) or _FakeArr())
    body = await _body(await _post(client, which, {
        f"{which}_url": "http://svc.test", f"{which}_api_key": "",
        f"clear_{which}_api_key": "1"}))
    assert body["ok"] is False
    assert "required" in body["detail"] and not built
