"""Adding the User's subtitle languages (and the Admin's Always get languages)
to a title's language profile. Bazarr is a stateful mock of the routes Usher
uses, behind a real BazarrClient, so the request bodies are the real ones:
the profile table is replaced whole by a write, as in Bazarr's source."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import bot.link_flow  # noqa: F401 (registers the Account hub the card links back to)
import bot.title_languages as tl
from bazarr import BazarrClient
from bot.follows import subscribe_show
from bot.subscriptions import subscription_add
from bot.title_languages import (PENDING_MAX_AGE_S, add_languages_for,
                                 plan_profile, run_title_language_pass)
from radarr import RadarrMovie
from sonarr import SonarrSeries
from tests._handler_harness import make_ctx, make_link, make_update

BASE = "http://bazarr.test"
NOW = 1_800_000_000
ALICE = 11
MOVIE_TMDB, MOVIE_ID = 600, 60
SHOW_TMDB, SHOW_TVDB, SERIES_ID = 500, 5000, 7
NAMES = {"en": "English", "fr": "French", "es": "Spanish", "de": "German"}


def item(code, n, **flags):
    out = {"id": n, "language": code, "audio_exclude": "False",
           "audio_only_include": "False", "hi": "False", "forced": "False"}
    out.update(flags)
    return out


def profile(pid, name, items, **over):
    out = {"profileId": pid, "name": name, "cutoff": None, "items": items,
           "mustContain": [], "mustNotContain": [], "originalFormat": None,
           "tag": None}
    out.update(over)
    return out


class FakeBazarr:
    """Languages, profiles, and the series and movies lists with their
    profile ids. A settings write with `languages-profiles` replaces the
    whole table (a profile not sent is deleted), as Bazarr's `post` does."""

    def __init__(self):
        self.enabled = {"en", "fr", "es"}
        self.profiles = [profile(1, "Admin English", [item("en", 1)]),
                         profile(2, "Admin Forced", [
                             item("en", 1), item("fr", 2, forced="True")],
                             mustContain=["x"], tag="keep")]
        self.series = {}     # sonarr id -> profileId
        self.movies = {}
        self.requests = []
        self.down = False

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("down", request=request)
        path, body = request.url.path, request.content.decode()
        if request.method == "GET":
            if path == "/api/system/languages":
                return httpx.Response(200, json=[
                    {"name": n, "code2": c, "code3": c + "x",
                     "enabled": c in self.enabled}
                    for c, n in NAMES.items()])
            if path == "/api/system/languages/profiles":
                return httpx.Response(200, json=self.profiles)
            if path in ("/api/series", "/api/movies"):
                table, key = ((self.series, "sonarrSeriesId")
                              if path == "/api/series"
                              else (self.movies, "radarrId"))
                ids = request.url.params.get_list(
                    "seriesid[]" if path == "/api/series" else "radarrid[]")
                rows = [{key: i, "profileId": p} for i, p in table.items()
                        if not ids or str(i) in ids]
                return httpx.Response(200, json={"data": rows,
                                                 "total": len(rows)})
        if request.method == "POST":
            pairs = httpx.QueryParams(body)
            if path == "/api/system/settings":
                sent = pairs.get("languages-profiles")
                if sent:
                    self.profiles = json.loads(sent)
                return httpx.Response(204)
            if path in ("/api/series", "/api/movies"):
                table = self.series if path == "/api/series" else self.movies
                ids = pairs.get_list("seriesid" if path == "/api/series"
                                     else "radarrid")
                pids = pairs.get_list("profileid")
                for i, p in zip(ids, pids):
                    table[int(i)] = int(p)
                return httpx.Response(204)
        return httpx.Response(404)

    def posts(self, path=None):
        return [r for r in self.requests if r.method == "POST"
                and (path is None or r.url.path == path)]

    def client(self) -> BazarrClient:
        c = BazarrClient(BASE, "k")
        c._client = httpx.AsyncClient(
            base_url=f"{BASE}/api", headers=c._client.headers,
            transport=httpx.MockTransport(self.handler))
        return c


