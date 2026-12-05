"""The panel behind a reverse proxy that serves it under a path prefix and
strips the prefix (the browser is at https://example.com/usher/admin/seerr,
Usher sees /admin/seerr). Every link, form action, redirect and script
request is relative to the page the browser is on, so the same panel works
under any prefix, on a subdomain and on direct access.

Seams: the HTTP routes (pages, redirects, cookies), the page script run in
node against a small fake page (the requests it makes), and the startup DM's
Admin UI link."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from http.cookies import SimpleCookie
from urllib.parse import urljoin, urlsplit

import pytest
from aiohttp import DummyCookieJar, web
from aiohttp.test_utils import TestClient, TestServer

import auth_util
import procutil
import webui
from settings import admin_ui_url

SECRET = b"0123456789abcdef0123456789abcdef"
_SESSION = webui._make_session_cookie(SECRET, "admin")
CSRF = webui.generate_csrf_token(SECRET, _SESSION.rsplit(".", 1)[-1])
BASE = "https://example.com/usher"
_NODE = shutil.which("node")
needs_node = pytest.mark.skipif(_NODE is None, reason="node is not installed")
TOPIC_KEYS = [t.key for t in webui.TOPICS]


@pytest.fixture(autouse=True)
def _reset_flag():
    procutil.reset_restart_pending()
    yield
    procutil.reset_restart_pending()


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    async def ping(key, url, secret):
        return False, f"{key} did not answer."
    monkeypatch.setattr(webui, "_ping_connection", ping)

    class Seerr:
        def __init__(self, url, key):
            pass

        async def get_main_settings(self):
            return {"newPlexLogin": True}

        async def close(self):
            pass
    monkeypatch.setattr(webui, "SeerrClient", Seerr)


def _store(tmp_path, *, admin: bool):
    store = webui.SettingsStore(tmp_path / "settings.json")
    s = store.settings
    if admin:
        s.admin.username = "admin"
        s.admin.password_hash = "x"
    s.telegram_bot_token = "111:stored"
    s.admin_telegram_id = 4242
    s.seerr_url = "http://192.0.2.10:5056"
    s.seerr_api_key = "seerr-key"
    store.save()
    return store


async def _client(tmp_path, store, extra_routes=()):
    app = web.Application()
    webui.attach_webui(
        app, settings_store=store, session_secret=SECRET, data_dir=tmp_path,
        settings_path=tmp_path / "settings.json",
        db_path=tmp_path / "mappings.sqlite")
    for path, handler in extra_routes:
        app.router.add_get(path, handler)
    c = TestClient(TestServer(app), cookie_jar=DummyCookieJar())
    await c.start_server()
    c.store = store  # type: ignore[attr-defined]
    return c


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.delenv("USHER_WEBHOOK_SECRET", raising=False)
    c = await _client(tmp_path, _store(tmp_path, admin=True))
    yield c
    await c.close()


@pytest.fixture
async def fresh(tmp_path, monkeypatch):
    """No Admin account yet: the first-run setup."""
    monkeypatch.delenv("USHER_WEBHOOK_SECRET", raising=False)
    c = await _client(tmp_path, _store(tmp_path, admin=False))
    yield c
    await c.close()


def _cookies():
    return {webui.SESSION_COOKIE: _SESSION, "usher_csrf": CSRF}


# Page parsing

class _Page(HTMLParser):
    """The URL-bearing attributes, the forms (action and fields), the body's
    data-root and the inline script text of one page."""
    URL_ATTRS = ("href", "action", "src", "data-url", "formaction")

    def __init__(self, html: str):
        super().__init__(convert_charrefs=True)
        self.urls: list[tuple[str, str, str]] = []
        self.forms: list[dict] = []
        self.root = None
        self.scripts: list[str] = []
        self._in_script = False
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        for name in self.URL_ATTRS:
            if a.get(name) is not None:
                self.urls.append((tag, name, a[name]))
        if tag == "body":
            self.root = a.get("data-root")
        if tag == "form":
            self.forms.append({"id": a.get("id"), "action": a.get("action"),
                               "fields": {}})
        if tag == "input" and self.forms and a.get("name"):
            if a.get("type") not in ("checkbox", "file"):
                self.forms[-1]["fields"][a["name"]] = a.get("value") or ""
        if tag == "script":
            self._in_script = True
            self.scripts.append("")

    def handle_endtag(self, tag):
        if tag == "script":
            self._in_script = False

    def handle_data(self, data):
        if self._in_script:
            self.scripts[-1] += data

    def form(self, *, id=None, action_end=None):
        for f in self.forms:
            if id is not None and f["id"] == id:
                return f
            if action_end is not None and (f["action"] or "").endswith(action_end):
                return f
        raise AssertionError(f"no form {id or action_end}")

    def link(self, path_end: str) -> str:
        for tag, name, value in self.urls:
            if tag == "a" and name == "href" and value.endswith(path_end):
                return value
        raise AssertionError(f"no link to {path_end}")


def _root_relative_urls(html: str) -> list[str]:
    """Every URL in the page that starts with "/": an attribute, or a string
    in a script that names a panel path."""
    page = _Page(html)
    bad = [f"{tag} {name}={value}" for tag, name, value in page.urls
           if value.startswith("/")]
    for script in page.scripts:
        bad += re.findall(r"""['"`]/[^'"`]*""", script)
    return bad


