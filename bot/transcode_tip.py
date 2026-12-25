"""A tip for a Reporter whose last play of the title was converted on the way
to their screen, shown before the Auto-fix offer (or the Subtitle fix choice).

The play comes from the same history query and row pick as the Admin's
playback lines (bot/playback.py last_play), read under the same time limit.
The tip reads the Reporter's own history (their Link, bot/history_user.py),
with the title's Plex rating key. A play from before the newest Auto-fix,
Redownload or Mark failed in the last 30 days (by anyone) on that movie or
episode gives no tip. Any failure (no Tautulli, no Link, no rating key, no safe
history match, no play found, an error, a timeout) gives no tip, so the offer
is shown as it is without one.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

from bot import playback

logger = logging.getLogger("usher." + __name__)

# Tautulli's per-part decision key -> (the part's name in the tip, the
# decisions that mean the part was converted). A subtitle burned into the
# picture counts as converted.
_PARTS = {"video_decision": ("video", ("transcode",)),
          "audio_decision": ("audio", ("transcode",)),
          "subtitle_decision": ("subtitles", ("transcode", "burn"))}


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
    parts = [name for k, (name, values) in _PARTS.items()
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


async def _tip(bot_data, link, media, season, episode,
               fix_age_seconds) -> str:
    if bot_data.get("tautulli") is None or link is None or not (
            link.plex_account_id is not None or link.plex_token
            or (link.plex_username or "").strip()):
        return ""
    rating_key = await bot_data["seerr"].get_media_rating_key(
        media.get("type"), media.get("tmdb_id"))
    if not rating_key:
        return ""
    play = await playback.last_play(
        bot_data, link=link, rating_key=rating_key, media_type=media.get("type"),
        season=season, episode=episode)
    if not play:
        return ""
    if fix_age_seconds is not None:
        # A play from before the newest Fix that replaced the video, in the
        # last 30 days, gives no tip. A play with no readable date can't be
        # placed after the Fix either.
        played = playback.play_time(play[0])
        if played is None or played < time.time() - fix_age_seconds:
            return ""
    return tip_text(*play)


async def transcode_tip(bot_data, *, link, media: dict,
                        season: Optional[int], episode: Optional[int],
                        fix_age_seconds: Optional[int] = None) -> str:
    """The tip for the Reporter's last play of `media` (one episode or a
    movie), or "" when there is none or it cannot be worked out. When the
    newest Auto-fix, Redownload or Mark failed in the last 30 days (by
    anyone) on that movie or episode ran `fix_age_seconds` ago, a play from
    before it gives no tip. Never raises; the whole lookup, the rating key
    read included, ends after PLAYBACK_TIMEOUT_S."""
    try:
        return await asyncio.wait_for(
            _tip(bot_data, link, media, season, episode,
                 fix_age_seconds),
            playback.PLAYBACK_TIMEOUT_S)
    except asyncio.TimeoutError:
        logger.debug("transcode tip lookup timed out")
    except Exception:
        logger.debug("transcode tip lookup failed", exc_info=True)
    return ""
