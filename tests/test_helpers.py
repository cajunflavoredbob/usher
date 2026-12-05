"""Tests for pure helpers in bot.shared / bot.ticket_flow: format_age, _derive_parent_name."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from bot.ticket_flow import _derive_parent_name
from bot.shared import format_age as format_age


def _iso(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) - delta).isoformat().replace("+00:00", "Z")


def test_format_age_just_now():
    assert format_age(_iso(timedelta(seconds=5))) == "just now"


def test_format_age_minutes():
    assert format_age(_iso(timedelta(minutes=5))) == "5m ago"


def test_format_age_hours():
    assert format_age(_iso(timedelta(hours=3))) == "3h ago"


def test_format_age_days():
    assert format_age(_iso(timedelta(days=2))) == "2d ago"


def test_format_age_old_returns_date():
    out = format_age(_iso(timedelta(days=14)))
    # Looks like YYYY-MM-DD.
    assert len(out) == 10 and out[4] == "-" and out[7] == "-"


def test_format_age_invalid_returns_qmark():
    assert format_age("not-a-date") == "?"


def test_format_age_warns_once_per_prefix(caplog):
    """Regression for an unparseable timestamp should log
    WARN once per distinct 20-char prefix so a Seerr format change doesn't
    pass silently, but repeat hits don't spam the log."""
    # Clear the module-level seen set so this test is order-independent.
    from bot.shared import _FORMAT_AGE_WARNED
    _FORMAT_AGE_WARNED.clear()
    caplog.set_level("WARNING", logger="usher")
    # First two calls share the same prefix -> one WARN.
    format_age("garbage-1234567890")
    format_age("garbage-1234567890")
    warnings = [r for r in caplog.records if r.levelname == "WARNING"
                and "format_age" in r.getMessage()]
    assert len(warnings) == 1
    # A different prefix -> another WARN.
    format_age("totally-different-prefix")
    warnings = [r for r in caplog.records if r.levelname == "WARNING"
                and "format_age" in r.getMessage()]
    assert len(warnings) == 2


# --- _derive_parent_name ---


@pytest.mark.parametrize("query,expected", [
    ("Demon Slayer - Infinity Castle", "Demon Slayer"),
    ("Demon Slayer — Infinity Castle", "Demon Slayer"),
    ("Avatar | The Last Airbender", "Avatar"),
    ("Star Wars: A New Hope", "Star Wars"),
])
def test_derive_parent_name_extracts(query, expected):
    assert _derive_parent_name(query) == expected


@pytest.mark.parametrize("query", [
    "Inception",                   # no separator
    "A - B",                       # parent too short
])
def test_derive_parent_name_returns_none(query):
    assert _derive_parent_name(query) is None


def test_bot_command_menu_covers_registered_commands():
    """The startup-registered menu must list every user-facing command the
    app registers (menu drift shipped 0.15.0 with /request invisible).
    Typed-only commands that left the menu under ADR 0009 (link and unlink,
    which /account replaces; requests and trending, which /request replaces; subscriptions and
    follows, which /account replaces; issue, which /tickets replaces; mystats, which the Trending list button replaces; invite, uninvite and status,
    which /admin replaces) are excluded."""
    import re
    from bot.app import _BOT_COMMANDS, _ADMIN_BOT_COMMANDS
    src = open("bot/app.py", encoding="utf-8").read()
    registered = set(re.findall(r'CommandHandler\("([a-z]+)"', src))
    registered |= {"request"}  # conversation entry lives in request_flow
    menu = {c for c, _ in _ADMIN_BOT_COMMANDS}
    # cancel is deliberately unlisted (contextual); start aliases help.
    missing = registered - menu - {"cancel", "start", "link", "unlink",
                                      "requests", "trending", "subscriptions", "follows",
                                      "issue", "uninvite", "status", "mystats"}
    assert not missing, f"commands missing from the Telegram menu: {missing}"
