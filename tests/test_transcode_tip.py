"""The transcode tip: when the Reporter's last play of the title was
transcoded, the offer on a Video, Audio or Subtitles Ticket starts with a short
tip saying which parts were converted and one step to try first."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import seerr as seerr_mod
from bot import playback
from bot.shared import AUTOFIX_ELIGIBLE_TYPES, ISSUE_OWNER_KEY
from bot.ticket_flow import ticket_description
from bot.transcode_tip import tip_text, transcode_tip
from seerr import SeerrClient
from store import RecentFixEvent
from tests._handler_harness import make_ctx, make_link, make_update

USER = 42
VIDEO, AUDIO, SUBTITLES, OTHER = 1, 2, 3, 4
USERS = [{"user_id": 9, "username": "user1plex", "email": "u@example.com"}]
MOVIE = {"type": "movie", "tmdb_id": 1, "seerr_media_id": 10,
         "title": "Some Movie", "year": "2026"}
SHOW = {"type": "tv", "tmdb_id": 7, "tvdb_id": 42, "seerr_media_id": 11,
        "title": "Some Show", "year": "2026"}


def _stream(**kw) -> dict:
    d = {"transcode_decision": "transcode", "video_decision": "transcode",
         "audio_decision": "direct play", "subtitle_decision": ""}
    d.update(kw)
    return d


def _tau(rows=None, stream=None, users=USERS):
    rows = [{"row_id": 7, "date": 1781568000, "parent_media_index": 1,
             "media_index": 5}] if rows is None else rows
    return SimpleNamespace(
        get_users=AsyncMock(return_value=users),
        get_history=AsyncMock(return_value=rows),
        get_stream_data=AsyncMock(
            return_value=_stream() if stream is None else stream),
    )


def _ctx(issue_type=VIDEO, *, tau="default", media=MOVIE, season=None,
         episode=None, bazarr=None, rating_key="100"):
    overrides = {"autofix_allow_all": True,
                 "tautulli": _tau() if tau == "default" else tau}
    if bazarr is not None:
        overrides["bazarr"] = bazarr
    ctx = make_ctx(admin_id=999, link=make_link(telegram_id=USER),
                   user_data={"media": dict(media), "issue_type": issue_type,
                              "season": season, "episode": episode},
                   bot_data_overrides=overrides)
    ctx.bot_data["seerr"].get_media_rating_key = AsyncMock(
        return_value=rating_key)
    ctx.bot_data["settings_store"].settings.daily_autofix_unlimited = False
    return ctx


async def _offer(ctx):
    update = make_update(text="it stutters", user_id=USER)
    await ticket_description(update, ctx)
    return update.effective_message.reply_calls[-1]["text"]


# --- the words ------------------------------------------------------------------


def test_the_tip_names_video_and_the_step_to_try_first():
    text = tip_text({}, _stream())
    assert "video" in text
    assert "Original or Maximum" in text
    assert "try this first" in text.lower()


def test_the_tip_names_every_converted_part_and_only_those():
    text = tip_text({}, _stream(video_decision="direct play",
                                audio_decision="transcode"))
    assert "converted (audio)." in text
    both = tip_text({}, _stream(audio_decision="transcode"))
    assert "video and audio" in both
    every = tip_text({}, _stream(audio_decision="transcode",
                                 subtitle_decision="transcode"))
    assert "video, audio and subtitles" in every


def test_converted_subtitles_say_a_different_subtitle_may_help():
    text = tip_text({}, _stream(subtitle_decision="transcode"))
    assert "different subtitle may help" in text
    assert "different subtitle" not in tip_text({}, _stream())


def test_burned_in_subtitles_count_as_converted():
    assert "different subtitle may help" in tip_text(
        {}, _stream(subtitle_decision="burn"))


@pytest.mark.parametrize("changes", [
    {},
    {"video_decision": "direct play", "audio_decision": "transcode"},
    {"video_decision": "direct play", "subtitle_decision": "transcode"},
    {"video_decision": "direct play", "subtitle_decision": "burn"},
    {"audio_decision": "transcode", "subtitle_decision": "transcode"},
])
def test_no_tip_variant_blames_the_reporter(changes):
    text = tip_text({}, _stream(**changes)).lower()
    assert text
    for word in ("wrong", "mistake", "fault", "should have", "you did"):
        assert word not in text
    assert "slow connection" in text


@pytest.mark.parametrize("decision", ["direct play", "copy", "", "Direct Play"])
def test_no_tip_for_a_direct_play_or_a_direct_stream(decision):
    assert tip_text({}, _stream(transcode_decision=decision,
                                video_decision="transcode")) == ""


def test_no_tip_when_no_part_is_named_as_converted():
    assert tip_text({}, _stream(video_decision="copy")) == ""
    assert tip_text({}, {"transcode_decision": "transcode"}) == ""


def test_a_part_missing_from_the_stream_is_read_from_the_history_row():
    text = tip_text({"audio_decision": "transcode"},
                    {"transcode_decision": "transcode"})
    assert "audio" in text


# --- the lookup ------------------------------------------------------------------


async def test_the_tip_looks_up_the_reporters_last_play_of_a_movie():
    tau = _tau()
    ctx = _ctx(tau=tau)
    text = await transcode_tip(ctx.bot_data, link=make_link(plex_username="User1Plex"),
                               media=MOVIE, season=None, episode=None)
    assert "Original or Maximum" in text
    ctx.bot_data["seerr"].get_media_rating_key.assert_awaited_once_with(
        "movie", 1)
    kw = tau.get_history.call_args.kwargs
    assert kw["user_id"] == 9 and kw["rating_key"] == "100"
    assert tau.get_stream_data.call_args.args[0] == 7


async def test_an_episode_ticket_uses_that_episodes_play():
    rows = [{"row_id": 1, "parent_media_index": 1, "media_index": 4},
            {"row_id": 2, "parent_media_index": 1, "media_index": 5}]
    tau = _tau(rows=rows)
    ctx = _ctx(tau=tau, media=SHOW)
    await transcode_tip(ctx.bot_data, link=make_link(plex_username="user1plex"), media=SHOW,
                        season=1, episode=5)
    assert tau.get_history.call_args.kwargs["grandparent_rating_key"] == "100"
    assert tau.get_stream_data.call_args.args[0] == 2


_SPECIALS_ROWS = [
    {"row_id": 1, "parent_media_index": 2, "media_index": 3},
    {"row_id": 2, "parent_media_index": 0, "media_index": 3}]


async def test_a_specials_episode_ticket_uses_only_a_play_of_season_0():
    tau = _tau(rows=_SPECIALS_ROWS)
    ctx = _ctx(tau=tau, media=SHOW)
    await transcode_tip(ctx.bot_data, link=make_link(plex_username="user1plex"), media=SHOW,
                        season=0, episode=3)
    assert tau.get_stream_data.call_args.args[0] == 2


async def test_a_specials_episode_with_no_special_play_gives_no_row():
    rows = [{"row_id": 1, "parent_media_index": 2, "media_index": 3}]
    assert playback._pick_row(rows, "tv", 0, 3) is None


async def test_season_0_with_no_episode_still_means_the_whole_show():
    assert playback._pick_row(_SPECIALS_ROWS, "tv", 0, None)["row_id"] == 1


@pytest.mark.parametrize("case", [
    "no tautulli", "no username", "no rating key", "unmapped reporter",
    "no play found", "tautulli error", "rating key lookup error"])
async def test_a_lookup_that_cannot_be_worked_out_shows_no_tip(case):
    tau = _tau()
    username = "user1plex"
    ctx = _ctx(tau=tau)
    if case == "no tautulli":
        ctx.bot_data["tautulli"] = None
    elif case == "no username":
        username = ""
    elif case == "no rating key":
        ctx.bot_data["seerr"].get_media_rating_key.return_value = None
    elif case == "unmapped reporter":
        tau.get_users.return_value = [{"user_id": 1, "username": "other"}]
    elif case == "no play found":
        tau.get_history.return_value = []
    elif case == "tautulli error":
        tau.get_stream_data.side_effect = RuntimeError("down")
    else:
        ctx.bot_data["seerr"].get_media_rating_key.side_effect = RuntimeError(
            "down")
    assert await transcode_tip(ctx.bot_data, link=make_link(
        plex_username=username,
        plex_token=None if case == "no username" else "plex-abc"),
                               media=MOVIE, season=None, episode=None) == ""
    if case == "no username":
        ctx.bot_data["seerr"].get_media_rating_key.assert_not_awaited()


async def test_a_slow_lookup_shows_no_tip_after_the_playback_timeout(
        monkeypatch):
    async def slow(*a, **k):
        await asyncio.sleep(0.5)
        return [{"row_id": 7}]
    tau = _tau()
    tau.get_history = slow
    monkeypatch.setattr(playback, "PLAYBACK_TIMEOUT_S", 0.05)
    ctx = _ctx(tau=tau)
    start = time.monotonic()
    assert await transcode_tip(ctx.bot_data, link=make_link(plex_username="user1plex"),
                               media=MOVIE, season=None, episode=None) == ""
    assert time.monotonic() - start < 0.4
    # Without the limit the same play gives a tip.
    monkeypatch.setattr(playback, "PLAYBACK_TIMEOUT_S", 5)
    assert "Original or Maximum" in await transcode_tip(
        ctx.bot_data, link=make_link(plex_username="user1plex"), media=MOVIE, season=None,
        episode=None)


async def test_a_slow_rating_key_lookup_shows_no_tip_after_the_timeout(
        monkeypatch):
    async def slow(*a, **k):
        await asyncio.sleep(0.5)
        return "100"
    monkeypatch.setattr(playback, "PLAYBACK_TIMEOUT_S", 0.05)
    ctx = _ctx()
    ctx.bot_data["seerr"].get_media_rating_key = slow
    start = time.monotonic()
    assert await transcode_tip(ctx.bot_data, link=make_link(plex_username="user1plex"),
                               media=MOVIE, season=None, episode=None) == ""
    assert time.monotonic() - start < 0.4


# --- the offer -------------------------------------------------------------------


@pytest.mark.parametrize("issue_type", [VIDEO, AUDIO, SUBTITLES])
async def test_the_auto_fix_offer_starts_with_the_tip(issue_type):
    text = await _offer(_ctx(issue_type))
    assert text.startswith("💡")
    assert "Original or Maximum" in text
    assert "Try to auto-fix?" in text


async def test_the_offer_after_a_recent_fix_also_starts_with_the_tip():
    ctx = _ctx(tau=_tau(rows=_played(60)))
    ctx.bot_data["store"].recent_fix_event.return_value = RecentFixEvent(
        "auto-fix", "complete", 7200)
    text = await _offer(ctx)
    assert text.startswith("💡")
    assert "Try auto-fix anyway?" in text


def _played(seconds_ago: int) -> list:
    return [{"row_id": 7, "date": int(time.time()) - seconds_ago,
             "parent_media_index": 1, "media_index": 5}]


async def test_a_play_before_the_latest_fix_gives_no_tip():
    ctx = _ctx(tau=_tau(rows=_played(10_000)))
    ctx.bot_data["store"].recent_fix_event.return_value = RecentFixEvent(
        "auto-fix", "complete", 7200)
    text = await _offer(ctx)
    assert "💡" not in text
    assert "Try auto-fix anyway?" in text


async def test_a_play_with_no_date_after_a_fix_gives_no_tip():
    ctx = _ctx(tau=_tau(rows=[{"row_id": 7}]))
    ctx.bot_data["store"].recent_fix_event.return_value = RecentFixEvent(
        "auto-fix", "complete", 7200)
    assert "💡" not in await _offer(ctx)


async def test_a_play_after_the_latest_fix_gives_the_tip():
    ctx = _ctx(tau=_tau(rows=_played(60)))
    ctx.bot_data["store"].recent_fix_event.return_value = RecentFixEvent(
        "auto-fix", "complete", 7200)
    assert (await _offer(ctx)).startswith("💡")


def _events(*events):
    """A recent_fix_event stand-in over (kind, age_seconds) pairs, newest
    first: it returns the first pair that passes the kinds filter."""
    async def lookup(media_type, tmdb_id, season=None, episode=None,
                     kinds=None):
        for kind, age in events:
            if kinds is None or kind in kinds:
                return RecentFixEvent(kind, "complete", age)
        return None
    return lookup


@pytest.mark.parametrize("kind", ["subtitle search", "subtitle replace",
                                  "subtitle sync"])
async def test_a_play_older_than_only_a_subtitle_fix_still_gives_the_tip(kind):
    ctx = _ctx(tau=_tau(rows=_played(10_000)))
    ctx.bot_data["store"].recent_fix_event.side_effect = _events((kind, 7200))
    text = await _offer(ctx)
    assert text.startswith("💡")
    # A video Ticket's warning looks only at Fixes that replaced the video.
    assert "ran on this title" not in text


@pytest.mark.parametrize("kind", ["auto-fix", "redownload", "mark failed"])
async def test_a_play_older_than_a_video_fix_gives_no_tip_after_a_subtitle_fix(
        kind):
    ctx = _ctx(tau=_tau(rows=_played(10_000)))
    ctx.bot_data["store"].recent_fix_event.side_effect = _events(
        ("subtitle sync", 60), (kind, 7200))
    text = await _offer(ctx)
    assert "💡" not in text
    assert "ran on this title 2 hours ago" in text
    assert "subtitle sync" not in text


async def test_the_subtitle_fix_choice_starts_with_the_tip():
    ctx = _ctx(SUBTITLES, bazarr=object())
    text = await _offer(ctx)
    assert text.startswith("💡")
    assert "What's wrong with the subtitles?" in text


@pytest.mark.parametrize("issue_type,bazarr", [(VIDEO, None),
                                                (SUBTITLES, object())])
async def test_a_draft_replaced_during_the_lookup_gets_no_offer(
        issue_type, bazarr):
    ctx = _ctx(issue_type, bazarr=bazarr)

    async def replaces_the_draft(*a, **k):
        # Another chat's /issue takes the draft and starts a newer search.
        ctx.user_data[ISSUE_OWNER_KEY] = 555
        ctx.user_data["search_version"] = 9
        return "100"

    ctx.bot_data["seerr"].get_media_rating_key = replaces_the_draft
    update = make_update(text="it stutters", user_id=USER)
    await ticket_description(update, ctx)
    sent = " ".join(c["text"] for c in update.effective_message.reply_calls)
    assert "auto-fix" not in sent.lower()
    assert "subtitles?" not in sent
    assert all(c.get("reply_markup") is None
               for c in update.effective_message.reply_calls)


@pytest.mark.parametrize("issue_type, bazarr", [(VIDEO, None),
                                                (SUBTITLES, object())])
async def test_a_report_replaced_in_the_same_chat_during_the_lookup_ends_quietly(
        issue_type, bazarr):
    ctx = _ctx(issue_type, bazarr=bazarr)
    ctx.user_data["search_version"] = 3

    async def bumps(*a, **k):
        # A new /issue in this chat bumps the version (the only bump a
        # report waiting for its description can meet).
        ctx.user_data["search_version"] = 4
        return "100"

    ctx.bot_data["seerr"].get_media_rating_key = bumps
    update = make_update(text="it stutters", user_id=USER)
    assert await ticket_description(update, ctx) is None
    assert update.effective_message.reply_calls == []


async def test_the_offer_carries_the_version_of_its_report():
    ctx = _ctx()
    ctx.user_data["search_version"] = 3
    update = make_update(text="it stutters", user_id=USER)
    await ticket_description(update, ctx)
    markup = update.effective_message.reply_calls[-1]["reply_markup"]
    data = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert data and all(":3:" in d for d in data)


async def test_a_direct_play_leaves_the_offer_unchanged():
    plain = await _offer(_ctx(tau=None))
    direct = await _offer(_ctx(tau=_tau(stream=_stream(
        transcode_decision="direct play"))))
    assert direct == plain
    assert "💡" not in direct


async def test_a_lookup_error_still_shows_the_offer_without_a_tip():
    ctx = _ctx(tau=_tau())
    ctx.bot_data["tautulli"].get_history.side_effect = RuntimeError("down")
    text = await _offer(ctx)
    assert text.startswith("Try to auto-fix?")


async def test_an_unreadable_link_still_shows_the_offer_without_a_tip():
    ctx = _ctx()
    ctx.bot_data["store"].get.side_effect = RuntimeError("db")
    text = await _offer(ctx)
    assert text.startswith("Try to auto-fix?")


async def test_a_reporter_without_a_plex_username_gets_no_lookup():
    tau = _tau()
    ctx = _ctx(tau=tau)
    ctx.bot_data["store"].get.return_value = make_link(
        telegram_id=USER, plex_username="")
    text = await _offer(ctx)
    assert text.startswith("Try to auto-fix?")
    tau.get_history.assert_not_called()


async def test_an_episode_offer_uses_the_picked_season_and_episode():
    rows = [{"row_id": 1, "parent_media_index": 2, "media_index": 3},
            {"row_id": 2, "parent_media_index": 1, "media_index": 3}]
    tau = _tau(rows=rows)
    ctx = _ctx(tau=tau, media=SHOW, season=1, episode=3)
    assert (await _offer(ctx)).startswith("💡")
    assert tau.get_stream_data.call_args.args[0] == 2


async def test_a_whole_season_ticket_does_no_lookup():
    tau = _tau()
    ctx = _ctx(tau=tau, media=SHOW, season=1, episode=None)
    update = make_update(text="it stutters", user_id=USER)
    await ticket_description(update, ctx)
    ctx.bot_data["seerr"].get_media_rating_key.assert_not_awaited()
    tau.get_history.assert_not_called()


async def test_an_other_ticket_does_no_lookup():
    tau = _tau()
    ctx = _ctx(OTHER, tau=tau)
    assert OTHER not in AUTOFIX_ELIGIBLE_TYPES
    update = make_update(text="it stutters", user_id=USER)
    await ticket_description(update, ctx)
    ctx.bot_data["seerr"].get_media_rating_key.assert_not_awaited()
    tau.get_history.assert_not_called()


# --- the Seerr read ----------------------------------------------------------------


def _seerr(monkeypatch, handler) -> SeerrClient:
    real = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(seerr_mod.httpx, "AsyncClient", patched)
    return SeerrClient("http://seerr.test", "key")


@pytest.mark.parametrize("media_type,path", [("movie", "/movie/5"),
                                              ("tv", "/tv/5")])
async def test_the_rating_key_is_the_titles_media_info_rating_key(
        monkeypatch, media_type, path):
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        return httpx.Response(200, json={"mediaInfo": {"ratingKey": 4321}})

    client = _seerr(monkeypatch, handler)
    assert await client.get_media_rating_key(media_type, 5) == "4321"
    assert seen["path"].endswith(path)


@pytest.mark.parametrize("body", [{}, {"mediaInfo": None},
                                  {"mediaInfo": {"ratingKey": ""}},
                                  {"mediaInfo": {"ratingKey": None}}])
async def test_a_title_without_a_rating_key_gives_none(monkeypatch, body):
    client = _seerr(monkeypatch, lambda r: httpx.Response(200, json=body))
    assert await client.get_media_rating_key("movie", 5) is None


async def test_a_title_held_only_in_4k_uses_its_4k_rating_key(monkeypatch):
    body = {"mediaInfo": {"ratingKey": None, "ratingKey4k": 777}}
    client = _seerr(monkeypatch, lambda r: httpx.Response(200, json=body))
    assert await client.get_media_rating_key("movie", 5) == "777"


async def test_the_plain_rating_key_wins_over_the_4k_one(monkeypatch):
    body = {"mediaInfo": {"ratingKey": 10, "ratingKey4k": 777}}
    client = _seerr(monkeypatch, lambda r: httpx.Response(200, json=body))
    assert await client.get_media_rating_key("movie", 5) == "10"
