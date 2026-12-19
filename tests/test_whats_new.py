"""What's new, Admin side: the startup rule that decides whether the Admin gets
a DM after an update, what it covers, and when the store remembers it."""
from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest, Forbidden

import bot.app as app_mod
from bot.whats_new import ADMIN_MARK, USERS_MARK, announce_whats_new

ADMIN = 999

LOG = """# Changelog

## [Unreleased]

### Added

- **Not out yet**: x

## [0.27.0] - 2026-03-03

### Added

- **Three**: x

## [0.26.0] - 2026-03-02

### Fixed

- **Two**: x

## [0.25.0] - 2026-03-01

### Changed

- **One**: x

## [0.24.0] - 2026-02-01

### Added

- **Zero**: x
"""


@pytest.fixture
def changelog(tmp_path):
    p = tmp_path / "CHANGELOG.md"
    p.write_text(LOG, encoding="utf-8")
    return p


def _app(store, send=None):
    bot = SimpleNamespace(send_message=send or AsyncMock(
        return_value=SimpleNamespace(message_id=1)))
    return SimpleNamespace(bot=bot,
                           bot_data={"store": store, "admin_id": ADMIN})


async def _link(store, tid=5):
    await store.link_with_plex(telegram_id=tid, seerr_id=tid,
                               seerr_display=f"u{tid}", plex_token="t",
                               plex_uuid="u", plex_username=f"p{tid}")


def _text(app):
    return app.bot.send_message.await_args.kwargs["text"]


async def test_a_new_install_sets_both_marks_and_sends_nothing(fresh_store, changelog):
    app = _app(fresh_store)
    await announce_whats_new(app, "0.27.0", changelog)
    app.bot.send_message.assert_not_awaited()
    assert await fresh_store.get_poller_mark(ADMIN_MARK) == "0.27.0"
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.27.0"


async def test_an_upgrade_from_before_the_feature_covers_the_current_release_only(
        fresh_store, changelog):
    await _link(fresh_store)
    app = _app(fresh_store)
    await announce_whats_new(app, "0.27.0", changelog)
    app.bot.send_message.assert_awaited_once()
    text = _text(app)
    assert "Three" in text and "Two" not in text and "One" not in text
    assert text.splitlines()[0] == "🆕 What's new in Usher 0.27.0"
    assert await fresh_store.get_poller_mark(ADMIN_MARK) == "0.27.0"
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.26.0"


async def test_the_dm_is_html_to_the_admin_ends_with_nothing_for_users_and_has_no_buttons(
        fresh_store, changelog):
    await _link(fresh_store)
    app = _app(fresh_store)
    await announce_whats_new(app, "0.27.0", changelog)
    kwargs = app.bot.send_message.await_args.kwargs
    assert kwargs["chat_id"] == ADMIN
    assert kwargs["parse_mode"] == "HTML"
    assert kwargs.get("reply_markup") is None
    assert kwargs["text"].endswith("Nothing for users this time.")


async def test_the_same_version_sends_nothing(fresh_store, changelog):
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.27.0")
    await _link(fresh_store)
    app = _app(fresh_store)
    await announce_whats_new(app, "0.27.0", changelog)
    app.bot.send_message.assert_not_awaited()
    assert await fresh_store.get_poller_mark(USERS_MARK) is None


async def test_a_downgrade_sets_both_marks_and_sends_nothing(fresh_store, changelog):
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.27.0")
    await _link(fresh_store)
    app = _app(fresh_store)
    await announce_whats_new(app, "0.25.0", changelog)
    app.bot.send_message.assert_not_awaited()
    assert await fresh_store.get_poller_mark(ADMIN_MARK) == "0.25.0"
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.25.0"


async def test_skipped_versions_get_one_dm_covering_all_three(fresh_store, changelog):
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.24.0")
    app = _app(fresh_store)
    await announce_whats_new(app, "0.27.0", changelog)
    app.bot.send_message.assert_awaited_once()
    text = _text(app)
    assert text.splitlines()[0] == "🆕 What's new in Usher 0.27.0 (from 0.24.0)"
    assert all(h in text for h in ("One", "Two", "Three"))
    assert "Zero" not in text
    assert await fresh_store.get_poller_mark(ADMIN_MARK) == "0.27.0"