# 1. No page uses a path that starts with "/"

async def _pages_of_a_signed_in_admin(client):
    paths = ["/admin"] + [f"/admin/{k}" for k in TOPIC_KEYS]
    out = {}
    for path in paths:
        r = await client.get(path, cookies=_cookies(), allow_redirects=False)
        assert r.status == 200, path
        out[path] = await r.text()
    return out


async def test_no_settings_page_links_or_scripts_a_path_that_starts_with_a_slash(client):
    pages = await _pages_of_a_signed_in_admin(client)
    for path, html in pages.items():
        assert _root_relative_urls(html) == [], path


async def test_no_page_seen_before_or_around_sign_in_uses_a_root_relative_path(fresh, tmp_path):
    seen = {}
    r = await fresh.get("/admin/setup")
    seen["setup"] = await r.text()
    csrf = webui.generate_csrf_token(SECRET)
    r = await fresh.post("/admin/setup", data={"csrf_token": csrf,
                                               "setup_token": "wrong"},
                         cookies={"usher_csrf": csrf})
    assert r.status == 403
    seen["setup bad token"] = await r.text()
    token = auth_util.load_or_create_setup_token(tmp_path)
    r = await fresh.post("/admin/setup", data={"csrf_token": csrf,
                                               "setup_token": token},
                         cookies={"usher_csrf": csrf})
    assert r.status == 400
    seen["setup errors"] = await r.text()
    r = await fresh.post("/admin/setup", data={
        "csrf_token": csrf, "setup_token": token, "username": "admin",
        "password": "correct horse battery", "confirm": "correct horse battery",
        "telegram_bot_token": "", "admin_telegram_id": "",
        "seerr_url": "http://192.0.2.10:5056", "seerr_api_key": ""},
        cookies={"usher_csrf": csrf})
    assert r.status == 200
    seen["setup complete"] = await r.text()
    r = await fresh.get("/admin/login")
    seen["login"] = await r.text()
    r = await fresh.post("/admin/login", data={
        "csrf_token": csrf, "username": "admin", "password": "wrong"},
        cookies={"usher_csrf": csrf}, allow_redirects=False)
    assert r.status == 401
    seen["login failed"] = await r.text()
    procutil.mark_restart_pending()
    r = await fresh.post("/admin/login", data={"csrf_token": csrf},
                         cookies={"usher_csrf": csrf})
    assert r.status == 503
    seen["restarting"] = await r.text()
    for name, html in seen.items():
        assert _root_relative_urls(html) == [], name


