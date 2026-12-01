"""The daily connection check: one pass tests every set-up connection with
its saved settings and remembers each result as from the daily check. Tests
drive the pass directly; nothing waits a day."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import conn_status
import webui
from bot import connection_check_job as job
from tests.test_flows_across_chats import _Rig

KEY = "very-secret-key-123"


@pytest.fixture
def store(tmp_path):
    return webui.SettingsStore(tmp_path / "settings.json")


def _ctx(store):
    bot = SimpleNamespace(send_message=AsyncMock())
    return SimpleNamespace(
        bot=bot,
        application=SimpleNamespace(bot_data={"settings_store": store}),
        bot_data={"settings_store": store})


def _set_up(store, *keys):
    s = store.settings
    for n, key in enumerate(keys):
        url_field, key_field = webui._CONN_FIELDS[key]
        setattr(s, url_field, f"http://192.0.2.{10 + n}:7878")
        setattr(s, key_field, KEY)


def _pings(monkeypatch, outcome=(True, "Connected")):
    calls = []

    async def fake(key, url, secret):
        calls.append((key, url, secret))
        result = outcome(key) if callable(outcome) else outcome
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(webui, "_ping_connection", fake)
    return calls


async def test_every_set_up_connection_is_tested_and_marked_daily(store, monkeypatch):
    keys = ("seerr", "plex", "radarr", "sonarr", "tautulli", "sabnzbd")
    _set_up(store, *keys)
    calls = _pings(monkeypatch)
    assert await job.run_pass(store) is True
    assert sorted(c[0] for c in calls) == sorted(keys)
    for key in keys:
        item = store.settings.test_results[key]
        assert item["source"] == "daily" and item["ok"] is True
    # It tested what is saved.
    assert ("radarr", store.settings.radarr_url, KEY) in calls


async def test_a_connection_not_set_up_is_skipped(store, monkeypatch):
    _set_up(store, "radarr")
    store.settings.sonarr_url = "http://192.0.2.50:8989"  # URL but no key
    store.settings.tautulli_api_key = KEY                  # key but no URL
    calls = _pings(monkeypatch)
    await job.run_pass(store)
    assert [c[0] for c in calls] == ["radarr"]
    assert set(store.settings.test_results) == {"radarr"}


async def test_a_failure_is_remembered_as_failed_and_raises_the_banner(store, monkeypatch):
    _set_up(store, "radarr", "sonarr")
    _pings(monkeypatch, lambda k: (False, "Down") if k == "radarr" else (True, "ok"))
    await job.run_pass(store)
    assert store.settings.test_results["radarr"]["ok"] is False
    assert store.settings.test_results["sonarr"]["ok"] is True
    status = webui._connection_status(store.settings, "radarr")
    assert status.text == "Failed" and "by Usher" in status.when


async def test_a_test_that_raises_is_a_failure_and_the_pass_goes_on(store, monkeypatch):
    _set_up(store, "radarr", "sonarr")
    _pings(monkeypatch, lambda k: RuntimeError("boom") if k == "radarr" else (True, "ok"))
    await job.run_pass(store)
    assert store.settings.test_results["radarr"]["ok"] is False
    assert store.settings.test_results["sonarr"]["ok"] is True


async def test_a_slow_service_is_cut_off_and_cannot_stall_the_pass(store, monkeypatch):
    _set_up(store, "radarr", "sonarr")
    monkeypatch.setattr(job, "TEST_TIMEOUT_S", 0.05)

    async def fake(key, url, secret):
        if key == "radarr":
            await asyncio.sleep(30)
        return True, "ok"

    monkeypatch.setattr(webui, "_ping_connection", fake)
    await asyncio.wait_for(job.run_pass(store), 5)
    assert store.settings.test_results["radarr"]["ok"] is False
    assert store.settings.test_results["sonarr"]["ok"] is True


async def test_the_pass_sends_no_message(store, monkeypatch):
    _set_up(store, "radarr")
    _pings(monkeypatch, (False, "Down"))
    ctx = _ctx(store)
    await job.connection_check_job(ctx)
    ctx.bot.send_message.assert_not_called()
    assert store.settings.test_results["radarr"]["source"] == "daily"


async def test_a_second_pass_while_one_runs_is_not_started(store, monkeypatch):
    _set_up(store, "radarr")
    release = asyncio.Event()
    started = asyncio.Event()
    calls = []

    async def fake(key, url, secret):
        calls.append(key)
        started.set()
        await release.wait()
        return True, "ok"

    monkeypatch.setattr(webui, "_ping_connection", fake)
    first = asyncio.create_task(job.run_pass(store))
    await asyncio.wait_for(started.wait(), 5)
    assert await job.run_pass(store) is False
    release.set()
    assert await first is True
    assert calls == ["radarr"]
    # Once it ends, the next pass runs.
    assert await job.run_pass(store) is True


async def test_settings_changed_mid_test_leave_the_old_result_out(store, monkeypatch):
    _set_up(store, "radarr")

    async def fake(key, url, secret):
        store.settings.radarr_url = "http://192.0.2.99:7878"
        return True, "ok"

    monkeypatch.setattr(webui, "_ping_connection", fake)
    await job.run_pass(store)
    assert "radarr" not in store.settings.test_results


async def test_the_result_is_saved_to_disk(store, monkeypatch):
    _set_up(store, "radarr")
    _pings(monkeypatch)
    await job.run_pass(store)
    reloaded = webui.SettingsStore(store.path)
    assert reloaded.settings.test_results["radarr"]["source"] == "daily"


async def test_a_failed_save_does_not_stop_the_other_tests(store, monkeypatch):
    _set_up(store, "radarr", "sonarr")
    calls = _pings(monkeypatch)
    real = webui._record_test

    async def flaky(st, key, *a, **k):
        if key == "radarr":
            raise OSError("disk full")
        return await real(st, key, *a, **k)

    monkeypatch.setattr(webui, "_record_test", flaky)
    await job.run_pass(store)
    assert [c[0] for c in calls] == ["radarr", "sonarr"]
    assert store.settings.test_results["sonarr"]["source"] == "daily"


async def test_the_job_is_scheduled_daily_after_startup(monkeypatch):
    rig = _Rig(monkeypatch)
    jobs = rig.app.job_queue.get_jobs_by_name("connection_check")
    assert len(jobs) == 1
    assert jobs[0].trigger.interval.total_seconds() == 24 * 3600
    assert 0 < job.CONNECTION_CHECK_FIRST_DELAY_S <= 300