async def test_ten_is_after_nine_when_comparing_marks(fresh_store, tmp_path):
    p = tmp_path / "CHANGELOG.md"
    p.write_text("## [0.10.0] - 2026-01-02\n\n### Added\n\n- **Ten**: x\n\n"
                 "## [0.9.0] - 2026-01-01\n\n### Added\n\n- **Nine**: x\n",
                 encoding="utf-8")
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.9.0")
    app = _app(fresh_store)
    await announce_whats_new(app, "0.10.0", p)
    assert "Ten" in _text(app)


async def test_the_mark_is_written_only_after_the_dm_went_out(fresh_store, changelog):
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.24.0")
    seen = []

    async def send(**kwargs):
        seen.append(await fresh_store.get_poller_mark(ADMIN_MARK))
        return SimpleNamespace(message_id=1)

    await announce_whats_new(_app(fresh_store, send), "0.27.0", changelog)
    assert seen == ["0.24.0"]
    assert await fresh_store.get_poller_mark(ADMIN_MARK) == "0.27.0"


@pytest.mark.parametrize("exc", [Forbidden("blocked"), BadRequest("chat not found"),
                                 RuntimeError("boom")])
async def test_a_failed_dm_leaves_the_mark_and_does_not_raise(
        fresh_store, changelog, exc):
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.24.0")
    app = _app(fresh_store, AsyncMock(side_effect=exc))
    await announce_whats_new(app, "0.27.0", changelog)
    assert await fresh_store.get_poller_mark(ADMIN_MARK) == "0.24.0"


async def test_a_missing_changelog_warns_sends_nothing_and_keeps_the_mark(
        fresh_store, tmp_path, caplog):
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.24.0")
    app = _app(fresh_store)
    with caplog.at_level(logging.WARNING, logger="usher"):
        await announce_whats_new(app, "0.27.0", tmp_path / "nope.md")
    app.bot.send_message.assert_not_awaited()
    assert await fresh_store.get_poller_mark(ADMIN_MARK) == "0.24.0"
    assert any("CHANGELOG" in r.message for r in caplog.records)


async def test_an_unreadable_changelog_warns_sends_nothing_and_keeps_the_mark(
        fresh_store, tmp_path, caplog):
    p = tmp_path / "CHANGELOG.md"
    p.write_bytes(b"\xff\xfe\x00bad")
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.24.0")
    app = _app(fresh_store)
    with caplog.at_level(logging.WARNING, logger="usher"):
        await announce_whats_new(app, "0.27.0", p)
    app.bot.send_message.assert_not_awaited()
    assert await fresh_store.get_poller_mark(ADMIN_MARK) == "0.24.0"
    assert any("CHANGELOG" in r.message for r in caplog.records)


async def test_a_version_with_no_changelog_section_sends_nothing_and_keeps_the_mark(
        fresh_store, changelog, caplog):
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.24.0")
    app = _app(fresh_store)
    with caplog.at_level(logging.WARNING, logger="usher"):
        await announce_whats_new(app, "0.28.0", changelog)
    app.bot.send_message.assert_not_awaited()
    assert await fresh_store.get_poller_mark(ADMIN_MARK) == "0.24.0"
    assert any("0.28.0" in r.message for r in caplog.records)


async def test_an_unparseable_mark_with_linked_users_is_an_upgrade(
        fresh_store, changelog):
    await fresh_store.set_poller_mark(ADMIN_MARK, "garbage")
    await _link(fresh_store)
    app = _app(fresh_store)
    await announce_whats_new(app, "0.27.0", changelog)
    text = _text(app)
    assert "Three" in text and "Two" not in text
    assert await fresh_store.get_poller_mark(ADMIN_MARK) == "0.27.0"


async def test_an_unparseable_mark_with_no_linked_users_is_a_new_install(
        fresh_store, changelog):
    await fresh_store.set_poller_mark(ADMIN_MARK, "garbage")
    app = _app(fresh_store)
    await announce_whats_new(app, "0.27.0", changelog)
    app.bot.send_message.assert_not_awaited()
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.27.0"