class Rig:
    def __init__(self, store):
        self.store = store
        self.bz = FakeBazarr()
        self.settings = SimpleNamespace(bazarr_always_get=[],
                                        bazarr_default_language="")
        self.radarr = SimpleNamespace(get_movie_by_tmdb=AsyncMock(
            side_effect=lambda t: RadarrMovie(
                id=MOVIE_ID, title="M", has_file=True, movie_file_id=1)
            if t == MOVIE_TMDB else None))
        self.sonarr = SimpleNamespace(get_series_by_tvdb=AsyncMock(
            side_effect=lambda t: SonarrSeries(id=SERIES_ID, title="S")
            if t == SHOW_TVDB else None))
        self.seerr = SimpleNamespace(
            get_tv_seasons=AsyncMock(return_value=([], SHOW_TVDB)))
        self.bd = {"bazarr": self.bz.client(), "store": store,
                   "radarr": self.radarr, "sonarr": self.sonarr,
                   "seerr": self.seerr,
                   "settings_store": SimpleNamespace(settings=self.settings)}
        self.app = SimpleNamespace(bot_data=self.bd)

    async def user(self, telegram_id, *langs):
        await self.store.link_with_plex(
            telegram_id=telegram_id, seerr_id=telegram_id, seerr_display="U",
            plex_token="t", plex_uuid=f"u{telegram_id}",
            plex_username=f"p{telegram_id}")
        for lang in langs:
            await self.store.add_subtitle_language(telegram_id, lang)

    def profile_posts(self):
        return [r for r in self.bz.posts("/api/system/settings")]

    def sent_profiles(self, n=0):
        form = httpx.QueryParams(self.profile_posts()[n].content.decode())
        return json.loads(form["languages-profiles"])


@pytest.fixture
def rig(fresh_store):
    return Rig(fresh_store)


def langs(p):
    return [i["language"] for i in p["items"]]


# --- Bazarr's own write routes: the request bodies ---------------------------

async def test_a_profile_write_sends_only_the_profiles_field_holding_every_profile():
    bz = FakeBazarr()
    client = bz.client()
    await client.set_language_profiles(bz.profiles)
    (post,) = bz.posts()
    pairs = httpx.QueryParams(post.content.decode())
    assert list(pairs.keys()) == ["languages-profiles"]
    assert json.loads(pairs["languages-profiles"]) == bz.profiles
    with pytest.raises(ValueError):
        await client.set_language_profiles([])
    assert len(bz.posts()) == 1
    await client.close()


async def test_a_title_gets_its_profile_by_position_in_two_lists():
    bz = FakeBazarr()
    client = bz.client()
    await client.set_series_profile([7, 8], [3, 4])
    await client.set_movie_profile([60], [3])
    series, movie = bz.posts()
    assert httpx.QueryParams(series.content.decode()).multi_items() == [
        ("seriesid", "7"), ("seriesid", "8"), ("profileid", "3"),
        ("profileid", "4")]
    assert httpx.QueryParams(movie.content.decode()).multi_items() == [
        ("radarrid", "60"), ("profileid", "3")]
    with pytest.raises(ValueError):
        await client.set_series_profile([7], [])
    await client.close()


# --- Choosing the profile -----------------------------------------------------

def test_a_title_with_no_profile_gets_a_new_plain_profile_named_for_its_languages():
    plan = plan_profile([profile(1, "A", [item("en", 1)])], None,
                        ["en", "fr"], NAMES)
    assert plan.create["profileId"] == 2
    assert plan.create["name"] == "Usher: English + French"
    assert [(i["language"], i["forced"], i["hi"]) for i in
            plan.create["items"]] == [("en", "False", "False"),
                                      ("fr", "False", "False")]
    assert plan.create["tag"] is None and plan.create["cutoff"] is None


def test_a_profile_with_exactly_the_wanted_plain_languages_is_reused():
    profiles = [profile(1, "A", [item("en", 1)]),
                profile(5, "Mine", [item("fr", 1), item("en", 2)])]
    plan = plan_profile(profiles, None, ["en", "fr"], NAMES)
    assert plan.profile_id == 5 and plan.create is None


