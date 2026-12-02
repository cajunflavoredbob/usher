"""The audio and subtitle languages of a video file, read from the media info
that Sonarr and Radarr keep for it.

Both apps send the media info as strings joined with a slash: `audioLanguages`
("eng/jpn") and `subtitles` ("eng/spa"). Depending on the version a token is a
three-letter code or a language name, so every token goes through `normalise`,
which gives the two-letter code for a language it knows and the lowercase
token itself for one it does not. The shapes are from the apps' API
documentation, not from a live response (see the decision log).

Pure code: no network, no bot imports."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

# (code2, code3, name, other three-letter codes). The first three-letter code
# is what the Ticket line shows.
_TABLE = (
    ("en", "eng", "English", ()),
    ("ja", "jpn", "Japanese", ()),
    ("es", "spa", "Spanish", ()),
    ("fr", "fra", "French", ("fre",)),
    ("de", "deu", "German", ("ger",)),
    ("it", "ita", "Italian", ()),
    ("pt", "por", "Portuguese", ()),
    ("ru", "rus", "Russian", ()),
    ("zh", "zho", "Chinese", ("chi",)),
    ("ko", "kor", "Korean", ()),
    ("nl", "nld", "Dutch", ("dut",)),
    ("sv", "swe", "Swedish", ()),
    ("no", "nor", "Norwegian", ("nob", "nno")),
    ("da", "dan", "Danish", ()),
    ("fi", "fin", "Finnish", ()),
    ("pl", "pol", "Polish", ()),
    ("cs", "ces", "Czech", ("cze",)),
    ("sk", "slk", "Slovak", ("slo",)),
    ("hu", "hun", "Hungarian", ()),
    ("ro", "ron", "Romanian", ("rum",)),
    ("bg", "bul", "Bulgarian", ()),
    ("el", "ell", "Greek", ("gre",)),
    ("tr", "tur", "Turkish", ()),
    ("he", "heb", "Hebrew", ()),
    ("ar", "ara", "Arabic", ()),
    ("fa", "fas", "Persian", ("per",)),
    ("hi", "hin", "Hindi", ()),
    ("bn", "ben", "Bengali", ()),
    ("ta", "tam", "Tamil", ()),
    ("te", "tel", "Telugu", ()),
    ("th", "tha", "Thai", ()),
    ("vi", "vie", "Vietnamese", ()),
    ("id", "ind", "Indonesian", ()),
    ("ms", "msa", "Malay", ("may",)),
    ("uk", "ukr", "Ukrainian", ()),
    ("hr", "hrv", "Croatian", ()),
    ("sr", "srp", "Serbian", ()),
    ("sl", "slv", "Slovenian", ()),
    ("lt", "lit", "Lithuanian", ()),
    ("lv", "lav", "Latvian", ()),
    ("et", "est", "Estonian", ()),
    ("is", "isl", "Icelandic", ("ice",)),
    ("ca", "cat", "Catalan", ()),
    ("eu", "eus", "Basque", ("baq",)),
    ("gl", "glg", "Galician", ()),
    ("la", "lat", "Latin", ()),
)

_BY_TOKEN: dict[str, str] = {}
_BY_CODE2: dict[str, tuple[str, str, str]] = {}
for _c2, _c3, _name, _alts in _TABLE:
    _BY_CODE2[_c2] = (_c2, _c3, _name)
    for _token in (_c2, _c3, _name.lower(), *_alts):
        _BY_TOKEN[_token] = _c2

# A name with a note after it ("English (US)", "English - SDH") reads as the
# name before the note.
_SPLIT = re.compile(r"[/,]")
_NOISE = re.compile(r"\s*[\(\[-].*$")


def normalise(token: str) -> str:
    """The two-letter code of a language code or name Usher knows, else the
    token in lowercase."""
    low = token.strip().lower()
    if low in _BY_TOKEN:
        return _BY_TOKEN[low]
    bare = _NOISE.sub("", low).strip()
    return _BY_TOKEN.get(bare, low)


def is_known(code: str) -> bool:
    """True when `code` is a two-letter code that `normalise` produced for a
    language Usher knows."""
    return code in _BY_CODE2


def display_code(code: str) -> str:
    """The three-letter code the Ticket line shows for a normalised language;
    an unknown one is shown as it was."""
    entry = _BY_CODE2.get(code)
    return entry[1] if entry else code


def language_name(code: str) -> str:
    """The English name of a normalised language; the code itself for an
    unknown one."""
    entry = _BY_CODE2.get(code)
    return entry[2] if entry else code


def split_languages(value) -> list[str]:
    """The normalised languages in a media info string ("eng/jpn" or
    "eng,jpn": split on a slash or a comma), each once, in order. Dropped:
    anything but a string, empty tokens, and a token that normalises to "und"
    or "unknown". A language Usher does not know is kept, in lowercase."""
    if not isinstance(value, str):
        return []
    out: list[str] = []
    for part in _SPLIT.split(value):
        if not part.strip():
            continue
        code = normalise(part)
        if code in ("und", "unknown", "") or code in out:
            continue
        out.append(code)
    return out


def has_undetermined(value) -> bool:
    """True when a media info string has an empty token, or one that
    normalises to "und" or "unknown" (the tokens split_languages drops apart
    from repeats)."""
    if not isinstance(value, str):
        return False
    return any(not part.strip() or normalise(part) in ("und", "unknown", "")
               for part in _SPLIT.split(value))


@dataclass(frozen=True)
class FileLanguages:
    """What Sonarr or Radarr say about one video file. `audio` and
    `built_in_subtitles` are normalised languages (both empty when the file
    record has no media info). `original` is the title's original language as
    a normalised code, None when the app did not say. `audio_undetermined` is
    True when the audio string had a track that is empty, "und" or "unknown"
    (such a track is not in `audio`)."""
    audio: list[str] = field(default_factory=list)
    built_in_subtitles: list[str] = field(default_factory=list)
    original: Optional[str] = None
    audio_undetermined: bool = False


def original_language(value) -> Optional[str]:
    """The normalised original language from the app's `originalLanguage`
    object ({"id": 1, "name": "English"}) or a plain name; None when it is
    missing, not a string, empty, or normalises to "unknown", "und", "any" or
    "original". A language Usher does not know is kept, in lowercase."""
    name = value.get("name") if isinstance(value, dict) else value
    if not isinstance(name, str) or not name.strip():
        return None
    code = normalise(name)
    return None if code in ("unknown", "und", "any", "original") else code


def from_file_record(record, original=None) -> FileLanguages:
    """The languages in a Sonarr episode file or Radarr movie file record (its
    `mediaInfo`), and the title's original language when `original` (the
    app's `originalLanguage` value) is given."""
    info = record.get("mediaInfo") if isinstance(record, dict) else None
    if not isinstance(info, dict):
        return FileLanguages(original=original_language(original))
    return FileLanguages(
        audio=split_languages(info.get("audioLanguages")),
        built_in_subtitles=split_languages(info.get("subtitles")),
        original=original_language(original),
        audio_undetermined=has_undetermined(info.get("audioLanguages")))