async def test_an_unparseable_current_version_sends_nothing(fresh_store, changelog):
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.24.0")
    app = _app(fresh_store)
    await announce_whats_new(app, "dev", changelog)
    app.bot.send_message.assert_not_awaited()
    assert await fresh_store.get_poller_mark(ADMIN_MARK) == "0.24.0"


async def test_a_store_failure_does_not_stop_startup(changelog):
    store = SimpleNamespace(get_poller_mark=AsyncMock(side_effect=RuntimeError("db")))
    app = _app(store)
    await announce_whats_new(app, "0.27.0", changelog)
    app.bot.send_message.assert_not_awaited()


class _FailingSecondWrite:
    """A store whose second set_poller_mark call fails, once."""

    def __init__(self, store):
        self._store = store
        self._calls = 0

    def __getattr__(self, name):
        return getattr(self._store, name)

    async def set_poller_mark(self, key, value):
        self._calls += 1
        if self._calls == 2:
            raise RuntimeError("db went away")
        await self._store.set_poller_mark(key, value)


async def test_a_new_install_whose_second_mark_write_fails_sets_both_next_start(
        fresh_store, changelog):
    await announce_whats_new(_app(_FailingSecondWrite(fresh_store)), "0.27.0",
                             changelog)
    app = _app(fresh_store)
    await announce_whats_new(app, "0.27.0", changelog)
    app.bot.send_message.assert_not_awaited()
    assert await fresh_store.get_poller_mark(ADMIN_MARK) == "0.27.0"
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.27.0"


async def test_a_downgrade_whose_second_mark_write_fails_sets_both_next_start(
        fresh_store, changelog):
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.27.0")
    await announce_whats_new(_app(_FailingSecondWrite(fresh_store)), "0.25.0",
                             changelog)
    app = _app(fresh_store)
    await announce_whats_new(app, "0.25.0", changelog)
    app.bot.send_message.assert_not_awaited()
    assert await fresh_store.get_poller_mark(ADMIN_MARK) == "0.25.0"
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.25.0"


async def test_post_init_sends_it_after_the_online_dm_and_before_resuming_broadcasts(
        monkeypatch):
    order: list[str] = []

    async def noop(*a, **k):
        return None

    def sync_noop(*a, **k):
        return None

    async def send(**kwargs):
        order.append("online" if "Bot is online" in kwargs["text"] else "other")

    async def whats_new(app, version):
        order.append("whats_new")

    async def resume(app):
        order.append("resume")

    async def checks(app):
        return {}

    async def runner(*a, **k):
        return object()

    for name, fn in (("_register_commands", noop), ("_register_profile", noop),
                     ("attach_webhook", sync_noop), ("attach_webui", sync_noop),
                     ("start_http_server", runner), ("_check_connections", checks),
                     ("announce_whats_new", whats_new),
                     ("resume_broadcasts", resume)):
        monkeypatch.setattr(app_mod, name, fn)
    monkeypatch.setattr(app_mod, "format_status", lambda summary: "")
    settings = SimpleNamespace(telegram_bot_token="t", admin_telegram_id=ADMIN,
                               webhook_secret="", usher_public_url="")
    store = SimpleNamespace(
        prune_autofix_history=AsyncMock(return_value=(0, 0)),
        count_decrypt_failures=AsyncMock(return_value=0))
    app = SimpleNamespace(
        bot=SimpleNamespace(send_message=send),
        bot_data={"settings_store": SimpleNamespace(settings=settings),
                  "store": store, "admin_id": ADMIN, "session_secret": "s",
                  "data_dir": Path("."), "settings_path": Path("."),
                  "db_path": ".", "trusted_proxies": [], "http_port": 8080,
                  "http_bind": "127.0.0.1"})
    await app_mod._post_init(app)
    assert order == ["online", "whats_new", "resume"]


def test_the_dockerfile_copies_the_changelog_to_dot_slash_changelog():
    from bot.release_notes import CHANGELOG_PATH
    lines = Path(CHANGELOG_PATH.parent / "Dockerfile").read_text(
        encoding="utf-8").splitlines()
    assert any(ln.split()[:3] == ["COPY", "CHANGELOG.md", "./CHANGELOG.md"]
               for ln in lines)
