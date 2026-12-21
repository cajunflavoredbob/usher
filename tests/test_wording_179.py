"""#179: wrong or stale wording across the bot."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot import link_flow
from bot.callback_prefixes import LINK_HELP
from tests._handler_harness import make_ctx, make_update


def test_link_consent_covers_requests_and_tickets():
    text, _ = link_flow._consent_prompt()
    assert "requests and tickets" in text
    assert "tickets you submit" not in text


async def test_link_success_names_requests_as_well_as_tickets():
    ctx = make_ctx()
    ctx.bot_data["seerr"].login_with_plex = AsyncMock(return_value=(7, "User1"))
    ctx.bot_data["plex"].get_user = AsyncMock(
        return_value=SimpleNamespace(uuid="u", username="user1plex"))
    ctx.bot_data["store"].link_with_plex = AsyncMock()
    await link_flow._finalize_link(make_update(callback_data=LINK_HELP), ctx, "tok")
    text = ctx.bot.send_message.call_args.kwargs["text"]
    assert "/request" in text and "/requests" in text
    assert "/issue" in text and "/tickets" in text