def audio_lacks_original(languages: FileLanguages) -> Optional[str]:
    """The original language's code when the file's audio is known not to
    hold it, else None. None also when the original language is unknown, the
    media info has no audio, an audio track is undetermined (empty, "und" or
    "unknown"), or an audio token is a language Usher does not know (it may
    be the original language under a name Usher cannot read)."""
    original = languages.original
    if original is None or not is_known(original) or not languages.audio:
        return None
    if languages.audio_undetermined:
        return None
    if original in languages.audio:
        return None
    if any(not is_known(code) for code in languages.audio):
        return None
    return original


def line(audio: list[str], built_in: list[str],
         separate: Optional[list[str]]) -> str:
    """The Ticket line, such as "Audio: eng, jpn. Subtitles: eng (separate),
    spa (built in)". `separate` is the separate subtitle languages the
    subtitle service lists, None when they could not be read. A part with
    nothing to list is left out, and "" is returned when both are."""
    parts = []
    if audio:
        parts.append("Audio: " + ", ".join(display_code(c) for c in audio))
    subs = [f"{display_code(c)} (separate)" for c in separate or []]
    subs += [f"{display_code(c)} (built in)" for c in built_in]
    if subs:
        parts.append("Subtitles: " + ", ".join(subs))
    return ". ".join(parts) + "." if parts else ""
