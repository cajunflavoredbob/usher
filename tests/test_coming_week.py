"""Tests for the Discover Hub's "Coming this week": the 7-day window from
Sonarr and Radarr, each entry's day, the Only-my-subscriptions filter, paging
and the cases where a service is missing or failing."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.callback_prefixes import DISCOVER_WEEK
from bot.coming_week import WEEK_PAGE_SIZE, coming_week_hub
from bot.discover_hub import DISCOVER_HUB
from bot.hub import back_button
from seerr import MediaResult

from tests._handler_harness import make_ctx, make_link, make_update

USER_ID = 42
ADMIN_ID = 999
TODAY = date.today()


def _iso(day: date) -> str:
    return day.isoformat()


def _ep(title, tmdb, day, season=1, number=1):
    # Noon UTC keeps the local day equal to `day` in any zone within 11h.
    stamp = datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc)
    return {"airDateUtc": stamp.isoformat().replace("+00:00", "Z"),
            "seasonNumber": season, "episodeNumber": number,
            "series": {"title": title, "tmdbId": tmdb}}


def _movie(title, tmdb, **dates):
    return {"title": title, "tmdbId": tmdb, **dates}


def _ctx(*, sonarr=None, radarr=None, linked=True, follows=()):
    ctx = make_ctx(admin_id=ADMIN_ID)
    store = SimpleNamespace(
        get=AsyncMock(return_value=make_link(telegram_id=USER_ID)
                      if linked else None),
        is_following=AsyncMock(return_value=False),
        has_subscription=AsyncMock(return_value=False),
        list_follow_ids=AsyncMock(return_value=[
            (t, v) for t, v in follows]))
    ctx.bot_data.update(store=store, sonarr=sonarr, radarr=radarr)
    return ctx


def _sonarr(eps):
    return SimpleNamespace(get_calendar=AsyncMock(return_value=eps))


def _radarr(movies):
    return SimpleNamespace(get_calendar=AsyncMock(return_value=movies))


async def _tap(ctx, data=DISCOVER_WEEK):
    upd = make_update(callback_data=data, user_id=USER_ID)
    await coming_week_hub(upd, ctx)
    return upd.callback_query.edits[-1]


def _cbs(edit):
    return [b.callback_data for row in edit["reply_markup"].inline_keyboard
            for b in row]


async def test_lists_episodes_and_movies_in_the_next_seven_days_by_day():
    d = lambda n: TODAY + timedelta(days=n)  # noqa: E731
    sonarr = _sonarr([_ep("Late Show", 2, d(5), 2, 3),
                      _ep("Early Show", 1, d(1), 1, 9),
                      _ep("Too Far", 3, d(7))])
    radarr = _radarr([_movie("Film A", 10, digitalRelease=_iso(d(3)) + "T00:00:00Z"),
                      _movie("Old Film", 11, inCinemas=_iso(d(-2)))])
    ctx = _ctx(sonarr=sonarr, radarr=radarr)
    edit = await _tap(ctx)
    text = edit["text"]
    assert text.index("Early Show") < text.index("Film A") < text.index("Late Show")
    assert "S01E09" in text and "S02E03" in text and "digital" in text
    assert "Too Far" not in text and "Old Film" not in text
    assert d(1).strftime("%a") in text
    start, end = sonarr.get_calendar.call_args.args
    assert start == _iso(TODAY) and end == _iso(d(7))
    assert radarr.get_calendar.call_args.args == (start, end)


async def test_movie_with_two_release_dates_in_the_window_appears_twice():
    radarr = _radarr([_movie("Film", 10, inCinemas=_iso(TODAY),
                             physicalRelease=_iso(TODAY + timedelta(days=2)))])
    edit = await _tap(_ctx(radarr=radarr))
    assert edit["text"].count("Film") == 2
    assert "in cinemas" in edit["text"] and "on disc" in edit["text"]


async def test_only_my_subscriptions_keeps_subscribed_shows_alone():
    sonarr = _sonarr([_ep("Followed", 1, TODAY), _ep("Other", 2, TODAY)])
    radarr = _radarr([_movie("Film", 10, inCinemas=_iso(TODAY))])
    ctx = _ctx(sonarr=sonarr, radarr=radarr, follows=[(1, 0)])
    everything = await _tap(ctx)
    assert f"{DISCOVER_WEEK}:1:0" in _cbs(everything)
    assert all(n in everything["text"] for n in ("Followed", "Other", "Film"))
    only = await _tap(ctx, f"{DISCOVER_WEEK}:1:0")
    assert "Followed" in only["text"]
    assert "Other" not in only["text"] and "Film" not in only["text"]
    assert f"{DISCOVER_WEEK}:0:0" in _cbs(only)


async def test_unlinked_user_gets_no_filter_button_and_forced_everything():
    sonarr = _sonarr([_ep("Other", 2, TODAY)])
    ctx = _ctx(sonarr=sonarr, linked=False)
    edit = await _tap(ctx, f"{DISCOVER_WEEK}:1:0")
    assert "Other" in edit["text"]
    assert not any(c.startswith(f"{DISCOVER_WEEK}:") for c in _cbs(edit))


async def test_missing_radarr_leaves_out_movies_only():
    ctx = _ctx(sonarr=_sonarr([_ep("Show", 1, TODAY)]))
    edit = await _tap(ctx)
    assert "Show" in edit["text"] and "Couldn't" not in edit["text"]


async def test_neither_service_shows_a_clear_message():
    edit = await _tap(_ctx())
    assert ("This server has no release calendar set up, so I have nothing "
            "to show.") in edit["text"]


async def test_failing_service_is_noted_and_the_other_still_lists():
    radarr = SimpleNamespace(get_calendar=AsyncMock(side_effect=RuntimeError))
    ctx = _ctx(sonarr=_sonarr([_ep("Show", 1, TODAY)]), radarr=radarr)
    edit = await _tap(ctx)
    assert "Show" in edit["text"] and ("Couldn't read the movie calendar, so that part is missing."
                                       in edit["text"])


async def test_every_service_failing_says_so():
    sonarr = SimpleNamespace(get_calendar=AsyncMock(side_effect=RuntimeError))
    edit = await _tap(_ctx(sonarr=sonarr))
    assert "couldn't read the calendar" in edit["text"]


async def test_empty_week_says_nothing_is_coming():
    edit = await _tap(_ctx(sonarr=_sonarr([])))
    assert "Nothing on the calendar" in edit["text"]


async def test_pages_hold_ten_entries_with_prev_and_next():
    eps = [_ep(f"Show {i:02d}", i + 1, TODAY, 1, i) for i in range(WEEK_PAGE_SIZE + 3)]
    ctx = _ctx(sonarr=_sonarr(eps))
    first = await _tap(ctx)
    assert "Show 09" in first["text"] and "Show 10" not in first["text"]
    assert f"{DISCOVER_WEEK}:0:1" in _cbs(first)
    second = await _tap(ctx, f"{DISCOVER_WEEK}:0:1")
    assert "Show 10" in second["text"] and "Show 09" not in second["text"]
    assert f"{DISCOVER_WEEK}:0:0" in _cbs(second)


async def test_clients_ask_the_calendar_with_the_documented_params():
    import httpx
    from radarr import RadarrClient
    from sonarr import SonarrClient
    seen = []

    def handler(request):
        seen.append((request.url.path, dict(request.url.params)))
        return httpx.Response(200, json=[])

    for cls in (SonarrClient, RadarrClient):
        client = cls("http://arr.test", "key")
        client._client = httpx.AsyncClient(
            base_url="http://arr.test/api/v3",
            transport=httpx.MockTransport(handler))
        assert await client.get_calendar("2026-11-14", "2026-11-21") == []
    assert seen == [
        ("/api/v3/calendar", {"start": "2026-11-14", "end": "2026-11-21",
                              "includeSeries": "true"}),
        ("/api/v3/calendar", {"start": "2026-11-14", "end": "2026-11-21"})]


async def test_filter_matches_a_sonarr_v3_series_by_tvdb_id():
    ep = _ep("Old Sonarr", 0, TODAY)
    ep["series"] = {"title": "Old Sonarr", "tvdbId": 77}
    ctx = _ctx(sonarr=_sonarr([ep, _ep("Other", 2, TODAY)]),
               follows=[(5, 77)])
    edit = await _tap(ctx, f"{DISCOVER_WEEK}:1:0")
    assert "Old Sonarr" in edit["text"] and "Other" not in edit["text"]


# --- number buttons that open a title's page ---------------------------------

def _open_cbs(edit):
    return [c for c in _cbs(edit) if c.startswith("dgi:")]


async def test_each_entry_is_numbered_and_its_number_carries_the_title_page_callback():
    d = lambda n: TODAY + timedelta(days=n)  # noqa: E731
    sonarr = _sonarr([_ep("Early Show", 1, d(1))])
    radarr = _radarr([_movie("Film A", 10, inCinemas=_iso(d(2)))])
    edit = await _tap(_ctx(sonarr=sonarr, radarr=radarr))
    text = edit["text"]
    assert "1. 📺 Early Show" in text and "2. 🎬 Film A" in text
    assert _open_cbs(edit) == ["dgi:tv:1", "dgi:movie:10"]
    labels = [b.text for row in edit["reply_markup"].inline_keyboard
              for b in row if b.callback_data.startswith("dgi:")]
    assert labels == ["1️⃣", "2️⃣"]


async def test_second_page_numbers_continue_from_the_first():
    eps = [_ep(f"Show {i:02d}", 100 + i, TODAY + timedelta(days=1))
           for i in range(WEEK_PAGE_SIZE + 1)]
    edit = await _tap(_ctx(sonarr=_sonarr(eps)), f"{DISCOVER_WEEK}:0:1")
    assert "11. 📺 Show 10" in edit["text"]
    assert _open_cbs(edit) == [f"dgi:tv:{100 + WEEK_PAGE_SIZE}"]


async def test_a_title_listed_twice_on_a_page_has_one_button():
    radarr = _radarr([_movie("Film", 10, inCinemas=_iso(TODAY),
                             physicalRelease=_iso(TODAY + timedelta(days=2)))])
    edit = await _tap(_ctx(radarr=radarr))
    assert edit["text"].count("Film") == 2
    assert _open_cbs(edit) == ["dgi:movie:10"]


async def test_an_entry_without_a_movie_database_id_is_listed_without_a_button():
    sonarr = _sonarr([_ep("No Id Show", 0, TODAY + timedelta(days=1)),
                      _ep("Known Show", 5, TODAY + timedelta(days=2))])
    edit = await _tap(_ctx(sonarr=sonarr))
    assert "No Id Show" in edit["text"]
    assert _open_cbs(edit) == ["dgi:tv:5"]


async def test_next_filter_and_back_buttons_stay_beside_the_number_buttons():
    eps = [_ep(f"Show {i:02d}", 100 + i, TODAY + timedelta(days=1))
           for i in range(WEEK_PAGE_SIZE + 1)]
    edit = await _tap(_ctx(sonarr=_sonarr(eps)))
    cbs = _cbs(edit)
    assert f"{DISCOVER_WEEK}:0:1" in cbs and f"{DISCOVER_WEEK}:1:0" in cbs
    assert back_button(DISCOVER_HUB).callback_data in cbs
    assert len(_open_cbs(edit)) == WEEK_PAGE_SIZE


async def test_prev_and_back_buttons_stay_beside_the_number_buttons_on_a_later_page():
    eps = [_ep(f"Show {i:02d}", 100 + i, TODAY + timedelta(days=1))
           for i in range(WEEK_PAGE_SIZE + 1)]
    edit = await _tap(_ctx(sonarr=_sonarr(eps)), f"{DISCOVER_WEEK}:0:1")
    cbs = _cbs(edit)
    assert f"{DISCOVER_WEEK}:0:0" in cbs
    assert back_button(DISCOVER_HUB).callback_data in cbs
    assert len(_open_cbs(edit)) == 1


async def _tap_number(ctx, edit, index=0):
    """Tap the `index`th number button of a list through the real handler."""
    from bot.digest import digest_info
    upd = make_update(callback_data=_open_cbs(edit)[index], user_id=USER_ID)
    await digest_info(upd, ctx)
    return upd


async def test_tapping_a_number_sends_the_title_page_as_a_new_message_and_keeps_the_list():
    ctx = _ctx(sonarr=_sonarr([_ep("Early Show", 1, TODAY)]))
    ctx.bot_data["seerr"].get_media_result = AsyncMock(
        return_value=MediaResult("tv", 1, "Early Show", "2008", None))
    upd = make_update(callback_data=DISCOVER_WEEK, user_id=USER_ID)
    await coming_week_hub(upd, ctx)
    edit = upd.callback_query.edits[-1]
    sent_before = ctx.bot.send_message.call_count
    tap = await _tap_number(ctx, edit)
    ctx.bot_data["seerr"].get_media_result.assert_awaited_once_with("tv", 1)
    assert ctx.bot.send_message.call_count == sent_before + 1
    assert "Early Show" in ctx.bot.send_message.call_args.kwargs["text"]
    assert len(upd.callback_query.edits) == 1
    assert tap.callback_query.edits == []


async def test_an_unlinked_user_tapping_a_number_is_told_to_link_first():
    ctx = _ctx(sonarr=_sonarr([_ep("Early Show", 1, TODAY)]), linked=False)
    ctx.bot_data["seerr"].get_media_result = AsyncMock()
    edit = await _tap(ctx)
    tap = await _tap_number(ctx, edit)
    assert any("/link first" in text and alert
               for text, alert in tap.callback_query.answers)
    ctx.bot_data["seerr"].get_media_result.assert_not_awaited()
    ctx.bot.send_message.assert_not_called()


async def test_a_failed_title_lookup_says_it_couldnt_load_the_title():
    ctx = _ctx(sonarr=_sonarr([_ep("Early Show", 1, TODAY)]))
    ctx.bot_data["seerr"].get_media_result = AsyncMock(
        side_effect=RuntimeError("down"))
    edit = await _tap(ctx)
    await _tap_number(ctx, edit)
    assert "Couldn't load that title" in \
        ctx.bot.send_message.call_args.kwargs["text"]