def test_no_page_builder_writes_a_root_relative_url():
    """Covers the pages the tests above do not reach (a locked-out login,
    a restore's result): webui.py writes no attribute or script request
    that starts with "/"."""
    import inspect
    source = inspect.getsource(webui)
    assert re.findall(r'(?:href|action|src|data-url)="/', source) == []
    assert re.findall(r"fetch\(\s*['\"]/", source) == []


# 2. Redirects

def _location_resolves_to(resp, request_path, expected_path):
    loc = resp.headers["Location"]
    assert not loc.startswith("/"), loc
    assert urlsplit(urljoin(BASE + request_path, loc)).path == "/usher" + expected_path


@pytest.mark.parametrize("path,signed_in,expected", [
    ("/admin", False, "/admin/login"),
    ("/admin/seerr", False, "/admin/login"),
    ("/admin/seerr/newplex-warning", False, "/admin/login"),
    ("/admin/setup", False, "/admin/login"),
    ("/admin/login", True, "/admin"),
    ("/admin?tab=telegram", True, "/admin/telegram"),
])
async def test_every_redirect_is_relative_to_the_page_it_answers(
        client, path, signed_in, expected):
    r = await client.get(path, cookies=_cookies() if signed_in else None,
                         allow_redirects=False)
    assert r.status == 302
    _location_resolves_to(r, path.split("?")[0], expected)


async def test_first_run_sends_every_panel_path_to_setup_relatively(fresh):
    for path in ("/admin", "/admin/seerr", "/admin/test/all"):
        r = await fresh.get(path, allow_redirects=False)
        assert r.status == 302
        _location_resolves_to(r, path, "/admin/setup")


async def test_a_redirect_any_panel_handler_raises_leaves_as_a_relative_location(tmp_path):
    """A later handler that redirects to an absolute /admin path still sends
    the browser to a path under the proxy's prefix."""
    async def later(request):
        raise web.HTTPFound("/admin/seerr")

    c = await _client(tmp_path, _store(tmp_path, admin=True),
                      extra_routes=[("/admin/later/page", later)])
    try:
        r = await c.get("/admin/later/page", cookies=_cookies(),
                        allow_redirects=False)
        assert r.status == 302
        _location_resolves_to(r, "/admin/later/page", "/admin/seerr")
    finally:
        await c.close()


async def test_an_encoded_slash_in_the_path_is_one_segment_for_the_redirect(client):
    """The browser sees /admin/foo%2Fbar as two segments, not three, so the
    way back to the root counts the path as it was sent, not decoded."""
    r = await client.get("/admin/foo%2Fbar", allow_redirects=False)
    assert r.status == 302
    _location_resolves_to(r, "/admin/foo%2Fbar", "/admin/login")


async def test_an_encoded_slash_in_the_path_is_one_segment_for_the_page_root(tmp_path):
    async def later(request):
        return web.Response(text=webui._page("Later", ""),
                            content_type="text/html")

    c = await _client(tmp_path, _store(tmp_path, admin=True),
                      extra_routes=[("/admin/later/{name}", later)])
    try:
        r = await c.get("/admin/later/foo%2Fbar", cookies=_cookies(),
                        allow_redirects=False)
        assert r.status == 200
        root = _Page(await r.text()).root
        assert urljoin(BASE + "/admin/later/foo%2Fbar", root) == BASE + "/"
    finally:
        await c.close()


async def test_direct_access_still_lands_on_the_same_paths(client):
    """No proxy: the relative URLs resolve to the very paths they always
    named."""
    r = await client.get("/admin/seerr", allow_redirects=False)
    assert urljoin("http://192.0.2.15:8765/admin/seerr",
                   r.headers["Location"]) == "http://192.0.2.15:8765/admin/login"
    page = _Page(await (await client.get("/admin", cookies=_cookies())).text())
    assert urljoin("http://192.0.2.15:8765/admin",
                   page.link("admin/seerr")) == "http://192.0.2.15:8765/admin/seerr"


# 3. Cookies

