"""The Telegram bot page warns before a save restarts Usher: a warning while
the bot token or Admin Telegram user ID differs from the loaded value, and
the Save button reading "Save and restart". Two seams: the page the Admin
gets (what is in the markup, with and without script) and the page script run
in node against a small fake form."""
from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import procutil
import webui

SECRET = b"0123456789abcdef0123456789abcdef"
_SESSION = webui._make_session_cookie(SECRET, "admin")
CSRF = webui.generate_csrf_token(SECRET, _SESSION.rsplit(".", 1)[-1])
_NODE = shutil.which("node")
needs_node = pytest.mark.skipif(_NODE is None, reason="node is not installed")


@pytest.fixture(autouse=True)
def _reset_flag():
    procutil.reset_restart_pending()
    yield
    procutil.reset_restart_pending()


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.delenv("USHER_WEBHOOK_SECRET", raising=False)
    settings_path = tmp_path / "settings.json"
    store = webui.SettingsStore(settings_path)
    s = store.settings
    s.admin.username = "admin"
    s.admin.password_hash = "x"
    s.telegram_bot_token = "111:stored"
    s.admin_telegram_id = 4242
    store.save()
    app = web.Application()
    webui.attach_webui(
        app, settings_store=store, session_secret=SECRET, data_dir=tmp_path,
        settings_path=settings_path, db_path=tmp_path / "mappings.sqlite")
    async with TestClient(TestServer(app)) as c:
        yield c


async def _page(client, path):
    r = await client.get(path, cookies={webui.SESSION_COOKIE: _SESSION,
                                        "usher_csrf": CSRF})
    return await r.text()


async def test_the_telegram_page_carries_the_warning_and_a_no_script_note(client):
    html = await _page(client, "/admin/telegram")
    assert "Saving restarts Usher." in html
    assert "about 10 seconds" in html
    assert "Save and restart" in html
    # Without script the fixed note says which fields restart Usher.
    assert ("Changing the bot token or the Admin Telegram user ID "
            "restarts Usher when you save.") in html


async def test_other_pages_have_no_restart_warning(client):
    for path in ("/admin/messages", "/admin/alarms", "/admin/retries"):
        html = await _page(client, path)
        assert "Saving restarts Usher." not in html.replace(webui.SCRIPT, ""), path
        assert "Save and restart" not in html, path


async def test_saving_still_works_without_the_script(client):
    r = await client.post("/admin/telegram", data={
        "csrf_token": CSRF, "telegram_bot_token": "",
        "admin_telegram_id": "4242"},
        cookies={webui.SESSION_COOKIE: _SESSION, "usher_csrf": CSRF})
    assert r.status == 200
    assert "restarting" not in await r.text()


_HARNESS = """
const cfg = JSON.parse(process.argv[2]);
function el(extra) { return Object.assign({ hidden: false, textContent: '',
  dataset: {}, addEventListener: (ev, fn) => { (el.l = el.l || []).push(fn); } }, extra); }
const token = el({ value: cfg.token, defaultValue: '',
                   dataset: { restartLabel: 'the bot token', restartLoaded: '' } });
// A page re-rendered after a failed save carries the typed value as
// defaultValue; the saved value stays in data-restart-loaded.
const admin = el({ value: cfg.shown || cfg.admin, defaultValue: cfg.shown || cfg.admin,
                   dataset: { restartLabel: 'the Admin Telegram user ID',
                              restartLoaded: cfg.admin } });
const box = el({ hidden: true });
const what = el();
const button = el({ textContent: 'Save', dataset: { restartSaveLabel: 'Save and restart' } });
const form = {
  dataset: { restartForm: '' },
  addEventListener: (ev, fn) => { (el.l = el.l || []).push(fn); },
  querySelectorAll: (q) => q === '[data-restart-label]' ? [token, admin, button].filter((e) => 'restartLabel' in e.dataset) : [],
  querySelector: (q) => ({ '[data-restart-box]': box, '[data-restart-what]': what,
                           '[data-restart-save]': button })[q] || null,
};
const pageshow = [];
globalThis.window = { addEventListener: (ev, fn) => { if (ev === 'pageshow') pageshow.push(fn); } };
globalThis.document = {
  documentElement: { setAttribute() {}, getAttribute: () => 'dark' },
  getElementById: () => null,
  querySelectorAll: (q) => q === 'form[data-restart-form]' ? [form] : [],
};
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.fetch = async () => ({ json: async () => ({}) });
eval(require('fs').readFileSync(process.argv[3], 'utf8'));
const snap = () => ({ hidden: box.hidden, what: what.textContent, label: button.textContent });
const out = [];
const initial = snap();
if (cfg.restore) { admin.value = cfg.restore; pageshow.forEach((fn) => fn()); out.push(snap()); }
for (const step of cfg.steps) {
  if ('token' in step) token.value = step.token;
  if ('admin' in step) admin.value = step.admin;
  (el.l || []).forEach((fn) => fn({ target: token }));
  out.push(snap());
}
console.log(JSON.stringify({ initial, steps: out }));
"""


