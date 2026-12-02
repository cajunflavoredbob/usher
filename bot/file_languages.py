"""File languages on Tickets and the language check on a finished Fix.

Two users of the same reads (Radarr or Sonarr for the file's media info, the
subtitle service for its separate subtitles):

- `ticket_languages_line` is the Admin's one-line "Audio: eng, jpn.
  Subtitles: eng (separate), spa (built in)" on the Ticket card and the
  new-Ticket DM. It runs next to the Tautulli playback lines under the same
  time limit. Every Radarr, Sonarr or Seerr failure (a service not set up,
  slow, failing, a title or file it cannot find, a Ticket on a whole season)
  gives no line; a subtitle-service failure only drops the separate
  subtitles.
- `language_gap` is what the Fix poller asks once a replacement has landed on
  an Audio or Subtitles Ticket: why the new file still lacks the wanted
  language, or "" when it has it or when that cannot be told. A wanted
  language Usher does not know, an unknown original language, or an unknown
  audio token is never a gap. An unreadable service is never a gap. A
  Subtitles gap is never
  enough to blocklist (see autofix_poll), because the subtitle service may
  not have fetched yet.

Every call is time-limited: the Radarr and Sonarr calls by `_other`, the
subtitle service's read by LOOKUP_S (it is optional on the card and is left
out of the line when it is slow). Text a Reporter sees (the gap) never names
a service."""
from __future__ import annotations

import asyncio
import html
import logging
from typing import Optional

from media_languages import (audio_lacks_original, is_known, language_name,
                             line, normalise)

from bot.playback import PLAYBACK_TIMEOUT_S
from bot.shared import ISSUE_TYPE_AUDIO, ISSUE_TYPE_SUBTITLES
from bot.subtitle_fetch import _other
from bot.subtitle_fix import SubtitleTarget, read_subtitles, resolve_target

logger = logging.getLogger("usher." + __name__)

# The subtitle service's read, on the card and after a Fix: short, because the
# answer is only a hint.
LOOKUP_S = 3.0
# The whole check after a Fix. The poller handles one Fix at a time, so this
# is the most one check can hold up the others.
GAP_TIMEOUT_S = 15.0


async def _file_languages(bot_data: dict, target, *, original: bool):
    """The file's FileLanguages through Radarr or Sonarr (time-limited);
    raises when the app is missing or fails."""
    if target.item_kind == "movie":
        return await _other(bot_data["radarr"].read_languages(target.item_id))
    return await _other(bot_data["sonarr"].read_languages(
        target.item_id, with_original=original))


async def _separate_and_all(bazarr, target) -> Optional[tuple[list[str], list[str]]]:
    """([separate languages], [every language]) the subtitle service lists for
    the title's file, non-forced ones only, each language once; None when it
    cannot be read in LOOKUP_S or does not know the title."""
    try:
        row = await asyncio.wait_for(
            read_subtitles(bazarr, target.item_kind, target.item_id),
            LOOKUP_S)
    except Exception:
        logger.debug("File languages: the subtitle read failed", exc_info=True)
        return None
    if row is None:
        return None
    separate: list[str] = []
    every: list[str] = []
    for sub in row.subtitles:
        if sub.forced:
            continue
        code = normalise(sub.code2)
        if code not in every:
            every.append(code)
        if sub.path and code not in separate:
            separate.append(code)
    return separate, every


async def _ticket_languages_line(bot_data: dict, issue) -> list[str]:
    media_type = getattr(issue, "media_type", "")
    tmdb_id = getattr(issue, "tmdb_id", None)
    season = getattr(issue, "problem_season", None)
    episode = getattr(issue, "problem_episode", None)
    if not tmdb_id or media_type not in ("movie", "tv"):
        return []
    media: dict = {"type": media_type, "tmdb_id": tmdb_id}
    if media_type == "tv":
        # A Ticket on a season or a whole show has no single file to read.
        if not episode or season is None:
            return []
        seerr = bot_data.get("seerr")
        if seerr is None:
            return []
        _seasons, media["tvdb_id"] = await _other(seerr.get_tv_seasons(tmdb_id))
    target = await resolve_target(bot_data, media, season, episode)
    languages = await _file_languages(bot_data, target, original=False)
    separate: Optional[list[str]] = None
    bazarr = bot_data.get("bazarr")
    if bazarr is not None:
        read = await _separate_and_all(bazarr, target)
        separate = read[0] if read else None
    text = line(languages.audio, languages.built_in_subtitles, separate)
    return [html.escape(text)] if text else []


