"""media_languages: reading the languages out of Sonarr and Radarr media info,
in the name form and the code form, and the Ticket line."""
from media_languages import (FileLanguages, audio_lacks_original,
                             display_code, from_file_record, language_name,
                             line, normalise, original_language,
                             split_languages)


def test_a_three_letter_code_a_two_letter_code_and_a_name_all_read_as_the_same_language():
    assert normalise("eng") == normalise("en") == normalise("English") == "en"
    assert normalise("fre") == normalise("fra") == normalise("French") == "fr"


def test_a_name_with_a_note_after_it_reads_as_the_name():
    assert normalise("English (US)") == "en"
    assert normalise("English - SDH") == "en"


def test_a_language_usher_does_not_know_stays_as_it_was_in_lowercase():
    assert normalise("Klingon") == "klingon"
    assert display_code("klingon") == "klingon"
    assert language_name("klingon") == "klingon"


def test_the_code_form_splits_on_slashes():
    assert split_languages("eng/jpn") == ["en", "ja"]


def test_the_name_form_splits_on_spaced_slashes_and_commas():
    assert split_languages("English / Japanese") == ["en", "ja"]
    assert split_languages("English, Spanish") == ["en", "es"]


def test_a_repeated_language_is_listed_once_and_undefined_is_left_out():
    assert split_languages("eng/und/ENG/") == ["en"]


def test_a_missing_or_non_text_value_gives_no_languages():
    assert split_languages(None) == []
    assert split_languages(5) == []
    assert split_languages("") == []


def test_a_file_record_gives_its_audio_and_built_in_subtitles():
    record = {"mediaInfo": {"audioLanguages": "eng/jpn", "subtitles": "eng"}}
    got = from_file_record(record, {"id": 1, "name": "Japanese"})
    assert got == FileLanguages(audio=["en", "ja"],
                                built_in_subtitles=["en"], original="ja")


def test_a_file_record_without_media_info_gives_no_languages():
    assert from_file_record({"id": 3}) == FileLanguages()
    assert from_file_record(None) == FileLanguages()


def test_the_original_language_is_read_from_the_object_or_a_name():
    assert original_language({"id": 8, "name": "French"}) == "fr"
    assert original_language("French") == "fr"


def test_an_unknown_missing_or_any_original_language_is_none():
    assert original_language({"id": 0, "name": "Unknown"}) is None
    assert original_language({"id": 0, "name": "Any"}) is None
    assert original_language(None) is None
    assert original_language({"name": ""}) is None


def test_audio_without_the_original_language_lacks_it():
    got = FileLanguages(audio=["fr"], original="en")
    assert audio_lacks_original(got) == "en"


def test_audio_with_the_original_language_lacks_nothing():
    assert audio_lacks_original(
        FileLanguages(audio=["ja", "en"], original="en")) is None


def test_audio_with_an_undetermined_track_lacks_nothing():
    got = from_file_record({"mediaInfo": {"audioLanguages": "und/eng"}},
                           {"id": 8, "name": "Japanese"})
    assert got.audio == ["en"]
    assert audio_lacks_original(got) is None
    assert audio_lacks_original(from_file_record(
        {"mediaInfo": {"audioLanguages": "/eng"}},
        {"id": 8, "name": "Japanese"})) is None
    assert audio_lacks_original(from_file_record(
        {"mediaInfo": {"audioLanguages": "eng"}},
        {"id": 8, "name": "Japanese"})) == "ja"


def test_audio_is_not_judged_without_an_original_language_or_without_audio():
    assert audio_lacks_original(FileLanguages(audio=["fr"])) is None
    assert audio_lacks_original(FileLanguages(audio=[], original="en")) is None


def test_audio_with_a_language_usher_does_not_know_is_not_judged():
    got = FileLanguages(audio=["fr", "klingon"], original="en")
    assert audio_lacks_original(got) is None


def test_an_original_language_usher_does_not_know_is_not_judged():
    got = FileLanguages(audio=["fr"], original="klingon")
    assert audio_lacks_original(got) is None


def test_the_line_lists_audio_then_separate_then_built_in_subtitles():
    assert line(["en", "ja"], ["es"], ["en"]) == (
        "Audio: eng, jpn. Subtitles: eng (separate), spa (built in).")


def test_the_line_shows_only_built_in_subtitles_when_none_could_be_read_separately():
    assert line(["en", "ja"], ["en"], None) == (
        "Audio: eng, jpn. Subtitles: eng (built in).")


def test_the_line_leaves_out_a_part_with_nothing_to_list():
    assert line(["en"], [], None) == "Audio: eng."
    assert line([], [], ["es"]) == "Subtitles: spa (separate)."
    assert line([], [], None) == ""
    assert line([], [], []) == ""
