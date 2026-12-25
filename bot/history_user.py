"""Which Tautulli user a Linked user's watch history is read from. Used by
/mystats, the automatic Subscriptions job and playback.last_play."""
from __future__ import annotations

import logging
from typing import Optional

from tautulli import match_history_user

logger = logging.getLogger("usher." + __name__)


async def fill_account_id(bot_data, link) -> Optional[int]:
    """The Link's Plex account id. A Link without one has it read with its
    sign-in token and saved. None when it cannot be read."""
    if link.plex_account_id is not None:
        return link.plex_account_id
    plex = bot_data.get("plex")
    if plex is None or not link.plex_token:
        return None
    account_id = None
    try:
        account_id = (await plex.get_user(link.plex_token)).id
        if account_id is not None:
            await bot_data["store"].set_plex_account_id(
                link.telegram_id, link.plex_token, account_id)
    except Exception as exc:
        # The type only: an error's text could hold the id.
        logger.warning("Couldn't fill the Plex account id (telegram_id=%d): %s",
                       link.telegram_id, type(exc).__name__)
    return account_id


async def history_user(bot_data, client, link) -> Optional[dict]:
    """The Tautulli user row holding `link`'s watch history, or None when
    there is no safe match."""
    account_id = await fill_account_id(bot_data, link)
    taken = set() if account_id is not None else (
        await bot_data["store"].saved_plex_account_ids(
            except_telegram_id=link.telegram_id))
    return match_history_user(
        await client.get_users(), account_id=account_id,
        username=link.plex_username, taken_ids=taken)
