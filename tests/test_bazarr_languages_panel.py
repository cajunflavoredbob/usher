"""The Bazarr page's Subtitle languages section: it lists the languages Bazarr
has enabled, enables one more or disables one no User chose, and leaves the
rest of the page alone. Bazarr is a stateful mock of its two language routes,
behind a real BazarrClient."""
from __future__ import annotations

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import webui
from bazarr import BazarrClient
from bot.subtitles import _enabled_languages
from settings import SettingsStore

SECRET = b"0123456789abcdef0123456789abcdef"
_SESSION = webui._make_session_cookie(SECRET, "admin")
CSRF = webui.generate_csrf_token(SECRET, _SESSION.rsplit(".", 1)[-1])
BASE = "http://bazarr.test"


class FakeBazarr:
    """Bazarr's languages and its settings save, as read from its source: the
    save switches off every language, then on the `languages-enabled` ones."""

    def __init__(self, enabled=("en",)):
        self.languages = {"en": "English", "fr": "French", "de": "German",
                          "es": "Spanish"}
        self.enabled = set(enabled)
        self.requests = []
        self.down = False
        self.refuse = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("down", request=request)
        if request.url.path == "/api/system/languages":
            return httpx.Response(200, json=[
                {"name": n, "code2": c, "code3": c + "x",
                 "enabled": c in self.enabled}
                for c, n in self.languages.items()])
        if request.url.path == "/api/system/settings":
            if self.refuse:
                return httpx.Response(406, text="refused")
            pairs = httpx.QueryParams(request.content.decode())
            sent = pairs.get_list("languages-enabled")
            if sent:
                self.enabled = set(sent)
            return httpx.Response(204)
        return httpx.Response(404)

    def posts(self):
        return [r for r in self.requests if r.method == "POST"]

    def client(self) -> BazarrClient:
        c = BazarrClient(BASE, "k")
        c._client = httpx.AsyncClient(
            base_url=f"{BASE}/api", headers=c._client.headers,
            transport=httpx.MockTransport(self.handler))
        return c


class FakeUsers:
    def __init__(self, chosen=()):
        self.chosen = list(chosen)
        self.fail = False

    async def list_chosen_subtitle_languages(self):
        if self.fail:
            raise RuntimeError("db")
        return self.chosen


@pytest.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.delenv("USHER_WEBHOOK_SECRET", raising=False)
    path = tmp_path / "settings.json"
    store = SettingsStore(path)
    store.settings.admin.username = "admin"
    store.settings.admin.password_hash = "x"
    store.settings.bazarr_url = BASE
    store.settings.bazarr_api_key = "k"
    store.save()
    bazarr = FakeBazarr()
    users = FakeUsers()
    monkeypatch.setattr(webui, "_bazarr_client", lambda s: bazarr.client())
    app = web.Application()
    webui.attach_webui(app, settings_store=store, session_secret=SECRET,
                       data_dir=tmp_path, settings_path=path,
                       db_path=tmp_path / "m.sqlite", http_port=8765)
    monkeypatch.setattr(webui, "_warning_user_store", users)
    async with TestClient(TestServer(app)) as c:
        c.store, c.bazarr, c.users = store, bazarr, users
        yield c


def _cookies():
    return {webui.SESSION_COOKIE: _SESSION, "usher_csrf": CSRF}


async def _change(c, action, code, csrf=CSRF):
    return await c.post("/admin/bazarr/languages", cookies=_cookies(),
                        data={"csrf_token": csrf, "action": action,
                              "code": code})


async def test_the_page_lists_the_enabled_languages_and_offers_the_rest(env):
    env.bazarr.enabled = {"en", "fr"}
    html = await (await env.get("/admin/bazarr", cookies=_cookies())).text()
    assert "Subtitle languages" in html
    listing = html.split('class="lang-list"')[1].split("</ul>")[0]
    assert "English" in listing and "French" in listing
    assert "German" not in listing
    select = html.split('name="code" aria-label')[1].split("</select>")[0]
    assert 'value="de"' in select and 'value="es"' in select
    assert 'value="en"' not in select


