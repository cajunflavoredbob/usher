"""One save for the Admin's cards that change a setting: set it in the live
settings the panel edits, save at once, and undo it in memory with a toast
when the save fails or a restore froze saves."""
from __future__ import annotations

import logging

def mark(on: bool) -> str:
    """The check or empty box in front of a switch's label."""
    return "✅" if on else "⬜"


NOT_SAVED = "Usher is restarting; your change was not saved."
SAVE_FAILED = "Couldn't save that. Try again."

logger = logging.getLogger("usher")


def refresh_autofix(bot_data: dict) -> None:
    """Copy the live Auto-fix list and Allow all users into the values the
    offer, the run-time re-check and /help read. An empty list
    leaves the Admin's ID in `bot_data["allowlist"]`, which has no effect
    because the Admin has no Auto-fix."""
    s = bot_data["settings_store"].settings
    bot_data["allowlist"] = (set(s.allowed_autofix_telegram_ids)
                             or {bot_data["admin_id"]})
    bot_data["autofix_allow_all"] = s.autofix_allow_all


async def save_setting(q, store, key: str, value, card: str,
                       *, bot_data: dict) -> bool:
    """Set `key` to `value` and save. Returns True when saved, and then
    refreshes the Auto-fix values in `bot_data`. When not
    saved, the value is put back and the Admin gets a toast on `q`; the
    put-back happens only while the value is still the one this tap set, so a
    tap that changed it meanwhile keeps its change."""
    cfg = store.settings
    old = getattr(cfg, key)
    setattr(cfg, key, value)
    try:
        saved = await store.save_async()
    except Exception:
        logger.exception("%s: saving the settings failed", card)
        saved = None
    if saved:
        refresh_autofix(bot_data)
        return True
    if getattr(cfg, key) == value:
        setattr(cfg, key, old)
    await q.answer(NOT_SAVED if saved is False else SAVE_FAILED,
                   show_alert=True)
    return False
