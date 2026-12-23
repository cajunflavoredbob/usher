"""The Subtitle fetch job, driven with fake Bazarr, Radarr, Sonarr and Seerr
clients and a real temporary store."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bazarr import SubtitleInfo, TitleNotSearchableError, TitleSubtitles
from bot import subtitle_fetch as sf
from http_util import TransientAPIError
from radarr import RadarrMovie
from seerr import RequestListItem
from sonarr import SonarrEpisode, SonarrSeries

DAY = 86400
NOW = 1_800_000_000
ALICE, BOB = 11, 12
SHOW_TMDB, SHOW_TVDB, SERIES_ID = 500, 5000, 7
MOVIE_TMDB, MOVIE_ID = 600, 60


def sub(code, *, path=None, forced=False):
    return SubtitleInfo(code2=code, forced=forced, path=path)


class FakeBazarr:
    """series: {series id: profile id or None}; a series id left out is
    unknown. movies: {radarr id: (profile id or None, [SubtitleInfo])}.
    episodes: {episode id: [SubtitleInfo]}. profiles: {profile id: [codes]};
    an entry is a code, or a dict of profile item fields (flags are the
    strings "True" and "False", as Bazarr sends them). profile_extra:
    {profile id: fields such as cutoff or groups} added to that profile."""

    def __init__(self):
        self.profiles = {1: ["en"]}
        self.profile_extra: dict = {}
        self.series = {SERIES_ID: 1}
        self.movies: dict = {}
        self.episodes: dict = {}
        self.searches: list[tuple] = []
        self.calls = 0
        self.fail_with = None
        self.hang = False

    async def _gate(self):
        self.calls += 1
        if self.hang:
            await asyncio.sleep(3600)
        if self.fail_with is not None:
            raise self.fail_with

    async def get_language_profiles(self):
        await self._gate()
        return [{"profileId": pid, "name": "p",
                 "items": [c if isinstance(c, dict) else {"language": c}
                           for c in codes], **self.profile_extra.get(pid, {})}
                for pid, codes in self.profiles.items()]

    async def get_series_profile(self, series_id):
        await self._gate()
        if series_id not in self.series:
            return False, None
        return True, self.series[series_id]

    async def get_episode_subtitles(self, ids):
        await self._gate()
        return [TitleSubtitles(item_id=i, subtitles=list(self.episodes[i]))
                for i in ids if i in self.episodes]

    async def get_movie_subtitles(self, ids):
        await self._gate()
        return [TitleSubtitles(item_id=i, subtitles=list(self.movies[i][1]),
                               profile_id=self.movies[i][0])
                for i in ids if i in self.movies]

    async def start_episode_search(self, series_id, episode_id, language,
                                   profile_id=None):
        # A real client given no profile id would read it first; the pass
        # must hand over the one it already read.
        assert profile_id is not None
        await self._gate()
        if self.series.get(series_id) is None:
            raise TitleNotSearchableError(TitleNotSearchableError.NO_PROFILE)
        self.searches.append(("episode", episode_id, language))

    async def start_movie_search(self, radarr_id, language, profile_id=None):
        assert profile_id is not None
        await self._gate()
        self.searches.append(("movie", radarr_id, language))


class Rig:
    def __init__(self, store, episode_ids=(101, 102, 103)):
        self.store = store
        self.bazarr = FakeBazarr()
        self.file_ids = {e: 1000 + e for e in episode_ids}
        self.bazarr.episodes = {e: [sub("en", path="/x.en.srt")]
                                for e in episode_ids}
        self.requests: list[RequestListItem] = []
        self.sonarr = SimpleNamespace(
            get_series_by_tvdb=AsyncMock(
                side_effect=lambda t: SonarrSeries(id=SERIES_ID, title="S")
                if t == SHOW_TVDB else None),
            get_series_episodes=AsyncMock(side_effect=self._episodes))
        self.radarr = SimpleNamespace(
            get_movie_by_tmdb=AsyncMock(side_effect=self._movie))
        self.seerr = SimpleNamespace(
            list_requests=AsyncMock(side_effect=self._list_requests),
            get_tv_seasons=AsyncMock(return_value=([], SHOW_TVDB)))
        self.settings = SimpleNamespace(bazarr_fetch_subtitles=True,
                                        bazarr_searches_per_pass=20)
        self.app = SimpleNamespace(bot_data={
            "bazarr": self.bazarr, "store": store, "sonarr": self.sonarr,
            "radarr": self.radarr, "seerr": self.seerr,
            "settings_store": SimpleNamespace(settings=self.settings)})

    async def _episodes(self, series_id):
        return [SonarrEpisode(id=e, season=1, episode=e - 100, title="t",
                              has_file=True, episode_file_id=self.file_ids[e])
                for e in self.file_ids]

    async def _movie(self, tmdb):
        if tmdb != MOVIE_TMDB:
            return None
        return RadarrMovie(id=MOVIE_ID, title="M", has_file=True,
                           movie_file_id=900)

    async def _list_requests(self, **kw):
        skip = kw.get("skip", 0)
        mine = [r for r in self.requests
                if r.requested_by_id == kw["requested_by"]]
        return mine[skip:skip + kw["take"]], len(mine)

    async def user(self, telegram_id, seerr_id, *langs):
        await self.store.link_with_plex(
            telegram_id=telegram_id, seerr_id=seerr_id, seerr_display="U",
            plex_token="t", plex_uuid=f"u{telegram_id}",
            plex_username=f"p{telegram_id}")
        for lang in langs:
            await self.store.add_subtitle_language(telegram_id, lang)

    async def run(self, now=NOW):
        return await sf.run_subtitle_fetch(self.app, now=now)


def request(rid, tmdb, user, media_type="tv", status=1):
    return RequestListItem(id=rid, status=status, media_type=media_type,
                           tmdb_id=tmdb, requested_by_id=user)


@pytest.fixture
def rig(fresh_store):
    return Rig(fresh_store)


async def test_two_users_with_different_languages_both_get_searches_for_each_episode(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.user(BOB, 2, "es")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    await rig.store.add_follow(BOB, SHOW_TMDB, SHOW_TVDB, "S")
    result = await rig.run()
    assert sorted(rig.bazarr.searches) == sorted(
        ("episode", e, lang) for e in (101, 102, 103) for lang in ("fr", "es"))
    assert result.searches == 6


async def test_a_language_in_the_titles_profile_gets_no_search(rig):
    await rig.user(ALICE, 1, "en", "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.bazarr.episodes = {101: []}
    rig.file_ids = {101: 1}
    await rig.run()
    assert rig.bazarr.searches == [("episode", 101, "fr")]


@pytest.mark.parametrize("flags", [
    {"forced": "True"}, {"audio_exclude": "True"},
    {"audio_only_include": "True"}, {"forced": "true"}])
async def test_a_profile_item_that_is_forced_or_audio_conditioned_does_not_cover_its_language(
        rig, flags):
    rig.bazarr.profiles = {1: [{"language": "en"},
                               {"language": "fr", **flags}]}
    await rig.user(ALICE, 1, "en", "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.bazarr.episodes = {101: []}
    rig.file_ids = {101: 1}
    await rig.run()
    assert rig.bazarr.searches == [("episode", 101, "fr")]


async def test_a_profile_item_with_false_flags_or_hearing_impaired_covers_its_language(rig):
    rig.bazarr.profiles = {1: [
        {"language": "en", "forced": "False", "audio_exclude": "False",
         "audio_only_include": "False", "hi": "False"},
        {"language": "fr", "hi": "True"}]}
    await rig.user(ALICE, 1, "en", "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    await rig.run()
    assert rig.bazarr.searches == []


@pytest.mark.parametrize("extra, searched", [
    ({"cutoff": 65535}, ["en", "fr"]),
    ({"cutoff": 1}, ["fr"]),
    ({"profileType": "enhanced", "cutoff": None, "groups": [
        {"id": 1, "operator": "OR", "items": [{"id": 1, "language": "en"},
                                              {"id": 2, "language": "fr"}]}]},
     ["en", "fr"]),
])
async def test_a_language_a_cutoff_or_either_or_group_lets_bazarr_skip_is_searched(
        rig, extra, searched):
    """Bazarr can stop at one language before the other here: a cutoff met by
    any item, a cutoff met by the English item, or an English or French
    group. A language Bazarr can stop without is searched."""
    rig.bazarr.profiles = {1: [{"id": 1, "language": "en"},
                               {"id": 2, "language": "fr"}]}
    rig.bazarr.profile_extra = {1: extra}
    await rig.user(ALICE, 1, "en", "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.bazarr.episodes = {101: []}
    rig.file_ids = {101: 1}
    await rig.run()
    assert sorted(rig.bazarr.searches) == [
        ("episode", 101, lang) for lang in searched]


async def test_a_language_the_cutoff_waits_for_or_an_all_of_group_holds_is_not_searched(rig):
    rig.bazarr.profiles = {1: [{"id": 1, "language": "en"},
                               {"id": 2, "language": "fr"}]}
    rig.bazarr.profile_extra = {1: {"profileType": "enhanced", "cutoff": 2,
                                    "groups": [
        {"id": 1, "operator": "AND", "items": [{"id": 1, "language": "en"}]},
        {"id": 2, "operator": "AND", "items": [{"id": 2, "language": "fr"}]}]}}
    await rig.user(ALICE, 1, "en", "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.bazarr.episodes = {101: []}
    rig.file_ids = {101: 1}
    await rig.run()
    assert rig.bazarr.searches == [("episode", 101, "en")]


async def test_only_profile_languages_wanted_means_no_bazarr_episode_calls(rig):
    await rig.user(ALICE, 1, "en")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    await rig.run()
    assert rig.bazarr.searches == []
    assert rig.bazarr.calls == 2  # profile list and series profile only


async def test_a_separate_or_built_in_subtitle_is_not_searched(rig):
    await rig.user(ALICE, 1, "fr", "es", "de")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.file_ids = {101: 1}
    rig.bazarr.episodes = {101: [sub("fr", path="/a.fr.srt"), sub("es")]}
    await rig.run()
    assert rig.bazarr.searches == [("episode", 101, "de")]


async def test_a_forced_only_subtitle_does_not_count_as_the_language(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.file_ids = {101: 1}
    rig.bazarr.episodes = {101: [sub("fr", path="/a.fr.forced.srt",
                                     forced=True)]}
    await rig.run()
    assert rig.bazarr.searches == [("episode", 101, "fr")]


async def test_a_movie_missing_a_language_is_searched(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_subscription(ALICE, "movie", MOVIE_TMDB, "M")
    rig.bazarr.movies = {MOVIE_ID: (1, [sub("en", path="/m.en.srt")])}
    await rig.run()
    assert rig.bazarr.searches == [("movie", MOVIE_ID, "fr")]


async def test_a_user_who_has_not_tapped_a_language_or_none_is_searched_in_the_default(rig):
    rig.settings.bazarr_default_language = "fr"
    await rig.user(ALICE, 1)
    await rig.store.add_subscription(ALICE, "movie", MOVIE_TMDB, "M")
    rig.bazarr.movies = {MOVIE_ID: (1, [sub("en", path="/m.en.srt")])}
    await rig.run()
    assert rig.bazarr.searches == [("movie", MOVIE_ID, "fr")]


async def test_a_user_who_picked_none_is_not_searched_in_the_default(rig):
    rig.settings.bazarr_default_language = "fr"
    await rig.user(ALICE, 1)
    await rig.store.clear_subtitle_choice(ALICE)
    await rig.store.add_subscription(ALICE, "movie", MOVIE_TMDB, "M")
    rig.bazarr.movies = {MOVIE_ID: (1, [sub("en", path="/m.en.srt")])}
    await rig.run()
    assert rig.bazarr.searches == []


async def test_a_follow_with_pings_off_makes_a_title_tracked(rig):
    rig.app.bot_data["settings_store"].settings.tg_notify_follows = False
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    await rig.store.set_pref(ALICE, "auto_follow", False)
    rig.file_ids = {101: 1}
    await rig.run()
    assert rig.bazarr.searches == [("episode", 101, "fr")]


async def test_a_subscription_makes_a_title_tracked(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_subscription(ALICE, "tv", SHOW_TMDB, "S")
    rig.file_ids = {101: 1}
    await rig.run()
    assert rig.bazarr.searches == [("episode", 101, "fr")]
    # Resolved through Seerr's TVDB id, since a Subscription stores none.
    rig.seerr.get_tv_seasons.assert_awaited_with(SHOW_TMDB)


@pytest.mark.parametrize("status", [1, 2, 3, 4, 5])
async def test_a_request_of_any_status_makes_a_title_tracked(rig, status):
    await rig.user(ALICE, 1, "fr")
    rig.requests = [request(1, SHOW_TMDB, 1, status=status)]
    rig.file_ids = {101: 1}
    await rig.run()
    assert rig.bazarr.searches == [("episode", 101, "fr")]


async def test_a_removed_follow_does_not_make_a_title_tracked(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    await rig.store.remove_follow(ALICE, SHOW_TMDB)
    await rig.run()
    assert rig.bazarr.searches == []
    assert rig.bazarr.calls == 0


async def test_requests_by_someone_else_are_not_this_users(rig):
    await rig.user(ALICE, 1, "fr")
    # A Seerr that ignored the requestedBy filter hands back another user's.
    rig.seerr.list_requests = AsyncMock(
        return_value=([request(1, SHOW_TMDB, 99)], 1))
    await rig.run()
    assert rig.bazarr.calls == 0


async def test_a_seerr_that_ignores_paging_ends_after_the_repeated_page(rig):
    await rig.user(ALICE, 1, "fr")
    page = [request(n, 9000 + n, 1, media_type="movie") for n in range(100)]
    rig.seerr.list_requests = AsyncMock(return_value=(page, 100))
    await rig.run()
    assert rig.seerr.list_requests.await_count == 2


async def test_requests_beyond_one_page_are_all_read(rig):
    await rig.user(ALICE, 1, "fr")
    rig.requests = [request(n, 9000 + n, 1, media_type="movie")
                    for n in range(130)] + [request(999, SHOW_TMDB, 1)]
    rig.file_ids = {101: 1}
    await rig.run()
    assert ("episode", 101, "fr") in rig.bazarr.searches


async def test_a_language_is_retried_after_1_then_3_then_7_days_then_never(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.file_ids = {101: 5}
    rig.bazarr.episodes = {101: []}

    async def searches_at(now):
        before = len(rig.bazarr.searches)
        await rig.run(now=now)
        return len(rig.bazarr.searches) - before

    assert await searches_at(NOW) == 1
    assert await searches_at(NOW + DAY - 1) == 0
    assert await searches_at(NOW + DAY) == 1
    assert await searches_at(NOW + DAY + 3 * DAY - 1) == 0
    assert await searches_at(NOW + 4 * DAY) == 1
    assert await searches_at(NOW + 4 * DAY + 7 * DAY - 1) == 0
    assert await searches_at(NOW + 11 * DAY) == 1
    assert await searches_at(NOW + 400 * DAY) == 0


async def test_a_new_file_id_starts_the_retries_again(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.file_ids = {101: 5}
    rig.bazarr.episodes = {101: []}
    await rig.run(now=NOW)
    await rig.run(now=NOW + 60)
    assert len(rig.bazarr.searches) == 1
    rig.file_ids = {101: 6}
    await rig.run(now=NOW + 120)
    assert len(rig.bazarr.searches) == 2
    # The count restarted: the next wait is 1 day, not 3.
    await rig.run(now=NOW + 120 + DAY)
    assert len(rig.bazarr.searches) == 3


async def test_a_language_that_appears_clears_its_row(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.file_ids = {101: 5}
    rig.bazarr.episodes = {101: []}
    await rig.run(now=NOW)
    rig.bazarr.episodes = {101: [sub("fr", path="/a.fr.srt")]}
    await rig.run(now=NOW + 60)
    assert await rig.store.get_subtitle_attempts("episode", [101]) == {}


async def test_a_pass_with_more_missing_languages_than_the_cap_starts_exactly_the_cap(rig):
    await rig.user(ALICE, 1, "fr", "es")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.settings.bazarr_searches_per_pass = 4
    result = await rig.run()
    assert len(rig.bazarr.searches) == 4
    assert result.capped is True


async def test_new_imports_are_searched_before_the_back_catalogue(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    # Episode 101 is the new import. Without new-first ordering the highest
    # numbered episode (103) would go first; with a cap of 1 it must be 101.
    await rig.store.add_new_content("sonarr:1", "episode", SHOW_TMDB, "S",
                                    season=1, episode=1, tvdb_id=SHOW_TVDB)
    rig.file_ids = {101: 1, 102: 2, 103: 3}
    rig.bazarr.episodes = {101: [], 102: [], 103: []}
    rig.settings.bazarr_searches_per_pass = 1
    await rig.run()
    assert rig.bazarr.searches == [("episode", 101, "fr")]


async def test_a_title_with_a_new_import_is_visited_before_other_titles(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_subscription(ALICE, "movie", MOVIE_TMDB, "M")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.bazarr.movies = {MOVIE_ID: (1, [])}
    rig.file_ids = {101: 1}
    await rig.store.add_new_content("sonarr:1", "episode", SHOW_TMDB, "S",
                                    season=1, episode=1, tvdb_id=SHOW_TVDB)
    rig.settings.bazarr_searches_per_pass = 1
    await rig.run()
    assert rig.bazarr.searches == [("episode", 101, "fr")]


async def test_a_series_with_no_profile_gets_no_search_call_and_is_counted(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.bazarr.series = {SERIES_ID: None}
    result = await rig.run()
    assert rig.bazarr.searches == []
    assert result.no_profile == 1
    rig.sonarr.get_series_episodes.assert_not_awaited()


async def test_a_movie_with_no_profile_gets_no_search(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_subscription(ALICE, "movie", MOVIE_TMDB, "M")
    rig.bazarr.movies = {MOVIE_ID: (None, [])}
    result = await rig.run()
    assert rig.bazarr.searches == []
    assert result.no_profile == 1


async def test_a_title_unknown_to_bazarr_is_skipped_and_the_pass_goes_on(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    await rig.store.add_subscription(ALICE, "movie", MOVIE_TMDB, "M")
    rig.bazarr.series = {}
    rig.file_ids = {101: 1}
    rig.bazarr.movies = {MOVIE_ID: (1, [])}
    # The show is visited first (new import), so the movie comes after it.
    await rig.store.add_new_content("sonarr:1", "episode", SHOW_TMDB, "S",
                                    season=1, episode=1, tvdb_id=SHOW_TVDB)
    result = await rig.run()
    assert rig.bazarr.searches == [("movie", MOVIE_ID, "fr")]
    assert result.unknown_to_bazarr == 1


async def test_a_title_not_in_radarr_or_sonarr_is_skipped(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_subscription(ALICE, "movie", 12345, "Nope")
    await rig.store.add_follow(ALICE, 777, 7777, "Nope")
    result = await rig.run()
    assert rig.bazarr.searches == []
    assert result.failed_titles == 0


async def test_bazarr_down_ends_the_pass_with_one_warning_and_the_next_pass_runs(
        rig, caplog):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    await rig.store.add_subscription(ALICE, "movie", MOVIE_TMDB, "M")
    rig.bazarr.movies = {MOVIE_ID: (1, [])}
    rig.bazarr.fail_with = TransientAPIError("down", service="Bazarr")
    with caplog.at_level(logging.WARNING, logger="usher"):
        result = await rig.run()
    assert result.bazarr_down is True
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert rig.bazarr.calls == 1
    rig.bazarr.fail_with = None
    rig.file_ids = {101: 1}
    result = await rig.run()
    assert result.bazarr_down is False
    assert ("episode", 101, "fr") in rig.bazarr.searches


async def test_a_bazarr_call_that_never_answers_ends_the_pass(rig, monkeypatch):
    monkeypatch.setattr(sf, "CALL_DEADLINE_S", 0.05)
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.bazarr.hang = True
    result = await asyncio.wait_for(rig.run(), 5)
    assert result.bazarr_down is True


async def test_a_search_whose_answer_is_lost_counts_as_tried(rig):
    from http_util import AmbiguousWriteError
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.file_ids = {101: 1}

    async def lost(series_id, episode_id, language, profile_id=None):
        raise AmbiguousWriteError("Bazarr")
    rig.bazarr.start_episode_search = lost
    result = await rig.run()
    assert result.bazarr_down is True
    attempts = await rig.store.get_subtitle_attempts("episode", [101])
    assert attempts[(101, "fr")][1] == 1


async def test_a_sonarr_call_that_hangs_skips_that_title_only(rig, monkeypatch):
    monkeypatch.setattr(sf, "CALL_DEADLINE_S", 0.05)
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    await rig.store.add_subscription(ALICE, "movie", MOVIE_TMDB, "M")
    rig.bazarr.movies = {MOVIE_ID: (1, [])}
    # The show is visited first (new import), so the movie comes after it.
    await rig.store.add_new_content("sonarr:1", "episode", SHOW_TMDB, "S",
                                    season=1, episode=1, tvdb_id=SHOW_TVDB)

    async def hang(tvdb):
        await asyncio.sleep(3600)
    rig.sonarr.get_series_by_tvdb = hang
    result = await asyncio.wait_for(rig.run(), 5)
    assert result.failed_titles == 1
    assert rig.bazarr.searches == [("movie", MOVIE_ID, "fr")]


async def test_five_titles_in_a_row_failing_ends_the_pass(rig):
    await rig.user(ALICE, 1, "fr")
    for n in range(8):
        await rig.store.add_subscription(ALICE, "movie", 700 + n, "M")
    rig.radarr.get_movie_by_tmdb = AsyncMock(side_effect=RuntimeError("down"))
    result = await rig.run()
    assert result.failed_titles == sf.TITLE_FAILURES_MAX


async def test_a_rejected_key_ends_the_pass_like_a_down_bazarr(rig):
    from http_util import PermanentAPIError
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.bazarr.fail_with = PermanentAPIError("no", status_code=401,
                                             service="Bazarr")
    result = await rig.run()
    assert result.bazarr_down is True


async def test_no_user_with_a_language_means_no_calls_at_all(rig):
    await rig.user(ALICE, 1)
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    await rig.run()
    assert rig.bazarr.calls == 0
    rig.seerr.list_requests.assert_not_awaited()
    rig.sonarr.get_series_by_tvdb.assert_not_awaited()


async def test_an_unlinked_users_languages_are_not_fetched(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    await rig.store.unlink(ALICE)
    await rig.run()
    assert rig.bazarr.calls == 0


async def test_a_pass_with_the_setting_off_or_no_bazarr_does_nothing(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.settings.bazarr_fetch_subtitles = False
    await rig.run()
    rig.settings.bazarr_fetch_subtitles = True
    rig.app.bot_data["bazarr"] = None
    await rig.run()
    assert rig.bazarr.calls == 0


async def test_the_job_is_scheduled_only_while_bazarr_is_set_up(
        monkeypatch):
    from tests.test_flows_across_chats import _Rig
    rig = _Rig(monkeypatch)
    app = rig.app
    settings = SimpleNamespace(bazarr_fetch_subtitles=True)
    app.bot_data["settings_store"] = SimpleNamespace(settings=settings)

    def jobs():
        return app.job_queue.get_jobs_by_name(sf.JOB_NAME)

    app.bot_data["bazarr"] = None
    sf.sync_subtitle_fetch_job(app)
    assert jobs() == ()
    app.bot_data["bazarr"] = object()
    settings.bazarr_fetch_subtitles = False
    sf.sync_subtitle_fetch_job(app)
    sf.sync_subtitle_fetch_job(app)
    assert len(jobs()) == 1
    assert jobs()[0].trigger.interval.total_seconds() == 6 * 3600
    assert 0 < sf.SUBTITLE_FETCH_FIRST_DELAY_S <= 300
    app.bot_data["bazarr"] = None
    sf.sync_subtitle_fetch_job(app)
    assert jobs() == ()


async def test_a_failed_episode_search_skips_that_episode_only(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.bazarr.episodes = {101: [], 102: [], 103: []}
    real = rig.bazarr.start_episode_search

    async def start(series_id, episode_id, language, profile_id=None):
        if episode_id == 103:
            raise RuntimeError("gone")
        await real(series_id, episode_id, language, profile_id)
    rig.bazarr.start_episode_search = start
    result = await rig.run()
    assert rig.bazarr.searches == [("episode", 102, "fr"),
                                   ("episode", 101, "fr")]
    assert result.failed_titles == 1
    assert result.bazarr_down is False


@pytest.mark.parametrize("status", [400, 404, 409, 422])
async def test_a_4xx_refusal_of_a_search_counts_as_tried_and_backs_off(
        rig, status):
    from http_util import PermanentAPIError
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.file_ids = {101: 1}

    async def refuse(series_id, episode_id, language, profile_id=None):
        raise PermanentAPIError("no", service="Bazarr", status_code=status)
    rig.bazarr.start_episode_search = refuse
    result = await rig.run()
    assert result.bazarr_down is False
    assert result.failed_titles == 0
    assert result.searches == 1
    attempts = await rig.store.get_subtitle_attempts("episode", [101])
    assert attempts[(101, "fr")][1] == 1


@pytest.mark.parametrize("status", [503, 408])
async def test_a_5xx_or_408_on_the_search_may_have_landed_so_it_counts_as_tried(
        rig, status):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.file_ids = {101: 1}

    async def boom(series_id, episode_id, language, profile_id=None):
        raise TransientAPIError("late", service="Bazarr", status_code=status)
    rig.bazarr.start_episode_search = boom
    result = await rig.run()
    assert result.bazarr_down is True
    assert result.searches == 1
    attempts = await rig.store.get_subtitle_attempts("episode", [101])
    assert attempts[(101, "fr")][1] == 1


@pytest.mark.parametrize("status", [None, 429])
async def test_a_search_that_never_left_is_not_counted_as_tried(rig, status):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.file_ids = {101: 1}

    async def boom(series_id, episode_id, language, profile_id=None):
        raise TransientAPIError("unsent", service="Bazarr",
                                status_code=status)
    rig.bazarr.start_episode_search = boom
    result = await rig.run()
    assert result.bazarr_down is True
    assert result.searches == 0
    assert await rig.store.get_subtitle_attempts("episode", [101]) == {}


async def test_a_timeout_while_reading_the_profile_records_no_attempt(
        rig, monkeypatch):
    monkeypatch.setattr(sf, "CALL_DEADLINE_S", 0.05)
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")

    async def hang(series_id):
        await asyncio.sleep(3600)
    rig.bazarr.get_series_profile = hang
    result = await asyncio.wait_for(rig.run(), 5)
    assert result.bazarr_down is True
    assert result.searches == 0
    assert await rig.store.get_subtitle_attempts("episode", [101]) == {}


async def test_a_settings_save_mid_pass_ends_the_pass_quietly(rig, caplog):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    await rig.store.add_subscription(ALICE, "movie", MOVIE_TMDB, "M")
    rig.bazarr.movies = {MOVIE_ID: (1, [])}
    await rig.store.add_new_content("sonarr:1", "episode", SHOW_TMDB, "S",
                                    season=1, episode=1, tvdb_id=SHOW_TVDB)
    rig.file_ids = {101: 1}

    async def closed(*a, **kw):
        # The settings save swaps the clients, then the old one is closed.
        rig.app.bot_data["bazarr"] = FakeBazarr()
        raise RuntimeError("Cannot send a request, as the client has been "
                           "closed.")
    rig.bazarr.get_series_profile = closed
    with caplog.at_level(logging.WARNING, logger="usher"):
        result = await rig.run()
    assert result.failed_titles == 0
    assert result.bazarr_down is False
    assert result.titles == 1  # the movie after it was not started
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_a_stale_attempt_row_for_a_language_no_longer_wanted_is_deleted(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.file_ids = {101: 1}
    rig.bazarr.episodes = {101: []}
    await rig.store.record_subtitle_attempt("episode", 101, "de", 1, NOW)
    await rig.run()
    attempts = await rig.store.get_subtitle_attempts("episode", [101])
    assert set(attempts) == {(101, "fr")}


async def test_a_row_for_a_language_now_in_the_profile_is_cleared_even_when_every_wanted_language_is_in_it(rig):
    await rig.user(ALICE, 1, "en")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    await rig.store.add_subscription(ALICE, "movie", MOVIE_TMDB, "M")
    rig.bazarr.movies = {MOVIE_ID: (1, [])}
    await rig.store.record_subtitle_attempt("episode", 101, "en", 1001, NOW)
    await rig.store.record_subtitle_attempt("movie", MOVIE_ID, "en", 900, NOW)
    await rig.run()
    assert await rig.store.get_subtitle_attempts("episode", [101]) == {}
    assert await rig.store.get_subtitle_attempts("movie", [MOVIE_ID]) == {}


async def test_a_clock_moved_back_counts_as_due(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.file_ids = {101: 1}
    rig.bazarr.episodes = {101: []}
    await rig.run(now=NOW)
    await rig.run(now=NOW - 3600)
    assert len(rig.bazarr.searches) == 2


# --- The job ---------------------------------------------------------------------

async def test_the_job_runs_the_language_pass_first_and_with_the_fetch_switch_off(
        rig, monkeypatch):
    order = []

    async def language_pass(app):
        order.append("languages")

    async def fetch_pass(app):
        order.append("fetch")
    monkeypatch.setattr(sf, "run_title_language_pass", language_pass)
    monkeypatch.setattr(sf, "run_subtitle_fetch", fetch_pass)
    rig.settings.bazarr_fetch_subtitles = False
    await sf.subtitle_fetch_job(SimpleNamespace(application=rig.app))
    assert order == ["languages", "fetch"]


async def test_the_job_with_the_fetch_switch_off_starts_no_search(
        rig, monkeypatch):
    async def language_pass(app):
        return None
    monkeypatch.setattr(sf, "run_title_language_pass", language_pass)
    rig.settings.bazarr_fetch_subtitles = False
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_subscription(ALICE, "movie", MOVIE_TMDB, "M")
    rig.bazarr.movies = {MOVIE_ID: (1, [sub("en", path="/m.en.srt")])}
    await sf.subtitle_fetch_job(SimpleNamespace(application=rig.app))
    assert rig.bazarr.searches == []


async def test_a_row_of_an_item_no_title_tracks_any_more_is_pruned_after_a_full_pass(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.file_ids = {101: 1}
    rig.bazarr.episodes = {101: []}
    await rig.store.record_subtitle_attempt("episode", 999, "fr", 5, NOW)
    await rig.store.record_subtitle_attempt("movie", 998, "fr", 5, NOW)
    await rig.run()
    assert await rig.store.get_subtitle_attempts("episode", [999]) == {}
    assert await rig.store.get_subtitle_attempts("movie", [998]) == {}


async def test_a_gave_up_row_of_a_tracked_title_survives_the_prune(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    await rig.store.add_subscription(ALICE, "movie", MOVIE_TMDB, "M")
    rig.bazarr.movies = {MOVIE_ID: (1, [])}
    rig.file_ids = {101: 1}
    rig.bazarr.episodes = {101: []}
    old = NOW - 400 * DAY
    for _ in range(4):
        await rig.store.record_subtitle_attempt("episode", 101, "fr", 1, old)
        await rig.store.record_subtitle_attempt("movie", MOVIE_ID, "fr", 900,
                                                old)
    await rig.run()
    assert rig.bazarr.searches == []
    assert (await rig.store.get_subtitle_attempts(
        "episode", [101]))[(101, "fr")] == (1, 4, old)
    assert (await rig.store.get_subtitle_attempts(
        "movie", [MOVIE_ID]))[(MOVIE_ID, "fr")] == (900, 4, old)


async def test_nothing_is_pruned_when_a_tracked_title_could_not_be_listed(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.bazarr.series = {SERIES_ID: None}  # no profile: episodes not listed
    await rig.store.record_subtitle_attempt("episode", 101, "fr", 1, NOW)
    await rig.run()
    assert (101, "fr") in await rig.store.get_subtitle_attempts(
        "episode", [101])


async def test_nothing_is_pruned_when_a_users_titles_could_not_be_read(rig):
    await rig.user(ALICE, 1, "fr")
    rig.seerr.list_requests = AsyncMock(side_effect=RuntimeError("down"))
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    await rig.store.record_subtitle_attempt("episode", 999, "fr", 5, NOW)
    await rig.run()
    assert (999, "fr") in await rig.store.get_subtitle_attempts(
        "episode", [999])


async def test_nothing_is_pruned_when_the_pass_ends_early(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.settings.bazarr_searches_per_pass = 1
    await rig.store.record_subtitle_attempt("episode", 999, "fr", 5, NOW)
    result = await rig.run()
    assert result.capped
    assert (999, "fr") in await rig.store.get_subtitle_attempts(
        "episode", [999])


async def test_nothing_is_pruned_when_a_title_failed(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_subscription(ALICE, "movie", MOVIE_TMDB, "M")
    rig.radarr.get_movie_by_tmdb = AsyncMock(side_effect=RuntimeError("x"))
    await rig.store.record_subtitle_attempt("movie", MOVIE_ID, "fr", 900, NOW)
    result = await rig.run()
    assert result.failed_titles == 1
    assert (MOVIE_ID, "fr") in await rig.store.get_subtitle_attempts(
        "movie", [MOVIE_ID])


async def test_nothing_is_pruned_when_a_users_request_list_was_cut_off(rig):
    await rig.user(ALICE, 1, "fr")
    async def endless(**kw):
        skip = kw.get("skip", 0)
        return [request(skip + n + 1, 9000 + skip + n, 1, media_type="movie")
                for n in range(kw["take"])], 10 ** 6
    rig.seerr.list_requests = AsyncMock(side_effect=endless)
    await rig.store.record_subtitle_attempt("episode", 999, "fr", 5, NOW)
    await rig.run()
    assert (999, "fr") in await rig.store.get_subtitle_attempts(
        "episode", [999])


async def test_nothing_is_pruned_when_a_user_with_a_seerr_id_has_no_seerr_client(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_follow(ALICE, SHOW_TMDB, SHOW_TVDB, "S")
    rig.app.bot_data["seerr"] = None
    await rig.store.record_subtitle_attempt("episode", 999, "fr", 5, NOW)
    await rig.run()
    assert (999, "fr") in await rig.store.get_subtitle_attempts(
        "episode", [999])


async def test_nothing_is_pruned_when_the_clients_were_swapped_after_the_last_title(rig):
    await rig.user(ALICE, 1, "fr")
    await rig.store.add_subscription(ALICE, "movie", MOVIE_TMDB, "M")
    rig.bazarr.movies = {MOVIE_ID: (1, [sub("fr", path="/m.fr.srt")])}
    await rig.store.record_subtitle_attempt("episode", 999, "fr", 5, NOW)
    swap = rig.radarr.get_movie_by_tmdb.side_effect

    async def swapped(tmdb):
        movie = await swap(tmdb)
        rig.app.bot_data["radarr"] = SimpleNamespace()
        return movie
    rig.radarr.get_movie_by_tmdb = AsyncMock(side_effect=swapped)
    result = await rig.run()
    assert result.failed_titles == 0
    assert (999, "fr") in await rig.store.get_subtitle_attempts(
        "episode", [999])
