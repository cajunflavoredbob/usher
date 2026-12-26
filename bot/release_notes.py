"""Release notes: reads CHANGELOG.md and builds the Admin's What's new DM and
the text Users get.

Pure: text in, text out. A release is a `## [x.y.z] - date` section; the
bullets under its HEADLINE_SECTIONS subsections give the Admin's headlines
(the text between a bullet's first `**` pair), and a `### For users`
subsection gives plain-word bullets for Users. Backticks are stripped from
both. Users get at most MAX_USER_NOTES of those bullets in all, however many
releases they cover. Any other subsection, a headline subsection's bullet with
no bold headline, and a heading that is not a plain x.y.z version (such as
Unreleased) are skipped, never fatal.

Versions compare as numbers, so 0.9.0 is before 0.10.0."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from bot.htmlcap import clip

# Found by this module's own path so it works from any working directory; the
# Dockerfile copies CHANGELOG.md next to bot/.
CHANGELOG_PATH = Path(__file__).resolve().parent.parent / "CHANGELOG.md"

# Telegram's message limit, in UTF-16 units after entities are parsed. The
# text is measured as the escaped HTML string, which is never shorter.
# htmlcap.cap_html is not used: it cuts lines from the end and its tail reads
# "(+N more lines)"; here the Admin's oldest releases go first, the User
# text's last bullets go first, and the closing line says notes were left out.
TELEGRAM_LIMIT = 4096
_HEADLINE_MAX = 300
LEFT_OUT = "Older notes were left out."
# The User text's own limit. The Admin's DM holds it under a heading, the
# USERS_LABEL line and possibly LEFT_OUT, so it must leave room for them.
USER_TEXT_LIMIT = 3800
USERS_LABEL = "Users will get:"
# The most `### For users` bullets Users get in one message, across every
# release it covers, so the message stays short. A section may
# hold no more, each bullet at most USER_NOTE_MAX characters; the CHANGELOG
# test in tests/test_release_notes.py holds every section to both.
MAX_USER_NOTES = 3
USER_NOTE_MAX = 100
NO_USER_NOTES = "Nothing for users this time."

# The `###` subsections that give the Admin headlines, in the order the DM
# lists them, and the one for Users. A bullet under any other is dropped.
HEADLINE_SECTIONS = ("Added", "Changed", "Deprecated", "Removed", "Fixed",
                     "Security", "Migration")
USERS_SECTION = "For users"

_VERSION = re.compile(r"\d+\.\d+\.\d+")
_RELEASE = re.compile(r"^## \[([^\]]+)\](?:\s*-\s*(\S+))?\s*$")
_SECTION = re.compile(r"^### (.+?)\s*$")
_BOLD = re.compile(r"\*\*(.+?)\*\*")


@dataclass(frozen=True)
class Release:
    version: str
    date: str
    added: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()
    fixed: tuple[str, ...] = ()
    deprecated: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    security: tuple[str, ...] = ()
    migration: tuple[str, ...] = ()
    for_users: tuple[str, ...] = ()


def parse_version(text: Optional[str]) -> Optional[tuple[int, ...]]:
    """(major, minor, patch) for a plain x.y.z string, else None."""
    if not isinstance(text, str) or not _VERSION.fullmatch(text):
        return None
    return tuple(int(p) for p in text.split("."))


def _headline(bullet: str) -> Optional[str]:
    m = _BOLD.search(bullet)
    if not m:
        return None
    return _plain(m.group(1)).rstrip(":").strip() or None


def _plain(text: str) -> str:
    """Markdown's backticks gone: Telegram would show them as they are."""
    return text.replace("`", "").strip()


def parse_changelog(text: str) -> list[Release]:
    """Every x.y.z release in the file, in file order."""
    names = [t.lower() for t in HEADLINE_SECTIONS]
    releases: list[Release] = []
    cur: Optional[dict] = None
    section: Optional[str] = None
    bullet: Optional[list[str]] = None
    nested = False  # a nested bullet ends the collecting of the parent's text

    def end_bullet() -> None:
        nonlocal bullet, nested
        if cur is not None and section is not None and bullet is not None:
            joined = " ".join(bullet)
            if section == USERS_SECTION.lower():
                cur["for_users"].append(_plain(joined))
            elif section in names:
                h = _headline(joined)
                if h:
                    cur[section].append(h)
        bullet = None
        nested = False

    def end_release() -> None:
        end_bullet()
        if cur is not None:
            releases.append(Release(
                cur["version"], cur["date"],
                for_users=tuple(cur["for_users"]),
                **{n: tuple(cur[n]) for n in names}))

    for line in text.splitlines():
        m = _RELEASE.match(line)
        if m:
            end_release()
            if parse_version(m.group(1)):
                cur = {"version": m.group(1), "date": m.group(2) or "",
                       "for_users": [], **{n: [] for n in names}}
            else:
                cur = None
            section = None
            continue
        if line.startswith("## "):
            end_release()
            cur, section = None, None
            continue
        m = _SECTION.match(line)
        if m:
            end_bullet()
            section = m.group(1).strip().lower()
            continue
        if line.startswith("- "):
            end_bullet()
            bullet = [line[2:].strip()]
        elif bullet is not None and line.startswith((" ", "\t")) \
                and line.strip():
            if line.lstrip().startswith("- "):
                nested = True
            elif not nested:
                bullet.append(line.strip())
        elif not line.strip():
            end_bullet()
    end_release()
    return releases