def test_a_profile_with_filters_or_flagged_items_is_not_reused_for_a_plain_title():
    for other in (profile(5, "F", [item("en", 1), item("fr", 2)],
                          mustContain=["x"]),
                  profile(5, "F", [item("en", 1), item("fr", 2, forced="True")]),
                  profile(5, "F", [item("en", 1), item("fr", 2), item("de", 3)])):
        plan = plan_profile([other], None, ["en", "fr"], NAMES)
        assert plan.create is not None and plan.profile_id == 6


def test_a_title_keeps_every_item_it_had_and_gains_only_the_new_language():
    current = profile(2, "Forced", [item("en", 1), item("fr", 2, forced="True")],
                      mustContain=["x"], cutoff=1)
    plan = plan_profile([current], 2, ["es"], NAMES)
    created = plan.create
    assert created["items"][:2] == current["items"]
    assert created["items"][2]["language"] == "es"
    assert created["items"][2]["id"] == 3
    assert created["mustContain"] == ["x"] and created["cutoff"] == 1


def test_nothing_is_added_when_the_title_already_has_the_languages_plain():
    p = profile(1, "A", [item("en", 1), item("fr", 2)])
    assert plan_profile([p], 1, ["fr", "en"], NAMES).create is None
    assert plan_profile([p], 1, ["fr"], NAMES).profile_id == 1
    assert plan_profile([p], None, [], NAMES).profile_id is None


def test_a_forced_only_item_does_not_count_as_the_plain_language():
    p = profile(1, "A", [item("fr", 1, forced="True")])
    assert plan_profile([p], 1, ["fr"], NAMES).create is not None


def test_a_profile_list_in_an_unknown_shape_is_refused():
    with pytest.raises(tl.ProfilesUnusable):
        plan_profile([{"profileId": "x", "items": []}], None, ["en"], NAMES)


# --- A Request or Subscribe ----------------------------------------------------

async def test_a_movie_gets_the_users_language_plus_always_get_in_a_created_profile(rig):
    await rig.user(ALICE, "fr")
    rig.settings.bazarr_always_get = ["en"]
    rig.bz.movies[MOVIE_ID] = None
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    (post,) = rig.profile_posts()
    sent = rig.sent_profiles()
    assert sent[:2] == [profile(1, "Admin English", [item("en", 1)]),
                        rig.bz.profiles[1]]
    assert len(sent) == 3 and langs(sent[2]) == ["en", "fr"]
    assert sent[2]["name"] == "Usher: English + French"
    assert rig.bz.movies[MOVIE_ID] == 3
    assert await rig.store.list_title_languages() == {}


async def test_an_existing_exact_profile_is_reused_and_no_profile_is_written(rig):
    await rig.user(ALICE, "en")
    rig.bz.series[SERIES_ID] = None
    await add_languages_for(rig.bd, "tv", SHOW_TMDB, ALICE, now=NOW)
    assert rig.profile_posts() == []
    assert rig.bz.series[SERIES_ID] == 1


async def test_a_title_that_already_has_a_language_keeps_it_and_no_profile_changes(rig):
    """A show with Spanish, then a Subscribe in French: the new profile holds
    both, and every profile sent back is the one that was read."""
    await rig.user(ALICE, "fr")
    rig.bz.profiles.append(profile(3, "Spanish", [item("es", 1)]))
    before = json.loads(json.dumps(rig.bz.profiles))
    rig.bz.series[SERIES_ID] = 3
    await add_languages_for(rig.bd, "tv", SHOW_TMDB, ALICE, now=NOW)
    sent = rig.sent_profiles()
    assert sent[:3] == before
    assert langs(sent[3]) == ["es", "fr"]
    assert rig.bz.series[SERIES_ID] == 4
    assert rig.bz.profiles[:3] == before


async def test_a_user_with_no_picks_and_no_default_adds_nothing(rig):
    await rig.user(ALICE)
    rig.bz.movies[MOVIE_ID] = None
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    assert rig.bz.requests == []
    assert await rig.store.list_title_languages() == {}


async def test_a_user_who_never_touched_their_card_gets_the_default(rig):
    await rig.user(ALICE)
    rig.settings.bazarr_default_language = "es"
    rig.bz.movies[MOVIE_ID] = None
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    assert langs(rig.sent_profiles()[-1]) == ["es"]


