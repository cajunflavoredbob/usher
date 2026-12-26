"""The /request results list stays usable after Request on a show's page:
at the season picker or the confirm step, a number on the list opens that
title's page and a page arrow redraws the list, and the half-made season pick
is dropped. Driven through the real request conversation, on the rig of
test_request_behalf_snapshot (the tapper is the Admin)."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from bot.callback_prefixes import (RQ_MEDIA, RQ_PAGE, RQ_SEASON,
                                   RQ_SEASON_DONE, TITLE_GO, TITLE_GO_4K)
from bot.shared import RQ_PICK_MEDIA, RQ_PICK_SEASONS
from seerr import MediaResult, SeasonAvailability
from tests.test_issue_resume_superseded import CHAT_ID, USER_ID
from tests.test_request_behalf_snapshot import (  # noqa: F401 (fixture)
    _filed_user_ids, _last_menu, h)


def _state(h):
    convs = h.app.bot_data["conversations"]["request"]._conversations
    return convs.get((CHAT_ID, USER_ID))


async def _show_request(h, at_confirm: bool) -> tuple[int, int]:
    """Search, open the show's page, tap its Request, and with `at_confirm`
    pick season 1 and go on to the confirm step. Returns (version, the
    list's message id)."""
    seerr = h.app.bot_data["seerr"]
    seerr.search = AsyncMock(return_value=[
        MediaResult("tv", 9, "Show B", "2024", None),
        MediaResult("movie", 444, "Movie B", "2021", None)])
    seerr.get_tv_season_availability = AsyncMock(
        return_value=[SeasonAvailability(1, True)])
    await h.say("/request b")
    version = h.user_data["rq_search_version"]
    listing = _last_menu(h)
    await h.tap(f"{RQ_MEDIA}:{version}:tv:9", listing)
    await h.tap(f"{TITLE_GO}:{version}:tv:9", _last_menu(h))
    assert "Which seasons?" in h.sent[-1]
    if at_confirm:
        picker = _last_menu(h)
        stamp = h.user_data["rq_media"]["stamp"]  # the picker's draft
        await h.tap(f"{RQ_SEASON}:{version}:1:{stamp}", picker)
        await h.tap(f"{RQ_SEASON_DONE}:{version}:{stamp}", picker)
        assert _state(h) != RQ_PICK_SEASONS
    return version, listing


@pytest.mark.parametrize("at_confirm", [False, True])
async def test_another_number_after_a_shows_request_opens_its_page(
        h, at_confirm):
    version, listing = await _show_request(h, at_confirm)
    await h.tap(f"{RQ_MEDIA}:{version}:movie:444", listing)
    assert "Movie B" in h.sent[-1]
    assert "expired" not in h.sent[-1]
    assert _state(h) == RQ_PICK_MEDIA
    assert "rq_selected" not in h.user_data
    await h.tap(f"{TITLE_GO}:{version}:movie:444", _last_menu(h))
    assert _filed_user_ids(h) == [None]


@pytest.mark.parametrize("at_confirm", [False, True])
async def test_a_page_arrow_after_a_shows_request_redraws_the_list(
        h, at_confirm):
    version, listing = await _show_request(h, at_confirm)
    await h.tap(f"{RQ_PAGE}:{version}:0", listing)
    assert "Show B" in h.sent[-1] and "Movie B" in h.sent[-1]
    assert _state(h) == RQ_PICK_MEDIA


@pytest.mark.parametrize("at_confirm", [False, True])
async def test_an_older_lists_number_after_a_shows_request_keeps_the_step(
        h, at_confirm):
    version, listing = await _show_request(h, at_confirm)
    state = _state(h)
    sent = len(h.sent)
    await h.tap(f"{RQ_MEDIA}:{version - 1}:movie:444", listing)
    assert len(h.sent) == sent
    assert _state(h) == state


async def test_a_forged_request_in_4k_for_a_show_opens_no_season_picker(h):
    """A forged Request in 4K tap for a show opens no season picker.
    (The request conversation takes Request in 4K only for a movie:
    bot/request_flow.py:267. The page never draws one for a show:
    bot/title_page.py:97.)"""
    version, listing = await _show_request(h, at_confirm=False)
    await h.tap(f"{RQ_MEDIA}:{version}:tv:9", listing)  # the page again
    sent = len(h.sent)
    await h.tap(f"{TITLE_GO_4K}:{version}:tv:9", _last_menu(h))
    assert not any("Which seasons?" in t for t in h.sent[sent:])
    assert _state(h) == RQ_PICK_MEDIA
