"""What's new, Users side: the Admin DM's "Users will get:" and buttons, the
Users mark, Send to users (the Broadcast job under a What's new header) and
Don't send."""
from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest, Forbidden

import bot.broadcast as bc
import bot.shared as shared
import bot.whats_new as wn
from bot.broadcast import resume_broadcasts, run_broadcast
from bot.callback_prefixes import HUB_OPEN, WHATS_NEW_SEND, WHATS_NEW_SKIP
from bot.whats_new import (ADMIN_MARK, USERS_MARK, announce_whats_new,
                           whats_new_send, whats_new_skip)
from store import UserStore

from tests._handler_harness import make_ctx, make_update

ADMIN = 999


def _log(*releases: tuple[str, str]) -> str:
    out = "# Changelog\n\n## [Unreleased]\n\n### Added\n\n- **Later**: x\n\n"
    for version, note in releases:
        users = f"\n### For users\n\n- {note}\n" if note else ""
        out += (f"## [{version}] - 2026-01-01\n\n### Added\n\n"
                f"- **H{version}**: x\n{users}\n")
    return out


LOG = _log(("0.27.0", "Note 27 <b>."), ("0.26.0", "Note 26."),
           ("0.25.0", "Note 25."), ("0.24.0", "Note 24."))


@pytest.fixture
def changelog(tmp_path, monkeypatch):
    p = tmp_path / "CHANGELOG.md"
    p.write_text(LOG, encoding="utf-8")
    monkeypatch.setattr(wn, "CHANGELOG_PATH", p)
    return p


@pytest.fixture(autouse=True)
def _no_spacing(monkeypatch):
    monkeypatch.setattr(bc, "BROADCAST_SEND_INTERVAL_S", 0)


def _app(store, send=None):
    bot = SimpleNamespace(send_message=send or AsyncMock(
        return_value=SimpleNamespace(message_id=1)))
    return SimpleNamespace(bot=bot,
                           bot_data={"store": store, "admin_id": ADMIN})


async def _link(store, *ids):
    for tid in ids:
        await store.link_with_plex(telegram_id=tid, seerr_id=tid,
                                   seerr_display=f"u{tid}", plex_token="t",
                                   plex_uuid="u", plex_username=f"p{tid}")


def _kw(app):
    return app.bot.send_message.await_args.kwargs


def _buttons(kwargs):
    markup = kwargs.get("reply_markup")
    if markup is None:
        return []
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def _db(store):
    return sqlite3.connect(store.path)


def _ctx(store):
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["store"] = store
    ctx.bot.send_message = AsyncMock(
        return_value=SimpleNamespace(message_id=700, chat_id=1))
    ctx.bot.edit_message_text = AsyncMock(
        return_value=SimpleNamespace(message_id=200, chat_id=100))
    ctx.application.bot = ctx.bot
    return ctx


@pytest.fixture(autouse=True)
def _running_version(monkeypatch):
    monkeypatch.setattr(wn, "USHER_VERSION", "0.27.0")


def _tap(prefix, version="0.27.0", user_id=ADMIN):
    upd = make_update(callback_data=f"{prefix}:{version}", user_id=user_id)
    upd.callback_query.message.text_html = (
        "🆕 What's new in Usher 0.27.0\n\n<b>Added</b>\n• H\n\n"
        "Users will get:\n• x")
    return upd


async def _drain(ctx):
    for task in list(ctx.application.bot_data.get("broadcast_tasks") or ()):
        await task


# --- the DM -------------------------------------------------------------------

async def test_the_dm_shows_the_user_text_and_two_buttons_carrying_the_version(
        fresh_store, changelog):
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.26.0")
    await fresh_store.set_poller_mark(USERS_MARK, "0.26.0")
    app = _app(fresh_store)
    await announce_whats_new(app, "0.27.0", changelog)
    text = _kw(app)["text"]
    assert text.endswith("Users will get:\n• Note 27 &lt;b&gt;.")
    assert _buttons(_kw(app)) == [f"{WHATS_NEW_SEND}:0.27.0",
                                  f"{WHATS_NEW_SKIP}:0.27.0"]