async def test_a_user_who_picked_none_keeps_none_whatever_the_default(rig):
    await rig.user(ALICE)
    rig.settings.bazarr_default_language = "es"
    await rig.store.begin_subtitle_choice(ALICE, "es")
    await rig.store.remove_subtitle_language(ALICE, "es")
    assert await rig.store.effective_subtitle_languages(ALICE, "es") == []
    rig.bz.movies[MOVIE_ID] = None
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    assert rig.bz.requests == []


async def test_a_language_bazarr_has_not_enabled_is_not_added(rig):
    await rig.user(ALICE, "de")
    rig.bz.movies[MOVIE_ID] = None
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    assert rig.profile_posts() == []
    assert rig.bz.movies[MOVIE_ID] is None


async def test_a_request_for_someone_else_adds_only_always_get(rig):
    rig.settings.bazarr_always_get = ["es"]
    rig.bz.movies[MOVIE_ID] = None
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, None, now=NOW)
    assert langs(rig.sent_profiles()[-1]) == ["es"]


async def test_a_bazarr_that_is_down_never_raises_and_the_languages_wait(rig):
    await rig.user(ALICE, "fr")
    rig.bz.down = True
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    assert await rig.store.list_title_languages() == {
        ("movie", MOVIE_TMDB): {"fr"}}


async def test_without_a_subtitle_service_nothing_is_saved(rig):
    await rig.user(ALICE, "fr")
    rig.bd["bazarr"] = None
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    assert await rig.store.list_title_languages() == {}


# --- A title Bazarr does not know yet -----------------------------------------

async def test_a_title_bazarr_does_not_know_yet_is_added_once_when_it_appears(rig):
    await rig.user(ALICE, "fr")
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    assert rig.profile_posts() == []
    assert await rig.store.list_title_languages() == {
        ("movie", MOVIE_TMDB): {"fr"}}
    waiting = await run_title_language_pass(rig.app, now=NOW + 60)
    assert waiting.waiting == 1 and rig.profile_posts() == []
    rig.bz.movies[MOVIE_ID] = None
    done = await run_title_language_pass(rig.app, now=NOW + 120)
    assert done.done == 1 and len(rig.profile_posts()) == 1
    assert rig.bz.movies[MOVIE_ID] == 3
    again = await run_title_language_pass(rig.app, now=NOW + 180)
    assert again.done == 0 and len(rig.profile_posts()) == 1
    assert await rig.store.list_title_languages() == {}


async def test_a_title_missing_from_radarr_or_sonarr_waits_too(rig):
    await rig.user(ALICE, "fr")
    await add_languages_for(rig.bd, "tv", 999, ALICE, now=NOW)
    rig.seerr.get_tv_seasons.return_value = ([], 0)
    await add_languages_for(rig.bd, "tv", 998, ALICE, now=NOW)
    assert len(await rig.store.list_title_languages()) == 2
    assert rig.profile_posts() == []


async def test_saved_languages_older_than_the_limit_are_dropped_and_logged(
        rig, caplog):
    await rig.store.add_title_languages("movie", MOVIE_TMDB, ["fr"], NOW)
    await rig.store.add_title_languages("movie", 601, ["fr"],
                                        NOW + PENDING_MAX_AGE_S)
    with caplog.at_level("INFO", logger="usher"):
        result = await run_title_language_pass(
            rig.app, now=NOW + PENDING_MAX_AGE_S + 10)
    assert result.dropped == 1
    assert await rig.store.list_title_languages() == {("movie", 601): {"fr"}}
    assert "dropped 1 saved languages" in caplog.text


async def test_a_failing_bazarr_ends_the_pass_after_three_failures_and_keeps_the_rows(
        rig):
    for tmdb in range(700, 706):
        await rig.store.add_title_languages("movie", tmdb, ["fr"], NOW)
    rig.radarr.get_movie_by_tmdb.side_effect = RuntimeError("down")
    result = await run_title_language_pass(rig.app, now=NOW)
    assert result.failed == tl.FAILURES_MAX
    assert len(await rig.store.list_title_languages()) == 6


# --- Titles with no profile ----------------------------------------------------

