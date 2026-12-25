"""Watch history is matched by the Linked User's Plex account id (#215), with a
safe name match only for a Link made before the id was saved, while plex.tv is
failing transiently."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from bot import history_user as history_user_mod
from bot.auto_follow import run_auto_follow
from bot.mystats_cmd import UNKNOWN_USER_MSG, cmd_mystats
from bot.ticket_flow import _reporter_tip
from bot.webhook_handlers import handle_seerr_reported
from http_util import PermanentAPIError, TransientAPIError
from plex import PlexClient, PlexUser
from seerr import IssueListItem
from store import UserStore
from tests._handler_harness import make_ctx, make_link, make_update

USER, OTHER_TG, ADMIN = 42, 43, 999
MINE, THEIRS = 111111, 222222


def _row(user_id, username="sam", **kw):
    return {"user_id": user_id, "username": username, **kw}


def _tau(users, history=()):
    return SimpleNamespace(
        get_users=AsyncMock(return_value=users),
        get_user_watch_time_stats=AsyncMock(return_value=[]),
        get_home_stats=AsyncMock(return_value=[]),
        get_history=AsyncMock(return_value=list(history)),
        get_metadata=AsyncMock(return_value={"guids": ["tmdb://5"]}),
        get_stream_data=AsyncMock(return_value={
            "transcode_decision": "transcode", "video_decision": "transcode",
            "player": "Den TV"}))


def _plex(account_id=MINE):
    return SimpleNamespace(get_user=AsyncMock(return_value=PlexUser(
        uuid="u", username="sam", id=account_id)))


def _failing(exc):
    return SimpleNamespace(get_user=AsyncMock(side_effect=exc))


def _down():
    return _failing(TransientAPIError(f"account {MINE} unreachable"))


def _refusing():
    return _failing(PermanentAPIError("no", status_code=401))


async def _link(store, telegram_id=USER, *, account_id=None, username="sam",
                token="tok"):
    await store.link_with_plex(
        telegram_id=telegram_id, seerr_id=telegram_id, seerr_display="U",
        plex_token=token, plex_uuid="u", plex_username=username,
        plex_account_id=account_id)


async def _mystats(store, tau, plex):
    """(reply, watch history user ids read) of one /mystats."""
    ctx = make_ctx(admin_id=ADMIN, bot_data_overrides={
        "store": store, "tautulli": tau, "plex": plex})
    upd = make_update(text="/mystats", user_id=USER)
    await cmd_mystats(upd, ctx)
    read = [c.args[0] for c in tau.get_user_watch_time_stats.call_args_list]
    return upd.effective_message.reply_calls[-1]["text"], read


# --- saving the id ---------------------------------------------------------------


async def test_plex_get_user_reads_the_numeric_account_id(tmp_path):
    client = PlexClient(client_id_path=tmp_path / "client_id")
    await client._http.aclose()
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={
            "id": MINE, "uuid": "u", "username": "sam"})))
    assert (await client.get_user("tok")).id == MINE
    await client.close()


async def test_a_new_link_saves_the_account_id(fresh_store):
    from bot.link_flow import _finalize_link
    ctx = make_ctx(admin_id=ADMIN, bot_data_overrides={
        "store": fresh_store, "plex": _plex()})
    ctx.bot_data["seerr"].login_with_plex = AsyncMock(return_value=(7, "S"))
    await _finalize_link(make_update(user_id=USER), ctx, "tok")
    assert (await fresh_store.get(USER)).plex_account_id == MINE


async def test_a_relink_with_a_failed_lookup_drops_the_old_account_id(
        fresh_store):
    await _link(fresh_store, account_id=MINE)
    await _link(fresh_store, account_id=None, username="", token="new")
    assert (await fresh_store.get(USER)).plex_account_id is None


# --- matching by id --------------------------------------------------------------


async def test_mystats_picks_the_users_own_row_by_id(fresh_store):
    await _link(fresh_store, account_id=MINE)
    _, read = await _mystats(
        fresh_store, _tau([_row(THEIRS), _row(MINE)]), _plex())
    assert read == [MINE]


async def test_after_a_rename_the_users_own_history_is_shown(fresh_store):
    await _link(fresh_store, account_id=MINE)
    tau = _tau([_row(THEIRS, "sam"), _row(MINE, "renamed")])
    _, read = await _mystats(fresh_store, tau, _plex())
    assert read == [MINE]


async def test_a_saved_id_with_no_row_shows_nothing(fresh_store):
    await _link(fresh_store, account_id=MINE)
    text, read = await _mystats(fresh_store, _tau([_row(THEIRS)]), _plex())
    assert read == [] and text == UNKNOWN_USER_MSG
    assert "Run /link again" in text


async def test_the_subscriptions_job_reads_the_users_own_row(fresh_store):
    await _link(fresh_store, account_id=MINE)
    tau = _tau([_row(THEIRS), _row(MINE)])
    await _run_job(fresh_store, tau, _plex())
    assert [c.kwargs["user_id"] for c in tau.get_history.call_args_list
            ] == [MINE]


async def _run_job(store, tau, plex):
    ctx = make_ctx(admin_id=ADMIN, bot_data_overrides={
        "store": store, "tautulli": tau, "plex": plex})
    await run_auto_follow(ctx.application)


# --- a Link from before the upgrade ----------------------------------------------


async def test_an_old_link_gains_its_id_from_its_token(fresh_store):
    await _link(fresh_store)
    plex = _plex()
    _, read = await _mystats(
        fresh_store, _tau([_row(THEIRS), _row(MINE)]), plex)
    assert read == [MINE]
    plex.get_user.assert_awaited_once_with("tok")
    assert (await fresh_store.get(USER)).plex_account_id == MINE


async def test_the_job_fills_ids_even_with_automatic_subscriptions_off(
        fresh_store):
    await _link(fresh_store)
    await fresh_store.set_pref(USER, "auto_follow", False)
    await _run_job(fresh_store, _tau([]), _plex())
    assert (await fresh_store.get(USER)).plex_account_id == MINE


async def test_an_id_read_with_a_replaced_token_is_not_saved(fresh_store):
    await _link(fresh_store, token="new")
    assert not await fresh_store.set_plex_account_id(USER, "old", THEIRS)
    assert (await fresh_store.get(USER)).plex_account_id is None


async def test_an_old_link_with_one_active_name_match_keeps_working(
        fresh_store):
    await _link(fresh_store)
    tau = _tau([_row(THEIRS, is_active=0), _row(MINE, is_active=1)])
    _, read = await _mystats(fresh_store, tau, _down())
    assert read == [MINE]


async def test_two_active_rows_with_the_name_show_nothing(fresh_store):
    await _link(fresh_store)
    text, read = await _mystats(
        fresh_store, _tau([_row(MINE), _row(THEIRS)]), _down())
    assert read == [] and text == UNKNOWN_USER_MSG


async def test_only_an_inactive_row_with_the_name_shows_nothing(fresh_store):
    await _link(fresh_store)
    text, read = await _mystats(
        fresh_store, _tau([_row(THEIRS, is_active=0)]), _down())
    assert read == [] and text == UNKNOWN_USER_MSG


async def test_a_name_row_saved_as_another_links_account_shows_nothing(
        fresh_store):
    await _link(fresh_store)
    await _link(fresh_store, OTHER_TG, account_id=THEIRS, username="newname")
    text, read = await _mystats(fresh_store, _tau([_row(THEIRS)]), _down())
    assert read == [] and text == UNKNOWN_USER_MSG


async def test_the_job_fills_every_id_before_matching_a_name(fresh_store):
    # USER's id lookup fails; OTHER_TG's Link gives THEIRS, so the
    # only row named "sam" is not USER's.
    await _link(fresh_store, token="bad")
    await _link(fresh_store, OTHER_TG, username="newname", token="good")

    async def get_user(token):
        if token == "bad":
            raise TransientAPIError("unreachable")
        return PlexUser(uuid="u", username="newname", id=THEIRS)

    tau = _tau([_row(THEIRS)])
    await fresh_store.set_pref(OTHER_TG, "auto_follow", False)
    await _run_job(fresh_store, tau, SimpleNamespace(get_user=get_user))
    tau.get_history.assert_not_called()


async def test_a_failed_id_read_logs_no_account_id(fresh_store, caplog):
    await _link(fresh_store)
    with caplog.at_level(logging.DEBUG, logger="usher"):
        await _mystats(fresh_store, _tau([_row(MINE)]), _down())
    assert "account id" in caplog.text
    assert str(MINE) not in caplog.text


# --- when the name may not stand in ----------------------------------------------


@pytest.mark.parametrize("plex", [
    _refusing(),
    _failing(PermanentAPIError("no", status_code=403)),
    _failing(PermanentAPIError("unreadable reply")),
    _plex(account_id=None),
], ids=["401", "403", "unreadable", "no id in reply"])
async def test_a_lookup_that_fails_for_good_gives_no_name_match(
        fresh_store, plex):
    await _link(fresh_store)
    tau = _tau([_row(MINE)])
    text, read = await _mystats(fresh_store, tau, plex)
    assert read == [] and text == UNKNOWN_USER_MSG
    await _run_job(fresh_store, tau, plex)
    tau.get_history.assert_not_called()


async def test_a_401_from_plex_tv_gives_no_name_match(fresh_store, tmp_path):
    client = PlexClient(client_id_path=tmp_path / "client_id")
    await client._http.aclose()
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(401)))
    await _link(fresh_store)
    text, read = await _mystats(fresh_store, _tau([_row(MINE)]), client)
    assert read == [] and text == UNKNOWN_USER_MSG
    await client.close()


@pytest.mark.parametrize("token", [None, ""])
async def test_a_link_with_no_readable_token_gives_no_name_match(token):
    link = make_link(plex_token=token, plex_username="sam")
    tau = _tau([_row(MINE)])
    store = SimpleNamespace(saved_plex_account_ids=AsyncMock(return_value=set()))
    assert await history_user_mod.history_user(
        {"plex": _plex(), "store": store}, tau, link) is None


async def test_a_transport_error_still_gives_the_name_match(fresh_store):
    await _link(fresh_store)
    _, read = await _mystats(
        fresh_store, _tau([_row(MINE)]),
        _failing(httpx.ConnectError("down")))
    assert read == [MINE]


async def test_a_hanging_plex_tv_is_cut_off_and_the_name_match_used(
        fresh_store, monkeypatch):
    monkeypatch.setattr(history_user_mod, "PLEX_ID_TIMEOUT_S", 0.05)

    async def get_user(token):
        await asyncio.sleep(2)
        return PlexUser(uuid="u", username="sam", id=THEIRS)

    await _link(fresh_store)
    _, read = await _mystats(
        fresh_store, _tau([_row(MINE)]), SimpleNamespace(get_user=get_user))
    assert read == [MINE]


async def test_an_id_that_cannot_be_saved_is_still_used(fresh_store):
    await _link(fresh_store)
    fresh_store.set_plex_account_id = AsyncMock(side_effect=OSError("disk"))
    _, read = await _mystats(
        fresh_store, _tau([_row(THEIRS), _row(MINE)]), _plex())
    assert read == [MINE]


# --- last_play -------------------------------------------------------------------


def _issue(**kw):
    d = dict(id=38, issue_type=1, status=1, created_at="2026-06-16T00:00:00Z",
             tmdb_id=555, media_type="movie", problem_season=None,
             problem_episode=None, created_by="Rep", description="stutters",
             rating_key="100", created_by_email="x@example.com",
             created_by_plex_username="sam", created_by_id=USER)
    d.update(kw)
    return IssueListItem(**d)


async def _admin_dm(store, users, plex=None):
    tau = _tau(users, history=[{"row_id": 7}])
    app = make_ctx(admin_id=ADMIN, bot_data_overrides={
        "tautulli": tau, "plex": plex or _down()}).application
    app.bot_data["store"].find_by_seerr_id = store.find_by_seerr_id
    app.bot_data["store"].saved_plex_account_ids = store.saved_plex_account_ids
    app.bot_data["seerr"].get_issue.return_value = _issue()
    await handle_seerr_reported(app, {
        "notification_type": "ISSUE_CREATED", "message": "stutters",
        "issue": {"issue_id": 38, "issue_type": "VIDEO",
                  "reportedBy_username": "Rep"},
        "media": {"media_type": "movie", "tmdbId": 555}})
    read = [c.kwargs["user_id"] for c in tau.get_history.call_args_list]
    return app.bot.send_message.call_args.kwargs["text"], read


async def test_the_admins_playback_lines_use_the_reporters_saved_id(
        fresh_store):
    await _link(fresh_store, account_id=MINE)
    text, read = await _admin_dm(
        fresh_store, [_row(THEIRS, email="x@example.com"), _row(MINE, "new")])
    assert read == [MINE] and "Den TV" in text


@pytest.mark.parametrize("plex, expected", [
    (_down(), [MINE]), (_refusing(), [])], ids=["outage", "refused"])
async def test_playback_lines_for_a_link_with_no_id(
        fresh_store, plex, expected):
    await _link(fresh_store)
    text, read = await _admin_dm(fresh_store, [_row(MINE)], plex)
    assert read == expected and ("Den TV" in text) == bool(expected)


async def test_a_linked_reporter_gets_no_email_match_for_playback_lines(
        fresh_store):
    await _link(fresh_store, account_id=MINE)
    text, read = await _admin_dm(
        fresh_store, [_row(THEIRS, email="x@example.com")])
    assert read == [] and "Den TV" not in text


async def test_the_transcode_tip_reads_the_reporters_own_play():
    tau = _tau([_row(THEIRS), _row(MINE)], history=[{"row_id": 7}])
    link = make_link(telegram_id=USER, plex_username="sam",
                     plex_account_id=MINE)
    ctx = make_ctx(admin_id=ADMIN, link=link,
                   bot_data_overrides={"tautulli": tau})
    ctx.bot_data["seerr"].get_media_rating_key.return_value = "100"
    assert await _reporter_tip(ctx, USER, {"type": "movie", "tmdb_id": 1},
                               None, None, None)
    assert tau.get_history.call_args.kwargs["user_id"] == MINE


# --- the migration ---------------------------------------------------------------


async def test_a_database_from_before_the_id_keeps_its_links(
        tmp_db_path, fresh_token_crypto):
    with sqlite3.connect(tmp_db_path) as c:
        c.execute(
            "CREATE TABLE user_mapping (telegram_id INTEGER PRIMARY KEY, "
            "seerr_id INTEGER NOT NULL, seerr_display TEXT NOT NULL, "
            "linked_at TEXT NOT NULL DEFAULT (datetime('now')), "
            "plex_token_enc TEXT, plex_uuid TEXT, plex_username TEXT)")
        c.execute(
            "INSERT INTO user_mapping (telegram_id, seerr_id, seerr_display, "
            "plex_token_enc, plex_uuid, plex_username) "
            "VALUES (?, 7, 'U', ?, 'u', 'sam')",
            (USER, fresh_token_crypto.encrypt("tok")))
        c.execute("PRAGMA user_version = 8")
    link = await UserStore(tmp_db_path, crypto=fresh_token_crypto).get(USER)
    assert (link.plex_token, link.plex_username, link.plex_account_id) == (
        "tok", "sam", None)
