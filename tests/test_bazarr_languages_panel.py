"""The Bazarr page's Subtitle languages section: it lists the languages Bazarr
has enabled, enables one more or disables one no User chose, and leaves the
rest of the page alone. Bazarr is a stateful mock of its two language routes,
behind a real BazarrClient."""
from __future__ import annotations

import asyncio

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
                          "es": "Spanish", "pt-BR": "Portuguese (Brazil)",
                          None: "Odd One"}
        self.enabled = set(enabled)
        self.requests = []
        self.down = False
        self.refuse = False
        self.delay = 0.0

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.down:
            raise httpx.ConnectError("down", request=request)
        if request.url.path == "/api/system/languages":
            return httpx.Response(200, json=[
                {"name": n, "code2": c, "code3": str(c) + "x",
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

    async def list_chosen_subtitle_languages(self, default=""):
        if self.fail:
            raise RuntimeError("db")
        return self.chosen


@pytest.fixture
async def env(tmp_path, monkeypatch, request):
    monkeypatch.delenv("USHER_WEBHOOK_SECRET", raising=False)
    path = tmp_path / "settings.json"
    store = SettingsStore(path)
    store.settings.admin.username = "admin"
    store.settings.admin.password_hash = "x"
    store.settings.bazarr_url = BASE
    store.settings.bazarr_api_key = "k"
    store.save()
    bazarr = FakeBazarr()
    # `indirect` parametrization passes the user store (None for no store).
    users = request.param if hasattr(request, "param") else FakeUsers()
    monkeypatch.setattr(webui, "_bazarr_client", lambda s: bazarr.client())
    app = web.Application()
    webui.attach_webui(app, settings_store=store, session_secret=SECRET,
                       data_dir=tmp_path, settings_path=path,
                       db_path=tmp_path / "m.sqlite", http_port=8765,
                       user_store=users)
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


async def test_a_language_set_as_always_get_or_default_cannot_be_disabled(env):
    env.bazarr.enabled = {"en", "fr", "es"}
    env.store.settings.bazarr_always_get = ["fr"]
    env.store.settings.bazarr_default_language = "es"
    html = await (await env.get("/admin/bazarr", cookies=_cookies())).text()
    listing = html.split('class="lang-list"')[1].split("</ul>")[0]
    assert listing.count("Set as Always get or Default for users") == 2
    for code in ("fr", "es"):
        r = await _change(env, "disable", code)
        assert r.status == 400
        assert "Always get or Default for users" in await r.text()
    assert env.bazarr.posts() == []
    r = await _change(env, "disable", "en")
    assert r.status == 200


async def test_the_default_reaches_the_chosen_languages_read(env):
    seen = []

    async def spy(default=""):
        seen.append(default)
        return []
    env.users.list_chosen_subtitle_languages = spy
    env.store.settings.bazarr_default_language = "es"
    await env.get("/admin/bazarr", cookies=_cookies())
    assert seen == ["es"]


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
    text = await r.text()
    assert "Bazarr did not accept the change, or could not be reached" in text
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


def _row(code, name, enabled=True):
    return {"code2": code, "name": name, "enabled": enabled}


async def test_adding_a_language_keeps_an_enabled_one_with_a_longer_code(env):
    env.bazarr.enabled = {"en", "pt-BR"}
    html = await (await env.get("/admin/bazarr", cookies=_cookies())).text()
    listing = html.split('class="lang-list"')[1].split("</ul>")[0]
    assert "Portuguese (Brazil)" in listing
    r = await _change(env, "add", "fr")
    assert r.status == 200
    assert env.bazarr.enabled == {"en", "pt-BR", "fr"}
    r = await _change(env, "disable", "pt-BR")
    assert r.status == 200
    assert env.bazarr.enabled == {"en", "fr"}


async def test_nothing_changes_while_an_enabled_language_has_no_usable_code(env):
    env.bazarr.enabled = {"en", "fr", None}
    for action, code in (("add", "de"), ("disable", "fr")):
        r = await _change(env, action, code)
        assert r.status == 400
        assert "cannot list" in await r.text()
    assert env.bazarr.posts() == []
    assert env.bazarr.enabled == {"en", "fr", None}


async def test_two_changes_made_at_once_both_apply(env):
    env.bazarr.delay = 0.05
    first, second = await asyncio.gather(_change(env, "add", "fr"),
                                         _change(env, "add", "de"))
    assert first.status == 200 and second.status == 200
    assert env.bazarr.enabled == {"en", "fr", "de"}


@pytest.mark.parametrize("env", [None], indirect=True)
async def test_with_no_user_store_nothing_is_disabled_and_no_button_shows(env):
    env.bazarr.enabled = {"en", "fr"}
    html = await (await env.get("/admin/bazarr", cookies=_cookies())).text()
    assert "French" in html
    assert 'aria-label="Disable' not in html
    assert "cannot be checked right now" in html
    r = await _change(env, "disable", "fr")
    assert r.status == 503
    assert env.bazarr.posts() == []


async def test_when_the_chosen_languages_cannot_be_read_no_disable_button_shows(env):
    env.bazarr.enabled = {"en", "fr"}
    env.users.fail = True
    html = await (await env.get("/admin/bazarr", cookies=_cookies())).text()
    assert "French" in html
    assert 'aria-label="Disable' not in html
    assert "cannot be checked right now" in html


async def test_a_write_that_times_out_says_so_and_the_list_shows_the_current_state(env, monkeypatch):
    async def hang(self, codes):
        await asyncio.sleep(5)
    monkeypatch.setattr(BazarrClient, "set_enabled_languages", hang)
    monkeypatch.setattr(webui, "BAZARR_LANGUAGES_DEADLINE_S", 0.3)
    r = await _change(env, "add", "fr")
    assert r.status == 502
    text = await r.text()
    assert "Bazarr did not answer in time" in text
    assert "shows what it has now" in text
    assert "Spanish" in text


async def test_a_change_made_while_the_settings_lock_stays_held_says_busy_and_sends_nothing(env, monkeypatch):
    from bazarr import settings_write_lock
    monkeypatch.setattr(webui, "BAZARR_LANGUAGES_DEADLINE_S", 0.3)
    async with settings_write_lock():
        r = await asyncio.wait_for(_change(env, "add", "fr"), 3)
    assert r.status == 503
    assert "Try again in a moment" in await r.text()
    assert env.bazarr.posts() == []
    assert (await _change(env, "add", "fr")).status == 200


async def test_an_unknown_action_is_refused_before_anything_is_sent(env):
    r = await _change(env, "nuke", "fr")
    assert r.status == 400
    assert "Unknown action." in await r.text()
    assert env.bazarr.posts() == []


async def test_a_missing_code_is_refused_before_anything_is_sent(env):
    r = await env.post("/admin/bazarr/languages", cookies=_cookies(),
                       data={"csrf_token": CSRF, "action": "add"})
    assert r.status == 400
    assert env.bazarr.posts() == []


async def test_the_add_and_disable_forms_drop_the_page_form_look(env):
    html = await (await env.get("/admin/bazarr", cookies=_cookies())).text()
    assert (".lang-list form { background: none; padding: 0; margin: 0; }"
            in html)
    assert "background: none; padding: 0; margin: 12px 0 0 0;" in html


# The decide step, on its own.

def test_deciding_to_add_keeps_every_enabled_language():
    rows = [_row("en", "English"), _row("pt-BR", "Portuguese"),
            _row("fr", "French", False)]
    change = webui._decide_language_change(rows, [], "add", "fr")
    assert change.refusal == ""
    assert sorted(change.wanted) == ["en", "fr", "pt-BR"]
    assert (change.name, change.verb) == ("French", "Enabled")


def test_deciding_to_disable_drops_only_that_language():
    rows = [_row("en", "English"), _row("fr", "French")]
    change = webui._decide_language_change(rows, [], "disable", "fr")
    assert change.refusal == "" and change.wanted == ["en"]
    assert (change.name, change.verb) == ("French", "Disabled")


@pytest.mark.parametrize("rows, chosen, action, code, status, words", [
    ([_row("en", "English"), _row(None, "Odd")], [], "add", "fr", 400,
     "cannot list"),
    ([_row("en", "English"), _row("", "Odd")], [], "disable", "en", 400,
     "cannot list"),
    ([_row("en", "English")], [], "add", "xx", 400, "no such language"),
    ([_row("en", "English")], [], "add", "en", 400, "no such language"),
    ([_row("en", "English")], [], "disable", "fr", 400, "not enabled"),
    ([_row("en", "English"), _row("fr", "French")], ["fr"], "disable", "fr",
     400, "chosen by a User"),
    ([_row("en", "English"), _row("fr", "French")], None, "disable", "fr",
     503, "nothing was disabled"),
    ([_row("en", "English")], [], "disable", "en", 400, "at least one"),
    ([_row("en", "English")], [], "nuke", "en", 400, "Unknown action"),
])
def test_deciding_refuses_with_a_plain_message(rows, chosen, action, code,
                                               status, words):
    change = webui._decide_language_change(rows, chosen, action, code)
    assert words in change.refusal
    assert change.status == status and change.wanted == []