async def test_the_pass_gives_titles_with_no_profile_the_always_get_languages(rig):
    rig.settings.bazarr_always_get = ["en", "es"]
    rig.bz.series.update({1: None, 2: 1})
    rig.bz.movies.update({10: None})
    result = await run_title_language_pass(rig.app, now=NOW)
    assert result.filled == 2
    assert rig.bz.series == {1: 3, 2: 1}
    assert rig.bz.movies == {10: 3}
    assert langs(rig.bz.profiles[-1]) == ["en", "es"]
    assert len(rig.profile_posts()) == 1


async def test_the_pass_changes_nothing_when_always_get_is_empty(rig):
    rig.bz.series.update({1: None})
    rig.bz.movies.update({10: None})
    result = await run_title_language_pass(rig.app, now=NOW)
    assert result.filled == 0 and rig.bz.requests == []
    assert rig.bz.series == {1: None}


async def test_the_pass_reuses_a_matching_profile_for_the_fill(rig):
    rig.settings.bazarr_always_get = ["en"]
    rig.bz.series.update({1: None})
    await run_title_language_pass(rig.app, now=NOW)
    assert rig.profile_posts() == [] and rig.bz.series == {1: 1}


# --- The Subtitles card's default and its store --------------------------------

async def test_the_default_applies_until_the_card_is_touched_then_the_picks_are_theirs(
        fresh_store):
    r = Rig(fresh_store)
    await r.user(ALICE)
    assert await fresh_store.effective_subtitle_languages(ALICE, "es") == ["es"]
    assert await fresh_store.effective_subtitle_languages(ALICE, "") == []
    await fresh_store.begin_subtitle_choice(ALICE, "es")
    await fresh_store.add_subtitle_language(ALICE, "fr")
    assert await fresh_store.effective_subtitle_languages(
        ALICE, "es") == ["es", "fr"]
    await fresh_store.remove_subtitle_language(ALICE, "es")
    await fresh_store.remove_subtitle_language(ALICE, "fr")
    assert await fresh_store.effective_subtitle_languages(ALICE, "es") == []


async def test_a_user_with_picks_from_before_the_default_existed_keeps_them(
        fresh_store):
    r = Rig(fresh_store)
    await r.user(ALICE, "fr")
    assert await fresh_store.effective_subtitle_languages(
        ALICE, "es") == ["fr"]
    await fresh_store.begin_subtitle_choice(ALICE, "es")
    assert await fresh_store.list_subtitle_languages(ALICE) == ["fr"]


async def test_an_unlink_brings_the_default_back(fresh_store):
    r = Rig(fresh_store)
    await r.user(ALICE)
    await fresh_store.begin_subtitle_choice(ALICE, "es")
    await fresh_store.remove_subtitle_language(ALICE, "es")
    await fresh_store.unlink(ALICE)
    await r.user(ALICE)
    assert await fresh_store.effective_subtitle_languages(ALICE, "es") == ["es"]


async def test_changing_a_users_languages_later_touches_no_title(rig):
    await rig.user(ALICE, "fr")
    rig.bz.movies[MOVIE_ID] = None
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    posts = len(rig.bz.posts())
    await rig.store.add_subtitle_language(ALICE, "es")
    await rig.store.remove_subtitle_language(ALICE, "fr")
    await run_title_language_pass(rig.app, now=NOW + 10)
    assert len(rig.bz.posts()) == posts


# --- The entry points ------------------------------------------------------------

async def _drain(bd):
    import asyncio
    await asyncio.gather(*list(bd.get("title_language_tasks", ())))


def _record(monkeypatch):
    calls = []

    async def fake(bd, media_type, tmdb_id, telegram_id, tvdb_id=0, now=None):
        calls.append((media_type, tmdb_id, telegram_id))
    monkeypatch.setattr(tl, "add_languages_for", fake)
    return calls


async def test_subscribing_to_a_show_adds_the_languages_once(
        fresh_store, monkeypatch):
    calls = _record(monkeypatch)
    fresh_store.get = AsyncMock(return_value=make_link(telegram_id=42))
    ctx = make_ctx(admin_id=999)
    ctx.bot_data["store"] = fresh_store
    ctx.bot_data["bazarr"] = object()
    for _ in range(2):
        await subscribe_show(make_update(callback_data="folad:500",
                                         user_id=42), ctx, 500)
    await _drain(ctx.bot_data)
    assert calls == [("tv", 500, 42)]


