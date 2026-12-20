"""Users see one word, Subscribe (ADR 0010).

Text a regular User can see says Subscribe, Unsubscribe and Subscriptions,
never Follow, Unfollow, follows or following. Same source scan as the
service-name guard: every string literal in bot/*.py, radarr.py, sonarr.py
and fix_result.py (text only the Admin sees included), docstrings and logger
arguments skipped. The web admin panel is not scanned. A string that uses the
word in another sense ("follow the prompt") is listed in OTHER_SENSE with the
reason. A second scan covers the real CHANGELOG.md `### For users` bullets
(the `## [Unreleased]` section included), which the What's new message sends
to Users.
"""
import re

from tests.test_no_service_names import ROOT, SCANNED, _strings

# The old word as a word, with its endings. "follow-up" and "follow up" are a
# different word (a Ticket's follow-up), so a hyphen or a space plus "up"
# right after it is let through.
FOLLOW_WORD = re.compile(r"\b(un)?follow(s|ed|ing|ers?)?\b(?![- ]up)",
                         re.IGNORECASE)

# (file, exact string literal) -> why it is not about Follows.
OTHER_SENSE: dict[tuple[str, str], str] = {
    ("bot/subtitle_fix.py",
     "⚠️ This fix can't be followed. No completion message will come, so "
     "check the subtitles later and ask the Admin if they don't turn up."):
        "a Fix that cannot be tracked to its end, nothing to do with Follows",
    ("bot/subtitle_fix.py",
     "⚠️ This fix can't be followed. No completion message will come, so "
     "check the subtitles later."):
        "a Fix that cannot be tracked to its end, nothing to do with Follows",
    ("bot/app.py", "follows"):
        "the typed /follows command name, which #130 asks to open the merged "
        "Subscriptions list; no help text or button shows it",
}


def _offenders():
    found = []
    for path in SCANNED:
        rel = path.relative_to(ROOT).as_posix()
        for line, text in _strings(path):
            if FOLLOW_WORD.search(text) and (rel, text) not in OTHER_SENSE:
                found.append(f"{rel}:{line}: {text!r}")
    return found


def test_no_user_facing_string_says_follow():
    offenders = _offenders()
    assert not offenders, (
        "These strings say Follow where Users read Subscribe. Reword them, "
        "or add them to OTHER_SENSE with why they mean something else:\n"
        + "\n".join(offenders))


def test_every_other_sense_entry_still_exists():
    present = set()
    for path in SCANNED:
        rel = path.relative_to(ROOT).as_posix()
        present.update((rel, text) for _, text in _strings(path))
    stale = sorted(key for key in OTHER_SENSE if key not in present)
    assert not stale, f"OTHER_SENSE lists strings no longer in the code: {stale}"


def test_the_guard_catches_the_old_wording():
    for text in ("➕ Follow", "🔕 Unfollow", "Automatic follows",
                 "You aren't following any shows", "Shows you follow",
                 "started following it"):
        assert FOLLOW_WORD.search(text), text
    for text in ("Subscribe", "Unsubscribe", "Automatic subscriptions",
                 "ticket follow-up", "Follow-up delay"):
        assert not FOLLOW_WORD.search(text), text


def test_no_for_users_bullet_in_the_real_changelog_says_follow():
    from tests.test_no_service_names import for_users_bullets
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    bad = [f"{rel}: {b}" for rel, b in for_users_bullets(text)
           if FOLLOW_WORD.search(b)]
    assert not bad, bad


def test_the_user_notes_follow_scan_reads_the_unreleased_section_too():
    from tests.test_no_service_names import for_users_bullets
    log = ("## [Unreleased]\n\n### For users\n\n- Unfollow a show.\n")
    assert [b for _, b in for_users_bullets(log)
            if FOLLOW_WORD.search(b)] == ["Unfollow a show."]
