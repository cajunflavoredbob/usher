"""Adding the User's subtitle languages (and the Admin's Always get languages)
to a title's language profile. Bazarr is a stateful mock of the routes Usher
uses, behind a real BazarrClient, so the request bodies are the real ones:
the profile table is replaced whole by a write, as in Bazarr's source."""
from __future__ import annotations

import ast
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import bot.link_flow  # noqa: F401 (registers the Account hub the card links back to)
import bot.title_languages as tl
from bazarr import BazarrClient, searched_languages
from bot.follows import subscribe_show
from bot.subscriptions import subscription_add
from bot.title_languages import (add_languages_for, plan_profile,
                                 run_title_language_pass)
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


def as_bazarr_reads(p):
    """A profile as Bazarr's profiles GET answers it after the settings post
    stored it (bazarr/api/system/settings.py post, bazarr/app/database.py
    update_profile_id_list at bfe4593): cutoff and originalFormat are integer
    columns that hold NULL for null, undefined or empty, mustContain and
    mustNotContain are stored as str(list) and read back with literal_eval,
    and items are stored as JSON."""
    def none_key(v):
        return v in ("null", "undefined", "", None)
    out = dict(p)
    out["cutoff"] = None if none_key(p["cutoff"]) else p["cutoff"]
    out["originalFormat"] = (None if none_key(p["originalFormat"])
                             else int(p["originalFormat"]))
    for key in ("mustContain", "mustNotContain"):
        out[key] = ast.literal_eval(str(p[key]))
    out["items"] = json.loads(json.dumps(p["items"]))
    out["tag"] = p.get("tag")
    return out


def enhanced(pid, name, groups, **over):
    """An enhanced profile as Bazarr 1.6.3 and 1.6.4 list it: `items` is the
    flat list of every group's items and `groups` keeps the groups."""
    return profile(pid, name, [i for g in groups for i in g["items"]],
                   profileType="enhanced", groups=groups, **over)


def group(gid, operator, *items):
    return {"id": gid, "operator": operator, "items": list(items)}


def refusal(sent, release):
    """What Bazarr's settings save answers a `languages-profiles` list with:
    None when it saves, else its 400 text. Read at the v1.6.3 and
    v1.6.4-beta.8 tags, bazarr/api/system/settings.py
    validate_languages_profiles and _enhanced_profile_error: an enhanced
    profile (on 1.6.4 every profile, and profileType defaults to enhanced)
    must send `items` as {"groups": [...]}, each group with an int id that is
    not 65535, an AND or OR operator and at least one item, and a cutoff that
    is null, 65535 or one of its group ids. v1.6.2 checks nothing."""
    if release == "1.6.2":
        return None
    default = "enhanced" if release == "1.6.4" else "basic"
    for p in sent:
        kind = p.get("profileType", default)
        if release == "1.6.4" and kind != "enhanced":
            return f"Languages profile {p['name']!r} has an unsupported type"
        if kind != "enhanced":
            continue
        groups = (p["items"].get("groups")
                  if isinstance(p["items"], dict) else None)
        if not isinstance(groups, list) or not groups:
            return (f"Languages profile {p['name']!r} is invalid: it must "
                    f"have at least one group")
        ids = [g.get("id") for g in groups]
        if any(not isinstance(i, int) or i == 65535 for i in ids) or (
                len(set(ids)) != len(ids)):
            return f"Languages profile {p['name']!r} has a bad group id"
        for g in groups:
            if g.get("operator") not in ("AND", "OR") or not g.get("items"):
                return f"Languages profile {p['name']!r} has a bad group"
        if p["cutoff"] not in ("null", "undefined", "", None, 65535, *ids):
            return f"Languages profile {p['name']!r}: cutoff matches no group"
    return None


def as_release_reads(p, release):
    """A saved profile as the profiles GET answers it on `release`
    (bazarr/app/database.py update_profile_id_list and parse_profile_items
    at v1.6.3 and v1.6.4-beta.8): 1.6.3 and later add profileType, and an
    enhanced profile comes back with flat `items` plus its `groups`."""
    out = as_bazarr_reads(p)
    if release == "1.6.2":
        return out
    out["profileType"] = p.get("profileType",
                               "enhanced" if release == "1.6.4" else "basic")
    if out["profileType"] == "enhanced":
        groups = out["items"]["groups"]
        out["items"] = [i for g in groups for i in g["items"]]
        out["groups"] = groups
    return out


class FakeBazarr:
    """Languages, profiles, and the series and movies lists with their
    profile ids. A settings write with `languages-profiles` replaces the
    whole table (a profile not sent is deleted), as Bazarr's `post` does, and
    what is stored comes back the way Bazarr reads it (as_bazarr_reads)."""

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
        self.hold = None     # an asyncio.Event: the first title read waits
        self.held = False
        self.release = "1.6.2"   # whose settings save and profile list
        self.refuse_all = False  # every profile save answers 400
        self.version = None      # the status version; None reports `release`

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("down", request=request)
        path, body = request.url.path, request.content.decode()
        if request.method == "GET":
            if (path == "/api/series" and self.hold is not None
                    and not self.held
                    and request.url.params.get_list("seriesid[]")):
                # Answer with the table as it is now, but only once released:
                # a read that a rival write has since made stale.
                self.held = True
                ids = request.url.params.get_list("seriesid[]")
                stale = [{"sonarrSeriesId": i, "profileId": p}
                         for i, p in self.series.items() if str(i) in ids]
                await self.hold.wait()
                return httpx.Response(200, json={"data": stale,
                                                 "total": len(stale)})
            if path == "/api/system/status":
                return httpx.Response(200, json={"data": {
                    "bazarr_version": self.version or self.release}})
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
                    error = ("refused" if self.refuse_all
                             else refusal(json.loads(sent), self.release))
                    if error:
                        return httpx.Response(400, json=error)
                    self.profiles = [as_release_reads(p, self.release)
                                     for p in json.loads(sent)]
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


