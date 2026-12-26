"""Release notes: CHANGELOG.md text in, the Admin's What's new text out."""
from __future__ import annotations

import html
import re
from pathlib import Path

import pytest

from _version import __version__
from bot.release_notes import (CHANGELOG_PATH, HEADLINE_SECTIONS, LEFT_OUT,
                               MAX_USER_NOTES, TELEGRAM_LIMIT, USERS_SECTION,
                               USER_NOTE_MAX,
                               USER_TEXT_LIMIT, admin_dm, admin_text,
                               latest_user_notes, parse_changelog, parse_version,
                               previous_release, user_text)

SAMPLE = """# Changelog

## [Unreleased]

### Added

- **Not released yet**: body.

## [0.3.0] - 2026-03-03

### Added

- **Big thing**: it does a lot. Long body with `code`.
- A bullet with no bold headline at all.

### Fixed

- **A bug**: gone now.

### For users

- You can now do the big thing from /account.
  A second line of the same note.

## [0.2.0] - 2026-02-02

### Changed

- **Tweaked wording**: it reads better.

### Notes

- **Not listed**: other sections are not headlines.

## [0.1.0] - 2026-01-01

### Added

- **First cut**
"""


def _utf16(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _plain(text: str) -> str:
    """What Telegram counts: tags gone, entities decoded."""
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def _release(version: str, n: int = 1, headline: str = "Change") -> str:
    bullets = "\n".join(f"- **{headline} {version} {i}**: body" for i in range(n))
    return f"## [{version}] - 2026-01-01\n\n### Added\n\n{bullets}\n"


def _log(*sections: str) -> str:
    return "# Changelog\n\n" + "\n".join(sections)


def _assert_well_formed(text: str) -> None:
    # every & starts a whole entity, and the only tags are balanced <b>
    assert not re.search(r"&(?!(amp|lt|gt|quot|#x27);)", text)
    assert "<" not in re.sub(r"</?b>", "", text)
    assert text.count("<b>") == text.count("</b>")


# --- parsing -----------------------------------------------------------------

def test_a_release_gives_its_headlines_by_group_without_bodies():
    rel = {r.version: r for r in parse_changelog(SAMPLE)}["0.3.0"]
    assert rel.date == "2026-03-03"
    assert rel.headlines["Added"] == ("Big thing",)
    assert rel.headlines["Changed"] == ()
    assert rel.headlines["Fixed"] == ("A bug",)


def test_a_bullet_with_no_bold_headline_is_skipped_not_fatal():
    rel = {r.version: r for r in parse_changelog(SAMPLE)}["0.3.0"]
    assert "A bullet" not in " ".join(rel.headlines["Added"])
    assert len(rel.headlines["Added"]) == 1


def test_other_subsections_are_not_headlines():
    rel = {r.version: r for r in parse_changelog(SAMPLE)}["0.2.0"]
    assert rel.headlines["Changed"] == ("Tweaked wording",)
    assert rel.headlines["Added"] == () and rel.headlines["Fixed"] == ()


def test_unreleased_is_not_a_release():
    assert [r.version for r in parse_changelog(SAMPLE)] == [
        "0.3.0", "0.2.0", "0.1.0"]


def test_a_colon_inside_the_bold_is_not_part_of_the_headline():
    text = "## [1.0.0] - 2026-01-01\n\n### Added\n\n- **Thing:** body\n"
    assert parse_changelog(text)[0].headlines["Added"] == ("Thing",)


def test_for_users_bullets_are_read_with_their_continuation_lines():
    rel = {r.version: r for r in parse_changelog(SAMPLE)}["0.3.0"]
    assert rel.for_users == (
        "You can now do the big thing from /account. "
        "A second line of the same note.",)


def test_a_nested_bullet_ends_the_collecting_but_keeps_the_parents_own_text():
    text = ("## [1.0.0] - 2026-01-01\n\n### For users\n\n"
            "- Parent text\n  wrapped parent\n  - nested\n    nested rest\n"
            "\n### Added\n\n- **Head**: body\n  - **Nested**: x\n    more\n")
    rel = parse_changelog(text)[0]
    assert rel.for_users == ("Parent text wrapped parent",)
    assert rel.headlines["Added"] == ("Head",)


def test_versions_compare_as_numbers_not_text():
    assert parse_version("0.9.0") < parse_version("0.10.0")
    assert parse_version("1.0.0") > parse_version("0.99.99")


def test_an_unparseable_version_is_none():
    for bad in ("", "abc", "1.x", "v1.2.3", "1.2.3-rc1", None):
        assert parse_version(bad) is None


def test_previous_release_is_the_one_just_below_the_current():
    rels = parse_changelog(SAMPLE)
    assert previous_release(rels, "0.3.0") == "0.2.0"
    assert previous_release(rels, "0.1.0") is None
    assert previous_release(rels, "0.2.5") == "0.2.0"


def test_the_real_changelog_parses_every_release():
    text = Path(CHANGELOG_PATH).read_text(encoding="utf-8")
    heads = re.findall(r"^## \[(\d+\.\d+\.\d+)\]", text, re.M)
    rels = parse_changelog(text)
    assert [r.version for r in rels] == heads
    assert len(heads) > 50
    assert all(r.date for r in rels)
    assert all(parse_version(r.version) for r in rels)
    assert any(any(r.headlines.values()) for r in rels)


# From 0.20.1 on, every Added, Changed, Deprecated, Removed, Fixed, Security
# and Migration bullet has a bold headline; 0.20.0 and older have some without.
_ALL_BOLD_SINCE = "0.20.1"


def test_every_bullet_in_the_real_changelog_since_0_20_1_gives_a_headline():
    text = Path(CHANGELOG_PATH).read_text(encoding="utf-8")
    # counted line by line, not through the parser
    counts: dict[str, int] = {}
    version, group = None, None
    for line in text.splitlines():
        m = re.match(r"^## \[(\d+\.\d+\.\d+)\]", line)
        if m:
            version, group = m.group(1), None
        elif line.startswith("## "):
            version, group = None, None
        elif line.startswith("### "):
            group = line[4:].strip().lower()
        elif line.startswith("- ") and version and group in (
                "added", "changed", "deprecated", "removed", "fixed",
                "security", "migration"):
            counts[version] = counts.get(version, 0) + 1
    rels = {r.version: r for r in parse_changelog(text)}
    since = parse_version(_ALL_BOLD_SINCE)
    checked = [v for v in rels if parse_version(v) >= since]
    assert len(checked) >= 9
    for v in checked:
        r = rels[v]
        assert sum(map(len, r.headlines.values())) == counts.get(v, 0), v


# --- the Admin text ----------------------------------------------------------

def test_one_release_has_the_heading_and_grouped_headlines():
    rels = parse_changelog(SAMPLE)
    out = admin_text(rels, "0.2.0", "0.3.0")
    assert out.splitlines()[0] == "🆕 What's new in Usher 0.3.0"
    assert out.index("Added") < out.index("Big thing")
    assert out.index("Big thing") < out.index("Fixed") < out.index("A bug")
    assert "Tweaked wording" not in out
    assert "body" not in out
    assert "from" not in out.splitlines()[0]


def test_several_releases_name_where_the_admin_came_from_newest_first():
    rels = parse_changelog(SAMPLE)
    out = admin_text(rels, "0.1.0", "0.3.0")
    assert out.splitlines()[0] == "🆕 What's new in Usher 0.3.0 (from 0.1.0)"
    assert out.index("Big thing") < out.index("Tweaked wording")
    assert "First cut" not in out


def test_skipped_versions_are_all_covered():
    rels = parse_changelog(_log(
        _release("0.27.0", headline="C"), _release("0.26.0", headline="B"),
        _release("0.25.0", headline="A"), _release("0.24.0", headline="Z")))
    out = admin_text(rels, "0.24.0", "0.27.0")
    assert out.splitlines()[0].endswith("0.27.0 (from 0.24.0)")
    assert all(f"{h} 0." in out for h in ("A", "B", "C"))
    assert "Z 0." not in out


def test_the_range_is_numeric_so_0_10_0_is_after_0_9_0():
    rels = parse_changelog(_log(_release("0.10.0", headline="Ten"),
                                _release("0.9.0", headline="Nine")))
    out = admin_text(rels, "0.9.0", "0.10.0")
    assert "Ten" in out and "Nine" not in out


def test_a_range_with_no_headlines_says_so():
    text = _log("## [2.0.0] - 2026-01-01\n\n### Notes\n\n- **Hidden**: x\n",
                _release("1.0.0"))
    out = admin_text(parse_changelog(text), "1.0.0", "2.0.0")
    assert out.splitlines()[0] == "🆕 What's new in Usher 2.0.0"
    assert out.endswith("\n\nNo headlines listed for this update.")
    assert "Hidden" not in out


def test_several_releases_with_no_headlines_give_the_sentence_not_bare_versions():
    text = _log("## [2.1.0] - 2026-01-03\n\n### Added\n\n- no bold here\n",
                "## [2.0.0] - 2026-01-02\n\n### Fixed\n\n- none here either\n",
                _release("1.0.0"))
    out = admin_text(parse_changelog(text), "1.0.0", "2.1.0")
    assert out.splitlines()[0] == "🆕 What's new in Usher 2.1.0 (from 1.0.0)"
    assert out.endswith("\n\nNo headlines listed for this update.")
    assert "<b>2.1.0</b>" not in out and "<b>2.0.0</b>" not in out


def test_a_release_with_no_headlines_in_a_mixed_range_has_no_bare_label():
    text = _log(_release("3.0.0", headline="Shown"),
                "## [2.0.0] - 2026-01-02\n\n### Added\n\n- no bold here\n",
                _release("1.0.0"))
    out = admin_text(parse_changelog(text), "1.0.0", "3.0.0")
    assert "Shown 3.0.0" in out
    assert "<b>2.0.0</b>" not in out
    assert "No headlines listed" not in out


def test_text_is_html_escaped():
    text = _log("## [2.0.0] - 2026-01-01\n\n### Added\n\n"
                "- **Fix <b>x</b> & \"y\"**: z\n")
    out = admin_text(parse_changelog(text), None, "2.0.0")
    assert "Fix &lt;b&gt;x&lt;/b&gt; &amp; &quot;y&quot;" in out
    _assert_well_formed(out)


def test_a_long_range_drops_the_oldest_releases_and_says_so():
    rels = parse_changelog(_log(*[
        _release(f"1.{i}.0", n=12, headline="H" * 90) for i in range(30, 0, -1)]))
    out = admin_text(rels, "1.0.0", "1.30.0")
    assert _utf16(out) <= TELEGRAM_LIMIT
    assert "1.30.0" in out and "1.1.0" not in out
    assert out.rstrip().splitlines()[-1] == "Older notes were left out."
    _assert_well_formed(out)


def test_one_release_too_long_alone_is_trimmed_and_says_so():
    rels = parse_changelog(_log(
        _release("1.1.0", n=200, headline="a&b <i> " * 10)))
    out = admin_text(rels, "1.0.0", "1.1.0")
    assert _utf16(out) <= TELEGRAM_LIMIT
    assert _utf16(_plain(out)) <= TELEGRAM_LIMIT
    assert out.rstrip().splitlines()[-1] == "Older notes were left out."
    _assert_well_formed(out)


def test_one_enormous_headline_is_clipped_not_cut_inside_an_entity():
    rels = parse_changelog(_log(
        _release("1.1.0", n=1, headline="&" * 6000)))
    out = admin_text(rels, "1.0.0", "1.1.0")
    assert _utf16(out) <= TELEGRAM_LIMIT
    assert "…" in out  # clipped, still listed
    _assert_well_formed(out)


def test_emoji_count_as_two_units():
    rels = parse_changelog(_log(
        _release("1.1.0", n=60, headline="\U0001F600" * 40)))
    out = admin_text(rels, "1.0.0", "1.1.0")
    assert _utf16(out) <= TELEGRAM_LIMIT
    assert out.rstrip().splitlines()[-1] == "Older notes were left out."


def test_a_later_plain_heading_ends_the_release_it_follows():
    text = ("## [1.0.0] - 2026-01-01\n\n### Added\n\n- **In**: x\n\n"
            "## Notes\n\n### Added\n\n- **Not a release**: x\n")
    rels = parse_changelog(text)
    assert [r.version for r in rels] == ["1.0.0"]
    assert rels[0].headlines["Added"] == ("In",)


def test_the_output_is_newest_first_whatever_the_file_order():
    text = _log(_release("1.0.0", headline="Old"),
                _release("2.0.0", headline="New"))
    out = admin_text(parse_changelog(text), None, "2.0.0")
    assert out.index("New 2.0.0") < out.index("Old 1.0.0")


def test_trimming_never_leaves_a_group_title_with_no_bullet_under_it():
    # Sweep the first headline's length so the total crosses the limit by every
    # small amount, including the one where dropping just the last bullet fits.
    for pad in range(100, 300):
        width = lambda i: pad if i == 0 else 250
        added = "\n".join(f"- **{'x' * width(i)}**: b" for i in range(16))
        text = (f"## [1.1.0] - 2026-01-01\n\n### Added\n\n{added}\n\n"
                f"### Changed\n\n- **{'y' * 60}**: b\n")
        out = admin_text(parse_changelog(text), "1.0.0", "1.1.0")
        assert _utf16(out) <= TELEGRAM_LIMIT
        assert "</b>\n\nOlder notes" not in out, pad


@pytest.mark.parametrize("title", ["Deprecated", "Removed", "Security",
                                   "Migration"])
def test_deprecated_removed_security_and_migration_each_give_the_admin_headlines(title):
    text = _log(f"## [2.0.0] - 2026-01-01\n\n### {title}\n\n- **Gone**: x\n")
    out = admin_text(parse_changelog(text), "1.0.0", "2.0.0")
    assert out.endswith(f"\n\n<b>{title}</b>\n• Gone")


def test_the_groups_come_in_a_fixed_order():
    titles = ["Added", "Changed", "Deprecated", "Removed", "Fixed",
              "Security", "Migration"]
    text = _log("## [2.0.0] - 2026-01-01\n\n" + "".join(
        f"### {t}\n\n- **x{t}**: x\n\n" for t in reversed(titles)))
    out = admin_text(parse_changelog(text), "1.0.0", "2.0.0")
    assert re.findall(r"<b>(\w+)</b>", out) == titles


def test_backticks_are_stripped_from_headlines_and_user_notes():
    text = _log("## [2.0.0] - 2026-01-01\n\n### Added\n\n"
                "- **`/mystats` shows `4K`**: x\n\n"
                "### For users\n\n- Try `/account` now.\n")
    dm, users = admin_dm(parse_changelog(text), "1.0.0", "1.0.0", "2.0.0")
    assert "• /mystats shows 4K\n" in dm
    assert users == "• Try /account now."
    assert "`" not in dm


# --- the current version has usable notes ------------------------------------------

def _notes_problems(changelog: str, version: str) -> list[str]:
    """What is wrong with the notes of `version`, one line each: it has no
    `## [version]` section; that section gives no headline; or a line in it
    or under `## [Unreleased]` starts with `#`, indented or not, and is not,
    from the first column, `### ` and a name from HEADLINE_SECTIONS or
    USERS_SECTION (any letter case, trailing spaces aside)."""
    known = [f"### {t}".lower() for t in (*HEADLINE_SECTIONS, USERS_SECTION)]
    problems, checked = [], None
    for line in changelog.splitlines():
        if line.startswith("## ["):
            name = line[4:].partition("]")[0]
            checked = name if name in (version, "Unreleased") else None
        elif (checked and line.lstrip().startswith("#")
              and line.rstrip().lower() not in known):
            problems.append(f"[{checked}]: unknown heading {line}")
    rel = next((r for r in parse_changelog(changelog)
                if r.version == version), None)
    if rel is None:
        problems.append(f"{version}: no section")
    elif not any(rel.headlines.values()):
        problems.append(f"{version}: no headlines")
    return problems


def test_the_current_version_has_usable_notes():
    text = Path(CHANGELOG_PATH).read_text(encoding="utf-8")
    assert _notes_problems(text, __version__) == []


def test_the_notes_check_catches_a_version_with_no_section():
    log = _log("## [Unreleased]\n\n### Added\n\n- **New**: x\n",
               _release("1.0.0"))
    assert _notes_problems(log, "1.1.0") == ["1.1.0: no section"]


@pytest.mark.parametrize("line", ["### Fixes", "### For user", "###Fixed",
                                  "## Fixed", "#### Fixed"])
def test_the_notes_check_catches_an_unknown_heading(line):
    log = _log(_release("1.1.0") + f"\n{line}\n\n- **Lost**: x\n",
               _release("1.0.0"))
    assert _notes_problems(log, "1.1.0") == [f"[1.1.0]: unknown heading {line}"]


@pytest.mark.parametrize("line", ["  ### For users", " ### Fixed",
                                  "   ## Notes"])
def test_the_notes_check_catches_an_indented_heading(line):
    log = _log(_release("1.1.0") + f"\n{line}\n\n- Plain note.\n",
               _release("1.0.0"))
    assert _notes_problems(log, "1.1.0") == [f"[1.1.0]: unknown heading {line}"]


def test_the_notes_check_catches_an_indented_first_heading():
    log = _log("## [1.1.0] - 2026-01-01\n\n  ### For users\n\n- Plain note.\n"
               "\n### Added\n\n- **x**: x\n", _release("1.0.0"))
    assert _notes_problems(log, "1.1.0") == [
        "[1.1.0]: unknown heading   ### For users"]


def test_the_notes_check_catches_an_unknown_heading_under_unreleased():
    log = _log("## [Unreleased]\n\n### Fixes\n\n- **Lost**: x\n",
               _release("1.0.0"))
    assert _notes_problems(log, "1.0.0") == [
        "[Unreleased]: unknown heading ### Fixes"]


def test_the_notes_check_reads_no_heading_of_an_older_release():
    log = _log(_release("1.1.0"),
               _release("1.0.0") + "\n### Notes\n\n- old\n")
    assert _notes_problems(log, "1.1.0") == []


@pytest.mark.parametrize("body", ["", "### Added\n\n- no bold headline\n",
                                  "### For users\n\n- Only for users.\n"])
def test_the_notes_check_catches_a_section_with_no_headlines(body):
    log = _log(f"## [1.1.0] - 2026-01-01\n\n{body}", _release("1.0.0"))
    assert _notes_problems(log, "1.1.0") == ["1.1.0: no headlines"]


def test_the_notes_check_passes_every_known_heading():
    log = _log("## [1.0.0] - 2026-01-01\n\n" + "".join(
        f"### {t}\n\n- **x**: x\n\n"
        for t in (*HEADLINE_SECTIONS, USERS_SECTION)))
    assert _notes_problems(log, "1.0.0") == []


# --- the User text and the DM ------------------------------------------------

def _users_release(version: str, *bullets: str) -> str:
    notes = "\n".join(f"- {b}" for b in bullets)
    return (f"## [{version}] - 2026-01-01\n\n### Added\n\n- **H{version}**: b\n"
            f"\n### For users\n\n{notes}\n")


def test_user_text_is_the_for_users_bullets_newest_first_without_versions():
    rels = parse_changelog(_log(_users_release("1.0.0", "Old note."),
                                _users_release("1.1.0", "New one.", "New two.")))
    out = user_text(rels, None, "1.1.0")
    assert out == "• New one.\n• New two.\n• Old note."


def test_user_text_holds_at_most_three_notes_across_releases():
    rels = parse_changelog(_log(*[_users_release(f"1.{i}.0", f"n{i}a.", f"n{i}b.")
                                  for i in range(1, 5)]))
    out = user_text(rels, None, "1.4.0")
    assert MAX_USER_NOTES == 3
    assert out == "• n4a.\n• n4b.\n• n3a."


def test_one_release_with_notes_has_no_version_label():
    rels = parse_changelog(_log(_users_release("1.1.0", "Only note.")))
    assert user_text(rels, None, "1.1.0") == "• Only note."


def test_user_text_covers_only_versions_after_the_mark_up_to_current():
    rels = parse_changelog(_log(_users_release("1.0.0", "A."),
                                _users_release("1.1.0", "B."),
                                _users_release("1.2.0", "C.")))
    out = user_text(rels, "1.0.0", "1.1.0")
    assert "B." in out and "A." not in out and "C." not in out


def test_user_text_is_empty_when_no_release_in_range_has_notes():
    rels = parse_changelog(_log(_release("1.0.0"), _users_release("0.9.0", "x")))
    assert user_text(rels, "0.9.0", "1.0.0") == ""


def test_user_text_is_html_escaped():
    rels = parse_changelog(_log(_users_release("1.0.0", "Use <b> & more")))
    assert user_text(rels, None, "1.0.0") == "• Use &lt;b&gt; &amp; more"


def test_notes_too_long_together_lose_their_last_bullets_and_say_so():
    rels = parse_changelog(_log(_users_release(
        "1.0.0", *[f"note {i} " + "w" * 1500 for i in range(3)])))
    out = user_text(rels, None, "1.0.0")
    assert _utf16(out) <= USER_TEXT_LIMIT
    assert out.startswith("• note 0") and "• note 1" in out
    assert "note 2" not in out and out.endswith("\n\n" + LEFT_OUT)
    _assert_well_formed(out)


def test_the_dm_shows_users_will_get_and_the_exact_user_text():
    rels = parse_changelog(_log(_users_release("1.0.0", "Try /account.")))
    dm, users = admin_dm(rels, None, None, "1.0.0")
    assert users == "• Try /account."
    assert dm.endswith("\n\nUsers will get:\n" + users)
    assert dm.startswith("🆕 What's new in Usher 1.0.0")


def test_the_dm_with_no_user_notes_says_so():
    rels = parse_changelog(_log(_release("1.0.0")))
    dm, users = admin_dm(rels, None, None, "1.0.0")
    assert users == ""
    assert dm.endswith("\n\nNothing for users this time.")
    assert "Users will get" not in dm


def test_the_dm_stays_one_message_with_a_long_user_text_and_long_headlines():
    rels = parse_changelog(_log(*[
        f"## [9999.{i}.0] - 2026-01-01\n\n### Added\n\n"
        + "\n".join(f"- **{'h' * 280}**: b" for _ in range(6))
        + "\n\n### For users\n\n" + "\n".join(f"- {'u' * 400}" for _ in range(4))
        + "\n" for i in range(1, 8)]))
    dm, users = admin_dm(rels, None, None, "9999.7.0")
    assert users and _utf16(users) <= USER_TEXT_LIMIT
    assert _utf16(dm) <= TELEGRAM_LIMIT
    assert dm.endswith(users)
    assert _utf16("🆕 What's new\n\n" + users) <= TELEGRAM_LIMIT
    _assert_well_formed(dm)


def test_every_real_release_and_unreleased_user_text_fits_the_user_limit():
    from bot.release_notes import Release
    from tests.test_no_service_names import for_users_bullets
    text = Path(CHANGELOG_PATH).read_text(encoding="utf-8")
    by_release: dict[str, list[str]] = {}
    for rel, bullet in for_users_bullets(text):
        by_release.setdefault(rel, []).append(bullet)
    for rel, bullets in by_release.items():
        one = Release("999.0.0", "", for_users=tuple(bullets))
        out = user_text([one], None, "999.0.0", limit=10 ** 9)
        assert _utf16(out) <= USER_TEXT_LIMIT, rel


def _for_users_rule_breaks(changelog: str) -> list[str]:
    """Each `### For users` section, `## [Unreleased]` included, that holds
    more than MAX_USER_NOTES bullets or a bullet over USER_NOTE_MAX
    characters, as one line naming the release."""
    from tests.test_no_service_names import for_users_bullets
    by_release: dict[str, list[str]] = {}
    for rel, bullet in for_users_bullets(changelog):
        by_release.setdefault(rel, []).append(bullet)
    breaks = []
    for rel, bullets in by_release.items():
        if len(bullets) > MAX_USER_NOTES:
            breaks.append(f"{rel}: {len(bullets)} bullets, at most {MAX_USER_NOTES}")
        breaks += [f"{rel}: {len(b)} characters, at most {USER_NOTE_MAX}: {b}"
                   for b in bullets if len(b) > USER_NOTE_MAX]
    return breaks


def test_every_real_for_users_section_is_at_most_three_short_bullets():
    text = Path(CHANGELOG_PATH).read_text(encoding="utf-8")
    assert _for_users_rule_breaks(text) == [], (
        "A ### For users section holds at most 3 bullets of at most 100 "
        "characters, big features only: see the top of CHANGELOG.md")


def test_the_for_users_rule_catches_too_many_or_too_long_bullets():
    head = "## [Unreleased]\n\n### For users\n\n"
    four = head + "".join(f"- Note {i}.\n" for i in range(4))
    assert _for_users_rule_breaks(four) == ["[Unreleased]: 4 bullets, at most 3"]
    long = head + "- " + "x" * 101 + "\n"
    assert len(_for_users_rule_breaks(long)) == 1
    ok = head + "- " + "x" * 100 + "\n- b\n- c\n"
    assert _for_users_rule_breaks(ok) == []


def test_the_length_check_catches_a_too_long_release_under_unreleased():
    from bot.release_notes import Release
    from tests.test_no_service_names import for_users_bullets
    log = "## [Unreleased]\n\n### For users\n\n" + "- " + "x" * 4000 + "\n"
    (rel, bullet), = for_users_bullets(log)
    one = Release("999.0.0", "", for_users=(bullet,))
    assert _utf16(user_text([one], None, "999.0.0", limit=10 ** 9)) \
        > USER_TEXT_LIMIT


def test_one_user_bullet_too_long_to_fit_gives_no_user_text():
    rels = parse_changelog(_log(_users_release("1.0.0", "w" * 4000)))
    assert user_text(rels, None, "1.0.0") == ""


def test_the_dm_for_a_user_bullet_too_long_to_fit_says_nothing_for_users():
    rels = parse_changelog(_log(_users_release("1.0.0", "w" * 4000)))
    dm, users = admin_dm(rels, None, None, "1.0.0")
    assert users == ""
    assert dm.endswith("\n\nNothing for users this time.")
    assert LEFT_OUT not in dm and "Users will get" not in dm


# --- the latest release with notes (the /help What's new button) -------------

def test_latest_notes_are_the_newest_release_with_notes_under_its_version():
    rels = parse_changelog(_log(_users_release("1.0.0", "Old note."),
                                _users_release("1.1.0", "New one.", "New two.")))
    assert latest_user_notes(rels, "1.1.0") == (
        "<b>🆕 What's new in Usher 1.1.0</b>\n\n• New one.\n• New two.")


def test_latest_notes_show_at_most_three_bullets():
    rels = parse_changelog(_log(_users_release("1.0.0", "A.", "B.", "C.", "D.")))
    assert latest_user_notes(rels, "1.0.0").endswith("\n\n• A.\n• B.\n• C.")


def test_latest_notes_skip_a_newer_release_without_notes():
    rels = parse_changelog(_log(_release("1.2.0"),
                                _users_release("1.1.0", "Note.")))
    assert "Usher 1.1.0" in latest_user_notes(rels, "1.2.0")


def test_latest_notes_ignore_a_release_above_the_running_version():
    rels = parse_changelog(_log(_users_release("1.3.0", "Future."),
                                _users_release("1.1.0", "Now.")))
    out = latest_user_notes(rels, "1.2.0")
    assert "Now." in out and "Future." not in out


def test_latest_notes_never_use_the_unreleased_section():
    text = ("# Changelog\n\n## [Unreleased]\n\n### For users\n\n- Soon.\n\n"
            + _users_release("1.0.0", "Done."))
    out = latest_user_notes(parse_changelog(text), "1.0.0")
    assert "Done." in out and "Soon." not in out


def test_latest_notes_are_empty_when_no_release_has_notes():
    rels = parse_changelog(_log(_release("1.0.0")))
    assert latest_user_notes(rels, "1.0.0") == ""


def test_latest_notes_are_html_escaped():
    rels = parse_changelog(_log(_users_release("1.0.0", "Use <b> & more")))
    assert "• Use &lt;b&gt; &amp; more" in latest_user_notes(rels, "1.0.0")


def test_a_release_whose_first_bullet_cannot_fit_counts_as_having_none():
    rels = parse_changelog(_log(_users_release("1.1.0", "w" * 4000),
                                _users_release("1.0.0", "Small.")))
    out = latest_user_notes(rels, "1.1.0")
    assert "Usher 1.0.0" in out and "Small." in out
    assert latest_user_notes(rels[:1], "1.1.0") == ""
