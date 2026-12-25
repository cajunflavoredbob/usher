"""Backup and restore use the encryption key path the bot actually runs with
(ENCRYPTION_KEY_PATH), not a hard-coded data_dir/encryption.key."""
from __future__ import annotations

import io
import sqlite3
import zipfile

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from cryptography.fernet import Fernet

import webui
from store import TokenCrypto, UserStore

SECRET = b"0123456789abcdef0123456789abcdef"
_SESSION = webui._make_session_cookie(SECRET, "admin")
CSRF = webui.generate_csrf_token(SECRET, _SESSION.rsplit(".", 1)[-1])


@pytest.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.delenv("USHER_WEBHOOK_SECRET", raising=False)
    monkeypatch.setattr(webui, "schedule_clean_exit", lambda *a, **k: None)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    key_dir = tmp_path / "keys"
    key_dir.mkdir()
    key_path = key_dir / "custom.key"
    key_path.write_bytes(Fernet.generate_key())
    settings_path = data_dir / "settings.json"
    store = webui.SettingsStore(settings_path)
    store.settings.admin.username = "admin"
    store.settings.admin.password_hash = "x"
    store.save()
    app = web.Application()
    webui.attach_webui(
        app, settings_store=store, session_secret=SECRET,
        data_dir=data_dir, settings_path=settings_path,
        db_path=data_dir / "mappings.sqlite", enc_key_path=key_path,
    )
    async with TestClient(TestServer(app)) as c:
        yield c, data_dir, key_path


def _cookies():
    return {webui.SESSION_COOKIE: _SESSION, "usher_csrf": CSRF}


async def test_backup_reads_key_from_custom_path(env):
    client, data_dir, key_path = env
    resp = await client.post("/admin/backup",
                             data={"csrf_token": CSRF, "passphrase": "",
                                   "unencrypted_ok": "1"},
                             cookies=_cookies())
    assert resp.status == 200
    with zipfile.ZipFile(io.BytesIO(await resp.read())) as zf:
        assert zf.read("encryption.key") == key_path.read_bytes()


async def test_restore_writes_key_to_custom_path_and_snapshots_it(env):
    client, data_dir, key_path = env
    old_key = key_path.read_bytes()
    new_key = Fernet.generate_key()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("settings.json", (data_dir / "settings.json").read_bytes())
        zf.writestr("encryption.key", new_key)
    form = {"csrf_token": CSRF, "passphrase": "", "confirm_restore": "1",
            "backup": buf.getvalue()}
    resp = await client.post("/admin/restore", data=form, cookies=_cookies())
    assert resp.status == 200
    assert key_path.read_bytes() == new_key
    assert not (data_dir / "encryption.key").exists()
    snaps = list(data_dir.glob("pre-restore-*/custom.key"))
    assert len(snaps) == 1 and snaps[0].read_bytes() == old_key


async def test_a_save_after_a_restore_does_not_write_over_it(env):
    client, data_dir, key_path = env
    store = client.server.app["settings_store"]
    restored = (data_dir / "settings.json").read_text().replace(
        '"admin"', '"restored-admin"', 1)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("settings.json", restored)
    form = {"csrf_token": CSRF, "passphrase": "", "confirm_restore": "1",
            "backup": buf.getvalue()}
    resp = await client.post("/admin/restore", data=form, cookies=_cookies())
    assert resp.status == 200
    done = await resp.text()
    assert "Refresh" not in done and 'href="../admin"' in done
    # A save thread that was queued before the restore runs now, holding the
    # old in-memory settings: it must not rename over the restored file.
    await store.save_async()
    assert (data_dir / "settings.json").read_text() == restored


async def test_a_restore_failing_after_settings_was_written_restarts(env, monkeypatch):
    client, data_dir, key_path = env
    exits = []
    monkeypatch.setattr(webui, "schedule_clean_exit",
                        lambda *a, **k: exits.append(a))
    real = webui.atomic_write_bytes

    def fail_on_key(path, data, *a, **k):
        if path == key_path:
            raise OSError("disk full")
        return real(path, data, *a, **k)

    monkeypatch.setattr(webui, "atomic_write_bytes", fail_on_key)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("settings.json", (data_dir / "settings.json").read_bytes())
        zf.writestr("encryption.key", Fernet.generate_key())
    form = {"csrf_token": CSRF, "passphrase": "", "confirm_restore": "1",
            "backup": buf.getvalue()}
    resp = await client.post("/admin/restore", data=form, cookies=_cookies())
    assert resp.status == 500
    text = await resp.text()
    assert "partway" in text and "restarting" in text
    # A POST response: a browser refresh would resubmit the restore, so the
    # page links to the panel (a GET) instead.
    assert "Refresh" not in text and 'href="../admin"' in text
    assert exits == [(2.0,)]
    # No settings form to Save over the restored file, no raw exception text,
    # no server path.
    assert "<form" not in text
    assert "disk full" not in text
    assert str(data_dir) not in text and "pre-restore-" not in text