async def test_a_basic_profile_is_sent_back_flat_and_an_enhanced_one_as_its_groups():
    bz = FakeBazarr()
    bz.release = "1.6.3"
    bz.profiles = [as_release_reads(p, "1.6.3") for p in bz.profiles]
    bz.profiles.append(enhanced(3, "Either", [
        group(1, "OR", item("en", 1), item("es", 2)),
        group(2, "AND", item("fr", 3))], cutoff=1))
    before = json.loads(json.dumps(bz.profiles))
    client = bz.client()
    await client.set_language_profiles(bz.profiles)
    await client.close()
    sent = json.loads(httpx.QueryParams(
        bz.posts()[0].content.decode())["languages-profiles"])
    assert sent[:2] == before[:2]
    assert sent[2]["items"] == {"groups": before[2]["groups"]}
    assert "groups" not in sent[2]
    assert sent[2]["profileType"] == "enhanced"
    assert bz.profiles == before


# --- Bazarr 1.6.3 and 1.6.4: enhanced profiles -----------------------------------

async def test_on_1_6_3_a_title_gains_a_language_beside_an_enhanced_profile(rig):
    """1.6.3 lists an enhanced profile flat with its groups but refuses it
    back flat with a 400; the save goes through, the profiles read are kept,
    and the title gets a new profile written in the enhanced form."""
    rig.bz.release = "1.6.3"
    rig.bz.profiles = [as_release_reads(p, "1.6.3") for p in rig.bz.profiles]
    rig.bz.profiles.append(enhanced(3, "Page made", [
        group(1, "AND", item("en", 1))]))
    before = json.loads(json.dumps(rig.bz.profiles))
    rig.bz.movies[MOVIE_ID] = None
    await rig.user(ALICE, "fr")
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    assert rig.bz.movies[MOVIE_ID] == 4
    assert len(rig.profile_posts()) == 1
    assert rig.bz.profiles[:3] == before
    assert langs(rig.bz.profiles[3]) == ["fr"]
    assert rig.bz.profiles[3]["profileType"] == "enhanced"


async def test_on_1_6_4_a_new_profile_is_written_as_one_all_of_group(rig):
    rig.bz.release = "1.6.4"
    rig.bz.profiles = [enhanced(1, "English", [group(1, "AND", item("en", 1))])]
    rig.bz.movies[MOVIE_ID] = None
    await rig.user(ALICE, "fr")
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    assert rig.bz.movies[MOVIE_ID] == 2
    made = rig.bz.profiles[1]
    assert made["profileType"] == "enhanced" and made["cutoff"] is None
    assert [(g["operator"], [i["language"] for i in g["items"]])
            for g in made["groups"]] == [("AND", ["fr"])]


async def test_on_1_6_4_an_empty_profile_table_gets_its_first_profile_as_groups(rig):
    """With no profile listed, the form follows the version Bazarr reports:
    1.6.4 refuses a flat profile."""
    rig.bz.release, rig.bz.version = "1.6.4", "v1.6.4-beta.8"
    rig.bz.profiles = []
    rig.bz.movies[MOVIE_ID] = None
    await rig.user(ALICE, "fr")
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    assert rig.bz.movies[MOVIE_ID] == 1
    (made,) = rig.bz.profiles
    assert made["profileType"] == "enhanced"
    assert [(g["operator"], [i["language"] for i in g["items"]])
            for g in made["groups"]] == [("AND", ["fr"])]


async def test_on_1_6_3_an_empty_profile_table_gets_a_flat_first_profile(rig):
    rig.bz.release = "1.6.3"
    rig.bz.profiles = []
    rig.bz.movies[MOVIE_ID] = None
    await rig.user(ALICE, "fr")
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    assert rig.bz.movies[MOVIE_ID] == 1
    (made,) = rig.bz.profiles
    assert made["profileType"] == "basic" and "groups" not in made
    assert langs(made) == ["fr"]


async def test_on_1_6_4_a_title_with_an_enhanced_profile_keeps_its_groups_and_gains_one(rig):
    rig.bz.release = "1.6.4"
    rig.bz.profiles = [enhanced(1, "English or Spanish", [
        group(4, "OR", item("en", 1), item("es", 2, hi="True"))],
        mustContain=["x"])]
    rig.bz.series[SERIES_ID] = 1
    await rig.user(ALICE, "fr")
    await add_languages_for(rig.bd, "tv", SHOW_TMDB, ALICE, now=NOW)
    assert rig.bz.series[SERIES_ID] == 2
    made = rig.bz.profiles[1]
    assert made["groups"][0] == rig.bz.profiles[0]["groups"][0]
    assert made["groups"][1]["operator"] == "AND"
    assert made["groups"][1]["id"] == 5
    assert made["groups"][1]["items"][0]["language"] == "fr"
    assert made["groups"][1]["items"][0]["id"] == 3
    assert made["mustContain"] == ["x"]


