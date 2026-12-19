"""What's new after an update, Admin side: at startup the Admin gets one DM
listing the headlines of every release since the version they last heard
about. The version the Admin was told about is kept in two marks in the
store's poller_marks table. When a DM is due, the Admin mark is written only
after the DM went out, so a blocked Admin, a Telegram error or a missing
CHANGELOG.md leaves it as it was and the next start tries again. A new install
and a downgrade set it without a DM. Nothing here may stop startup."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from bot.release_notes import (CHANGELOG_PATH, admin_text, parse_changelog,
                               parse_version, previous_release)

logger = logging.getLogger("usher")

ADMIN_MARK = "whats_new_admin"
# The version Users were last sent up to (or skipped up to). Set here only on
# a new install and on a downgrade.
USERS_MARK = "whats_new_users"


async def _set_both_marks(store, current: str) -> None:
    """USERS_MARK first: if the second write fails, the Admin mark is still
    missing or old, so the next start sets both again (a new install: if still
    no linked user)."""
    await store.set_poller_mark(USERS_MARK, current)
    await store.set_poller_mark(ADMIN_MARK, current)


async def announce_whats_new(app, current: str,
                             changelog_path: Optional[Path] = None) -> None:
    """Run the startup rule for version `current`. Never raises."""
    try:
        await _announce(app, current, changelog_path or CHANGELOG_PATH)
    except Exception as exc:
        logger.warning("What's new check failed: %s", exc, exc_info=exc)


async def _announce(app, current: str, path: Path) -> None:
    cur = parse_version(current)
    if cur is None:
        logger.warning("What's new skipped: version %r is not x.y.z", current)
        return
    store = app.bot_data["store"]
    mark = await store.get_poller_mark(ADMIN_MARK)
    prev = parse_version(mark) if mark is not None else None
    if mark is not None and prev is None:
        logger.warning("What's new: stored version %r is unreadable; "
                       "treating it as no mark", mark)

    after: Optional[str]
    if prev is None:
        if not await store.list_linked_ids():
            # A new install: nothing to announce.
            await _set_both_marks(store, current)
            return
        after = None  # an upgrade from before this feature: current only
    elif prev == cur:
        return
    elif prev > cur:
        # A downgrade announces nothing.
        await _set_both_marks(store, current)
        return
    else:
        after = mark

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        logger.warning("What's new skipped: CHANGELOG.md is missing or "
                       "unreadable (%s)", exc)
        return
    releases = parse_changelog(text)
    if not any(r.version == current for r in releases):
        logger.warning("What's new skipped: CHANGELOG.md has no section "
                       "for %s", current)
        return
    if after is None:
        after = previous_release(releases, current)

    await app.bot.send_message(
        chat_id=app.bot_data["admin_id"],
        text=admin_text(releases, after, current),
        parse_mode="HTML")
    await store.set_poller_mark(ADMIN_MARK, current)
