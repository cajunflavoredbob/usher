"""Panel theme and logo: two logo-based palettes behind tokens, the logo in
every page's header and as the favicon, and AA contrast in both themes."""
from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import webui

SECRET = b"0123456789abcdef0123456789abcdef"
_SESSION = webui._make_session_cookie(SECRET, "admin")
CSRF = webui.generate_csrf_token(SECRET, _SESSION.rsplit(".", 1)[-1])


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.delenv("USHER_WEBHOOK_SECRET", raising=False)
    settings_path = tmp_path / "settings.json"
    store = webui.SettingsStore(settings_path)
    store.settings.admin.username = "admin"
    store.settings.admin.password_hash = "x"
    store.save()
    app = web.Application()
    webui.attach_webui(
        app, settings_store=store, session_secret=SECRET, data_dir=tmp_path,
        settings_path=settings_path, db_path=tmp_path / "mappings.sqlite")
    async with TestClient(TestServer(app)) as c:
        c.settings_store = store  # type: ignore[attr-defined]
        yield c


def _cookies():
    return {webui.SESSION_COOKIE: _SESSION, "usher_csrf": CSRF}


async def _pages(client) -> dict[str, str]:
    """The settings, login and setup pages, as the Admin would get them."""
    out = {}
    out["settings"] = await (await client.get(
        "/admin", cookies=_cookies())).text()
    out["login"] = await (await client.get("/admin/login")).text()
    admin = client.settings_store.settings.admin
    saved = (admin.username, admin.password_hash)
    admin.username = admin.password_hash = ""
    out["setup"] = await (await client.get("/admin/setup")).text()
    admin.username, admin.password_hash = saved
    return out


def _token_blocks(css: str) -> dict[str, dict[str, str]]:
    """Token name -> value, per theme ("dark" is the plain :root block)."""
    blocks = {}
    for sel, body in re.findall(r"(:root(?:\[[^\]]*\])?)\s*\{([^}]*)\}", css):
        theme = "light" if "light" in sel else "dark"
        blocks[theme] = dict(re.findall(r"(--[\w-]+):\s*([^;]+);", body))
    return blocks