async def test_a_restore_failing_before_any_write_does_not_restart_or_freeze(env, monkeypatch):
    client, data_dir, key_path = env
    store = client.server.app["settings_store"]
    exits = []
    monkeypatch.setattr(webui, "schedule_clean_exit",
                        lambda *a, **k: exits.append(a))

    # The real write_restored: its write fails, so it must not freeze saves.
    def boom(path, data, *a, **k):
        raise OSError("read-only volume")

    import settings as settings_mod
    monkeypatch.setattr(settings_mod, "atomic_write_bytes", boom)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("settings.json", (data_dir / "settings.json").read_bytes())
    form = {"csrf_token": CSRF, "passphrase": "", "confirm_restore": "1",
            "backup": buf.getvalue()}
    resp = await client.post("/admin/restore", data=form, cookies=_cookies())
    assert resp.status == 500
    assert "partway" not in await resp.text()
    assert exits == []
    store.settings.admin.username = "after"
    await store.save_async()
    assert '"after"' in (data_dir / "settings.json").read_text()


def _plain_backup(data_dir):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("settings.json", (data_dir / "settings.json").read_bytes())
    return buf.getvalue()


async def test_a_restore_without_the_confirm_field_is_refused_and_changes_nothing(env):
    client, data_dir, key_path = env
    before = (data_dir / "settings.json").read_bytes()
    form = {"csrf_token": CSRF, "passphrase": "", "backup": _plain_backup(data_dir)}
    resp = await client.post("/admin/restore", data=form, cookies=_cookies())
    assert resp.status == 400
    assert ("Tick the box to confirm that Restore overwrites your current "
            "settings and data.") in await resp.text()
    assert (data_dir / "settings.json").read_bytes() == before
    assert not list(data_dir.glob("pre-restore-*"))


async def test_the_restore_form_has_a_required_confirm_checkbox(env):
    client, data_dir, key_path = env
    html = await (await client.get("/admin/backup", cookies=_cookies())).text()
    assert 'name="confirm_restore" value="1" required' in html


async def test_the_backup_page_carries_the_pop_up_warnings_script(env):
    client, data_dir, key_path = env
    html = await (await client.get("/admin/backup", cookies=_cookies())).text()
    # The panel sends no Content-Security-Policy, so its inline script runs.
    assert "Content-Security-Policy" not in (await client.get(
        "/admin/backup", cookies=_cookies())).headers
    assert "window.confirm" in html
    assert 'data-confirm="Restore overwrites your current settings and data. Continue?"' in html
    assert ('data-confirm="This backup has no passphrase, so it holds every key '
            'and token in plain text. Download anyway?"') in html
    assert 'data-confirm-when-empty="passphrase"' in html
    assert 'id="plain-text-warning"' in html


async def test_the_restore_warning_is_said_once_and_keeps_the_snapshot_line(env):
    client, data_dir, key_path = env
    html = await (await client.get("/admin/backup", cookies=_cookies())).text()
    assert "A snapshot is saved first." in html
    assert html.count("overwrites my current settings and data") == 0
    assert "I understand this overwrites" not in html


def _run_confirm_script(tmp_path, passphrase, answer):
    import json
    import pathlib
    import shutil
    import subprocess
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    src = tmp_path / "s.js"
    src.write_text(webui.SCRIPT.replace("<script>", "").replace("</script>", ""),
                   encoding="utf-8")
    harness = pathlib.Path(__file__).parent / "_confirm_harness.js"
    out = subprocess.run([node, str(harness), str(src), passphrase, answer],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def test_ok_on_the_pop_up_ticks_the_box_and_lets_the_form_submit(tmp_path):
    out = _run_confirm_script(tmp_path, "", "yes")
    assert out["asked"] == 1 and not out["prevented"] and out["checked"]
    # The pop-up replaces the box, so the box is hidden and not required.
    assert out["hiddenBox"] and not out["required"]


def test_cancel_on_the_pop_up_stops_the_submit_and_ticks_nothing(tmp_path):
    out = _run_confirm_script(tmp_path, "", "no")
    assert out["asked"] == 1 and out["prevented"] and not out["checked"]


def test_a_typed_passphrase_skips_the_pop_up_and_hides_the_plain_text_note(tmp_path):
    out = _run_confirm_script(tmp_path, "a-long-passphrase", "no")
    assert out["asked"] == 0 and not out["prevented"]
    assert out["warningHidden"] is True
    # A case that starts with an empty field shows the note visible, then
    # hides it after typing.
    empty = _run_confirm_script(tmp_path, "", "yes")
    assert empty["warningHidden"] is False and empty["warningAfterTyping"] is True


async def test_a_backup_from_before_the_plex_account_id_restores(env):
    client, data_dir, key_path = env
    old = data_dir.parent / "old.sqlite"
    with sqlite3.connect(old) as c:
        c.execute(
            "CREATE TABLE user_mapping (telegram_id INTEGER PRIMARY KEY, "
            "seerr_id INTEGER NOT NULL, seerr_display TEXT NOT NULL, "
            "linked_at TEXT NOT NULL DEFAULT (datetime('now')), "
            "plex_token_enc TEXT, plex_uuid TEXT, plex_username TEXT)")
        c.execute("INSERT INTO user_mapping (telegram_id, seerr_id, "
                  "seerr_display, plex_username) VALUES (42, 7, 'U', 'sam')")
        c.execute("PRAGMA user_version = 8")
    c.close()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.write(old, "mappings.sqlite")
    form = {"csrf_token": CSRF, "passphrase": "", "confirm_restore": "1",
            "backup": buf.getvalue()}
    resp = await client.post("/admin/restore", data=form, cookies=_cookies())
    assert resp.status == 200
    store = UserStore(data_dir / "mappings.sqlite",
                      crypto=TokenCrypto(key_path=key_path))
    link = await store.get(42)
    assert (link.plex_username, link.plex_account_id) == ("sam", None)
