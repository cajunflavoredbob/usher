"""Tests for Coming soon (#135): who gets it, which Requested titles it lists,
what each message holds, and when each slot sends and what it covers."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from bot import hub
from bot.callback_prefixes import (DIGEST_INFO, FOLLOW_ADD, NOTIFY_OPEN,
                                   SUBSCRIPTION_ADD)
from bot.coming_soon import COMING_SOON_INTRO, run_coming_soon_if_due
from bot.digest import DIGEST_INTRO, run_digest_if_due
from seerr import (MEDIA_STATUS_AVAILABLE, MEDIA_STATUS_BLOCKLISTED,
                   MEDIA_STATUS_DELETED, MEDIA_STATUS_PARTIALLY_AVAILABLE,
                   MEDIA_STATUS_PENDING, MEDIA_STATUS_PROCESSING,
                   MEDIA_STATUS_UNKNOWN, REQUEST_STATUS_APPROVED,
                   REQUEST_STATUS_COMPLETED, REQUEST_STATUS_DECLINED,
                   REQUEST_STATUS_FAILED, REQUEST_STATUS_PENDING, MediaResult,
                   RequestListItem)

from tests._handler_harness import make_ctx

# Every "now" is built in UTC. 2026-11-14 is a Saturday, 2026-11-15 a Sunday.
NOW = datetime(2026, 11, 14, 18, 5, tzinfo=timezone.utc)
NEXT_DAY = NOW + timedelta(days=1)
SUNDAY = datetime(2026, 11, 15, 18, 5, tzinfo=timezone.utc)
RECENT = "2026-11-14T12:00:00.000Z"  # inside the day before NOW


@pytest.fixture(autouse=True)
def _restore_hubs(monkeypatch):
    monkeypatch.setattr(hub, "HUBS", dict(hub.HUBS))


async def _link(store, telegram_id):
    await store.link_with_plex(
        telegram_id=telegram_id, seerr_id=telegram_id, seerr_display="U",
        plex_token="tok", plex_uuid=f"u{telegram_id}",
        plex_username=f"p{telegram_id}")


async def _daily_only(store, telegram_id):
    await store.set_pref(telegram_id, "coming_soon_daily", True)
    await store.set_pref(telegram_id, "coming_soon_weekly", False)


def req(rid, media_type, tmdb_id, created=RECENT, status=REQUEST_STATUS_APPROVED,
        by=100):
    return RequestListItem(id=rid, status=status, media_type=media_type,
                           tmdb_id=tmdb_id, created_at=created,
                           requested_by=f"Person{by}", requested_by_id=by)


class World:
    """The request service as the tests need it: a newest-first list of
    Requests and a table of titles."""

    def __init__(self):
        self.requests: list[RequestListItem] = []
        self.titles: dict[tuple, MediaResult] = {}

    def title(self, media_type, tmdb_id, name=None, status=None, popularity=0):
        self.titles[(media_type, tmdb_id)] = MediaResult(
            media_type, tmdb_id, name or f"Title {tmdb_id}", "", None,
            status=status, popularity=popularity)

    def ask(self, item, name=None, status=None, popularity=0):
        """Add a Request and, unless the title is known, its title."""
        self.requests.append(item)
        if (item.media_type, item.tmdb_id) not in self.titles:
            self.title(item.media_type, item.tmdb_id, name, status, popularity)

    async def list_requests(self, *, filter="all", take=25, skip=0,
                            requested_by=None, as_plex_token=None):
        items = [r for r in self.requests
                 if requested_by is None or r.requested_by_id == requested_by]
        return items[skip:skip + take], len(items)

    async def get_media_result(self, media_type, tmdb_id):
        return self.titles.get((media_type, tmdb_id))


def _ctx(store, world, *, enabled=True, hour=18, daily=True, digest=False):
    ctx = make_ctx(admin_id=999)
    ctx.bot_data["store"] = store
    cfg = ctx.bot_data["settings_store"].settings
    cfg.coming_soon_enabled, cfg.digest_enabled = enabled, digest
    cfg.daily_hour, cfg.daily_on = hour, daily
    cfg.time_zone = "UTC"
    seerr = ctx.bot_data["seerr"]
    seerr.list_requests = AsyncMock(side_effect=world.list_requests)
    seerr.get_media_result = AsyncMock(side_effect=world.get_media_result)
    return ctx


def _sends(ctx):
    return ctx.application.bot.send_message.call_args_list


def _texts(call):
    return call.kwargs["text"]


def _buttons(call):
    return [b for row in call.kwargs["reply_markup"].inline_keyboard
            for b in row]


async def _one_movie_world(store, uid=1, **ask):
    await _link(store, uid)
    await _daily_only(store, uid)
    world = World()
    world.ask(req(1, "movie", 550), "Fight Club", **ask)
    return world


# --- which titles it lists -------------------------------------------------

async def test_it_lists_requested_titles_that_are_not_on_the_server_yet(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    world.ask(req(1, "movie", 1), "No Record")
    world.ask(req(2, "movie", 2), "Unknown One", status=MEDIA_STATUS_UNKNOWN)
    world.ask(req(3, "movie", 3), "Pending One", status=MEDIA_STATUS_PENDING)
    world.ask(req(4, "tv", 4), "Processing Show",
              status=MEDIA_STATUS_PROCESSING)
    ctx = _ctx(fresh_store, world)
    assert await run_coming_soon_if_due(ctx.application, NOW) == 1
    text = _texts(_sends(ctx)[0])
    for name in ("No Record", "Unknown One", "Pending One", "Processing Show"):
        assert name in text
    assert "🎬 No Record" in text and "📺 Processing Show" in text
    assert "Daily" in text and "Coming soon" in text


@pytest.mark.parametrize("status", [
    MEDIA_STATUS_AVAILABLE, MEDIA_STATUS_PARTIALLY_AVAILABLE,
    MEDIA_STATUS_DELETED, MEDIA_STATUS_BLOCKLISTED])
async def test_a_title_that_is_available_partly_available_deleted_or_blocklisted_is_left_out(
        fresh_store, status):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    world.ask(req(1, "movie", 1), "Gone Title", status=status)
    world.ask(req(2, "tv", 2), "Waiting Show")
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    text = _texts(_sends(ctx)[0])
    assert "Gone Title" not in text and "Waiting Show" in text


async def test_a_show_already_partly_on_the_server_is_left_out(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    world.ask(req(1, "tv", 7), "Half Show",
              status=MEDIA_STATUS_PARTIALLY_AVAILABLE)
    ctx = _ctx(fresh_store, world)
    assert await run_coming_soon_if_due(ctx.application, NOW) == 0
    assert _sends(ctx) == []


@pytest.mark.parametrize("status", [
    REQUEST_STATUS_DECLINED, REQUEST_STATUS_COMPLETED, REQUEST_STATUS_FAILED])
async def test_a_request_that_is_not_pending_or_approved_is_left_out(
        fresh_store, status):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    world.ask(req(1, "movie", 1, status=status), "Dead Request")
    world.ask(req(2, "movie", 2, status=REQUEST_STATUS_PENDING), "Live One")
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    text = _texts(_sends(ctx)[0])
    assert "Dead Request" not in text and "Live One" in text


async def test_a_title_the_request_service_cannot_be_asked_about_is_left_out(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    world.ask(req(1, "movie", 1), "Broken Lookup")
    world.ask(req(2, "movie", 2), "Unknown Title")
    world.ask(req(3, "movie", 3), "Fine One")
    del world.titles[("movie", 2)]  # the service returns nothing for it
    ctx = _ctx(fresh_store, world)
    real = ctx.bot_data["seerr"].get_media_result.side_effect

    async def lookup(media_type, tmdb_id):
        if tmdb_id == 1:
            raise RuntimeError("down")
        return await real(media_type, tmdb_id)

    ctx.bot_data["seerr"].get_media_result.side_effect = lookup
    await run_coming_soon_if_due(ctx.application, NOW)
    text = _texts(_sends(ctx)[0])
    assert "Fine One" in text
    assert "Broken Lookup" not in text and "Unknown Title" not in text


async def test_a_title_requested_twice_is_listed_once(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    world.ask(req(1, "movie", 1, by=100), "Twice Asked")
    world.ask(req(2, "movie", 1, by=101), "Twice Asked")
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    assert _texts(_sends(ctx)[0]).count("Twice Asked") == 1


async def test_a_movie_and_a_show_with_the_same_id_are_both_listed(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    world.ask(req(1, "movie", 5), "Movie Five")
    world.ask(req(2, "tv", 5), "Show Five")
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    text = _texts(_sends(ctx)[0])
    assert "Movie Five" in text and "Show Five" in text


async def test_an_unreadable_request_date_is_skipped_and_a_naive_one_is_still_listed(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    world.ask(req(1, "movie", 1, created=""), "No Date")
    world.ask(req(2, "movie", 2, created="garbage"), "Bad Date")
    world.ask(req(3, "movie", 3, created="2026-11-14T12:00:00"), "Naive Date")
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    text = _texts(_sends(ctx)[0])
    assert "Naive Date" in text
    assert "No Date" not in text and "Bad Date" not in text


# --- what each title carries ---------------------------------------------------

async def test_each_title_has_a_details_button_and_a_subscribe_button(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    world.ask(req(1, "movie", 10), "A Movie", popularity=9)
    world.ask(req(2, "tv", 20), "A Show", popularity=5)
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    rows = _sends(ctx)[0].kwargs["reply_markup"].inline_keyboard
    assert [[b.callback_data for b in row] for row in rows[:2]] == [
        [f"{DIGEST_INFO}:movie:10", f"{SUBSCRIPTION_ADD}:movie:10"],
        [f"{DIGEST_INFO}:tv:20", f"{FOLLOW_ADD}:20"]]
    assert all("Subscribe" in row[1].text and row[0].url is None
               for row in rows[:2])


async def test_it_never_says_who_requested_a_title(fresh_store):
    world = await _one_movie_world(fresh_store)
    world.requests[0] = req(1, "movie", 550, by=100)
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    call = _sends(ctx)[0]
    seen = [_texts(call)] + [b.text for b in _buttons(call)]
    seen += [b.callback_data or b.url or "" for b in _buttons(call)]
    assert not [t for t in seen if "Person100" in t]
    assert "requested by" not in _texts(call).lower()


async def test_no_coming_soon_text_or_button_names_a_backend_service(
        fresh_store):
    from tests.test_no_service_names import SERVICE_NAME
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    for i in range(1, 13):
        world.ask(req(i, "movie", i), f"Movie {i:02d}")
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    call = _sends(ctx)[0]
    seen = [_texts(call)] + [b.text for b in _buttons(call)]
    assert "more" in _texts(call) and len(seen) > 10
    assert not [t for t in seen if re.search(SERVICE_NAME, t)]


# --- what it leaves out for one user --------------------------------------------

async def test_titles_the_user_requested_themselves_are_left_out(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    world.ask(req(1, "movie", 1, by=1), "My Own Request")
    world.ask(req(2, "movie", 2, by=100), "Someone Elses")
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    text = _texts(_sends(ctx)[0])
    assert "My Own Request" not in text and "Someone Elses" in text


async def test_another_users_request_is_still_listed_for_everyone_else(
        fresh_store):
    for uid in (1, 2):
        await _link(fresh_store, uid)
        await _daily_only(fresh_store, uid)
    world = World()
    world.ask(req(1, "movie", 1, by=1), "Asked By One")
    world.ask(req(2, "movie", 2, by=2), "Asked By Two")
    ctx = _ctx(fresh_store, world)
    assert await run_coming_soon_if_due(ctx.application, NOW) == 2
    by_user = {c.kwargs["chat_id"]: _texts(c) for c in _sends(ctx)}
    assert "Asked By One" not in by_user[1] and "Asked By Two" in by_user[1]
    assert "Asked By Two" not in by_user[2] and "Asked By One" in by_user[2]


async def test_titles_the_user_subscribes_to_are_left_out(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    for i, name in ((1, "By Row"), (2, "By Follow"), (3, "Pinged"),
                    (4, "Open One")):
        world.ask(req(i, "movie" if i != 2 else "tv", i), name)
    await fresh_store.add_subscription(1, "movie", 1, "By Row")
    await fresh_store.add_follow(1, 2, 0, "By Follow")
    await fresh_store.add_subscription(1, "movie", 3, "Pinged")
    with fresh_store._conn() as c:  # a Subscription that already pinged
        c.execute("INSERT INTO availability_pinged (telegram_id, media_type, "
                  "tmdb_id) VALUES (1, 'movie', 3)")
        c.execute("DELETE FROM availability_subs WHERE tmdb_id = 3")
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    text = _texts(_sends(ctx)[0])
    assert "Open One" in text
    for gone in ("By Row", "By Follow", "Pinged"):
        assert gone not in text


async def test_a_movie_subscription_does_not_hide_a_show_with_the_same_id(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    world.ask(req(1, "tv", 9), "Show Nine")
    await fresh_store.add_subscription(1, "movie", 9, "Movie Nine")
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    assert "Show Nine" in _texts(_sends(ctx)[0])


async def test_a_failed_requests_lookup_for_the_user_still_sends(
        fresh_store, caplog):
    world = await _one_movie_world(fresh_store)
    ctx = _ctx(fresh_store, world)
    real = ctx.bot_data["seerr"].list_requests.side_effect

    async def lookup(**kwargs):
        if kwargs.get("requested_by") is not None:
            raise RuntimeError("down")
        return await real(**kwargs)

    ctx.bot_data["seerr"].list_requests.side_effect = lookup
    with caplog.at_level("WARNING", logger="usher"):
        assert await run_coming_soon_if_due(ctx.application, NOW) == 1
    assert "Fight Club" in _texts(_sends(ctx)[0])


# --- ranking and the cap ----------------------------------------------------------

async def test_titles_are_ranked_by_popularity_then_title(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    for i, (name, pop) in enumerate(
            (("Bravo", 5.0), ("alpha", 5.0), ("Zulu", 90.5), ("Mike", 7.0)),
            start=1):
        world.ask(req(i, "movie", i), name, popularity=pop)
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    text = _texts(_sends(ctx)[0])
    order = [text.index(n) for n in ("Zulu", "Mike", "alpha", "Bravo")]
    assert order == sorted(order)


async def _world_with_movies(store, count):
    await _link(store, 1)
    await _daily_only(store, 1)
    world = World()
    for i in range(1, count + 1):
        world.ask(req(i, "movie", i), f"Movie {i:02d}", popularity=100 - i)
    return world


@pytest.mark.parametrize("count,shown,more", [
    (9, 9, 0), (10, 10, 0), (11, 10, 1), (25, 10, 15)])
async def test_the_default_cap_is_ten_and_the_rest_are_counted(
        fresh_store, count, shown, more):
    world = await _world_with_movies(fresh_store, count)
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    call = _sends(ctx)[0]
    assert len(re.findall(r"🎬 Movie", _texts(call))) == shown
    if more:
        assert f"…and {more} more." in _texts(call)
    else:
        assert "more" not in _texts(call)
    # One Subscribe button per shown title; the settings row is not one.
    assert len([b for b in _buttons(call) if "Subscribe" in b.text]) == shown


@pytest.mark.parametrize("cap", [5, 20])
async def test_the_users_saved_cap_limits_the_titles_listed(fresh_store, cap):
    world = await _world_with_movies(fresh_store, 12)
    await fresh_store.set_title_cap(1, cap)
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    text = _texts(_sends(ctx)[0])
    assert len(re.findall(r"🎬 Movie", text)) == min(cap, 12)
    assert ("more" in text) == (cap < 12)


async def test_the_count_leaves_out_what_the_user_already_requested(
        fresh_store):
    world = await _world_with_movies(fresh_store, 12)
    world.requests[0] = req(1, "movie", 1, by=1)  # the user's own, top ranked
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    text = _texts(_sends(ctx)[0])
    assert "Movie 01" not in text and "…and 1 more." in text


# --- who gets it -------------------------------------------------------------------

async def test_only_linked_users_who_ticked_the_slot_get_it(fresh_store):
    for uid in (1, 2, 3):
        await _link(fresh_store, uid)
    await _daily_only(fresh_store, 1)
    await _daily_only(fresh_store, 3)
    await fresh_store.set_pref(3, "coming_soon_daily", False)
    await fresh_store.set_pref(77, "coming_soon_daily", True)  # never Linked
    world = World()
    world.ask(req(1, "movie", 1, by=100), "Open One")
    ctx = _ctx(fresh_store, world)
    assert await run_coming_soon_if_due(ctx.application, NOW) == 1
    assert [c.kwargs["chat_id"] for c in _sends(ctx)] == [1]


async def test_a_digest_tick_does_not_get_coming_soon(fresh_store):
    await _link(fresh_store, 1)
    await fresh_store.set_pref(1, "digest_daily", True)
    await fresh_store.set_pref(1, "coming_soon_weekly", False)
    world = World()
    world.ask(req(1, "movie", 1, by=100), "Open One")
    ctx = _ctx(fresh_store, world)
    assert await run_coming_soon_if_due(ctx.application, NOW) == 0


async def test_a_new_user_gets_coming_soon_on_weekly_only_when_sending(fresh_store):
    await _link(fresh_store, 1)
    world = World()
    world.ask(req(1, "movie", 1, by=100), "Open One")
    ctx = _ctx(fresh_store, world)
    assert await run_coming_soon_if_due(ctx.application, NOW) == 0  # Saturday
    again = _ctx(fresh_store, world)
    assert await run_coming_soon_if_due(again.application, SUNDAY) == 1
    assert "Weekly" in _texts(_sends(again)[0])


# --- the switches --------------------------------------------------------------------

async def test_the_coming_soon_switch_off_sends_nothing_and_sets_no_mark(
        fresh_store):
    world = await _one_movie_world(fresh_store)
    ctx = _ctx(fresh_store, world, enabled=False, digest=True)
    assert await run_coming_soon_if_due(ctx.application, NOW) == 0
    assert _sends(ctx) == []
    assert await fresh_store.get_poller_mark("coming_soon_sent") is None


async def test_a_slot_switched_off_sends_nothing(fresh_store):
    world = await _one_movie_world(fresh_store)
    ctx = _ctx(fresh_store, world, daily=False)
    assert await run_coming_soon_if_due(ctx.application, NOW) == 0
    assert _sends(ctx) == []


async def test_coming_soon_sends_with_the_digest_switch_off(fresh_store):
    world = await _one_movie_world(fresh_store)
    ctx = _ctx(fresh_store, world, digest=False)
    assert await run_coming_soon_if_due(ctx.application, NOW) == 1


async def test_the_digest_still_runs_with_coming_soon_off(fresh_store):
    await _link(fresh_store, 1)
    await fresh_store.set_pref(1, "digest_daily", True)
    await fresh_store.add_new_content("radarr:1", "movie", 550, "Fight Club",
                                      added_at="2026-11-14 12:00:00")
    world = World()
    ctx = _ctx(fresh_store, world, enabled=False, digest=True)
    ctx.bot_data["seerr"].get_media_url.return_value = "https://x.example/w"
    assert await run_digest_if_due(ctx.application, NOW) == 1
    assert await run_coming_soon_if_due(ctx.application, NOW) == 0


# --- when it runs and what it covers -----------------------------------------------

async def test_an_empty_period_sends_nothing_and_leaves_the_intro(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    world.ask(req(1, "movie", 1, created="2026-11-10T12:00:00.000Z"), "Old")
    ctx = _ctx(fresh_store, world)
    assert await run_coming_soon_if_due(ctx.application, NOW) == 0
    assert _sends(ctx) == []
    assert not await fresh_store.intro_seen(1, COMING_SOON_INTRO)


async def test_a_slot_runs_only_in_its_hour_and_not_twice_after_a_restart(
        fresh_store):
    world = await _one_movie_world(fresh_store)
    ctx = _ctx(fresh_store, world, hour=7)
    assert await run_coming_soon_if_due(ctx.application, NOW) == 0  # 18 != 7
    ctx.bot_data["settings_store"].settings.daily_hour = 18
    assert await run_coming_soon_if_due(ctx.application, NOW) == 1
    later = NOW.replace(minute=45)
    assert await run_coming_soon_if_due(ctx.application, later) == 0
    restarted = _ctx(fresh_store, world)
    assert await run_coming_soon_if_due(restarted.application, later) == 0
    assert len(_sends(ctx)) == 1 and _sends(restarted) == []


async def test_the_sent_mark_is_set_before_the_dms_go_out(fresh_store):
    world = await _one_movie_world(fresh_store)
    ctx = _ctx(fresh_store, world)
    seen = []

    async def crash(**kwargs):
        seen.append(await fresh_store.get_poller_mark("coming_soon_sent"))
        raise RuntimeError("boom")

    ctx.application.bot.send_message = crash
    await run_coming_soon_if_due(ctx.application, NOW)
    assert seen == ["2026-11-14 18:05:00"]
    again = _ctx(fresh_store, world)
    assert await run_coming_soon_if_due(again.application, NOW) == 0
    assert _sends(again) == []


async def test_the_digest_and_coming_soon_keep_separate_sent_marks(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await fresh_store.set_pref(1, "digest_daily", True)
    await fresh_store.add_new_content("radarr:1", "movie", 550, "Fight Club",
                                      added_at="2026-11-14 12:00:00")
    world = World()
    world.ask(req(1, "movie", 1, by=100), "Open One")
    ctx = _ctx(fresh_store, world, digest=True)
    ctx.bot_data["seerr"].get_media_url.return_value = "https://x.example/w"
    assert await run_digest_if_due(ctx.application, NOW) == 1
    assert await run_coming_soon_if_due(ctx.application, NOW) == 1
    assert await fresh_store.get_poller_mark("digest_sent")
    assert await fresh_store.get_poller_mark("coming_soon_sent")


async def test_a_first_daily_run_covers_one_day_and_the_next_covers_since(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    world.ask(req(1, "movie", 1, created="2026-11-13T18:04:59.000Z"), "TooOld")
    world.ask(req(2, "movie", 2, created="2026-11-13T18:05:00.000Z"),
              "ExactStart")
    world.ask(req(3, "movie", 3, created="2026-11-14T15:00:00.000Z"), "Inside")
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    first = _texts(_sends(ctx)[0])
    assert "TooOld" not in first
    assert "ExactStart" in first and "Inside" in first
    world.ask(req(4, "movie", 4, created="2026-11-15T09:00:00.000Z"), "Later")
    await run_coming_soon_if_due(ctx.application, NEXT_DAY)
    second = _texts(_sends(ctx)[1])
    assert "Later" in second
    assert "Inside" not in second and "ExactStart" not in second


async def test_a_request_made_exactly_at_the_last_send_time_is_listed_once(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    world.ask(req(1, "movie", 1, created="2026-11-14T15:00:00.000Z"), "Early")
    world.ask(req(2, "movie", 2, created="2026-11-14T18:05:00.000Z"),
              "AtSendTime")
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    assert "AtSendTime" not in _texts(_sends(ctx)[0])  # the end is excluded
    await run_coming_soon_if_due(ctx.application, NEXT_DAY)
    second = _texts(_sends(ctx)[1])
    assert "AtSendTime" in second and "Early" not in second


async def test_a_request_inside_the_send_second_lands_in_one_period_only(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    world.ask(req(1, "movie", 1, created="2026-11-14T18:05:00.500Z"), "Edge")
    ctx = _ctx(fresh_store, world)
    # The send runs 0.9 s into the second; the mark keeps whole seconds.
    await run_coming_soon_if_due(
        ctx.application, NOW.replace(microsecond=900000))
    assert _sends(ctx) == []
    await run_coming_soon_if_due(ctx.application, NEXT_DAY)
    assert "Edge" in _texts(_sends(ctx)[0])
    await run_coming_soon_if_due(ctx.application, NEXT_DAY + timedelta(days=1))
    assert len(_sends(ctx)) == 1


async def test_weekly_covers_seven_days_on_its_first_run_and_then_since(
        fresh_store):
    await _link(fresh_store, 1)  # Weekly is ticked by default
    world = World()
    world.ask(req(1, "movie", 1, created="2026-11-08T18:04:59.000Z"), "TooOld")
    world.ask(req(2, "movie", 2, created="2026-11-08T18:05:00.000Z"), "Edge")
    world.ask(req(3, "movie", 3, created="2026-11-12T09:00:00.000Z"), "Mid")
    ctx = _ctx(fresh_store, world)
    assert await run_coming_soon_if_due(ctx.application, SUNDAY) == 1
    text = _texts(_sends(ctx)[0])
    assert "Weekly" in text and "TooOld" not in text
    assert "Edge" in text and "Mid" in text
    world.ask(req(4, "movie", 4, created="2026-11-16T09:00:00.000Z"), "Next")
    await run_coming_soon_if_due(ctx.application, SUNDAY + timedelta(days=7))
    second = _texts(_sends(ctx)[1])
    assert "Next" in second and "Mid" not in second


async def test_monthly_sends_on_its_day_and_covers_the_previous_month(
        fresh_store):
    await _link(fresh_store, 1)
    await fresh_store.set_pref(1, "coming_soon_weekly", False)
    await fresh_store.set_pref(1, "coming_soon_monthly", True)
    first = datetime(2026, 12, 1, 18, 5, tzinfo=timezone.utc)
    world = World()
    world.ask(req(1, "movie", 1, created="2026-11-01T18:04:59.000Z"), "TooOld")
    world.ask(req(2, "movie", 2, created="2026-11-01T18:05:00.000Z"), "Edge")
    world.ask(req(3, "movie", 3, created="2026-11-20T09:00:00.000Z"), "Mid")
    ctx = _ctx(fresh_store, world)
    ctx.bot_data["settings_store"].settings.monthly_when = "start"
    assert await run_coming_soon_if_due(ctx.application, NOW) == 0  # the 14th
    assert await run_coming_soon_if_due(ctx.application, first) == 1
    text = _texts(_sends(ctx)[0])
    assert "Monthly" in text and "TooOld" not in text
    assert "Edge" in text and "Mid" in text


async def test_requests_are_read_across_pages_and_stop_once_before_the_period(
        fresh_store, monkeypatch):
    import bot.coming_soon as module
    monkeypatch.setattr(module, "REQUESTS_PAGE", 2)
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    for i in (1, 2, 3):
        world.ask(req(i, "movie", i, created=f"2026-11-14T1{i}:00:00.000Z"),
                  f"Fresh {i}")
    for i in (4, 5, 6):
        world.ask(req(i, "movie", i, created="2026-11-01T10:00:00.000Z"),
                  f"Stale {i}")
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    text = _texts(_sends(ctx)[0])
    assert all(f"Fresh {i}" in text for i in (1, 2, 3))
    assert "Stale" not in text
    pages = [c.kwargs["skip"] for c in
             ctx.bot_data["seerr"].list_requests.call_args_list
             if c.kwargs.get("requested_by") is None]
    assert pages == [0, 2]  # the second page reached back before the period


async def test_a_failed_later_page_keeps_the_pages_already_read(
        fresh_store, monkeypatch, caplog):
    import bot.coming_soon as module
    monkeypatch.setattr(module, "REQUESTS_PAGE", 1)
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    world.ask(req(1, "movie", 1, created="2026-11-14T13:00:00.000Z"), "Page One")
    world.ask(req(2, "movie", 2, created="2026-11-14T12:00:00.000Z"), "Page Two")
    ctx = _ctx(fresh_store, world)
    real = ctx.bot_data["seerr"].list_requests.side_effect

    async def lookup(**kwargs):
        if kwargs.get("skip", 0) >= 1 and kwargs.get("requested_by") is None:
            raise RuntimeError("down")
        return await real(**kwargs)

    ctx.bot_data["seerr"].list_requests.side_effect = lookup
    with caplog.at_level("WARNING", logger="usher"):
        assert await run_coming_soon_if_due(ctx.application, NOW) == 1
    text = _texts(_sends(ctx)[0])
    assert "Page One" in text and "Page Two" not in text
    assert "Coming soon Requests lookup failed" in caplog.text


async def test_nothing_sends_when_the_request_service_is_not_linked(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    ctx = _ctx(fresh_store, World())
    ctx.bot_data["seerr"] = None
    assert await run_coming_soon_if_due(ctx.application, NOW) == 0


# --- the intro on a user's first Coming soon ---------------------------------------------

def _settings_buttons(call):
    return [b for b in _buttons(call) if b.callback_data == NOTIFY_OPEN]


async def test_the_first_coming_soon_opens_with_an_intro_and_ends_with_settings(
        fresh_store):
    world = await _one_movie_world(fresh_store)
    ctx = _ctx(fresh_store, world)
    ctx.bot_data["settings_store"].settings.monthly_on = False
    await run_coming_soon_if_due(ctx.application, NOW)
    call = _sends(ctx)[0]
    text = _texts(call)
    assert text.startswith("👋 <b>This is your Coming soon</b>")
    assert "Requested on this server that are not here yet" in text
    assert "Daily: every day at 6:00 PM UTC" in text
    assert "Weekly: Sundays at 6:00 PM UTC" in text and "Monthly" not in text
    assert "Change this any time in /account → Notifications." in text
    assert text.index("Change this any time") < text.index("⏳")
    rows = call.kwargs["reply_markup"].inline_keyboard
    assert len(_settings_buttons(call)) == 1
    assert [(b.text, b.callback_data) for b in rows[-1]] == [
        ("⚙️ Notification settings", NOTIFY_OPEN)]


async def test_a_later_coming_soon_has_no_intro_and_no_settings_button(
        fresh_store):
    world = await _one_movie_world(fresh_store)
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    world.ask(req(2, "movie", 2, created="2026-11-15T09:00:00.000Z"), "Fresh")
    assert await run_coming_soon_if_due(ctx.application, NEXT_DAY) == 1
    first, later = _sends(ctx)
    assert _settings_buttons(first) and not _settings_buttons(later)
    assert "👋" not in _texts(later) and "/account" not in _texts(later)
    assert "Fresh" in _texts(later)


async def test_a_failed_send_keeps_the_intro_for_the_next_one(fresh_store):
    world = await _one_movie_world(fresh_store)
    ctx = _ctx(fresh_store, world)
    ctx.application.bot.send_message.side_effect = RuntimeError("blocked")
    assert await run_coming_soon_if_due(ctx.application, NOW) == 0
    assert not await fresh_store.intro_seen(1, COMING_SOON_INTRO)
    ctx.application.bot.send_message.side_effect = None
    world.ask(req(2, "movie", 2, created="2026-11-15T09:00:00.000Z"), "Fresh")
    assert await run_coming_soon_if_due(ctx.application, NEXT_DAY) == 1
    assert "👋" in _texts(_sends(ctx)[-1])
    assert await fresh_store.intro_seen(1, COMING_SOON_INTRO)


async def test_a_user_with_nothing_left_keeps_the_intro(fresh_store):
    world = await _one_movie_world(fresh_store)
    await fresh_store.add_subscription(1, "movie", 550, "Fight Club")
    ctx = _ctx(fresh_store, world)
    assert await run_coming_soon_if_due(ctx.application, NOW) == 0
    assert not await fresh_store.intro_seen(1, COMING_SOON_INTRO)


async def test_a_failed_intro_mark_after_a_good_send_still_counts_and_is_logged(
        fresh_store, caplog):
    world = await _one_movie_world(fresh_store)
    ctx = _ctx(fresh_store, world)
    fresh_store.mark_intro_seen = AsyncMock(side_effect=RuntimeError("disk"))
    with caplog.at_level("ERROR"):
        assert await run_coming_soon_if_due(ctx.application, NOW) == 1
    assert "intro mark" in caplog.text


async def test_the_digest_intro_does_not_use_up_the_coming_soon_intro(
        fresh_store):
    world = await _one_movie_world(fresh_store)
    await fresh_store.mark_intro_seen(1, DIGEST_INTRO)
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    assert "👋" in _texts(_sends(ctx)[0])


async def test_the_intro_is_kept_per_user_and_survives_a_restart(
        tmp_db_path, fresh_token_crypto):
    from store import UserStore
    store = UserStore(tmp_db_path, crypto=fresh_token_crypto)
    for uid in (1, 2):
        await _link(store, uid)
        await _daily_only(store, uid)
    await store.mark_intro_seen(1, COMING_SOON_INTRO)
    world = World()
    world.ask(req(1, "movie", 1, by=100), "Open One")
    ctx = _ctx(store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    by_user = {c.kwargs["chat_id"]: c for c in _sends(ctx)}
    assert "👋" not in _texts(by_user[1]) and "👋" in _texts(by_user[2])
    restarted = UserStore(tmp_db_path, crypto=fresh_token_crypto)
    assert await restarted.intro_seen(2, COMING_SOON_INTRO)


async def test_a_user_with_two_slots_ticked_sees_the_intro_once(fresh_store):
    await _link(fresh_store, 1)
    await fresh_store.set_pref(1, "coming_soon_daily", True)  # weekly is on
    world = World()
    world.ask(req(1, "movie", 1, created="2026-11-15T10:00:00.000Z",
                  by=100), "Open One")
    ctx = _ctx(fresh_store, world)
    assert await run_coming_soon_if_due(ctx.application, SUNDAY) == 2
    first, second = _sends(ctx)
    assert "Daily" in _texts(first) and "👋" in _texts(first)
    assert "Weekly" in _texts(second) and "👋" not in _texts(second)
    assert not _settings_buttons(second)


# --- the schedule, the store and the wiring ------------------------------------------

async def test_the_store_reads_weekly_as_the_only_default_tick_for_coming_soon(
        fresh_store):
    await _link(fresh_store, 1)
    prefs = await fresh_store.get_prefs(1)
    assert (prefs["coming_soon_daily"], prefs["coming_soon_weekly"],
            prefs["coming_soon_monthly"]) == (False, True, False)
    assert await fresh_store.list_coming_soon_users("weekly") == [1]
    assert await fresh_store.list_coming_soon_users("daily") == []
    assert await fresh_store.list_coming_soon_users("monthly") == []
    await fresh_store.set_pref(1, "auto_follow", False)  # a row now exists
    assert await fresh_store.list_coming_soon_users("weekly") == [1]


async def test_a_row_from_before_coming_soon_reads_as_weekly_only(
        tmp_db_path, fresh_token_crypto):
    import sqlite3
    from contextlib import closing
    from store import UserStore
    with closing(sqlite3.connect(tmp_db_path)) as c, c:
        c.execute("CREATE TABLE user_prefs (telegram_id INTEGER PRIMARY KEY, "
                  "digest INTEGER NOT NULL DEFAULT 0, "
                  "auto_follow INTEGER NOT NULL DEFAULT 1, "
                  "digest_daily INTEGER NOT NULL DEFAULT 0, "
                  "digest_weekly INTEGER NOT NULL DEFAULT 1, "
                  "digest_monthly INTEGER NOT NULL DEFAULT 0)")
        c.execute("INSERT INTO user_prefs (telegram_id, digest_daily) "
                  "VALUES (5, 1)")
        c.execute("PRAGMA user_version = 6")
    store = UserStore(tmp_db_path, crypto=fresh_token_crypto)
    prefs = await store.get_prefs(5)
    assert prefs["digest_daily"] is True
    assert (prefs["coming_soon_daily"], prefs["coming_soon_weekly"],
            prefs["coming_soon_monthly"]) == (False, True, False)
    await _link(store, 5)
    assert await store.list_coming_soon_users("weekly") == [5]


async def test_app_source_mentions_the_job_and_its_taps():
    from pathlib import Path
    src = Path("bot/app.py").read_text(encoding="utf-8")
    assert re.search(r"run_repeating\(\s*coming_soon_job", src)
    assert "NOTIFY_COMING_SOON" in src and "notify_coming_soon" in src
    assert "*COMING_SOON_TICKS.values()" in src
    assert "*COMING_SOON_CAP_TOGGLES" in src


async def test_a_request_for_something_other_than_a_movie_or_show_is_skipped(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    world.ask(req(1, "person", 3), "Not A Title")
    world.ask(req(2, "movie", 4), "A Movie")
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    text = _texts(_sends(ctx)[0])
    assert "A Movie" in text and "Not A Title" not in text


async def test_paging_stops_when_any_request_on_a_page_is_before_the_period(
        fresh_store, monkeypatch):
    import bot.coming_soon as module
    monkeypatch.setattr(module, "REQUESTS_PAGE", 2)
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    world.ask(req(1, "movie", 1, created="2026-11-01T10:00:00.000Z"), "Stale")
    world.ask(req(2, "movie", 2, created="2026-11-14T12:00:00.000Z"), "Fresh")
    world.ask(req(3, "movie", 3, created="2026-11-14T13:00:00.000Z"), "Later")
    ctx = _ctx(fresh_store, world)
    await run_coming_soon_if_due(ctx.application, NOW)
    skips = [c.kwargs["skip"] for c in
             ctx.bot_data["seerr"].list_requests.call_args_list
             if c.kwargs.get("requested_by") is None]
    assert skips == [0]


async def test_hitting_the_page_cap_before_the_period_start_is_logged(
        fresh_store, monkeypatch, caplog):
    import bot.coming_soon as cs
    monkeypatch.setattr(cs, "REQUESTS_PAGES_MAX", 2)
    monkeypatch.setattr(cs, "REQUESTS_PAGE", 10)
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    world = World()
    for i in range(1, 31):
        world.ask(req(i, "movie", i), f"Movie {i:02d}")
    ctx = _ctx(fresh_store, world)
    with caplog.at_level("WARNING", logger="usher"):
        await run_coming_soon_if_due(ctx.application, NOW)
    assert any("page cap" in r.getMessage() and "not read" in r.getMessage()
               for r in caplog.records)


async def test_a_failed_first_requests_read_logs_a_warning_and_sends_nothing(
        fresh_store, caplog):
    world = await _one_movie_world(fresh_store)
    ctx = _ctx(fresh_store, world)
    ctx.bot_data["seerr"].list_requests = AsyncMock(side_effect=OSError("x"))
    with caplog.at_level("WARNING", logger="usher"):
        assert await run_coming_soon_if_due(ctx.application, NOW) == 0
    assert any("Requests lookup failed after 0 read" in r.getMessage()
               for r in caplog.records)


async def test_no_pause_after_a_user_with_nothing_to_send(
        fresh_store, monkeypatch):
    import asyncio
    await _link(fresh_store, 1)
    await _link(fresh_store, 2)
    await _daily_only(fresh_store, 1)
    await _daily_only(fresh_store, 2)
    world = World()
    world.ask(req(1, "movie", 1, by=1), "Mine")  # user 1 requested it
    ctx = _ctx(fresh_store, world)
    pauses = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", pauses)
    assert await run_coming_soon_if_due(ctx.application, NOW) == 1
    assert pauses.await_count == 1  # user 2 only