async def test_a_dm_with_no_user_notes_says_so_and_has_no_buttons(
        fresh_store, tmp_path):
    p = tmp_path / "CHANGELOG.md"
    p.write_text(_log(("0.27.0", ""), ("0.26.0", "Old note.")), encoding="utf-8")
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.26.0")
    await fresh_store.set_poller_mark(USERS_MARK, "0.26.0")
    app = _app(fresh_store)
    await announce_whats_new(app, "0.27.0", p)
    assert _kw(app)["text"].endswith("Nothing for users this time.")
    assert "Users will get" not in _kw(app)["text"]
    assert _buttons(_kw(app)) == []


async def test_an_unanswered_dm_folds_into_the_next(fresh_store, changelog):
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.25.0")
    await fresh_store.set_poller_mark(USERS_MARK, "0.25.0")
    await announce_whats_new(_app(fresh_store), "0.26.0", changelog)
    app = _app(fresh_store)
    await announce_whats_new(app, "0.27.0", changelog)
    text = _kw(app)["text"]
    assert "Note 26." in text and "Note 27" in text
    assert "Note 25." not in text
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.25.0"


async def test_with_no_users_mark_two_unanswered_updates_keep_the_first_ones_notes(
        fresh_store, changelog):
    # Ticket 01 ran at 0.25.0 with no Users mark; 0.26.0 and 0.27.0 follow.
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.25.0")
    await announce_whats_new(_app(fresh_store), "0.26.0", changelog)
    app = _app(fresh_store)
    await announce_whats_new(app, "0.27.0", changelog)
    text = _kw(app)["text"]
    assert all(n in text for n in ("Note 25.", "Note 26.", "Note 27"))
    assert "Note 24." not in text


async def test_an_upgrade_from_before_the_feature_offers_the_current_release_only(
        fresh_store, changelog):
    await _link(fresh_store, 5)
    app = _app(fresh_store)
    await announce_whats_new(app, "0.27.0", changelog)
    text = _kw(app)["text"]
    assert "Note 27" in text and "Note 26." not in text
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.26.0"


async def test_the_baseline_is_zero_when_no_release_is_below(fresh_store, tmp_path):
    p = tmp_path / "CHANGELOG.md"
    p.write_text(_log(("0.1.0", "First.")), encoding="utf-8")
    await _link(fresh_store, 5)
    app = _app(fresh_store)
    await announce_whats_new(app, "0.1.0", p)
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.0.0"
    assert "First." in _kw(app)["text"]


async def test_an_unreadable_users_mark_is_settled_again(fresh_store, changelog):
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.26.0")
    await fresh_store.set_poller_mark(USERS_MARK, "garbage")
    await announce_whats_new(_app(fresh_store), "0.27.0", changelog)
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.25.0"


async def test_the_users_mark_is_written_before_the_dm_goes_out(
        fresh_store, changelog):
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.26.0")
    seen = []

    async def send(**kwargs):
        seen.append(await fresh_store.get_poller_mark(USERS_MARK))
        return SimpleNamespace(message_id=1)

    await announce_whats_new(_app(fresh_store, send), "0.27.0", changelog)
    assert seen == ["0.25.0"]


async def test_a_failed_dm_leaves_the_admin_mark_and_keeps_the_baseline_it_wrote(
        fresh_store, changelog):
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.26.0")
    app = _app(fresh_store, AsyncMock(side_effect=Forbidden("blocked")))
    await announce_whats_new(app, "0.27.0", changelog)
    assert await fresh_store.get_poller_mark(ADMIN_MARK) == "0.26.0"
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.25.0"


async def test_an_existing_users_mark_is_left_alone(fresh_store, changelog):
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.26.0")
    await fresh_store.set_poller_mark(USERS_MARK, "0.24.0")
    await announce_whats_new(_app(fresh_store), "0.27.0", changelog)
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.24.0"


# --- Send to users --------------------------------------------------------------

