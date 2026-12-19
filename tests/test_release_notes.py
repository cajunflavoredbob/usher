"""Release notes: CHANGELOG.md text in, the Admin's What's new text out."""
from __future__ import annotations

import html
import re
from pathlib import Path

from bot.release_notes import (CHANGELOG_PATH, TELEGRAM_LIMIT, admin_text,
                               parse_changelog, parse_version,
                               previous_release)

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

### Security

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
    assert rel.added == ("Big thing",)
    assert rel.changed == ()
    assert rel.fixed == ("A bug",)


def test_a_bullet_with_no_bold_headline_is_skipped_not_fatal():
    rel = {r.version: r for r in parse_changelog(SAMPLE)}["0.3.0"]
    assert "A bullet" not in " ".join(rel.added)
    assert len(rel.added) == 1


def test_other_subsections_are_not_headlines():
    rel = {r.version: r for r in parse_changelog(SAMPLE)}["0.2.0"]
    assert rel.changed == ("Tweaked wording",)
    assert rel.added == () and rel.fixed == ()


def test_unreleased_is_not_a_release():
    assert [r.version for r in parse_changelog(SAMPLE)] == [
        "0.3.0", "0.2.0", "0.1.0"]


def test_a_colon_inside_the_bold_is_not_part_of_the_headline():
    text = "## [1.0.0] - 2026-01-01\n\n### Added\n\n- **Thing:** body\n"
    assert parse_changelog(text)[0].added == ("Thing",)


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
    assert rel.added == ("Head",)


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
    assert any(r.added or r.changed or r.fixed for r in rels)


# From 0.20.1 on, every Added, Changed and Fixed bullet has a bold headline;
# 0.20.0 and older have some without.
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
                "added", "changed", "fixed"):
            counts[version] = counts.get(version, 0) + 1
    rels = {r.version: r for r in parse_changelog(text)}
    since = parse_version(_ALL_BOLD_SINCE)
    checked = [v for v in rels if parse_version(v) >= since]
    assert len(checked) >= 9
    for v in checked:
        r = rels[v]
        assert len(r.added) + len(r.changed) + len(r.fixed) == counts.get(v, 0), v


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
    text = _log("## [2.0.0] - 2026-01-01\n\n### Security\n\n- **Hidden**: x\n",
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
    assert rels[0].added == ("In",)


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
