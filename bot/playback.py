"""How a Reporter last played a Ticket's title, from Tautulli.

The lines are Admin-only: callers add them to the Admin's new-Ticket DM and
the Admin's Ticket card, never to a Reporter's view. The last play itself
(last_play) also feeds the Reporter's transcode tip (bot/transcode_tip.py),
which shows the Reporter a short tip, never these lines. Every failure (no Tautulli,
no Plex ratingKey, an unmapped Reporter, no matching play, a Tautulli error)
returns no lines, so the message simply omits them.
"""
from __future__ import annotations

import datetime
import asyncio
import html
import logging
from datetime import tzinfo
from typing import Optional

from bot.history_user import history_user
from bot.shared import whole_specials, zone_of
from tautulli import find_user_by_plex_username, find_user_for_share

logger = logging.getLogger("usher." + __name__)

# History rows fetched when the match is made here (episodes), newest first.
_HISTORY_ROWS = 200

# Tautulli's transcode_decision values, as lowercase words. Now playing shows
# them as they are; the Ticket lines capitalize the first letter.
DECISIONS = {"direct play": "direct play", "copy": "direct stream",
             "transcode": "transcode"}


def _int(v) -> Optional[int]:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _pick_row(rows: list, media_type: str, season: Optional[int],
              episode: Optional[int], *,
              specials: bool = False) -> Optional[dict]:
    """The newest history row for the Ticket's scope. A movie or a Ticket
    on the whole show takes the newest row; a season-only Ticket the newest
    row of that season (the whole Specials, with `specials`, season 0); an
    episode Ticket only that season and episode."""
    # Seerr sends 0 for "not set". Season 0 with an episode number is
    # Specials; season 0 with no episode is a whole-show Ticket unless
    # `specials` says it is the whole Specials.
    episode = episode or None
    if episode is None and not specials:
        season = season or None
    for r in rows:  # Tautulli returns newest first
        if media_type == "tv":
            if season is not None and _int(r.get("parent_media_index")) != season:
                continue
            if episode is not None and _int(r.get("media_index")) != episode:
                continue
        if r.get("row_id") is None:
            continue
        return r
    return None


def play_time(row: dict) -> Optional[int]:
    """When the play began (Tautulli's history `date`, epoch seconds), or
    None when the row has none."""
    return _int(row.get("date")) or None


def _format(row: dict, stream: dict,
            zone: Optional[tzinfo] = None) -> list[str]:
    def get(key):
        v = stream.get(key)
        return v if v not in (None, "") else row.get(key)

    decision = str(get("transcode_decision") or "").strip().lower()
    decision = DECISIONS.get(decision, decision).capitalize()
    parts = []
    player = str(get("player") or "").strip()
    platform = str(get("platform") or "").strip()
    if player:
        parts.append(f"<b>Player:</b> {html.escape(player)}")
    if platform:
        parts.append(f"<b>Platform:</b> {html.escape(platform)}")
    if decision:
        parts.append(f"<b>Playback:</b> {html.escape(decision)}")
    video = str(get("video_codec") or "").strip()
    audio = str(get("audio_codec") or "").strip()
    codecs = ", ".join(c for c in (
        f"video {video}" if video else "", f"audio {audio}" if audio else "") if c)
    if codecs:
        parts.append(f"<b>Codecs:</b> {html.escape(codecs)}")
    when = play_time(row)
    if when:
        try:
            parts.append("<b>Played:</b> " + datetime.datetime.fromtimestamp(
                when, zone).strftime("%Y-%m-%d"))
        except (OverflowError, OSError, ValueError):
            pass
    return parts


async def last_play(bot_data, *, link, rating_key, media_type, season,
                    episode, plex_username=None, email=None,
                    specials: bool = False
                    ) -> Optional[tuple[dict, dict]]:
    """The Reporter's most recent play of a title as (history row, stream
    data), or None when the Reporter has no Tautulli user or no matching play.
    Tautulli errors are raised. The Admin's playback lines and the Reporter's
    transcode tip both use this history query and row pick. A Linked
    Reporter's `link` alone picks the user (history_user); plex_username and
    email are for a Reporter with no Link."""
    client = bot_data["tautulli"]
    if link is not None:
        user = await history_user(bot_data, client, link)
    else:
        user = await find_user_by_plex_username(client, plex_username)
        user = user or await find_user_for_share(client, email, plex_username)
    if not user or user.get("user_id") is None:
        return None
    key = ("rating_key" if media_type == "movie"
           else "grandparent_rating_key")
    rows = await client.get_history(
        user_id=user["user_id"], order_column="date", order_dir="desc",
        length=1 if media_type == "movie" else _HISTORY_ROWS,
        **{key: rating_key})
    row = _pick_row(rows, media_type, season, episode, specials=specials)
    if row is None:
        return None
    stream = await client.get_stream_data(row["row_id"])
    return row, stream if isinstance(stream, dict) else {}


async def _playback_lines(bot_data, issue) -> list[str]:
    """HTML lines describing the Reporter's last play of the Ticket's
    title, or [] when anything is missing or fails. `issue` is a Seerr
    IssueListItem fetched with the Admin key."""
    rating_key = getattr(issue, "rating_key", None)
    if bot_data.get("tautulli") is None or not rating_key:
        return []
    try:
        seerr_id = getattr(issue, "created_by_id", None)
        link = (await bot_data["store"].find_by_seerr_id(seerr_id)
                if seerr_id else None)
        play = await last_play(
            bot_data, link=link,
            plex_username=getattr(issue, "created_by_plex_username", None),
            email=getattr(issue, "created_by_email", None),
            rating_key=rating_key, media_type=getattr(issue, "media_type", ""),
            season=getattr(issue, "problem_season", None),
            episode=getattr(issue, "problem_episode", None),
            specials=await whole_specials(bot_data.get("store"), issue) is True)
        return _format(*play, zone_of(bot_data)) if play else []
    except Exception:
        logger.debug("Tautulli playback lookup failed", exc_info=True)
        return []


# Upper bound on the Tautulli lookups, so a slow Tautulli cannot hold back the
# Admin's new-Ticket DM or Ticket card.
PLAYBACK_TIMEOUT_S = 8.0


async def playback_lines(bot_data, issue) -> list[str]:
    """`_playback_lines` with a time limit; [] on timeout."""
    try:
        return await asyncio.wait_for(_playback_lines(bot_data, issue),
                                      PLAYBACK_TIMEOUT_S)
    except asyncio.TimeoutError:
        logger.debug("Tautulli playback lookup timed out")
        return []