def _lum(hex_colour: str) -> float:
    h = hex_colour.lstrip("#")
    rgb = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
           for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast(a: str, b: str) -> float:
    hi, lo = sorted((_lum(a), _lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


async def test_every_panel_page_has_the_logo_in_its_header_and_as_favicon(client):
    for name, html in (await _pages(client)).items():
        assert 'class="brand"' in html, name
        assert "<svg" in html.split('class="brand"', 1)[1].split("</header>")[0], name
        assert re.search(r'<link rel="icon"[^>]*image/svg\+xml', html), name


def test_the_restarting_page_also_carries_the_logo():
    html = webui._restarting_response().text
    assert 'class="brand"' in html
    assert "<svg" in html


async def test_no_colour_is_hard_coded_outside_the_token_blocks(client):
    for name, html in (await _pages(client)).items():
        no_logo = re.sub(r"<svg.*?</svg>", "", html, flags=re.S)
        no_logo = re.sub(r'<link rel="icon"[^>]*>', "", no_logo)
        no_tokens = re.sub(r":root(\[[^\]]*\])?\s*\{[^}]*\}", "", no_logo)
        assert not re.search(r"(?<!&)#[0-9a-fA-F]{3,8}\b", no_tokens), name
        assert not re.search(r"\b(rgb|rgba|hsl|hsla)\(", no_tokens), name


def test_both_themes_define_the_same_tokens():
    themes = _token_blocks(webui.CSS)
    assert set(themes) == {"dark", "light"}
    assert themes["dark"].keys() == themes["light"].keys()


def test_dark_is_the_default_and_old_theme_names_are_gone():
    assert 'data-theme="alucard"' not in webui.CSS
    assert "Dracula" not in webui.CSS
    assert ":root {" in webui.CSS
    assert _token_blocks(webui.CSS)["dark"]["--bg"] == "#0d1424"
    assert _token_blocks(webui.CSS)["light"]["--bg"] == "#f3f2f9"


def test_the_light_glow_over_the_light_background_is_lavender_not_cream():
    t = _token_blocks(webui.CSS)["light"]
    r, g, b, a = (float(v) for v in re.fullmatch(
        r"rgba\(\s*(\d+),\s*(\d+),\s*(\d+),\s*([\d.]+)\s*\)",
        t["--glow"]).groups())
    bg = [int(t["--bg"][i:i + 2], 16) for i in (1, 3, 5)]
    over = [a * c + (1 - a) * base for c, base in zip((r, g, b), bg)]
    # Cream or beige has red above blue; lavender has blue at least as high.
    assert over[2] >= over[0] and over[2] > over[1], over


def test_status_colours_are_separate_from_gold():
    for theme, t in _token_blocks(webui.CSS).items():
        assert t["--accent"] == "#f5b83d", theme
        status = {t["--green"], t["--red"], t["--warning"]}
        assert len(status) == 3 and t["--accent"] not in status, theme


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_text_pairs_meet_wcag_aa(theme):
    t = _token_blocks(webui.CSS)[theme]
    pairs = [
        ("--fg", "--bg"), ("--fg", "--surface"), ("--fg", "--surface-2"),
        ("--muted", "--bg"), ("--muted", "--surface"), ("--muted", "--surface-2"),
        ("--label", "--surface"), ("--label", "--bg"),
        ("--link", "--surface"), ("--link", "--bg"),
        ("--on-accent", "--accent"), ("--on-accent", "--accent-hover"),
        ("--btn-2-fg", "--btn-2"), ("--btn-2-fg", "--btn-2-hover"),
        ("--fg", "--input-bg"),
        ("--on-status", "--green"), ("--on-status", "--red"),
        ("--on-status", "--warning"),
        ("--green", "--surface"), ("--red", "--surface"),
        ("--warning", "--surface"), ("--warning", "--warn-bg"),
        ("--fg", "--warn-bg"),
        ("--red", "--bad-bg"), ("--fg", "--bad-bg"),
    ]
    for fg, bg in pairs:
        assert _contrast(t[fg], t[bg]) >= 4.5, (theme, fg, bg)


_NODE = shutil.which("node")

_HARNESS = """
const store = JSON.parse(process.argv[2]);
const attrs = {};
const doc = {
  documentElement: {
    setAttribute: (k, v) => { attrs[k] = v; },
    getAttribute: (k) => attrs[k],
  },
  getElementById: (id) => id === 'theme-toggle' ? btn : null,
  querySelectorAll: () => [],
};
const saved = {};
let handler = null;
const btn = {
  addEventListener: (ev, fn) => { handler = fn; },
  textContent: '', title: '',
};
globalThis.document = doc;
globalThis.localStorage = {
  getItem: (k) => (k in store ? store[k] : null),
  setItem: (k, v) => { saved[k] = v; },
};
globalThis.fetch = async () => ({ json: async () => ({}) });
const src = require('fs').readFileSync(process.argv[3], 'utf8');
eval(src);
const out = { initial: attrs['data-theme'] };
if (process.argv[4] === 'toggle') {
  handler();
  out.after = attrs['data-theme'];
  out.saved = saved['usher-theme'];
}
console.log(JSON.stringify(out));
"""


def _run_js(tmp_path, scripts_html, store, mode=""):
    """Run the given <script> blocks in one fake page and return what the
    harness printed."""
    code = scripts_html.replace("<script>", "").replace("</script>", "")
    src = tmp_path / "s.js"
    src.write_text(code, encoding="utf-8")
    harness = tmp_path / "h.js"
    harness.write_text(_HARNESS, encoding="utf-8")
    out = subprocess.run(
        [_NODE, str(harness), json.dumps(store), str(src), mode],
        capture_output=True, text=True, check=True).stdout
    return json.loads(out)


needs_node = pytest.mark.skipif(_NODE is None, reason="node is not installed")


@needs_node
@pytest.mark.parametrize("saved,expected", [
    ({"usher-theme": "alucard"}, "light"),
    ({"usher-theme": "light"}, "light"),
    ({"usher-theme": "van-helsing"}, "dark"),
    ({"usher-theme": "dark"}, "dark"),
    ({"usher-theme": "anything"}, "dark"),
    ({}, "dark"),
])
def test_the_saved_theme_applies_before_paint(tmp_path, saved, expected):
    assert _run_js(tmp_path, webui.THEME_BOOT, saved)["initial"] == expected
    # The boot script sits in the head, ahead of the stylesheet.
    page = webui._page("X", "")
    assert page.index("usher-theme") < page.index("<style>")


@needs_node
@pytest.mark.parametrize("start,flipped", [("dark", "light"), ("light", "dark")])
def test_the_toggle_flips_the_theme_and_saves_it(tmp_path, start, flipped):
    out = _run_js(tmp_path, webui.THEME_BOOT + webui.SCRIPT,
                  {"usher-theme": start}, "toggle")
    assert out["initial"] == start
    assert out["after"] == flipped and out["saved"] == flipped


def test_the_inlined_logo_is_the_repo_icon():
    icon = (webui.Path(webui.__file__).parent / "icon.svg").read_text("utf-8")
    shapes = lambda svg: re.findall(r' (?:d|x|y|cx|cy|rx|ry|fill|stroke)="([^"]+)"', svg)
    assert [v for v in shapes(icon) if v != "url(#g)"] == \
        [v for v in shapes(webui.LOGO_SVG) if v != "url(#usher-logo-g)"]
