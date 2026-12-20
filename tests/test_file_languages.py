"""The Admin's file-languages line on the Ticket card and the new-Ticket DM,
and the language check after a Fix (bot/file_languages.py)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bazarr import SubtitleInfo, TitleSubtitles
from bot import file_languages
from bot.file_languages import language_gap, ticket_languages_line
from bot.tickets import tk_open
from bot.webhook_handlers import handle_seerr_reported
from media_languages import FileLanguages
from seerr import IssueListItem
from tests._handler_harness import make_ctx, make_link, make_update

EN_JA = FileLanguages(audio=["en", "ja"], built_in_subtitles=["en"])


def _issue(**kw) -> IssueListItem:
    d = dict(id=38, issue_type=2, status=1, created_at="2026-06-16T00:00:00Z",
             tmdb_id=555, media_type="movie", problem_season=None,
             problem_episode=None, created_by="Rep", description="wrong")
    d.update(kw)
    return IssueListItem(**d)


def _bot_data(languages=EN_JA, subtitles=None, tv=False, bazarr=True):
    """bot_data whose Radarr or Sonarr says `languages`, and whose subtitle
    service lists `subtitles` (a list of SubtitleInfo; None = unreadable)."""
    radarr = SimpleNamespace(
        get_movie_by_tmdb=AsyncMock(return_value=SimpleNamespace(
            id=5, has_file=True)),
        read_languages=AsyncMock(return_value=languages))
    sonarr = SimpleNamespace(
        get_series_by_tvdb=AsyncMock(return_value=SimpleNamespace(id=3)),
        get_episodes=AsyncMock(return_value=[SimpleNamespace(
            id=11, season=1, episode=2, has_file=True)]),
        read_languages=AsyncMock(return_value=languages))
    seerr = SimpleNamespace(get_tv_seasons=AsyncMock(return_value=([], 4000)))
    if subtitles is None:
        read = AsyncMock(side_effect=RuntimeError("down"))
    else:
        read = AsyncMock(return_value=[TitleSubtitles(
            item_id=11 if tv else 5, subtitles=subtitles)])
    bz = SimpleNamespace(get_movie_subtitles=read, get_episode_subtitles=read)
    data = {"radarr": radarr, "sonarr": sonarr, "seerr": seerr}
    if bazarr:
        data["bazarr"] = bz
    return data


# --- the line -----------------------------------------------------------------


async def test_a_movie_ticket_shows_audio_and_built_in_subtitles():
    data = _bot_data(subtitles=[], bazarr=False)
    assert await ticket_languages_line(data, _issue()) == [
        "Audio: eng, jpn. Subtitles: eng (built in)."]
    data["radarr"].read_languages.assert_awaited_once_with(5)


async def test_a_separate_subtitle_from_the_subtitle_service_is_added():
    data = _bot_data(subtitles=[SubtitleInfo("es", path="/m/x.es.srt")])
    assert await ticket_languages_line(data, _issue()) == [
        "Audio: eng, jpn. Subtitles: spa (separate), eng (built in)."]


async def test_a_subtitle_the_service_lists_without_a_file_is_not_called_separate():
    data = _bot_data(subtitles=[SubtitleInfo("es", path=None)])
    assert await ticket_languages_line(data, _issue()) == [
        "Audio: eng, jpn. Subtitles: eng (built in)."]


async def test_a_forced_separate_subtitle_is_not_listed():
    data = _bot_data(subtitles=[SubtitleInfo("es", forced=True, path="/x")])
    assert await ticket_languages_line(data, _issue()) == [
        "Audio: eng, jpn. Subtitles: eng (built in)."]


async def test_an_unreadable_subtitle_service_leaves_only_the_built_in_part():
    data = _bot_data(subtitles=None)
    assert await ticket_languages_line(data, _issue()) == [
        "Audio: eng, jpn. Subtitles: eng (built in)."]


async def test_a_slow_subtitle_service_does_not_hold_the_line_back(monkeypatch):
    monkeypatch.setattr(file_languages, "LOOKUP_S", 0.05)
    data = _bot_data(subtitles=[])

    async def never(*_a):
        await asyncio.Event().wait()
    data["bazarr"].get_movie_subtitles = never
    assert await ticket_languages_line(data, _issue()) == [
        "Audio: eng, jpn. Subtitles: eng (built in)."]


async def test_an_episode_ticket_reads_the_episode_through_the_shows_tvdb_id():
    data = _bot_data(subtitles=[], tv=True)
    issue = _issue(media_type="tv", problem_season=1, problem_episode=2)
    assert await ticket_languages_line(data, issue) == [
        "Audio: eng, jpn. Subtitles: eng (built in)."]
    data["sonarr"].get_series_by_tvdb.assert_awaited_once_with(4000)
    data["sonarr"].read_languages.assert_awaited_once_with(
        11, with_original=False)


async def test_a_season_ticket_has_no_line():
    data = _bot_data()
    issue = _issue(media_type="tv", problem_season=1, problem_episode=None)
    assert await ticket_languages_line(data, issue) == []
    data["seerr"].get_tv_seasons.assert_not_called()
    data["sonarr"].read_languages.assert_not_called()


async def test_a_failing_radarr_gives_no_line():
    data = _bot_data()
    data["radarr"].read_languages.side_effect = RuntimeError("down")
    assert await ticket_languages_line(data, _issue()) == []


async def test_a_slow_radarr_gives_no_line_within_the_playback_limit(monkeypatch):
    monkeypatch.setattr(file_languages, "PLAYBACK_TIMEOUT_S", 0.05)
    data = _bot_data()

    async def slow(*_a, **_k):
        await asyncio.sleep(5)
    data["radarr"].read_languages = slow
    assert await ticket_languages_line(data, _issue()) == []


async def test_a_movie_not_in_radarr_gives_no_line():
    data = _bot_data()
    data["radarr"].get_movie_by_tmdb.return_value = None
    assert await ticket_languages_line(data, _issue()) == []


async def test_no_radarr_gives_no_line():
    data = _bot_data()
    del data["radarr"]
    assert await ticket_languages_line(data, _issue()) == []


async def test_a_file_with_no_media_info_gives_no_line():
    data = _bot_data(languages=FileLanguages(), bazarr=False)
    assert await ticket_languages_line(data, _issue()) == []


# --- the card and the DM ------------------------------------------------------


def _dm_payload():
    return {"notification_type": "ISSUE_CREATED", "message": "wrong",
            "issue": {"issue_id": 38, "issue_type": "AUDIO",
                      "reportedBy_username": "Rep"},
            "media": {"media_type": "movie", "tmdbId": 555}}


async def test_the_new_ticket_dm_carries_the_line_without_tautulli():
    data = _bot_data(subtitles=[], bazarr=False)
    app = make_ctx(admin_id=999, bot_data_overrides={
        "radarr": data["radarr"]}).application
    app.bot_data["store"].get = AsyncMock(return_value=make_link(
        telegram_id=999, plex_username="adminplex"))
    app.bot_data["seerr"].get_issue.return_value = _issue()
    await handle_seerr_reported(app, _dm_payload())
    text = app.bot.send_message.call_args.kwargs["text"]
    assert "Audio: eng, jpn. Subtitles: eng (built in)." in text
    assert "New ticket" in text


async def test_the_new_ticket_dm_still_goes_out_when_radarr_fails():
    data = _bot_data()
    data["radarr"].read_languages.side_effect = RuntimeError("down")
    app = make_ctx(admin_id=999, bot_data_overrides={
        "radarr": data["radarr"]}).application
    app.bot_data["store"].get = AsyncMock(return_value=make_link(
        telegram_id=999, plex_username="adminplex"))
    app.bot_data["seerr"].get_issue.return_value = _issue()
    await handle_seerr_reported(app, _dm_payload())
    text = app.bot.send_message.call_args.kwargs["text"]
    assert "New ticket" in text and "Audio:" not in text


async def _card(ctx, user_id):
    upd = make_update(callback_data="tkopen:38", user_id=user_id)
    await tk_open(upd, ctx)
    return upd.callback_query.message.reply_calls[0]["text"]


async def test_the_admins_card_shows_the_line_and_a_reporters_view_does_not():
    data = _bot_data(subtitles=[], bazarr=False)
    ctx = make_ctx(admin_id=999, bot_data_overrides={
        "radarr": data["radarr"]})
    ctx.bot_data["seerr"].get_issue.return_value = _issue()
    assert "Audio: eng, jpn." in await _card(ctx, 999)
    data["radarr"].read_languages.reset_mock()
    ctx2 = make_ctx(admin_id=999, link=make_link(telegram_id=42,
                                                 plex_token="tok"),
                    bot_data_overrides={"radarr": data["radarr"]})
    ctx2.bot_data["seerr"].get_issue.return_value = _issue()
    reporter_card = await _card(ctx2, 42)
    assert "Ticket #38" in reporter_card and "Audio:" not in reporter_card
    data["radarr"].read_languages.assert_not_called()


async def test_the_card_still_renders_when_the_language_read_fails():
    data = _bot_data()
    data["radarr"].read_languages.side_effect = RuntimeError("down")
    ctx = make_ctx(admin_id=999, bot_data_overrides={
        "radarr": data["radarr"]})
    ctx.bot_data["seerr"].get_issue.return_value = _issue()
    text = await _card(ctx, 999)
    assert "Ticket #38" in text and "Audio:" not in text


# --- the gap after a Fix ------------------------------------------------------


def _fix(issue_type, media_type="movie"):
    return SimpleNamespace(
        id=1, issue_type=issue_type, media_type=media_type,
        radarr_movie_id=5 if media_type == "movie" else None,
        sonarr_series_id=3 if media_type == "tv" else None,
        sonarr_episode_id=11 if media_type == "tv" else None)


async def test_an_audio_ticket_whose_new_file_lacks_the_original_language_has_a_gap():
    data = _bot_data(languages=FileLanguages(audio=["fr"], original="en"))
    assert await language_gap(data, _fix(2), []) == "no English audio"
    data["radarr"].read_languages.assert_awaited_once_with(5)


async def test_an_audio_ticket_whose_new_file_has_the_original_language_has_no_gap():
    data = _bot_data(languages=FileLanguages(audio=["ja", "en"], original="en"))
    assert await language_gap(data, _fix(2), []) == ""


async def test_an_episode_audio_ticket_reads_the_original_language_through_sonarr():
    data = _bot_data(languages=FileLanguages(audio=["fr"], original="ja"))
    assert await language_gap(data, _fix(2, "tv"), []) == "no Japanese audio"
    data["sonarr"].read_languages.assert_awaited_once_with(
        11, with_original=True)


async def test_a_video_ticket_is_not_checked():
    data = _bot_data(languages=FileLanguages(audio=["fr"], original="en"))
    assert await language_gap(data, _fix(1), ["en"]) == ""
    data["radarr"].read_languages.assert_not_called()


async def test_an_audio_ticket_whose_languages_cannot_be_read_has_no_gap():
    data = _bot_data()
    data["radarr"].read_languages.side_effect = RuntimeError("down")
    assert await language_gap(data, _fix(2), []) == ""


async def test_a_slow_language_check_has_no_gap(monkeypatch):
    monkeypatch.setattr(file_languages, "GAP_TIMEOUT_S", 0.05)
    data = _bot_data()

    async def slow(*_a, **_k):
        await asyncio.sleep(5)
    data["radarr"].read_languages = slow
    assert await language_gap(data, _fix(2), []) == ""


async def test_a_subtitles_ticket_with_none_of_the_wanted_languages_has_a_gap():
    data = _bot_data(languages=FileLanguages(built_in_subtitles=["fr"]),
                     subtitles=[SubtitleInfo("de", path="/x.de.srt")])
    assert await language_gap(data, _fix(3), ["en", "es"]) == (
        "no English or Spanish subtitles")


async def test_a_wanted_language_built_into_the_file_is_no_gap():
    data = _bot_data(languages=FileLanguages(built_in_subtitles=["en"]),
                     subtitles=[])
    assert await language_gap(data, _fix(3), ["en"]) == ""


async def test_a_wanted_language_the_subtitle_service_lists_is_no_gap():
    data = _bot_data(languages=FileLanguages(),
                     subtitles=[SubtitleInfo("es", path="/x.es.srt")])
    assert await language_gap(data, _fix(3), ["en", "es"]) == ""


async def test_a_forced_subtitle_in_the_wanted_language_does_not_count():
    data = _bot_data(languages=FileLanguages(),
                     subtitles=[SubtitleInfo("en", forced=True, path="/f")])
    assert await language_gap(data, _fix(3), ["en"]) == "no English subtitles"


async def test_a_wanted_language_usher_does_not_know_is_never_a_gap():
    data = _bot_data(languages=FileLanguages(), subtitles=[])
    assert await language_gap(data, _fix(3), ["zt"]) == ""
    assert await language_gap(data, _fix(3), ["en", "zt"]) == ""


async def test_a_subtitles_ticket_is_not_judged_when_the_subtitle_service_cannot_be_read():
    data = _bot_data(languages=FileLanguages(), subtitles=None)
    assert await language_gap(data, _fix(3), ["en"]) == ""


async def test_a_subtitles_ticket_is_not_judged_when_the_subtitle_service_does_not_know_the_file():
    data = _bot_data(languages=FileLanguages(), subtitles=[])
    data["bazarr"].get_movie_subtitles = AsyncMock(return_value=[])
    assert await language_gap(data, _fix(3), ["en"]) == ""


async def test_a_subtitles_ticket_without_the_subtitle_service_or_languages_is_not_judged():
    data = _bot_data(languages=FileLanguages(), subtitles=[], bazarr=False)
    assert await language_gap(data, _fix(3), ["en"]) == ""
    data = _bot_data(languages=FileLanguages(), subtitles=[])
    assert await language_gap(data, _fix(3), []) == ""