async def test_sign_in_cookies_cover_every_path_under_any_prefix(client, monkeypatch):
    monkeypatch.setattr(webui, "verify_password", lambda pw, stored: True)
    csrf = webui.generate_csrf_token(SECRET)
    r = await client.post("/admin/login", data={
        "csrf_token": csrf, "username": "admin", "password": "pw"},
        cookies={"usher_csrf": csrf}, allow_redirects=False)
    assert r.status == 302
    jar = SimpleCookie()
    for header in r.headers.getall("Set-Cookie"):
        jar.load(header)
    for name in (webui.SESSION_COOKIE, webui.DEVICE_COOKIE, "usher_csrf"):
        assert jar[name]["path"] == "/", name


# 4. The page script's requests, run in node

_HARNESS = """
const cfg = JSON.parse(process.argv[2]);
const calls = [];
const listeners = {};
function el(id, extra) {
  return Object.assign({ id, hidden: false, textContent: '', dataset: {},
    disabled: false, classList: { add() {}, remove() {}, toggle() {} },
    appendChild() {}, querySelector: () => null, remove() {},
    addEventListener: (ev, fn) => { listeners[id] = fn; } }, extra);
}
const els = {
  'test-all': el('test-all'), 'test-all-results': el('test-all-results'),
  'test-all-form': el('test-all-form'), 'failure-banners': el('failure-banners'),
  'newplex-banner': el('newplex-banner', { hidden: true }),
  'newplex-dismiss': el('newplex-dismiss'),
  'newplex-dismiss-error': el('newplex-dismiss-error'),
};
const testBtn = el('test-btn', { dataset: { test: 'seerr', form: 'seerr-form' } });
const rows = {};
globalThis.window = { addEventListener() {} };
globalThis.FormData = function () { this.append = function () {}; };
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.document = {
  body: { dataset: { root: cfg.root } },
  documentElement: { setAttribute() {}, getAttribute: () => 'dark' },
  getElementById: (id) => els[id] || null,
  createElement: () => el('new'),
  createTextNode: () => ({}),
  querySelector: (q) => { calls.push(['select', q]);
                          return rows[q] || (rows[q] = { outerHTML: '' }); },
  querySelectorAll: (q) => q === '.test-btn[data-test]' ? [testBtn] : [],
};
globalThis.fetch = async (url, opts) => {
  calls.push([(opts && opts.method) || 'GET', url]);
  return { ok: true, json: async () => ({ show: true, ok: false, detail: '',
    results: [{ key: 'seerr', title: 'Seerr', ok: false, detail: 'x',
                status_html: '<span></span>' }], banners_html: '' }) };
};
eval(require('fs').readFileSync(process.argv[3], 'utf8'));
(async () => {
  await new Promise((r) => setTimeout(r, 0));
  await listeners['test-btn']();
  await listeners['test-all']();
  await listeners['newplex-dismiss']();
  console.log(JSON.stringify(calls));
  process.exit(0);
})();
"""


def _script_calls(tmp_path, root: str) -> list[list[str]]:
    src = tmp_path / "s.js"
    src.write_text(webui.SCRIPT.replace("<script>", "").replace("</script>", ""),
                   encoding="utf-8")
    harness = tmp_path / "h.js"
    harness.write_text(_HARNESS, encoding="utf-8")
    out = subprocess.run([_NODE, str(harness), json.dumps({"root": root}), str(src)],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)


@needs_node
async def test_the_page_script_builds_every_request_from_the_page_root(tmp_path):
    calls = _script_calls(tmp_path, "../")
    page = BASE + "/admin/seerr"
    fetched = [(m, urljoin(page, u)) for m, u in calls if m != "select"]
    assert fetched == [
        ("GET", BASE + "/admin/seerr/newplex-warning"),
        ("POST", BASE + "/admin/test/seerr"),
        ("POST", BASE + "/admin/test/all"),
        ("POST", BASE + "/admin/seerr/newplex-warning/dismiss"),
    ]
    # Test all finds each row by its key, never by its link.
    assert ["select", 'a.row[data-key="seerr"] .row-status'] in calls


