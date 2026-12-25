"""Which Tautulli user a Linked user's watch history is read from. Used by
/mystats, the automatic Subscriptions job and playback.last_play."""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

import httpx

from http_util import TransientAPIError
from tautulli import match_history_user

logger = logging.getLogger("usher." + __name__)

# Longest wait for plex.tv to give a Link's account id, so a hanging plex.tv
# leaves the callers' own time limits room for Tautulli.
PLEX_ID_TIMEOUT_S = 3.0

# Failures treated as passing. Any other, a refused token included, is not.
_TRANSIENT = (asyncio.TimeoutError, TransientAPIError, httpx.TransportError)


async def _account_id(bot_data, link) -> tuple[Optional[int], bool]:
    """(the Link's Plex account id, whether a name match may stand in for a
    missing one). A Link without an id has it read with its sign-in token and
    saved. The name may stand in only when that read failed transiently."""
    if link.plex_account_id is not None:
        return link.plex_account_id, False
    plex = bot_data.get("plex")
    if plex is None or not link.plex_token:
        return None, False
    account_id, transient = None, False
    try:
        account_id = (await asyncio.wait_for(
            plex.get_user(link.plex_token), PLEX_ID_TIMEOUT_S)).id
        if account_id is not None:
            await bot_data["store"].set_plex_account_id(
                link.telegram_id, link.plex_token, account_id)
    except Exception as exc:
        # The type only: an error's text could hold the id.
        logger.warning("Couldn't fill the Plex account id (telegram_id=%d): %s",
                       link.telegram_id, type(exc).__name__)
        transient = isinstance(exc, _TRANSIENT)
    return account_id, account_id is None and transient


async def fill_account_id(bot_data, link) -> Optional[int]:
    """The Link's Plex account id, read and saved if missing. None when it
    cannot be read."""
    return (await _account_id(bot_data, link))[0]


async def history_user(bot_data, client, link) -> Optional[dict]:
    """The Tautulli user row holding `link`'s watch history, or None when
    there is no safe match."""
    account_id, by_name = await _account_id(bot_data, link)
    if account_id is None and not by_name:
        return None
    taken = set() if account_id is not None else (
        await bot_data["store"].saved_plex_account_ids(
            except_telegram_id=link.telegram_id))
    return match_history_user(
        await client.get_users(), account_id=account_id,
        username=link.plex_username, taken_ids=taken)