async def _due(store):
    """A store where the DM for 0.27.0 is out and unanswered."""
    await store.set_poller_mark(ADMIN_MARK, "0.27.0")
    await store.set_poller_mark(USERS_MARK, "0.26.0")


async def test_send_reaches_every_linked_user_but_the_admin_as_html_under_the_header(
        fresh_store, changelog):
    await _link(fresh_store, ADMIN, 1, 2)
    await _due(fresh_store)
    ctx = _ctx(fresh_store)
    upd = _tap(WHATS_NEW_SEND)
    await whats_new_send(upd, ctx)
    await _drain(ctx)
    calls = ctx.bot.send_message.await_args_list
    assert sorted(c.kwargs["chat_id"] for c in calls) == [1, 2]
    for c in calls:
        assert c.kwargs["text"] == "🆕 What's new\n\n• Note 27 &lt;b&gt;."
        assert c.kwargs["parse_mode"] == "HTML"
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.27.0"


async def test_the_text_sent_is_the_text_the_dm_showed(fresh_store, changelog):
    await _link(fresh_store, 1)
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.26.0")
    app = _app(fresh_store)
    await announce_whats_new(app, "0.27.0", changelog)
    shown = _kw(app)["text"].split("Users will get:\n", 1)[1]
    ctx = _ctx(fresh_store)
    await whats_new_send(_tap(WHATS_NEW_SEND), ctx)
    await _drain(ctx)
    assert ctx.bot.send_message.await_args.kwargs["text"] == \
        f"🆕 What's new\n\n{shown}"


async def test_send_edits_the_dm_into_a_sending_note_then_the_whats_new_report(
        fresh_store, changelog):
    await _link(fresh_store, 1, 2, 3)
    await _due(fresh_store)
    ctx = _ctx(fresh_store)

    async def send(chat_id, text, **kw):
        if chat_id == 2:
            raise Forbidden("blocked")
        return SimpleNamespace(message_id=1, chat_id=chat_id)
    ctx.bot.send_message = AsyncMock(side_effect=send)
    upd = _tap(WHATS_NEW_SEND)
    await whats_new_send(upd, ctx)
    assert upd.callback_query.edits[0]["text"].startswith("🆕 Sending to 3")
    assert "reply_markup" not in upd.callback_query.edits[0]
    await _drain(ctx)
    kw = ctx.bot.edit_message_text.await_args.kwargs
    assert kw["message_id"] == upd.callback_query.message.message_id
    assert kw["text"].splitlines()[0] == "🆕 What's new done."
    assert "Sent: 2" in kw["text"] and "Couldn't reach: 1" in kw["text"]
    assert [b.callback_data for r in kw["reply_markup"].inline_keyboard
            for b in r] == [f"{HUB_OPEN}:admin"]


async def test_send_creates_the_whats_new_job_and_sets_the_users_mark(fresh_store, changelog):
    await _link(fresh_store, 1)
    await _due(fresh_store)
    ctx = _ctx(fresh_store)
    await whats_new_send(_tap(WHATS_NEW_SEND), ctx)
    rows = _db(fresh_store).execute(
        "SELECT kind, text FROM broadcasts").fetchall()
    assert rows == [("whats_new", "• Note 27 &lt;b&gt;.")]
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.27.0"
    await _drain(ctx)


async def test_two_taps_at_once_create_one_job_and_the_loser_is_told(
        fresh_store, changelog):
    await _link(fresh_store, 1)
    await _due(fresh_store)
    ctx = _ctx(fresh_store)
    a, b = _tap(WHATS_NEW_SEND), _tap(WHATS_NEW_SEND)
    await asyncio.gather(whats_new_send(a, ctx), whats_new_send(b, ctx))
    await _drain(ctx)
    assert _db(fresh_store).execute(
        "SELECT COUNT(*) FROM broadcasts").fetchone()[0] == 1
    assert ctx.bot.send_message.await_count == 1
    answers = [x.callback_query.answers[-1][0] for x in (a, b)]
    assert "Already handled." in answers