async def test_a_refused_profile_save_logs_a_warning_with_the_status_and_counts_as_failed(
        rig, caplog):
    rig.bz.refuse_all = True
    rig.bz.movies[MOVIE_ID] = None
    await rig.store.add_title_languages("movie", MOVIE_TMDB, ["fr"], NOW)
    with caplog.at_level("WARNING", logger="usher"):
        result = await run_title_language_pass(rig.app, now=NOW)
    assert result.failed == 1
    assert rig.bz.movies[MOVIE_ID] is None
    assert any(r.levelname == "WARNING" and "refused" in r.getMessage()
               and "400" in r.getMessage() for r in caplog.records)


# --- A cutoff or an either-or group ----------------------------------------------

def test_a_cutoff_is_dropped_from_the_profile_a_language_is_added_to():
    for cutoff in (65535, 1):
        current = profile(1, "English", [item("en", 1)], cutoff=cutoff)
        plan = plan_profile([current], 1, ["es"], NAMES)
        assert plan.create["cutoff"] is None
        assert langs(plan.create) == ["en", "es"]
        assert searched_languages(plan.create) == {"en", "es"}


def test_a_language_held_back_by_a_cutoff_gets_a_profile_without_it():
    current = profile(1, "Any", [item("en", 1), item("es", 2)], cutoff=65535)
    plan = plan_profile([current], 1, ["es"], NAMES)
    assert plan.create is not None and plan.create["cutoff"] is None
    assert langs(plan.create) == ["en", "es"]


def test_a_language_in_an_either_or_group_is_added_in_its_own_all_of_group():
    current = enhanced(1, "English or Spanish", [
        group(1, "OR", item("en", 1), item("es", 2))], cutoff=1)
    plan = plan_profile([current], 1, ["es"], NAMES)
    assert plan.create["cutoff"] is None
    assert [(g["id"], g["operator"], [i["language"] for i in g["items"]])
            for g in plan.create["groups"]] == [
        (1, "OR", ["en", "es"]), (2, "AND", ["es"])]
    assert searched_languages(plan.create) == {"es"}


def test_a_language_in_an_all_of_group_with_no_cutoff_needs_nothing_added():
    current = enhanced(1, "Both", [
        group(1, "AND", item("en", 1), item("es", 2))])
    assert plan_profile([current], 1, ["es"], NAMES) == tl.Plan(1)


@pytest.mark.parametrize("p, searched", [
    (profile(1, "A", [item("en", 1), item("es", 2)]), {"en", "es"}),
    (profile(1, "A", [item("en", 1), item("es", 2)], cutoff=65535), set()),
    (profile(1, "A", [item("es", 1), item("es", 2, hi="True")],
             cutoff=65535), {"es"}),
    (profile(1, "A", [item("en", 1), item("es", 2)], cutoff=2), {"es"}),
    (profile(1, "A", [item("en", 1), item("es", 2)], cutoff=9),
     {"en", "es"}),
    (profile(1, "A", [item("en", 1), item("es", 2, forced="True")],
             cutoff=1), {"en"}),
    (enhanced(1, "E", [group(1, "OR", item("en", 1), item("es", 2)),
                       group(2, "AND", item("fr", 3))]), {"fr"}),
    (enhanced(1, "E", [group(1, "AND", item("en", 1), item("es", 2)),
                       group(2, "AND", item("fr", 3))], cutoff=1),
     {"en", "es"}),
    (enhanced(1, "E", [group(1, "AND", item("en", 1)),
                       group(2, "AND", item("fr", 2))], cutoff=65535), set()),
    (enhanced(1, "E", [group(1, "OR", item("en", 1),
                             item("en", 2, hi="True"))], cutoff=65535),
     {"en"}),
])
def test_a_language_is_searched_only_when_no_cutoff_or_either_or_group_can_stop_bazarr_first(
        p, searched):
    """Bazarr's rule, read at v1.6.2 (bazarr/subtitles/indexer/series.py
    list_missing_subtitles, bazarr/app/database.py get_profile_cutoff) and
    v1.6.3 and v1.6.4-beta.8 (bazarr/subtitles/indexer/profile_requirements.py
    calculate_missing_subtitles and calculate_enhanced_missing_subtitles): a
    met cutoff means nothing is missing; 65535 is met by any item (basic) or
    any satisfied group (enhanced), another cutoff by that item or group, and
    a cutoff matching none is never met. An OR group is satisfied by any one
    of its items."""
    assert searched_languages(p) == searched


# --- Choosing the profile -----------------------------------------------------

def test_a_profile_made_on_bazarrs_page_with_original_format_0_is_reused():
    page = profile(5, "Mine", [item("en", 1), item("fr", 2)], originalFormat=0)
    plan = plan_profile([page], None, ["en", "fr"], NAMES)
    assert plan == tl.Plan(5)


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


def test_a_profile_with_filters_flagged_items_or_extra_languages_is_not_reused_for_a_plain_title():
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
    assert created["mustContain"] == ["x"] and created["cutoff"] is None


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
    before = json.loads(json.dumps(rig.bz.profiles))
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    assert len(rig.profile_posts()) == 1
    sent = rig.sent_profiles()
    assert sent[:2] == before
    assert len(sent) == 3 and langs(sent[2]) == ["en", "fr"]
    assert sent[2]["name"] == "Usher: English + French"
    assert rig.bz.movies[MOVIE_ID] == 3
    assert await rig.store.list_title_languages() == {
        ("movie", MOVIE_TMDB): {"en", "fr"}}