async def ticket_languages_line(bot_data: dict, issue) -> list[str]:
    """[the Admin's languages line] for the Ticket `issue` (a Seerr
    IssueListItem read with the Admin key), or [] when anything is missing,
    fails or runs past PLAYBACK_TIMEOUT_S. Every Radarr, Sonarr or Seerr
    failure gives no line; a subtitle-service failure only drops the separate
    subtitles."""
    try:
        return await asyncio.wait_for(_ticket_languages_line(bot_data, issue),
                                      PLAYBACK_TIMEOUT_S)
    except Exception:
        logger.debug("File languages line failed", exc_info=True)
        return []


def _names(codes: list[str]) -> str:
    return " or ".join(language_name(c) for c in codes)


async def _audio_gap(bot_data: dict, fix) -> str:
    target = _target_of(fix)
    if target is None:
        return ""
    languages = await _file_languages(bot_data, target, original=True)
    missing = audio_lacks_original(languages)
    return f"no {language_name(missing)} audio" if missing else ""


async def _subtitle_gap(bot_data: dict, fix, wanted: list[str]) -> str:
    bazarr = bot_data.get("bazarr")
    target = _target_of(fix)
    codes = [normalise(w) for w in wanted]
    if bazarr is None or target is None or not codes:
        return ""
    if any(not is_known(c) for c in codes):
        return ""
    languages = await _file_languages(bot_data, target, original=False)
    if any(c in languages.built_in_subtitles for c in codes):
        return ""
    read = await _separate_and_all(bazarr, target)
    if read is None or any(c in read[1] for c in codes):
        return ""
    return f"no {_names(codes)} subtitles"


def _target_of(fix):
    """The SubtitleTarget a pending Fix's file is read through; None when the
    row has no movie or episode id."""
    if fix.media_type == "movie" and fix.radarr_movie_id:
        return SubtitleTarget("movie", fix.radarr_movie_id)
    if fix.media_type == "tv" and fix.sonarr_episode_id:
        return SubtitleTarget("episode", fix.sonarr_episode_id,
                              fix.sonarr_series_id)
    return None


async def language_gap(bot_data: dict, fix, wanted_subtitles: list[str]) -> str:
    """Why the replacement a finished Fix brought back still lacks the wanted
    language, as a phrase such as "no English audio" or "no Spanish
    subtitles"; "" when it has the language, when the Ticket is not an Audio
    or Subtitles Ticket, or when that cannot be told (a service missing,
    failing or slow, a wanted or original language Usher does not know, an
    unknown audio token). Never raises.

    - An Audio Ticket (fix.issue_type): the title's original language, from
      Radarr or Sonarr, against the file's audio.
    - A Subtitles Ticket: none of `wanted_subtitles` (the Reporter's Subtitle
      languages) among the file's built-in subtitles or the non-forced
      subtitles the subtitle service lists."""
    try:
        if fix.issue_type == ISSUE_TYPE_AUDIO:
            return await asyncio.wait_for(_audio_gap(bot_data, fix),
                                          GAP_TIMEOUT_S)
        if fix.issue_type == ISSUE_TYPE_SUBTITLES:
            return await asyncio.wait_for(
                _subtitle_gap(bot_data, fix, wanted_subtitles), GAP_TIMEOUT_S)
    except Exception:
        logger.info("Language check after Fix %s could not be made",
                    getattr(fix, "id", "?"), exc_info=True)
    return ""