async def test_a_tap_after_send_changes_nothing_and_says_it_was_handled(
        fresh_store, changelog):
    await _link(fresh_store, 1)
    await _due(fresh_store)
    ctx = _ctx(fresh_store)
    await whats_new_send(_tap(WHATS_NEW_SEND), ctx)
    await _drain(ctx)
    again = _tap(WHATS_NEW_SEND)
    skip = _tap(WHATS_NEW_SKIP)
    await whats_new_send(again, ctx)
    await whats_new_skip(skip, ctx)
    assert again.callback_query.answers[-1] == ("Already handled.", True)
    assert skip.callback_query.answers[-1] == ("Already handled.", True)
    assert again.callback_query.edits == [] and skip.callback_query.edits == []
    assert _db(fresh_store).execute(
        "SELECT COUNT(*) FROM broadcasts").fetchone()[0] == 1


async def test_a_tap_for_a_version_that_is_not_running_changes_nothing(
        fresh_store, changelog, monkeypatch):
    await _link(fresh_store, 1)
    await _due(fresh_store)
    monkeypatch.setattr(wn, "USHER_VERSION", "0.28.0")
    ctx = _ctx(fresh_store)
    for fn, prefix in ((whats_new_send, WHATS_NEW_SEND),
                       (whats_new_skip, WHATS_NEW_SKIP)):
        upd = _tap(prefix)
        await fn(upd, ctx)
        assert upd.callback_query.answers[-1][1] is True
        assert upd.callback_query.edits == []
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.26.0"
    assert _db(fresh_store).execute(
        "SELECT COUNT(*) FROM broadcasts").fetchone()[0] == 0


async def test_a_tap_with_no_readable_version_changes_nothing(
        fresh_store, changelog):
    await _link(fresh_store, 1)
    await _due(fresh_store)
    ctx = _ctx(fresh_store)
    upd = make_update(callback_data=WHATS_NEW_SEND, user_id=ADMIN)
    await whats_new_send(upd, ctx)
    assert upd.callback_query.answers[-1] == ("That button is old.", True)
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.26.0"


@pytest.mark.parametrize("fn, prefix", [(whats_new_send, WHATS_NEW_SEND),
                                        (whats_new_skip, WHATS_NEW_SKIP)])
async def test_a_non_admin_or_a_group_tap_is_refused_as_broadcast_refuses(
        fresh_store, changelog, fn, prefix):
    await _link(fresh_store, 1)
    await _due(fresh_store)
    ctx = _ctx(fresh_store)
    other = _tap(prefix, user_id=42)
    await fn(other, ctx)
    assert other.callback_query.answers[-1] == ("Admin only.", True)
    group = _tap(prefix)
    group.effective_chat.type = "group"
    await fn(group, ctx)
    assert group.callback_query.answers[-1] == ("DM me /admin", True)
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.26.0"
    assert _db(fresh_store).execute(
        "SELECT COUNT(*) FROM broadcasts").fetchone()[0] == 0


async def test_send_with_no_other_linked_user_says_so_and_leaves_the_mark(
        fresh_store, changelog):
    await _link(fresh_store, ADMIN)
    await _due(fresh_store)
    ctx = _ctx(fresh_store)
    upd = _tap(WHATS_NEW_SEND)
    await whats_new_send(upd, ctx)
    assert upd.callback_query.answers[-1] == ("No Linked users to send to.", True)
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.26.0"
    assert _db(fresh_store).execute(
        "SELECT COUNT(*) FROM broadcasts").fetchone()[0] == 0


async def test_send_with_an_unreadable_changelog_says_so_and_changes_nothing(
        fresh_store, changelog):
    await _link(fresh_store, 1)
    await _due(fresh_store)
    changelog.write_bytes(b"\xff\xfe\x00bad")
    ctx = _ctx(fresh_store)
    upd = _tap(WHATS_NEW_SEND)
    await whats_new_send(upd, ctx)
    assert "can't read the release notes" in upd.callback_query.answers[-1][0]
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.26.0"
    assert _db(fresh_store).execute(
        "SELECT COUNT(*) FROM broadcasts").fetchone()[0] == 0