async def test_an_existing_exact_profile_is_reused_and_no_profile_is_written(rig):
    await rig.user(ALICE, "en")
    rig.bz.series[SERIES_ID] = None
    await add_languages_for(rig.bd, "tv", SHOW_TMDB, ALICE, now=NOW)
    assert rig.profile_posts() == []
    assert rig.bz.series[SERIES_ID] == 1


async def test_a_title_that_already_has_a_language_keeps_it_and_no_existing_profile_changes(rig):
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


async def test_a_user_who_has_not_tapped_a_language_or_none_gets_the_default(rig):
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


async def test_a_title_added_for_nobody_adds_only_always_get(rig):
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
    assert await rig.store.list_title_languages() == {
        ("movie", MOVIE_TMDB): {"fr"}}


async def test_a_title_bazarr_does_not_list_or_with_no_tvdb_id_waits(rig):
    await rig.user(ALICE, "fr")
    await add_languages_for(rig.bd, "tv", 999, ALICE, now=NOW)
    rig.seerr.get_tv_seasons.return_value = ([], 0)
    await add_languages_for(rig.bd, "tv", 998, ALICE, now=NOW)
    assert len(await rig.store.list_title_languages()) == 2
    assert rig.profile_posts() == []


@pytest.mark.parametrize("days", [14, 45, 90])
async def test_a_movie_requested_long_before_bazarr_lists_it_still_gets_its_languages(
        rig, days):
    await rig.user(ALICE, "fr")
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    late = NOW + days * 86400 + 10
    waiting = await run_title_language_pass(rig.app, now=late)
    assert waiting.waiting == 1 and rig.profile_posts() == []
    rig.bz.movies[MOVIE_ID] = None
    done = await run_title_language_pass(rig.app, now=late + 60)
    assert done.done == 1
    assert langs(rig.bz.profiles[rig.bz.movies[MOVIE_ID] - 1]) == ["fr"]


async def test_a_movie_whose_profile_was_dropped_after_a_file_replace_gets_its_languages_back_on_the_next_pass(
        rig):
    await rig.user(ALICE, "fr")
    rig.bz.movies[MOVIE_ID] = None
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    assert rig.bz.movies[MOVIE_ID] == 3
    rig.bz.movies[MOVIE_ID] = None
    result = await run_title_language_pass(rig.app, now=NOW + 6 * 3600)
    assert result.done == 1
    assert rig.bz.movies[MOVIE_ID] == 3
    assert len(rig.profile_posts()) == 1


async def test_a_language_already_on_the_profile_is_not_added_twice_and_causes_no_write(
        rig):
    await rig.user(ALICE, "fr")
    rig.bz.movies[MOVIE_ID] = None
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    before = len(rig.bz.requests)
    posts = len(rig.bz.posts())
    result = await run_title_language_pass(rig.app, now=NOW + 6 * 3600)
    assert result.done == 0
    assert len(rig.bz.posts()) == posts
    assert rig.bz.movies[MOVIE_ID] == 3
    assert len(rig.bz.requests) > before
    assert langs(rig.bz.profiles[2]) == ["fr"]


async def test_a_language_removed_by_hand_comes_back_on_the_next_pass(rig):
    await rig.user(ALICE, "fr", "es")
    rig.bz.movies[MOVIE_ID] = None
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    assert set(langs(rig.bz.profiles[rig.bz.movies[MOVIE_ID] - 1])) == {
        "fr", "es"}
    rig.bz.movies[MOVIE_ID] = 3
    rig.bz.profiles[2] = profile(3, "By hand", [item("fr", 1)])
    result = await run_title_language_pass(rig.app, now=NOW + 6 * 3600)
    assert result.done == 1
    assert set(langs(rig.bz.profiles[rig.bz.movies[MOVIE_ID] - 1])) == {
        "fr", "es"}


async def test_languages_pending_before_the_upgrade_are_kept_and_added(rig):
    """A row from before the upgrade (queued long ago, never tried) is the
    lasting record: the pass adds it and the row stays."""
    await rig.store.add_title_languages("movie", MOVIE_TMDB, ["fr"], NOW)
    rig.bz.movies[MOVIE_ID] = None
    result = await run_title_language_pass(rig.app, now=NOW + 200 * 86400)
    assert result.done == 1
    assert langs(rig.bz.profiles[rig.bz.movies[MOVIE_ID] - 1]) == ["fr"]
    assert await rig.store.list_title_languages() == {
        ("movie", MOVIE_TMDB): {"fr"}}