async def test_adding_a_language_sends_the_whole_list_and_nothing_else(env):
    r = await _change(env, "add", "fr")
    assert r.status == 200
    assert "Enabled French." in await r.text()
    assert env.bazarr.enabled == {"en", "fr"}
    (post,) = env.bazarr.posts()
    assert post.url.path == "/api/system/settings"
    assert httpx.QueryParams(post.content.decode()).multi_items() == [
        ("languages-enabled", "en"), ("languages-enabled", "fr")]


async def test_a_language_added_in_the_panel_is_offered_on_the_next_subtitles_read(env):
    reader = env.bazarr.client()
    assert ("fr", "French") not in await _enabled_languages(reader)
    await _change(env, "add", "fr")
    assert ("fr", "French") in await _enabled_languages(reader)
    await reader.close()


async def test_adding_a_language_bazarr_does_not_know_or_already_has_is_refused(env):
    for code in ("xx", "en", ""):
        r = await _change(env, "add", code)
        assert r.status == 400
    assert env.bazarr.posts() == []


async def test_a_language_no_user_chose_can_be_disabled(env):
    env.bazarr.enabled = {"en", "fr"}
    r = await _change(env, "disable", "fr")
    assert r.status == 200
    assert "Disabled French." in await r.text()
    assert env.bazarr.enabled == {"en"}


async def test_a_language_a_user_chose_cannot_be_disabled(env):
    env.bazarr.enabled = {"en", "fr"}
    env.users.chosen = ["fr"]
    html = await (await env.get("/admin/bazarr", cookies=_cookies())).text()
    assert "In use by a User" in html
    r = await _change(env, "disable", "fr")
    assert r.status == 400
    assert "chosen by a User" in await r.text()
    assert env.bazarr.posts() == [] and env.bazarr.enabled == {"en", "fr"}


async def test_nothing_is_disabled_when_the_chosen_languages_cannot_be_read(env):
    env.bazarr.enabled = {"en", "fr"}
    env.users.fail = True
    r = await _change(env, "disable", "fr")
    assert r.status == 503
    assert env.bazarr.posts() == []


async def test_the_last_enabled_language_cannot_be_disabled(env):
    r = await _change(env, "disable", "en")
    assert r.status == 400
    assert env.bazarr.posts() == []


async def test_a_change_without_the_csrf_token_is_refused(env):
    r = await _change(env, "add", "fr", csrf="")
    assert r.status == 403
    assert env.bazarr.requests == []


async def test_a_change_without_signing_in_is_refused(env):
    r = await env.post("/admin/bazarr/languages", allow_redirects=False,
                       data={"csrf_token": CSRF, "action": "add",
                             "code": "fr"})
    assert r.status in (302, 401, 403)
    assert env.bazarr.posts() == []


async def test_a_refusal_from_bazarr_is_reported_and_nothing_changes(env):
    env.bazarr.refuse = True
    r = await _change(env, "add", "fr")
    assert r.status == 502
    assert "Bazarr did not accept the change" in await r.text()
    assert env.bazarr.enabled == {"en"}


async def test_an_unreachable_bazarr_says_so_and_the_page_still_saves(env, monkeypatch):
    monkeypatch.setattr(webui, "BAZARR_LANGUAGES_DEADLINE_S", 2.0)
    env.bazarr.down = True
    html = await (await env.get("/admin/bazarr", cookies=_cookies())).text()
    assert "Could not read Bazarr's languages" in html
    assert 'name="bazarr_searches_per_pass"' in html
    r = await env.post("/admin/bazarr", cookies=_cookies(), data={
        "csrf_token": CSRF, "bazarr_url": BASE, "bazarr_api_key": "",
        "bazarr_searches_per_pass": "33"})
    assert r.status == 200
    assert env.store.settings.bazarr_searches_per_pass == 33
    assert "Could not read Bazarr's languages" in await r.text()


async def test_a_bazarr_that_is_not_connected_says_so(env, monkeypatch):
    monkeypatch.setattr(webui, "_bazarr_client", lambda s: None)
    html = await (await env.get("/admin/bazarr", cookies=_cookies())).text()
    assert "Connect Bazarr above to manage its subtitle languages here." in html
    r = await _change(env, "add", "fr")
    assert r.status == 400