async def test_send_with_no_user_notes_left_says_so_and_changes_nothing(
        fresh_store, changelog):
    await _link(fresh_store, 1)
    await _due(fresh_store)
    changelog.write_text(_log(("0.27.0", ""), ("0.26.0", "Old.")),
                         encoding="utf-8")
    ctx = _ctx(fresh_store)
    upd = _tap(WHATS_NEW_SEND)
    await whats_new_send(upd, ctx)
    assert upd.callback_query.answers[-1] == (
        "There is nothing for users to send.", True)
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.26.0"


async def test_send_uses_the_users_mark_as_the_start_of_the_range(
        fresh_store, changelog):
    await _link(fresh_store, 1)
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.27.0")
    await fresh_store.set_poller_mark(USERS_MARK, "0.25.0")
    ctx = _ctx(fresh_store)
    await whats_new_send(_tap(WHATS_NEW_SEND), ctx)
    await _drain(ctx)
    text = ctx.bot.send_message.await_args.kwargs["text"]
    assert "Note 26." in text and "Note 27" in text and "Note 25." not in text


# --- Don't send ---------------------------------------------------------------

async def test_dont_send_sets_the_mark_edits_the_dm_and_a_later_dm_leaves_the_notes_out(
        fresh_store, changelog):
    await _link(fresh_store, 1)
    await _due(fresh_store)
    ctx = _ctx(fresh_store)
    upd = _tap(WHATS_NEW_SKIP)
    await whats_new_skip(upd, ctx)
    assert "Not sent" in upd.callback_query.edits[0]["text"]
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.27.0"
    ctx.bot.send_message.assert_not_called()
    changelog.write_text(LOG.replace("## [0.27.0]", "## [0.28.0]")
                         .replace("Note 27", "Note 28")
                         + "\n## [0.27.0] - 2026-01-01\n\n### For users\n\n"
                           "- Note 27 <b>.\n", encoding="utf-8")
    app = _app(fresh_store)
    await announce_whats_new(app, "0.28.0", changelog)
    assert "Note 27" not in _kw(app)["text"].split("Users will get:")[-1]
    assert "Note 28" in _kw(app)["text"]


async def test_two_skip_taps_at_once_set_the_mark_once_and_tell_the_loser(
        fresh_store, changelog):
    await _due(fresh_store)
    ctx = _ctx(fresh_store)
    a, b = _tap(WHATS_NEW_SKIP), _tap(WHATS_NEW_SKIP)
    await asyncio.gather(whats_new_skip(a, ctx), whats_new_skip(b, ctx))
    edits = len(a.callback_query.edits) + len(b.callback_query.edits)
    answers = [x.callback_query.answers[-1][0] for x in (a, b)]
    assert edits == 1 and "Already handled." in answers


# --- the store -----------------------------------------------------------------

async def test_a_failed_job_creation_leaves_the_mark_as_it_was(fresh_store):
    await fresh_store.set_poller_mark(USERS_MARK, "0.26.0")
    with pytest.raises(Exception):
        await fresh_store.create_whats_new_broadcast(
            USERS_MARK, "0.26.0", "0.27.0", "t", 100, 200, [[1]])
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.26.0"
    assert _db(fresh_store).execute(
        "SELECT COUNT(*) FROM broadcasts").fetchone()[0] == 0


async def test_creating_the_job_with_a_changed_mark_creates_nothing(fresh_store):
    await fresh_store.set_poller_mark(USERS_MARK, "0.27.0")
    got = await fresh_store.create_whats_new_broadcast(
        USERS_MARK, "0.26.0", "0.27.0", "t", 100, 200, [1])
    assert got is None
    assert _db(fresh_store).execute(
        "SELECT COUNT(*) FROM broadcasts").fetchone()[0] == 0


