"""The Digest schedule settings: defaults, the one-time migration, the
Monthly dates and backups that hold the old fields."""
import json

import pytest

from settings import Settings, SettingsStore, monthly_send_day


def test_a_new_server_starts_with_everything_on_at_6_pm():
    s = Settings()
    assert (s.digest_enabled, s.coming_soon_enabled) == (True, True)
    assert (s.daily_on, s.weekly_on, s.monthly_on) == (True, True, True)
    assert (s.daily_hour, s.weekly_hour, s.monthly_hour) == (18, 18, 18)
    assert s.weekly_day == 6  # Sunday
    assert s.monthly_when == "start"


def test_a_freshly_seeded_settings_file_holds_those_defaults(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    on_disk = json.loads((tmp_path / "settings.json").read_text())
    s = store.settings
    assert (s.digest_enabled, s.daily_hour, s.weekly_day) == (True, 18, 6)
    assert on_disk["digest_schedule_migrated"] is True


def _old_file(tmp_path, **extra):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"webhook_secret": "x", **extra}))
    return path


def test_an_existing_install_gets_the_digest_on_and_its_hour_in_all_slots(tmp_path):
    path = _old_file(tmp_path, digest_enabled=False, digest_hour=7,
                     tg_notify_digest=False)
    s = SettingsStore(path).settings
    assert s.digest_enabled is True
    assert (s.daily_hour, s.weekly_hour, s.monthly_hour) == (7, 7, 7)
    assert (s.daily_on, s.weekly_on, s.monthly_on) == (True, True, True)
    assert (s.weekly_day, s.monthly_when) == (6, "start")


def test_an_old_hour_of_zero_carries_over(tmp_path):
    s = SettingsStore(_old_file(tmp_path, digest_hour=0)).settings
    assert (s.daily_hour, s.weekly_hour, s.monthly_hour) == (0, 0, 0)


def test_an_old_file_with_no_hour_uses_6_pm(tmp_path):
    s = SettingsStore(_old_file(tmp_path)).settings
    assert (s.daily_hour, s.weekly_hour, s.monthly_hour) == (18, 18, 18)


def test_an_unusable_old_hour_falls_back_to_6_pm(tmp_path):
    s = SettingsStore(_old_file(tmp_path, digest_hour=30)).settings
    assert (s.daily_hour, s.weekly_hour, s.monthly_hour) == (18, 18, 18)


def test_the_migration_runs_once_and_a_later_off_sticks(tmp_path):
    path = _old_file(tmp_path, digest_hour=7)
    store = SettingsStore(path)
    assert json.loads(path.read_text())["digest_schedule_migrated"] is True
    store.settings.digest_enabled = False
    store.settings.weekly_hour = 9
    store.save()
    again = SettingsStore(path).settings
    assert again.digest_enabled is False
    assert (again.daily_hour, again.weekly_hour) == (7, 9)


def test_old_backup_fields_load_without_error():
    old = {"tg_notify_digest": True, "digest_enabled": True, "digest_hour": 5,
           "tg_notify_requester": False}
    s = Settings.from_dict(old)
    assert s.daily_hour == 5 and s.tg_notify_requester is False
    assert "tg_notify_digest" not in s.to_dict()
    assert "digest_hour" not in s.to_dict()


def test_an_infinite_saved_number_falls_back_to_the_default():
    s = Settings.from_dict({"digest_schedule_migrated": True,
                            "daily_hour": float("inf"),
                            "weekly_day": float("inf")})
    assert (s.daily_hour, s.weekly_day) == (18, 6)


def test_an_infinity_in_the_saved_file_does_not_make_it_corrupt(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"webhook_secret": "x", "digest_schedule_migrated": true, '
                    '"weekly_hour": Infinity}')
    s = SettingsStore(path).settings
    assert s.weekly_hour == 18 and s.webhook_secret == "x"
    assert not list(tmp_path.glob("settings.json.corrupt.*"))


def test_a_read_only_file_does_not_stop_the_migration_from_loading(
        tmp_path, monkeypatch, caplog):
    path = _old_file(tmp_path, digest_enabled=False, digest_hour=7)

    def refuse(self, s):
        raise PermissionError("read-only")

    monkeypatch.setattr(SettingsStore, "_write", refuse)
    with caplog.at_level("WARNING", logger="usher.settings"):
        s = SettingsStore(path).settings
    assert s.digest_enabled is True and s.daily_hour == 7
    assert "Digest schedule migration" in caplog.text


@pytest.mark.parametrize("key,bad,expect", [
    ("daily_hour", 24, 18), ("weekly_hour", -1, 18), ("monthly_hour", "x", 18),
    ("weekly_day", 7, 6), ("monthly_when", "last", "start")])
def test_unusable_saved_schedule_values_fall_back_to_the_defaults(key, bad, expect):
    s = Settings.from_dict({"digest_schedule_migrated": True, key: bad})
    assert getattr(s, key) == expect


@pytest.mark.parametrize("when,year,month,day", [
    ("start", 2026, 2, 1), ("middle", 2026, 2, 15), ("end", 2026, 2, 28),
    ("end", 2024, 2, 29), ("end", 2026, 12, 31), ("end", 2026, 4, 30)])
def test_monthly_start_middle_and_end_are_the_1st_15th_and_last_day(
        when, year, month, day):
    assert monthly_send_day(when, year, month) == day