# 5. Test all's banners belong to the overview

async def test_test_all_banners_link_from_the_overview(client):
    r = await client.post("/admin/test/all", data={"csrf_token": CSRF},
                          cookies=_cookies())
    data = await r.json()
    page = _Page(data["banners_html"])
    assert page.urls, data["banners_html"]
    for _tag, _name, href in page.urls:
        assert urlsplit(urljoin(BASE + "/admin", href)).path.startswith(
            "/usher/admin/"), href
    assert urljoin(BASE + "/admin", page.link("admin/seerr")) == BASE + "/admin/seerr"


async def test_overview_rows_carry_their_key_for_test_all(client):
    html = await (await client.get("/admin", cookies=_cookies())).text()
    for key in ("seerr", "plex", "telegram"):
        assert re.search(rf'<a class="row" data-key="{key}" href="[^"]*admin/{key}"',
                         html), key


# 6. The whole flow behind a prefix-stripping proxy

class _PrefixBrowser:
    """A browser at https://example.com/usher/..., with a proxy that strips
    /usher before Usher sees the request. Every URL it follows resolves
    against the page it is on, the way a browser's does, and must stay under
    /usher/. Cookies go back only on paths their Path attribute covers."""

    def __init__(self, client):
        self.client = client
        self.url = BASE + "/admin"
        self.cookies: dict[str, tuple[str, str]] = {}
        self.html = ""
        self.visited: list[str] = []

    def resolve(self, ref: str) -> str:
        url = urljoin(self.url, ref)
        assert url.startswith(BASE + "/"), (self.url, ref, url)
        return url

    async def go(self, method: str, url: str, data=None):
        assert url.startswith(BASE + "/"), url
        self.visited.append(f"{method} {url}")
        parts = urlsplit(url)
        path = parts.path[len("/usher"):] + (f"?{parts.query}" if parts.query else "")
        sent = {n: v for n, (v, p) in self.cookies.items()
                if parts.path == p or parts.path.startswith(p.rstrip("/") + "/")}
        headers = {"Cookie": "; ".join(f"{n}={v}" for n, v in sent.items())} if sent else {}
        r = await self.client.request(method, path, data=data, headers=headers,
                                      allow_redirects=False)
        jar = SimpleCookie()
        for header in r.headers.getall("Set-Cookie", []):
            jar.load(header)
        for name, morsel in jar.items():
            cpath = morsel["path"] or parts.path.rsplit("/", 1)[0] or "/"
            if morsel["max-age"] == "0":
                self.cookies.pop(name, None)
            else:
                self.cookies[name] = (morsel.value, cpath)
        body = await r.text()
        if r.status in (301, 302, 303):
            loc = r.headers["Location"]
            assert not loc.startswith("/"), loc
            nxt = urljoin(url, loc)
            return await self.go("GET", nxt)
        if r.content_type == "text/html":
            self.url, self.html = url, body
            assert _root_relative_urls(body) == [], url
        return r, body

    @property
    def page(self) -> _Page:
        return _Page(self.html)

    async def submit(self, form: dict, **changes):
        return await self.go("POST", self.resolve(form["action"]),
                             data={**form["fields"], **changes})

    async def script_request(self, method: str, endpoint: str, form: dict):
        """What the page script sends: the body's data-root plus the
        endpoint, resolved against this page."""
        url = self.resolve((self.page.root or "") + endpoint)
        r = await self.client.request(
            method, urlsplit(url).path[len("/usher"):], data=form["fields"],
            headers={"Cookie": "; ".join(f"{n}={v}" for n, (v, _p)
                                          in self.cookies.items())},
            allow_redirects=False)
        assert r.status == 200, (url, r.status)
        return url, await r.json()