async def test_compare_and_set_treats_a_missing_row_as_none(fresh_store):
    assert await fresh_store.compare_and_set_poller_mark("k", None, "1")
    assert not await fresh_store.compare_and_set_poller_mark("k", None, "2")
    assert await fresh_store.get_poller_mark("k") == "1"


async def test_a_resumed_whats_new_job_keeps_its_kind(fresh_store):
    await fresh_store.create_whats_new_broadcast(
        USERS_MARK, None, "0.27.0", "• x", 100, 200, [1, 2])
    ctx = _ctx(fresh_store)
    await resume_broadcasts(ctx.application)
    await _drain(ctx)
    *sent, report = ctx.bot.send_message.await_args_list
    for c in sent:
        assert c.kwargs["text"] == "🆕 What's new\n\n• x"
        assert c.kwargs["parse_mode"] == "HTML"
    # The headlines are gone after a restart: the DM stays, the report is new.
    ctx.bot.edit_message_text.assert_not_awaited()
    assert report.kwargs["text"].startswith("🆕 What's new done.")


async def test_a_broadcast_row_from_before_the_kind_column_resumes_as_plain_text(
        tmp_db_path: Path, fresh_token_crypto):
    with sqlite3.connect(tmp_db_path) as c:
        c.execute("CREATE TABLE broadcasts (id INTEGER PRIMARY KEY "
                  "AUTOINCREMENT, text TEXT NOT NULL, chat_id INTEGER NOT "
                  "NULL, message_id INTEGER, status TEXT NOT NULL DEFAULT "
                  "'sending', created_at TEXT NOT NULL DEFAULT "
                  "(datetime('now')))")
        c.execute("INSERT INTO broadcasts (text, chat_id, message_id) "
                  "VALUES ('hello *x*', 100, 200)")
        c.execute("CREATE TABLE broadcast_recipients (broadcast_id INTEGER "
                  "NOT NULL, telegram_id INTEGER NOT NULL, status TEXT NOT "
                  "NULL DEFAULT 'pending', PRIMARY KEY (broadcast_id, "
                  "telegram_id))")
        c.execute("INSERT INTO broadcast_recipients (broadcast_id, "
                  "telegram_id) VALUES (1, 7)")
    store = UserStore(tmp_db_path, crypto=fresh_token_crypto)
    ctx = _ctx(store)
    await resume_broadcasts(ctx.application)
    await _drain(ctx)
    kw = ctx.bot.send_message.await_args.kwargs
    assert kw["text"] == "📣 From the Admin\n\nhello *x*"
    assert "parse_mode" not in kw


async def test_a_typed_broadcast_still_goes_out_as_plain_text_under_its_header(
        fresh_store):
    bid = await fresh_store.create_broadcast("hi <b>", 100, 200, [1])
    ctx = _ctx(fresh_store)
    await run_broadcast(ctx.application, bid)
    kw = ctx.bot.send_message.await_args.kwargs
    assert kw["text"] == "📣 From the Admin\n\nhi <b>"
    assert "parse_mode" not in kw
    assert ctx.bot.edit_message_text.await_args.kwargs["text"].startswith(
        "📣 Broadcast done.")


# --- wiring --------------------------------------------------------------------

def test_both_whats_new_prefixes_are_exempt_from_the_button_gate():
    assert {WHATS_NEW_SEND, WHATS_NEW_SKIP} <= shared._GATE_EXEMPT_PREFIXES


def test_the_app_routes_both_taps_to_their_handlers(monkeypatch):
    from unittest.mock import MagicMock

    import bot.app as app_mod
    from telegram.ext import CallbackQueryHandler
    monkeypatch.setattr(app_mod, "_build_clients_from_settings",
                        lambda app: None)
    settings = MagicMock()
    settings.settings.telegram_bot_token = "123:abc"
    settings.settings.admin_telegram_id = ADMIN
    app = app_mod._build_app(settings, b"secret", MagicMock(), MagicMock(),
                             Path("."), Path("settings.json"), ":memory:",
                             8080, "127.0.0.1")
    routes = {h.callback: h.pattern.pattern
              for hs in app.handlers.values() for h in hs
              if isinstance(h, CallbackQueryHandler) and h.pattern}
    assert routes[whats_new_send] == fr"^{WHATS_NEW_SEND}:\d+\.\d+\.\d+$"
    assert routes[whats_new_skip] == fr"^{WHATS_NEW_SKIP}:\d+\.\d+\.\d+$"
    assert app_mod.USHER_VERSION.count(".") == 2  # the tapped version shape