async def test_subscribing_to_a_movie_adds_the_languages(monkeypatch):
    calls = _record(monkeypatch)
    ctx = make_ctx(admin_id=999, link=make_link(telegram_id=42))
    ctx.bot_data["bazarr"] = object()
    await subscription_add(make_update(callback_data="subadd:movie:600",
                                       user_id=42), ctx)
    await _drain(ctx.bot_data)
    assert calls == [("movie", 600, 42)]


async def test_a_subscribe_without_a_subtitle_service_starts_nothing(monkeypatch):
    calls = _record(monkeypatch)
    ctx = make_ctx(admin_id=999, link=make_link(telegram_id=42))
    await subscription_add(make_update(callback_data="subadd:movie:600",
                                       user_id=42), ctx)
    assert calls == [] and "title_language_tasks" not in ctx.bot_data


async def test_a_remaining_seasons_request_adds_the_languages(monkeypatch):
    from bot.request_flow import remaining_seasons_send
    from seerr import REQUEST_STATUS_PENDING, CreatedRequest
    from seerr import SeasonAvailability
    calls = _record(monkeypatch)
    ctx = make_ctx(admin_id=999, link=make_link(telegram_id=42))
    ctx.bot_data["bazarr"] = object()
    ctx.bot_data["seerr"].get_tv_season_availability.return_value = [
        SeasonAvailability(1, False)]
    ctx.bot_data["seerr"].create_request.return_value = CreatedRequest(
        id=3, status=REQUEST_STATUS_PENDING, seasons=[1])
    await remaining_seasons_send(make_update(callback_data="rqrgo:500",
                                             user_id=42), ctx)
    await _drain(ctx.bot_data)
    assert calls == [("tv", 500, 42)]


async def test_a_failed_request_adds_nothing(monkeypatch):
    from bot.request_flow import remaining_seasons_send
    from seerr import SeasonAvailability
    calls = _record(monkeypatch)
    ctx = make_ctx(admin_id=999, link=make_link(telegram_id=42))
    ctx.bot_data["bazarr"] = object()
    ctx.bot_data["seerr"].get_tv_season_availability.return_value = [
        SeasonAvailability(1, False)]
    ctx.bot_data["seerr"].create_request.side_effect = RuntimeError("no")
    await remaining_seasons_send(make_update(callback_data="rqrgo:500",
                                             user_id=42), ctx)
    await _drain(ctx.bot_data)
    assert calls == []


# --- The Subtitles card ---------------------------------------------------------

def _labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


async def test_the_card_shows_the_default_as_chosen_until_the_user_changes_it(
        rig):
    from bot.subtitles import _card
    await rig.user(ALICE)
    text, markup = await _card(rig.store, rig.bz.client(), ALICE, 0, "es")
    assert "✅ Spanish" in _labels(markup)
    text, markup = await _card(rig.store, rig.bz.client(), ALICE, 0, "")
    assert not any(label.startswith("✅") for label in _labels(markup))


async def test_tapping_the_default_picks_none_and_tapping_another_keeps_it(rig):
    from bot.subtitles import subtitle_toggle
    await rig.user(ALICE)
    ctx = make_ctx(admin_id=999, link=make_link(telegram_id=ALICE))
    ctx.bot_data.update({"store": rig.store, "bazarr": rig.bz.client(),
                         "settings_store": rig.bd["settings_store"]})
    rig.settings.bazarr_default_language = "es"
    ctx.bot_data["store"].get = AsyncMock(
        return_value=make_link(telegram_id=ALICE))
    await subtitle_toggle(make_update(callback_data="stt:fr",
                                      user_id=ALICE), ctx)
    assert await rig.store.effective_subtitle_languages(
        ALICE, "es") == ["es", "fr"]
    await subtitle_toggle(make_update(callback_data="stt:es",
                                      user_id=ALICE), ctx)
    await subtitle_toggle(make_update(callback_data="stt:fr",
                                      user_id=ALICE), ctx)
    assert await rig.store.effective_subtitle_languages(ALICE, "es") == []