def _run(tmp_path, token, admin, steps, **extra):
    src = tmp_path / "s.js"
    src.write_text(webui.SCRIPT.replace("<script>", "").replace("</script>", ""),
                   encoding="utf-8")
    harness = tmp_path / "h.js"
    harness.write_text(_HARNESS, encoding="utf-8")
    out = subprocess.run(
        [_NODE, str(harness),
         json.dumps({"token": token, "admin": admin, "steps": steps, **extra}), str(src)],
        capture_output=True, text=True, check=True).stdout
    return json.loads(out)


@needs_node
def test_nothing_shows_while_the_fields_match_the_loaded_values(tmp_path):
    out = _run(tmp_path, "", "4242", [{}])
    assert out["initial"] == {"hidden": True, "what": "", "label": "Save"}
    assert out["steps"] == [out["initial"]]


@needs_node
def test_a_changed_token_shows_the_warning_and_relabels_save(tmp_path):
    out = _run(tmp_path, "", "4242", [{"token": "5:new"}])
    assert out["steps"][0] == {
        "hidden": False, "what": "the bot token", "label": "Save and restart"}


@needs_node
def test_a_changed_admin_id_names_it(tmp_path):
    out = _run(tmp_path, "", "4242", [{"admin": "9"}])
    assert out["steps"][0]["what"] == "the Admin Telegram user ID"
    assert out["steps"][0]["label"] == "Save and restart"


@needs_node
def test_both_changed_names_both(tmp_path):
    out = _run(tmp_path, "", "4242", [{"token": "5:new", "admin": "9"}])
    assert out["steps"][0]["what"] == \
        "the bot token and the Admin Telegram user ID"


@needs_node
def test_changing_the_fields_back_removes_the_warning(tmp_path):
    out = _run(tmp_path, "", "4242",
               [{"token": "5:new", "admin": "9"}, {"token": ""}, {"admin": "4242"}])
    assert out["steps"][1]["what"] == "the Admin Telegram user ID"
    assert out["steps"][2] == {"hidden": True, "what": "", "label": "Save"}


@needs_node
def test_spaces_around_an_unchanged_value_do_not_count(tmp_path):
    out = _run(tmp_path, "", "4242", [{"admin": " 4242 "}, {"token": "  "}])
    assert all(s["hidden"] for s in out["steps"])


async def test_only_the_two_fields_are_watched_for_changes(client):
    html = await _page(client, "/admin/telegram")
    tags = re.findall(r"<(\w+)[^>]*data-restart-label=", html.replace(webui.SCRIPT, ""))
    names = re.findall(r'<input[^>]*name="(\w+)"[^>]*data-restart-label=',
                       html.replace(webui.SCRIPT, ""))
    assert tags == ["input", "input"]
    assert set(names) == {"telegram_bot_token", "admin_telegram_id"}


@needs_node
def test_a_typed_id_still_warns_after_a_failed_save_re_renders_the_page(tmp_path):
    # The re-render puts the typed ID in the field as its default value.
    out = _run(tmp_path, "", "4242", [{}], shown="9")
    assert out["initial"] == {
        "hidden": False, "what": "the Admin Telegram user ID",
        "label": "Save and restart"}


@needs_node
def test_a_value_the_browser_restores_after_load_shows_the_warning(tmp_path):
    out = _run(tmp_path, "", "4242", [], restore="9")
    assert out["initial"]["hidden"] is True
    assert out["steps"][0]["hidden"] is False
    assert out["steps"][0]["label"] == "Save and restart"