async def test_setup_sign_in_save_test_and_log_out_all_stay_under_the_prefix(fresh, tmp_path):
    b = _PrefixBrowser(fresh)
    # A fresh browser opens the panel and is sent to setup.
    r, _ = await b.go("GET", BASE + "/admin")
    assert b.url == BASE + "/admin/setup"
    setup = b.page.form(id="setup-form")
    test_url = b.resolve(next(v for _t, n, v in b.page.urls if n == "data-url"))
    assert test_url == BASE + "/admin/setup/test-seerr"
    token = auth_util.load_or_create_setup_token(tmp_path)
    password = "correct horse battery"
    r, body = await b.submit(setup, setup_token=token, username="admin",
                             password=password, confirm=password,
                             seerr_url="http://192.0.2.10:5056")
    assert "Setup Complete" in body
    # "open the panel" goes to the overview, which asks for sign-in.
    r, _ = await b.go("GET", b.resolve(b.page.link("admin")))
    assert b.url == BASE + "/admin/login"
    r, body = await b.submit(b.page.form(action_end="admin/login"),
                             username="admin", password=password)
    assert b.url == BASE + "/admin"
    assert "<h1>Settings</h1>" in body
    assert {webui.SESSION_COOKIE, webui.DEVICE_COOKIE, "usher_csrf"} <= set(b.cookies)
    overview = b.page
    # Test all, then its failure banner's button, from the overview.
    url, data = await b.script_request("POST", "admin/test/all",
                                       overview.form(id="test-all-form"))
    assert url == BASE + "/admin/test/all"
    banner_link = _Page(data["banners_html"]).link("admin/seerr")
    assert b.resolve(banner_link) == BASE + "/admin/seerr"
    # A topic page from its row, then its Test and Save.
    r, _ = await b.go("GET", b.resolve(overview.link("admin/seerr")))
    assert b.url == BASE + "/admin/seerr"
    seerr = b.page.form(id="seerr-form")
    url, data = await b.script_request("POST", "admin/test/seerr", seerr)
    assert url == BASE + "/admin/test/seerr"
    assert data["detail"] == "seerr did not answer."
    url, data = await b.script_request("GET", "admin/seerr/newplex-warning",
                                       {"fields": {}})
    assert url == BASE + "/admin/seerr/newplex-warning"
    assert data == {"show": True}
    r, body = await b.submit(seerr, seerr_url="http://192.0.2.11:5056",
                             webhook_secret="a-webhook-secret-long-enough")
    assert r.status == 200, body
    assert fresh.store.settings.seerr_url == "http://192.0.2.11:5056"
    # Back to Settings, then log out.
    r, _ = await b.go("GET", b.resolve(b.page.link("admin")))
    assert b.url == BASE + "/admin"
    r, _ = await b.submit(b.page.form(action_end="admin/logout"))
    assert b.url == BASE + "/admin/login"
    assert webui.SESSION_COOKIE not in b.cookies
    assert all(v.split(" ", 1)[1].startswith(BASE + "/") for v in b.visited)


# 7. The Usher Admin UI URL may carry a path

@pytest.mark.parametrize("configured", ["https://example.com/usher",
                                        "https://example.com/usher/admin",
                                        "https://example.com/usher/"])
async def test_a_prefixed_admin_ui_url_shapes_the_webhook_url(client, configured):
    client.store.settings.usher_public_url = configured
    html = await (await client.get("/admin/seerr", cookies=_cookies())).text()
    assert "https://example.com/usher/webhook/seerr" in html


@pytest.mark.parametrize("configured", ["https://example.com/usher",
                                        "https://example.com/usher/admin"])
def test_the_startup_dm_links_the_prefixed_panel(configured):
    assert admin_ui_url(configured, 8765) == "https://example.com/usher/admin"


def test_the_startup_dm_link_without_a_configured_url_names_the_port():
    assert admin_ui_url("", 8765) == "http://<host>:8765/admin"


async def test_the_admin_ui_url_hint_says_a_path_is_allowed_if_the_proxy_strips_it(client):
    html = await (await client.get("/admin/telegram", cookies=_cookies())).text()
    assert 'placeholder="https://usher.example.com or https://example.com/usher"' in html
    assert ("A path is allowed, for a reverse proxy that serves Usher under "
            "that path and strips it before passing requests on.") in html
