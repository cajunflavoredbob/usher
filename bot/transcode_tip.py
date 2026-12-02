"""A tip for a Reporter whose last play of the title was converted on the way
to their screen, shown before the Auto-fix offer (or the Subtitle fix choice).

The play is the one the Admin's playback lines use (bot/playback.py: the
Reporter's Plex username and the title's Plex rating key), read under the same
time limit. Any failure (no Tautulli, no Plex username, no rating key, an
unmapped Reporter, no play found, an error, a timeout) gives no tip, so the
offer is shown as it is without one.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

from bot import playback

logger = logging.getLogger("usher." + __name__)

# Tautulli's per-part decisions that mean the part was converted. A subtitle
# burned into the picture counts as converted.
_CONVERTED = {"video_decision": ("transcode",),
              "audio_decision": ("transcode",),
              "subtitle_decision": ("transcode", "burn")}
_PART_NAMES = {"video_decision": "video", "audio_decision": "audio",
               "subtitle_decision": "subtitles"}


def _join(parts: list[str]) -> str:
    return parts[0] if len(parts) == 1 else (
        ", ".join(parts[:-1]) + " and " + parts[-1])


def tip_text(row: dict, stream: dict) -> str:
    """The tip for one play, or "" unless Tautulli says the play was a
    transcode and names at least one converted part (video, audio or
    subtitles). Each decision is read from the stream data, else from the
    history row."""
    def get(key: str) -> str:
        v = stream.get(key)
        v = v if v not in (None, "") else row.get(key)
        return str(v or "").strip().lower()

    if get("transcode_decision") != "transcode":
        return ""
    parts = [_PART_NAMES[k] for k, values in _CONVERTED.items()
             if get(k) in values]
    if not parts:
        return ""
    text = (f"💡 Your last play of this was converted ({_join(parts)}). "
            "Try this first: set the app's video quality to Original or "
            "Maximum, then try again. Converting is sometimes needed on a "
            "slow connection, so it may not be a problem with the file.")
    if "subtitles" in parts:
        text += " A different subtitle may help."
    return text


async def _tip(bot_data, plex_username, media, season, episode) -> str:
    client = bot_data.get("tautulli")
    if client is None or not (plex_username or "").strip():
        return ""
    rating_key = await bot_data["seerr"].get_media_rating_key(
        media.get("type"), media.get("tmdb_id"))
    if not rating_key:
        return ""
    play = await playback.last_play(
        client, plex_username=plex_username, email=None,
        rating_key=rating_key, media_type=media.get("type"),
        season=season, episode=episode)
    return tip_text(*play) if play else ""


async def transcode_tip(bot_data, *, plex_username: Optional[str], media: dict,
                        season: Optional[int], episode: Optional[int]) -> str:
    """The tip for the Reporter's last play of `media` (one episode or a
    movie), or "" when there is none or it cannot be worked out. Never raises;
    the whole lookup, the rating key read included, ends after
    PLAYBACK_TIMEOUT_S."""
    try:
        return await asyncio.wait_for(
            _tip(bot_data, plex_username, media, season, episode),
            playback.PLAYBACK_TIMEOUT_S)
    except asyncio.TimeoutError:
        logger.debug("transcode tip lookup timed out")
    except Exception:
        logger.debug("transcode tip lookup failed", exc_info=True)
    return ""