def previous_release(releases: list[Release], current: str) -> Optional[str]:
    """The newest release below `current`, or None."""
    cur = parse_version(current)
    if cur is None:
        return None
    below = [(parse_version(r.version), r.version) for r in releases
             if parse_version(r.version) < cur]
    return max(below)[1] if below else None


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _release_lines(rel: Release, label: bool) -> list[str]:
    """The release's headline lines, with its version label first when asked;
    empty when the release has no headlines."""
    lines: list[str] = []
    for title in HEADLINE_SECTIONS:
        items = getattr(rel, title.lower())
        if not items:
            continue
        lines.append(f"<b>{title}</b>")
        lines.extend(f"• {html.escape(clip(i, _HEADLINE_MAX))}" for i in items)
    if lines and label:
        lines.insert(0, f"<b>{html.escape(rel.version)}</b>")
    return lines


def _fit(heading: Optional[str], blocks: list[list[str]], limit: int,
         reserve: int = 0) -> str:
    """Join `heading` and the blocks (each a list of whole lines, newest
    first) with blank lines, so that the result plus `reserve` units the
    caller adds after it fits `limit`: the oldest blocks go first, then the
    newest block's last lines, and a closing line says notes were left out.
    Whole lines only are dropped, so no entity or tag is ever cut."""
    omitted = False

    def build() -> str:
        parts = [heading] if heading else []
        parts += ["\n".join(b) for b in blocks if b]
        if omitted:
            parts.append(LEFT_OUT)
        return "\n\n".join(parts)

    while _units(build()) + reserve > limit:
        omitted = True
        if len(blocks) > 1:
            blocks.pop()
        elif blocks[0]:
            blocks[0].pop()
            # no group title left hanging without a bullet under it
            while blocks[0] and blocks[0][-1].startswith("<b>"):
                blocks[0].pop()
        else:
            break
    return build()


def _picked(releases: list[Release], after: Optional[str],
            current: str) -> list[Release]:
    """The releases after `after` up to and including `current`, newest
    first. `after` None means no lower bound."""
    hi = parse_version(current)
    lo = parse_version(after) if after is not None else None
    picked = [r for r in releases
              if hi is not None and parse_version(r.version) <= hi
              and (lo is None or parse_version(r.version) > lo)]
    picked.sort(key=lambda r: parse_version(r.version), reverse=True)
    return picked


def admin_text(releases: list[Release], after: Optional[str],
               current: str, limit: int = TELEGRAM_LIMIT,
               reserve: int = 0) -> str:
    """The Admin's What's new text (HTML) for the releases after `after` up to
    and including `current`, newest first. `after` None means no lower bound.
    With the `reserve` units the caller appends it is never longer than
    `limit`: the oldest releases go first, then the newest release's last
    lines, and a closing line says notes were left out."""
    picked = _picked(releases, after, current)

    heading = f"🆕 What's new in Usher {html.escape(current)}"
    if len(picked) > 1 and after is not None:
        heading += f" (from {html.escape(after)})"

    blocks = [b for b in (_release_lines(r, label=len(picked) > 1)
                          for r in picked) if b]
    if not blocks:
        return f"{heading}\n\nNo headlines listed for this update."
    return _fit(heading, blocks, limit, reserve)


def user_text(releases: list[Release], after: Optional[str], current: str,
              limit: int = USER_TEXT_LIMIT) -> str:
    """The text Users get (HTML) for the releases after `after` up to and
    including `current`: the `### For users` bullets, newest release first and
    in file order within a release, at most MAX_USER_NOTES in all, with no
    version labels. Empty when no release in the range has any, or when not
    even one bullet fits `limit`. Never longer than `limit`: the last bullets
    go first, with a closing line saying so."""
    notes = [b for r in _picked(releases, after, current) for b in r.for_users]
    lines = [f"• {html.escape(b)}" for b in notes[:MAX_USER_NOTES]]
    if not lines:
        return ""
    out = _fit(None, [lines], limit)
    # A bullet too long to fit leaves only the closing line: no notes.
    return "" if out == LEFT_OUT else out


def latest_user_notes(releases: list[Release], current: str) -> str:
    """The latest release's `### For users` notes (HTML) under a bold heading
    with its version: the newest release at or below `current` that has notes
    and where the first bullet fits USER_TEXT_LIMIT (with the closing line,
    when later bullets are cut). Empty when there is none. Unreleased never
    counts."""
    cur = parse_version(current)
    if cur is None:
        return ""
    ranked = sorted((r for r in releases
                     if r.for_users and parse_version(r.version) <= cur),
                    key=lambda r: parse_version(r.version), reverse=True)
    for rel in ranked:
        text = user_text([rel], None, rel.version)
        if text:
            return (f"<b>🆕 What's new in Usher {html.escape(rel.version)}"
                    f"</b>\n\n{text}")
    return ""


def admin_dm(releases: list[Release], admin_after: Optional[str],
             users_after: Optional[str], current: str) -> tuple[str, str]:
    """(the Admin's What's new DM text, the User text it shows). The DM is the
    Admin text, then USERS_LABEL and the User text exactly as Users get it,
    or NO_USER_NOTES when there is none. Always one message: the User text
    has its own lower limit, and the headlines are trimmed into the room it
    leaves."""
    users = user_text(releases, users_after, current)
    tail = f"{USERS_LABEL}\n{users}" if users else NO_USER_NOTES
    head = admin_text(releases, admin_after, current,
                      reserve=_units("\n\n" + tail))
    return f"{head}\n\n{tail}", users