async def test_a_failing_lookup_ends_the_saved_titles_after_failures_max_failures_and_keeps_the_rows(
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

async def test_the_default_applies_until_a_language_is_tapped_then_the_picks_are_theirs(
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


async def test_the_card_shows_the_default_as_chosen_for_a_user_who_has_not_tapped_a_language_or_none(
        rig):
    from bot.subtitles import _card
    await rig.user(ALICE)
    text, markup = await _card(rig.store, rig.bz.client(), ALICE, 0, "es")
    assert "✅ Spanish" in _labels(markup)
    text, markup = await _card(rig.store, rig.bz.client(), ALICE, 0, "")
    assert not any(label.startswith("✅") for label in _labels(markup))


async def test_tapping_another_language_keeps_the_default_as_a_pick_and_tapping_each_pick_leaves_none(rig):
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


# --- Everyone's languages, the default included ------------------------------

async def test_every_users_languages_count_the_default_until_they_tap_a_language_or_none(
        rig):
    await rig.user(ALICE)
    await rig.user(12, "fr")
    await rig.user(13)
    await rig.store.begin_subtitle_choice(13, "es")
    await rig.store.remove_subtitle_language(13, "es")
    assert await rig.store.effective_subtitle_languages_by_user("es") == {
        ALICE: ["es"], 12: ["fr"]}
    assert await rig.store.effective_subtitle_languages_by_user("") == {
        12: ["fr"]}
    assert await rig.store.list_chosen_subtitle_languages("es") == ["es", "fr"]
    assert await rig.store.list_chosen_subtitle_languages() == ["fr"]


async def test_a_person_with_no_mapping_has_no_languages_even_with_a_default(
        rig):
    assert await rig.store.effective_subtitle_languages(99, "es") == []
    assert await rig.store.effective_subtitle_languages_by_user("es") == {}


async def test_the_none_button_clears_the_picks_and_ends_the_default(rig):
    from bot.subtitles import subtitle_none
    await rig.user(ALICE, "fr")
    rig.settings.bazarr_default_language = "es"
    ctx = make_ctx(admin_id=999, link=make_link(telegram_id=ALICE))
    ctx.bot_data.update({"store": rig.store, "bazarr": rig.bz.client(),
                         "settings_store": rig.bd["settings_store"]})
    ctx.bot_data["store"].get = AsyncMock(
        return_value=make_link(telegram_id=ALICE))
    upd = make_update(callback_data="stn", user_id=ALICE)
    await subtitle_none(upd, ctx)
    assert await rig.store.effective_subtitle_languages(ALICE, "es") == []
    assert await rig.store.list_subtitle_languages(ALICE) == []
    assert not any(b.callback_data == "stn"
                   for row in upd.callback_query.edits[-1][
                       "reply_markup"].inline_keyboard for b in row)


async def test_the_none_button_shows_only_while_there_is_a_pick(rig):
    from bot.subtitles import _card
    await rig.user(ALICE, "fr")
    _, markup = await _card(rig.store, rig.bz.client(), ALICE, 0, "")
    assert "🚫 None" in _labels(markup)
    await rig.store.clear_subtitle_choice(ALICE)
    _, markup = await _card(rig.store, rig.bz.client(), ALICE, 0, "")
    assert "🚫 None" not in _labels(markup)


async def test_the_ticket_reporters_languages_include_the_default(rig):
    from bot.tickets import _reporter_subtitle_languages
    await rig.store.link_with_plex(
        telegram_id=ALICE, seerr_id=77, seerr_display="U", plex_token="t",
        plex_uuid="u", plex_username="p")
    rig.settings.bazarr_default_language = "es"
    ctx = SimpleNamespace(bot_data=rig.bd)
    fix = SimpleNamespace(reporter_id=77)
    assert await _reporter_subtitle_languages(ctx, fix) == ["es"]


# --- Racing adds ------------------------------------------------------------------

async def test_two_adds_on_one_title_at_once_keep_both_languages(rig):
    rig.bz.enabled.add("de")
    await rig.user(ALICE, "fr")
    await rig.user(12, "de")
    rig.bz.profiles.append(profile(3, "Spanish", [item("es", 1)]))
    rig.bz.series[SERIES_ID] = 3
    rig.bz.hold = asyncio.Event()
    first = asyncio.create_task(add_languages_for(
        rig.bd, "tv", SHOW_TMDB, ALICE, now=NOW))
    while not rig.bz.held:
        await asyncio.sleep(0)
    second = asyncio.create_task(add_languages_for(
        rig.bd, "tv", SHOW_TMDB, 12, now=NOW))
    await asyncio.sleep(0.05)
    rig.bz.hold.set()
    await asyncio.gather(first, second)
    final = next(p for p in rig.bz.profiles
                 if p["profileId"] == rig.bz.series[SERIES_ID])
    assert set(langs(final)) == {"es", "fr", "de"}
    assert await rig.store.list_title_languages() == {
        ("tv", SHOW_TMDB): {"fr", "de"}}


async def test_the_fill_leaves_a_title_that_gained_a_profile_since_the_list(rig):
    rig.settings.bazarr_always_get = ["en"]
    rig.bz.series.update({1: None, 2: None})
    real = rig.bd["bazarr"].list_titles_without_profile

    async def list_then_a_profile_appears(kind):
        ids = await real(kind)
        if kind == "series":
            rig.bz.series[1] = 2
        return ids
    rig.bd["bazarr"].list_titles_without_profile = list_then_a_profile_appears
    result = await run_title_language_pass(rig.app, now=NOW)
    assert rig.bz.series == {1: 2, 2: 1}
    assert result.filled == 1


async def test_the_fill_gives_the_write_lock_up_between_small_batches(rig):
    rig.settings.bazarr_always_get = ["en"]
    rig.bz.series.update({n: None for n in range(1, 21)})
    bazarr = rig.bd["bazarr"]
    real = bazarr.get_series_profile
    reads = []

    async def slow_read(item_id):
        await asyncio.sleep(0)
        reads.append(item_id)
        return await real(item_id)
    bazarr.get_series_profile = slow_read
    seen = []

    async def rival():
        async with tl.settings_write_lock():
            seen.append(len(reads))
    passing = asyncio.create_task(run_title_language_pass(rig.app, now=NOW))
    while not reads:
        await asyncio.sleep(0)
    await asyncio.wait_for(rival(), 5)
    result = await asyncio.wait_for(passing, 10)
    assert seen[0] <= 5
    assert result.filled == 20


async def test_the_fill_stops_when_the_connection_was_replaced_between_batches(rig):
    rig.settings.bazarr_always_get = ["en"]
    rig.bz.series.update({n: None for n in range(1, 4 * tl.FILL_CHUNK)})
    bazarr = rig.bd["bazarr"]
    real = bazarr.set_series_profile

    async def replace_then_set(ids, pids):
        rig.bd["bazarr"] = object()
        await real(ids, pids)
    bazarr.set_series_profile = replace_then_set
    result = await run_title_language_pass(rig.app, now=NOW)
    assert result.filled == tl.FILL_CHUNK


async def test_titles_that_cannot_be_filled_do_not_use_up_the_pass_limit(
        rig, monkeypatch):
    monkeypatch.setattr(tl, "FILL_TITLES_MAX", 5)
    rig.settings.bazarr_always_get = ["en"]
    stale = list(range(1, 11))           # listed as bare, but have a profile
    bare = [11, 12, 13]
    rig.bz.series.update({**{n: 1 for n in stale}, **{n: None for n in bare}})
    bazarr = rig.bd["bazarr"]

    async def listed(kind):
        return stale + bare if kind == "series" else []
    bazarr.list_titles_without_profile = listed
    result = await run_title_language_pass(rig.app, now=NOW)
    assert result.filled == 3
    assert all(rig.bz.series[n] == 1 for n in bare)


# --- Reusing a profile -------------------------------------------------------------

async def test_a_profile_usher_wrote_is_reused_when_bazarr_answers_in_its_own_shape(rig):
    """Bazarr stores mustContain as str(list) and the cutoff and originalFormat
    in integer columns; the profile it answers with is the one reused."""
    rig.bz.enabled.add("de")
    rig.bz.profiles.append(profile(
        3, "Spanish", [item("es", 1)], cutoff=1, originalFormat=True,
        mustContain=["x"], mustNotContain=["cam"]))
    rig.bz.series[SERIES_ID] = 3
    rig.bz.movies[MOVIE_ID] = 3
    await rig.user(ALICE, "fr")
    await add_languages_for(rig.bd, "tv", SHOW_TMDB, ALICE, now=NOW)
    made = rig.bz.series[SERIES_ID]
    assert made == 4 and len(rig.profile_posts()) == 1
    assert rig.bz.profiles[3]["originalFormat"] == 1
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    assert rig.bz.movies[MOVIE_ID] == made and len(rig.profile_posts()) == 1


async def test_a_title_with_no_profile_reuses_a_profile_usher_made_for_the_fill(rig):
    rig.settings.bazarr_always_get = ["es", "fr"]
    rig.bz.series.update({1: None})
    rig.bz.movies.update({10: None})
    await run_title_language_pass(rig.app, now=NOW)
    assert len(rig.profile_posts()) == 1
    assert rig.bz.series[1] == rig.bz.movies[10] == 3


def test_two_titles_with_the_same_real_cutoff_profile_get_the_same_new_profile():
    profiles = [profile(3, "Spanish", [item("es", 1)], cutoff=1,
                        originalFormat=True, mustNotContain=["cam"])]
    first = plan_profile(profiles, 3, ["fr"], NAMES)
    assert first.create is not None
    second = plan_profile([*profiles, first.create], 3, ["fr"], NAMES)
    assert second.create is None
    assert second.profile_id == first.create["profileId"]


def test_a_profile_with_other_filters_is_not_reused_for_a_title_with_a_cutoff():
    current = profile(3, "Spanish", [item("es", 1)], cutoff=1)
    other = profile(4, "X", [item("es", 1), item("fr", 2)], cutoff=1,
                    mustNotContain=["cam"])
    assert plan_profile([current, other], 3, ["fr"], NAMES).create is not None


# --- Pending titles take turns ---------------------------------------------------

async def test_pending_titles_take_turns_so_a_long_wait_list_cannot_starve_new_ones(
        rig):
    for n in range(150):
        await rig.store.add_title_languages("movie", 1000 + n, ["fr"],
                                            NOW + n)
    await run_title_language_pass(rig.app, now=NOW + 1000)
    first = [c.args[0] for c in rig.radarr.get_movie_by_tmdb.await_args_list]
    assert first == list(range(1000, 1100))
    rig.radarr.get_movie_by_tmdb.reset_mock()
    await run_title_language_pass(rig.app, now=NOW + 2000)
    second = [c.args[0] for c in rig.radarr.get_movie_by_tmdb.await_args_list]
    assert second[:50] == list(range(1100, 1150))
    assert len(second) == 100


async def test_failures_in_the_saved_titles_do_not_skip_the_fill(rig):
    for tmdb in range(700, 706):
        await rig.store.add_title_languages("movie", tmdb, ["fr"], NOW)
    rig.radarr.get_movie_by_tmdb.side_effect = RuntimeError("down")
    rig.settings.bazarr_always_get = ["en"]
    rig.bz.series.update({1: None})
    result = await run_title_language_pass(rig.app, now=NOW)
    assert result.failed == tl.FAILURES_MAX
    assert result.filled == 1 and rig.bz.series == {1: 1}


async def test_past_the_row_limit_the_oldest_titles_go_with_all_their_languages_and_the_log_counts_titles(
        rig, caplog, monkeypatch):
    monkeypatch.setattr(tl, "PENDING_ROWS_MAX", 5)
    await rig.user(ALICE, "fr", "es")
    for tmdb in range(900, 904):
        with caplog.at_level("WARNING", logger="usher"):
            await add_languages_for(rig.bd, "movie", tmdb, ALICE, now=NOW + tmdb)
    left = await rig.store.list_title_languages()
    assert left == {("movie", 902): {"fr", "es"}, ("movie", 903): {"fr", "es"}}
    assert "1 of the oldest saved titles were dropped to stay within 5" in caplog.text


async def test_a_title_just_added_to_is_not_the_one_the_row_limit_drops(rig):
    await rig.store.add_title_languages("movie", 1, ["fr"], NOW)
    await rig.store.add_title_languages("movie", 2, ["fr"], NOW + 1)
    dropped = await rig.store.add_title_languages("movie", 1, ["es"], NOW + 2,
                                                  2)
    assert dropped == 1
    assert await rig.store.list_title_languages() == {
        ("movie", 1): {"fr", "es"}}


async def test_a_new_language_on_a_title_already_tried_does_not_cut_the_line(rig):
    await rig.store.add_title_languages("movie", 1, ["fr"], NOW)
    await rig.store.add_title_languages("movie", 2, ["fr"], NOW + 1)
    await rig.store.mark_title_languages_tried("movie", 1, NOW + 60)
    await rig.store.mark_title_languages_tried("movie", 2, NOW + 50)
    await rig.store.add_title_languages("movie", 1, ["es"], NOW + 100)
    assert list(await rig.store.list_title_languages()) == [
        ("movie", 2), ("movie", 1)]
    await rig.store.mark_title_languages_tried("movie", 2, NOW + 70)
    await rig.store.add_title_languages("movie", 2, ["es"], NOW + 101)
    assert list(await rig.store.list_title_languages()) == [
        ("movie", 1), ("movie", 2)]


# --- A language Bazarr has not enabled yet -------------------------------------

async def test_a_language_bazarr_has_not_enabled_waits_and_is_added_once_it_is(
        rig, caplog):
    await rig.user(ALICE, "de", "fr")
    rig.bz.movies[MOVIE_ID] = None
    with caplog.at_level("INFO", logger="usher"):
        await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    assert langs(rig.sent_profiles()[-1]) == ["fr"]
    assert await rig.store.list_title_languages() == {
        ("movie", MOVIE_TMDB): {"de", "fr"}}
    assert "not enabled in the service yet" in caplog.text
    rig.bz.enabled.add("de")
    result = await run_title_language_pass(rig.app, now=NOW + 60)
    assert result.done == 1
    assert langs(rig.bz.profiles[rig.bz.movies[MOVIE_ID] - 1]) == ["fr", "de"]
    assert await rig.store.list_title_languages() == {
        ("movie", MOVIE_TMDB): {"fr", "de"}}


async def test_only_unenabled_languages_leave_the_title_waiting(rig):
    await rig.user(ALICE, "de")
    rig.bz.movies[MOVIE_ID] = None
    await add_languages_for(rig.bd, "movie", MOVIE_TMDB, ALICE, now=NOW)
    result = await run_title_language_pass(rig.app, now=NOW + 60)
    assert result.waiting == 1 and result.done == 0
    assert rig.bz.movies[MOVIE_ID] is None


# --- The entry points, through the real code ---------------------------------------

async def test_a_request_for_someone_else_passes_that_persons_id(monkeypatch):
    from bot.request_flow import request_submit
    from seerr import REQUEST_STATUS_APPROVED, CreatedRequest
    calls = _record(monkeypatch)
    person = {"seerr_id": 21, "name": "P", "telegram_id": 1001}
    ctx = make_ctx(admin_id=999, user_data={
        "rq_media": {"type": "movie", "tmdb_id": 1, "title": "M", "year": ""},
        "rq_for": dict(person),
        "rq_confirm_for": {"gen": 0, "version": 1, "target": dict(person)},
        "rq_search_version": 1})
    ctx.bot_data["bazarr"] = object()
    ctx.bot_data["seerr"].create_request.return_value = CreatedRequest(
        id=5, status=REQUEST_STATUS_APPROVED)
    await request_submit(make_update(callback_data="rqgo:1", user_id=999), ctx)
    await _drain(ctx.bot_data)
    assert calls == [("movie", 1, 1001)]


async def test_a_users_own_request_passes_their_id(monkeypatch):
    from bot.request_flow import request_submit
    from seerr import REQUEST_STATUS_APPROVED, CreatedRequest
    calls = _record(monkeypatch)
    ctx = make_ctx(admin_id=999, link=make_link(telegram_id=42), user_data={
        "rq_media": {"type": "movie", "tmdb_id": 1, "title": "M", "year": ""},
        "rq_confirm_for": {"gen": 0, "version": 1, "target": None},
        "rq_search_version": 1})
    ctx.bot_data["bazarr"] = object()
    ctx.bot_data["seerr"].create_request.return_value = CreatedRequest(
        id=5, status=REQUEST_STATUS_APPROVED)
    await request_submit(make_update(callback_data="rqgo:1", user_id=42), ctx)
    await _drain(ctx.bot_data)
    assert calls == [("movie", 1, 42)]


async def test_a_resumed_request_adds_the_languages(monkeypatch):
    from bot.request_flow import _resume_submit_request
    from seerr import REQUEST_STATUS_APPROVED, CreatedRequest
    calls = _record(monkeypatch)
    ctx = make_ctx(admin_id=999, link=make_link(telegram_id=42))
    ctx.bot_data["conversations"] = {}
    ctx.bot_data["bazarr"] = object()
    ctx.bot_data["seerr"].create_request.return_value = CreatedRequest(
        id=9, status=REQUEST_STATUS_APPROVED)
    await _resume_submit_request(
        make_update(text="resumed", user_id=42), ctx,
        {"media": {"type": "movie", "tmdb_id": 550, "title": "M",
                   "year": "2020"}, "seasons": None, "is4k": False})
    await _drain(ctx.bot_data)
    assert calls == [("movie", 550, 42)]


async def test_the_row_limit_drops_an_applied_title_before_an_older_one_still_waiting(rig):
    await rig.store.add_title_languages("movie", 1, ["fr"], NOW)
    await rig.store.add_title_languages("movie", 2, ["fr"], NOW + 1)
    await rig.store.mark_title_languages_applied("movie", 2, True)
    dropped = await rig.store.add_title_languages("movie", 3, ["fr"], NOW + 2,
                                                  2)
    assert dropped == 1
    assert set(await rig.store.list_title_languages()) == {
        ("movie", 1), ("movie", 3)}


async def test_a_repeat_request_renews_a_titles_age_for_the_row_limit(rig):
    await rig.store.add_title_languages("movie", 1, ["fr"], NOW)
    await rig.store.add_title_languages("movie", 2, ["fr"], NOW + 1)
    await rig.store.add_title_languages("movie", 1, ["fr"], NOW + 2)
    await rig.store.add_title_languages("movie", 3, ["fr"], NOW + 3, 2)
    assert set(await rig.store.list_title_languages()) == {
        ("movie", 1), ("movie", 3)}


async def test_a_pass_marks_a_title_applied_so_the_row_limit_drops_it_first(rig):
    rig.bz.movies[MOVIE_ID] = None
    await rig.store.add_title_languages("movie", 900, ["fr"], NOW - 10)
    await rig.store.add_title_languages("movie", MOVIE_TMDB, ["fr"], NOW)
    await run_title_language_pass(rig.app, now=NOW + 10)
    await rig.store.add_title_languages("movie", 901, ["fr"], NOW + 30, 2)
    assert set(await rig.store.list_title_languages()) == {
        ("movie", 900), ("movie", 901)}


async def test_a_new_language_on_an_applied_title_makes_it_wait_again(rig):
    await rig.store.add_title_languages("movie", 1, ["fr"], NOW)
    await rig.store.mark_title_languages_applied("movie", 1, True)
    await rig.store.add_title_languages("movie", 1, ["es"], NOW + 1)
    await rig.store.add_title_languages("movie", 2, ["fr"], NOW + 2)
    await rig.store.mark_title_languages_applied("movie", 2, True)
    await rig.store.add_title_languages("movie", 3, ["fr"], NOW + 3, 3)
    assert set(await rig.store.list_title_languages()) == {
        ("movie", 1), ("movie", 3)}


async def test_passes_rotate_over_saved_titles_that_are_all_applied(
        rig, monkeypatch):
    monkeypatch.setattr(tl, "PASS_TITLES_MAX", 3)
    rig.radarr.get_movie_by_tmdb.side_effect = lambda t: RadarrMovie(
        id=MOVIE_ID, title="M", has_file=True, movie_file_id=1)
    for n in range(7):
        await rig.store.add_title_languages("movie", 2000 + n, ["fr"], NOW)
        await rig.store.mark_title_languages_applied("movie", 2000 + n, True)
    await run_title_language_pass(rig.app, now=NOW + 100)
    first = [c.args[0] for c in rig.radarr.get_movie_by_tmdb.await_args_list]
    rig.radarr.get_movie_by_tmdb.reset_mock()
    await run_title_language_pass(rig.app, now=NOW + 200)
    second = [c.args[0] for c in rig.radarr.get_movie_by_tmdb.await_args_list]
    assert first == [2000, 2001, 2002]
    assert second == [2003, 2004, 2005]


async def test_rows_saved_before_the_applied_column_read_as_not_applied(
        tmp_db_path, fresh_token_crypto):
    import sqlite3
    from store import UserStore
    with sqlite3.connect(tmp_db_path) as c:
        c.execute("CREATE TABLE pending_title_languages ("
                  "media_type TEXT NOT NULL, tmdb_id INTEGER NOT NULL, "
                  "language TEXT NOT NULL, queued_at INTEGER NOT NULL, "
                  "last_tried INTEGER NOT NULL DEFAULT 0, "
                  "PRIMARY KEY (media_type, tmdb_id, language))")
        c.execute("INSERT INTO pending_title_languages VALUES "
                  "('movie', 1, 'fr', 100, 0)")
    store = UserStore(tmp_db_path, crypto=fresh_token_crypto)
    await store.add_title_languages("movie", 2, ["fr"], 200)
    await store.mark_title_languages_applied("movie", 2, True)
    await store.add_title_languages("movie", 3, ["fr"], 300, 2)
    assert set(await store.list_title_languages()) == {
        ("movie", 1), ("movie", 3)}
