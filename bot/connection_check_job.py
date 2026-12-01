"""The daily connection check.

Once a day, shortly after startup first, Usher runs the Test for every
connection that is set up, with the saved URL and key, and remembers each
result as from the daily check (the overview says so). It sends no message:
the service alarms already cover service health. A connection with no URL or
no key is skipped. One pass runs at a time, and each Test stops at its own
deadline (webui.PING_DEADLINE_S, with TEST_TIMEOUT_S as a backstop) so one
slow service cannot stall the rest."""
from __future__ import annotations

import asyncio
import logging

import conn_status
import webui
from settings import SettingsStore
from telegram.ext import ContextTypes

logger = logging.getLogger("usher")

CONNECTION_CHECK_INTERVAL_S = 24 * 60 * 60
CONNECTION_CHECK_FIRST_DELAY_S = 120
# Only a backstop: a Test stops itself at webui.PING_DEADLINE_S and says the
# service did not answer, so this fires only if a Test hangs past that.
TEST_TIMEOUT_S = webui.PING_DEADLINE_S + 10.0

# One pass at a time (a process holds one settings store).
_busy = False


async def _test_one(key: str, url: str, secret: str) -> tuple[bool, str]:
    try:
        return await asyncio.wait_for(
            webui._ping_connection(key, url, secret), TEST_TIMEOUT_S)
    except asyncio.TimeoutError:
        return False, "Timed out."
    except Exception as exc:
        logger.warning("Daily check of %s failed: %s", key, type(exc).__name__)
        return False, f"Failed ({type(exc).__name__})."


async def run_pass(store: SettingsStore) -> bool:
    """Test every set-up connection once. Returns False, doing nothing, when
    a pass is already running."""
    global _busy
    if _busy:
        return False
    _busy = True
    try:
        for key in conn_status.CONNECTIONS:
            url, secret = webui._connection_pair(store.settings, key)
            if not (url or "").strip() or not secret:
                continue
            ok, detail = await _test_one(key, url, secret)
            try:
                await webui._record_test(store, key, url, secret, ok, detail,
                                         source="daily")
            except Exception as exc:
                # A failed write must not stop the other connections' tests.
                logger.exception("Daily check could not save %s", key,
                                 exc_info=exc)
        return True
    finally:
        _busy = False


async def connection_check_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    store: SettingsStore = ctx.application.bot_data["settings_store"]
    try:
        await run_pass(store)
    except Exception as exc:
        logger.exception("Daily connection check failed (will retry tomorrow)",
                         exc_info=exc)
