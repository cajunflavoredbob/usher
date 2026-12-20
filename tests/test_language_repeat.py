"""A finished Fix on an Audio or Subtitles Ticket whose new file still lacks the
wanted language is a Repeat, as well as the same-release check: the refund, the
message, Ask the Admin and the blocklist-on-repeat switch all follow it."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bazarr import SubtitleInfo, TitleSubtitles
from bot import autofix_poll
from bot.autofix_poll import poll_pending_autofixes
from fix_result import FixResult
from fix_result import ReleaseFingerprint as FP
from media_languages import FileLanguages, from_file_record
from seerr import IssueListItem
from store import PendingAutofix, UserStore
from tests._handler_harness import make_ctx, make_message

ADMIN = 999
REPORTER = 42
AUDIO, SUBTITLES, VIDEO = 2, 3, 1


def _fix(user_id: int = REPORTER, *, issue_type: int = AUDIO,
         reporter: int | None = REPORTER, marked: int = 0) -> PendingAutofix:
    now = datetime.now(timezone.utc)
    return PendingAutofix(
        id=1, chat_id=100, user_id=user_id, media_type="movie",
        radarr_movie_id=555, sonarr_series_id=None, sonarr_episode_id=None,
        sonarr_season=None, expected_episode_ids=[], label="Test Movie",
        ticket_id=7, ticket_url="http://seerr.example/issues/7",
        started_at=now.strftime("%Y-%m-%d %H:%M:%S"),
        timeout_at=(now + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"),
        message_id=300, before_fingerprint=FP(release_name="Movie.2020-GRP"),
        auto_blocklisted=marked, issue_type=issue_type,
        reporter_telegram_id=reporter)


@pytest.fixture(autouse=True)
def _clear_inflight():
    autofix_poll._inflight.clear()
    yield
    autofix_poll._inflight.clear()


async def _tick(*, languages=FileLanguages(audio=["fr"], original="en"),
                same=False, issue_type=AUDIO, user_id=REPORTER, marked=0,
                blocklist=False, wanted=("en",), subtitles=None,
                languages_error=False, reporter=REPORTER):
    fix = _fix(user_id, issue_type=issue_type, marked=marked,
               reporter=reporter)
    fix.is_complete = AsyncMock(return_value=(True, ""))  # type: ignore[method-assign]
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["settings_store"].settings.autofix_blocklist_on_repeat = blocklist
    ctx.bot_data["seerr"].get_issue.return_value = IssueListItem(
        id=7, issue_type=issue_type, status=1,
        created_at="2026-05-29T12:00:00Z", tmdb_id=12345, media_type="movie",
        problem_season=None, problem_episode=None, created_by="someone")
    radarr = ctx.bot_data["radarr"]
    radarr.read_fingerprint = AsyncMock(return_value=FP(
        release_name="Movie.2020-GRP" if same else "Other.2020-X",
        group="GRP", quality="WEBDL-1080p"))
    radarr.read_languages = AsyncMock(
        side_effect=RuntimeError("down") if languages_error
        else None, return_value=languages)
    radarr.get_queue_progress = AsyncMock(return_value=None)
    radarr.mark_failed.return_value = FixResult.success(
        "Blocklisted and searching.", ["blocklist", "delete", "search"],
        poll_info={"movie_id": 555})
    if subtitles is not None:
        ctx.bot_data["bazarr"] = SimpleNamespace(
            get_movie_subtitles=AsyncMock(return_value=[TitleSubtitles(
                item_id=555, subtitles=subtitles)]))
    store = ctx.bot_data["store"]
    store.list_pending_autofixes = AsyncMock(return_value=[fix])
    store.mark_autofix_status = AsyncMock()
    store.effective_subtitle_languages = AsyncMock(return_value=list(wanted))
    store.log_autofix.return_value = 77
    ctx.bot.send_message = AsyncMock(return_value=make_message(message_id=900))
    ctx.bot.edit_message_text = AsyncMock()
    await poll_pending_autofixes(ctx)
    return ctx


def _sent(ctx, chat_id):
    return [c.kwargs for c in ctx.bot.send_message.call_args_list
            if c.kwargs["chat_id"] == chat_id]


def _callbacks(kwargs) -> list[str]:
    markup = kwargs.get("reply_markup")
    return [b.callback_data for row in markup.inline_keyboard
            for b in row] if markup else []


def _card_text(ctx) -> str:
    return ctx.bot.edit_message_text.call_args.kwargs["text"]


# --- audio ----------------------------------------------------------------------


async def test_an_audio_fix_whose_new_file_lacks_the_original_language_is_a_repeat_even_for_a_different_release():
    ctx = await _tick()
    store = ctx.bot_data["store"]
    store.mark_autofix_repeat.assert_awaited_once_with(1, refunded=True)
    dm = _sent(ctx, 100)[-1]
    assert "looks like it still has no English audio" in dm["text"]
    assert "same release" not in dm["text"]
    assert "That use was given back" in dm["text"]
    assert any(c.startswith("askadm:") for c in _callbacks(dm))
    assert "no English audio" in _card_text(ctx)


async def test_the_language_repeat_message_is_a_hint_and_names_no_service():
    audio = await _tick()
    subtitles = await _tick(issue_type=SUBTITLES,
                            languages=FileLanguages(built_in_subtitles=["fr"]),
                            subtitles=[SubtitleInfo("de", path="/x.de.srt")])
    for ctx, lacking in ((audio, "no English audio"),
                         (subtitles, "no English subtitles")):
        text = _sent(ctx, 100)[-1]["text"]
        assert lacking in text
        assert "may not have fixed the problem" in text
        for word in ("Radarr", "Sonarr", "Bazarr"):
            assert word not in text and word not in _card_text(ctx)


async def test_an_audio_fix_with_the_original_language_and_a_different_release_is_not_a_repeat():
    ctx = await _tick(languages=FileLanguages(audio=["ja", "en"],
                                              original="en"))
    ctx.bot_data["store"].mark_autofix_repeat.assert_not_awaited()
    dm = _sent(ctx, 100)[-1]
    assert "looks like" not in dm["text"]
    assert not any(c.startswith("askadm:") for c in _callbacks(dm))
    assert "🎉" in dm["text"]


async def test_the_same_release_that_also_lacks_the_language_says_both():
    ctx = await _tick(same=True)
    text = _sent(ctx, 100)[-1]["text"]
    assert "looks like the same release" in text
    assert "It also looks like it still has no English audio" in text


@pytest.mark.parametrize("audio", ["und/eng", "/eng", "unknown/eng"])
async def test_an_audio_track_with_an_undetermined_language_is_no_repeat_and_runs_no_mark_failed(audio):
    languages = from_file_record(
        {"mediaInfo": {"audioLanguages": audio}}, {"id": 8, "name": "Japanese"})
    ctx = await _tick(languages=languages, blocklist=True)
    ctx.bot_data["store"].mark_autofix_repeat.assert_not_awaited()
    ctx.bot_data["radarr"].mark_failed.assert_not_awaited()
    assert "🎉" in _sent(ctx, 100)[-1]["text"]


async def test_a_language_check_that_fails_leaves_a_different_release_not_a_repeat():
    ctx = await _tick(languages_error=True)
    ctx.bot_data["store"].mark_autofix_repeat.assert_not_awaited()
    assert "🎉" in _sent(ctx, 100)[-1]["text"]


async def test_a_video_ticket_is_not_checked_for_language():
    ctx = await _tick(issue_type=VIDEO)
    ctx.bot_data["radarr"].read_languages.assert_not_called()
    ctx.bot_data["store"].mark_autofix_repeat.assert_not_awaited()


async def test_an_admins_language_repeat_is_not_refunded_and_offers_mark_failed():
    ctx = await _tick(user_id=ADMIN, reporter=None)
    ctx.bot_data["store"].mark_autofix_repeat.assert_awaited_once_with(
        1, refunded=False)
    dm = _sent(ctx, 100)[-1]
    assert "given back" not in dm["text"]
    assert "tkfm:7" in _callbacks(dm)
    assert not any(c.startswith("askadm:") for c in _callbacks(dm))


# --- subtitles ------------------------------------------------------------------


async def test_an_admins_missing_subtitle_language_repeat_does_not_offer_mark_failed():
    ctx = await _tick(user_id=ADMIN, issue_type=SUBTITLES,
                      languages=FileLanguages(built_in_subtitles=["fr"]),
                      wanted=("en",), subtitles=[])
    dm = _sent(ctx, 100)[-1]
    assert "no English subtitles" in dm["text"]
    assert "tkfm:7" not in _callbacks(dm)
    assert "Mark Failed" not in dm["text"]


async def test_an_admins_subtitle_repeat_of_the_same_release_still_offers_mark_failed():
    ctx = await _tick(user_id=ADMIN, issue_type=SUBTITLES, same=True,
                      languages=FileLanguages(built_in_subtitles=["en"]),
                      wanted=("en",), subtitles=[])
    assert "tkfm:7" in _callbacks(_sent(ctx, 100)[-1])


async def test_a_subtitles_fix_with_none_of_the_reporters_languages_is_a_repeat():
    ctx = await _tick(issue_type=SUBTITLES,
                      languages=FileLanguages(built_in_subtitles=["fr"]),
                      wanted=("en", "es"),
                      subtitles=[SubtitleInfo("de", path="/x.de.srt")])
    ctx.bot_data["store"].effective_subtitle_languages.assert_awaited_once_with(
        REPORTER, "")
    ctx.bot_data["store"].mark_autofix_repeat.assert_awaited_once_with(
        1, refunded=True)
    assert ("looks like it still has no English or Spanish subtitles"
            in _sent(ctx, 100)[-1]["text"])


async def test_a_subtitles_fix_with_a_reporters_language_built_in_is_not_a_repeat():
    ctx = await _tick(issue_type=SUBTITLES,
                      languages=FileLanguages(built_in_subtitles=["en"]),
                      subtitles=[])
    ctx.bot_data["store"].mark_autofix_repeat.assert_not_awaited()


async def test_a_subtitles_fix_with_a_reporters_language_separate_is_not_a_repeat():
    ctx = await _tick(issue_type=SUBTITLES, languages=FileLanguages(),
                      subtitles=[SubtitleInfo("en", path="/x.en.srt")])
    ctx.bot_data["store"].mark_autofix_repeat.assert_not_awaited()


async def test_a_subtitles_fix_for_a_reporter_with_no_languages_is_not_checked():
    ctx = await _tick(issue_type=SUBTITLES, languages=FileLanguages(),
                      wanted=(), subtitles=[])
    ctx.bot_data["store"].mark_autofix_repeat.assert_not_awaited()


async def test_an_audio_fix_does_not_read_the_reporters_subtitle_languages():
    ctx = await _tick()
    ctx.bot_data["store"].effective_subtitle_languages.assert_not_called()


# --- blocklist on a repeat ------------------------------------------------------


async def test_a_language_repeat_runs_the_one_time_mark_failed_and_the_retry_carries_the_issue_type():
    ctx = await _tick(blocklist=True)
    ctx.bot_data["radarr"].mark_failed.assert_awaited_once()
    store = ctx.bot_data["store"]
    kwargs = store.add_pending_autofix.call_args.kwargs
    assert kwargs["auto_blocklisted"] is True
    assert kwargs["issue_type"] == AUDIO
    (admin_dm,) = _sent(ctx, ADMIN)
    assert "looks like it still has no English audio" in admin_dm["text"]
    assert "same release" not in admin_dm["text"]
    assert "different release now" in _sent(ctx, 100)[-1]["text"]


async def test_the_retrys_own_language_repeat_does_not_run_mark_failed_again():
    ctx = await _tick(blocklist=True, marked=1)
    ctx.bot_data["radarr"].mark_failed.assert_not_awaited()
    ctx.bot_data["store"].add_pending_autofix.assert_not_awaited()
    ctx.bot_data["store"].mark_autofix_repeat.assert_awaited_once_with(
        1, refunded=False)


async def test_a_language_repeat_with_the_switch_off_runs_no_mark_failed():
    ctx = await _tick(blocklist=False)
    ctx.bot_data["radarr"].mark_failed.assert_not_awaited()


async def test_a_subtitles_language_repeat_never_runs_mark_failed_even_with_the_switch_on():
    ctx = await _tick(blocklist=True, issue_type=SUBTITLES,
                      languages=FileLanguages(built_in_subtitles=["fr"]),
                      subtitles=[SubtitleInfo("de", path="/x.de.srt")])
    ctx.bot_data["radarr"].mark_failed.assert_not_awaited()
    ctx.bot_data["store"].add_pending_autofix.assert_not_awaited()
    assert _sent(ctx, ADMIN) == []
    dm = _sent(ctx, 100)[-1]
    assert "different release now" not in dm["text"]
    # It is still a Repeat: the use is given back and Ask the Admin is offered.
    ctx.bot_data["store"].mark_autofix_repeat.assert_awaited_once_with(
        1, refunded=True)
    assert any(c.startswith("askadm:") for c in _callbacks(dm))


async def test_a_subtitles_fix_that_brings_back_the_same_release_still_runs_mark_failed():
    ctx = await _tick(blocklist=True, same=True, issue_type=SUBTITLES,
                      languages=FileLanguages(built_in_subtitles=["fr"]),
                      subtitles=[SubtitleInfo("de", path="/x.de.srt")])
    ctx.bot_data["radarr"].mark_failed.assert_awaited_once()


# --- the stored facts -----------------------------------------------------------


async def test_the_issue_type_and_reporter_are_stored_and_read_back(
        fresh_store: UserStore):
    common = dict(chat_id=1, user_id=2, media_type="movie", label="M",
                  ticket_id=3, ticket_url="u", radarr_movie_id=9)
    await fresh_store.add_pending_autofix(**common)
    await fresh_store.add_pending_autofix(
        **common, issue_type=3, reporter_telegram_id=77)
    plain, typed = await fresh_store.list_pending_autofixes()
    assert (plain.issue_type, plain.reporter_telegram_id) == (0, None)
    assert (typed.issue_type, typed.reporter_telegram_id) == (3, 77)


# --- what the two enqueue paths store -------------------------------------------


def _fix_context(issue_type, reporter_id=31):
    from bot.tickets import _FixContext
    return _FixContext(ticket_id=7, media={"type": "movie", "tmdb_id": 7},
                       season=None, episode=None, label="Movie",
                       issue_type=issue_type, reporter_id=reporter_id)


async def _enqueue(store, fix, user_id=ADMIN):
    from bot.tickets import enqueue_fix_completion
    result = FixResult.success("ok", steps_done=["delete", "search"],
                               poll_info={"movie_id": 9})
    await enqueue_fix_completion(store, fix=fix, result=result, chat_id=1,
                                 user_id=user_id, ticket_url="http://x/issues/7")
    return store.add_pending_autofix.call_args.kwargs


async def test_an_admin_fix_on_a_subtitles_ticket_stores_the_linked_reporters_telegram_id():
    store = SimpleNamespace(
        add_pending_autofix=AsyncMock(return_value=3),
        find_by_seerr_id=AsyncMock(return_value=SimpleNamespace(
            telegram_id=555)))
    kwargs = await _enqueue(store, _fix_context(SUBTITLES))
    store.find_by_seerr_id.assert_awaited_once_with(31)
    assert kwargs["issue_type"] == SUBTITLES
    assert kwargs["reporter_telegram_id"] == 555


async def test_a_fix_on_an_audio_ticket_stores_the_issue_type_and_looks_up_no_reporter():
    store = SimpleNamespace(add_pending_autofix=AsyncMock(return_value=3),
                            find_by_seerr_id=AsyncMock())
    kwargs = await _enqueue(store, _fix_context(AUDIO))
    store.find_by_seerr_id.assert_not_called()
    assert kwargs["issue_type"] == AUDIO
    assert kwargs["reporter_telegram_id"] is None


async def test_a_failed_reporter_lookup_still_enqueues_the_fix():
    store = SimpleNamespace(
        add_pending_autofix=AsyncMock(return_value=3),
        find_by_seerr_id=AsyncMock(side_effect=RuntimeError("db")))
    kwargs = await _enqueue(store, _fix_context(SUBTITLES))
    assert kwargs["reporter_telegram_id"] is None


async def test_a_reporters_own_auto_fix_stores_the_issue_type_and_their_telegram_id():
    from unittest.mock import patch
    from bot import ticket_flow
    from seerr import CreatedIssue
    from tests._handler_harness import make_link, make_update
    user = 42
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=user),
                   user_data={"media": {"type": "movie", "tmdb_id": 7,
                                        "title": "Movie", "year": "2026",
                                        "seerr_media_id": 10},
                              "issue_type": SUBTITLES, "season": None,
                              "episode": None, "description": "none"})
    ctx.bot_data["seerr"].create_issue = AsyncMock(
        return_value=CreatedIssue(id=77, url="http://seerr.example/issues/77"))
    ctx.bot_data["allowlist"] = {user}
    ctx.bot_data["settings_store"].settings.daily_autofix_unlimited = True
    result = FixResult.success("ok", steps_done=["delete", "search"],
                               poll_info={"movie_id": 9})
    upd = make_update(callback_data="x", user_id=user)
    with patch.object(ticket_flow, "run_arr_action", AsyncMock(return_value=result)):
        await ticket_flow._submit_ticket_inner(upd, ctx, autofix=True)
    kwargs = ctx.bot_data["store"].add_pending_autofix.call_args.kwargs
    assert kwargs["issue_type"] == SUBTITLES
    assert kwargs["reporter_telegram_id"] == user