# --- a failure after the claim ------------------------------------------------

async def test_send_still_sends_when_the_answer_raises_after_the_job_is_made(
        fresh_store, changelog):
    await _link(fresh_store, 1, 2)
    await _due(fresh_store)
    ctx = _ctx(fresh_store)
    upd = _tap(WHATS_NEW_SEND)

    async def too_old(text="", show_alert=False):
        raise BadRequest("Query is too old")
    upd.callback_query.answer = too_old
    await whats_new_send(upd, ctx)
    await _drain(ctx)
    assert sorted(c.kwargs["chat_id"]
                  for c in ctx.bot.send_message.await_args_list) == [1, 2]


async def test_send_still_sends_when_the_sending_edit_raises(
        fresh_store, changelog):
    await _link(fresh_store, 1)
    await _due(fresh_store)
    ctx = _ctx(fresh_store)
    upd = _tap(WHATS_NEW_SEND)

    async def broken(text, **kwargs):
        raise BadRequest("message can't be edited")
    upd.callback_query.edit_message_text = broken
    upd.callback_query.message.reply_text = broken
    await whats_new_send(upd, ctx)
    await _drain(ctx)
    assert [c.kwargs["chat_id"]
            for c in ctx.bot.send_message.await_args_list] == [1]


async def test_send_answers_before_the_sending_edit_and_that_before_the_start(
        fresh_store, changelog):
    await _link(fresh_store, 1)
    await _due(fresh_store)
    ctx = _ctx(fresh_store)
    upd = _tap(WHATS_NEW_SEND)
    order: list[str] = []
    real_answer = upd.callback_query.answer
    real_edit = upd.callback_query.edit_message_text

    async def answer(*a, **k):
        order.append("answer")
        return await real_answer(*a, **k)

    async def edit(text, **k):
        order.append("edit")
        return await real_edit(text, **k)
    upd.callback_query.answer = answer
    upd.callback_query.edit_message_text = edit
    real_start = wn.start_broadcast
    wn.start_broadcast = lambda *a: (order.append("start"),
                                     real_start(*a))[1]
    try:
        await whats_new_send(upd, ctx)
    finally:
        wn.start_broadcast = real_start
    await _drain(ctx)
    assert order == ["answer", "edit", "start"]


async def test_skip_still_edits_the_dm_when_the_answer_raises_after_the_mark(
        fresh_store, changelog):
    await _due(fresh_store)
    ctx = _ctx(fresh_store)
    upd = _tap(WHATS_NEW_SKIP)

    async def too_old(text="", show_alert=False):
        raise BadRequest("Query is too old")
    upd.callback_query.answer = too_old
    await whats_new_skip(upd, ctx)
    assert await fresh_store.get_poller_mark(USERS_MARK) == "0.27.0"
    assert "Not sent" in upd.callback_query.edits[0]["text"]


async def test_a_dm_for_a_user_bullet_too_long_to_fit_has_no_buttons(
        fresh_store, tmp_path):
    p = tmp_path / "CHANGELOG.md"
    p.write_text(_log(("0.27.0", "w" * 4000), ("0.26.0", "Old.")),
                 encoding="utf-8")
    await fresh_store.set_poller_mark(ADMIN_MARK, "0.26.0")
    await fresh_store.set_poller_mark(USERS_MARK, "0.26.0")
    app = _app(fresh_store)
    await announce_whats_new(app, "0.27.0", p)
    assert _kw(app)["text"].endswith("Nothing for users this time.")
    assert _buttons(_kw(app)) == []
