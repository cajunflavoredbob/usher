"""A connection Test has one overall deadline, so a save (which waits for
its Test) and the daily check finish soon when a service never answers,
and say the service did not answer instead of a bare "Timed out."."""
from __future__ import annotations

import asyncio

import pytest

import webui
from bot import connection_check_job as job
from settings import SettingsStore


class _Hangs:
    """A client whose ping never answers, like a host that drops packets."""

    def __init__(self, *a, **k):
        self.closed = False

    async def ping(self):
        await asyncio.sleep(3600)

    async def get_server_name(self, retries=3):
        await asyncio.sleep(3600)

    async def close(self):
        self.closed = True


@pytest.mark.parametrize("key, module, cls, label", [
    ("seerr", "webui", "SeerrClient", "Seerr"),
    ("radarr", "webui", "RadarrClient", "Radarr"),
    ("sonarr", "webui", "SonarrClient", "Sonarr"),
    ("tautulli", "tautulli", "TautulliClient", "Tautulli"),
    ("sabnzbd", "sabnzbd", "SabnzbdClient", "SABnzbd"),
])
async def test_a_test_that_gets_no_answer_stops_at_the_deadline(
        monkeypatch, key, module, cls, label):
    import importlib
    made = []
    monkeypatch.setattr(importlib.import_module(module), cls,
                        lambda *a, **k: made.append(_Hangs()) or made[-1])
    monkeypatch.setattr(webui, "PING_DEADLINE_S", 0.05)
    ok, detail = await asyncio.wait_for(
        webui._ping_connection(key, "http://192.0.2.10:7878", "k" * 32), 5)
    assert ok is False
    assert detail == (f"{label} did not answer within 0.05 seconds. Check it "
                      "is running and the address is right.")
    assert made[0].closed


async def test_a_plex_test_that_gets_no_answer_stops_at_the_deadline(monkeypatch):
    import plex_server
    monkeypatch.setattr(plex_server, "PlexServerClient", _Hangs)
    monkeypatch.setattr(webui, "PING_DEADLINE_S", 0.05)
    ok, detail = await asyncio.wait_for(
        webui._ping_connection("plex", "http://192.0.2.10:32400", "t" * 20), 5)
    assert ok is False
    assert detail.startswith("The Plex server did not answer within 0.05 seconds.")


def test_the_deadline_fits_a_save():
    # A save waits for its Test, so the Admin waits at most this long.
    assert webui.PING_DEADLINE_S <= 20


def test_the_daily_check_cap_is_only_a_backstop():
    # The Test's own deadline must fire first, so a down host reads as
    # "did not answer", not the daily check's "Timed out.".
    assert job.TEST_TIMEOUT_S > webui.PING_DEADLINE_S


async def test_the_daily_check_records_the_tests_own_no_answer_line(
        tmp_path, monkeypatch):
    store = SettingsStore(tmp_path / "settings.json")
    store.settings.radarr_url = "http://192.0.2.10:7878"
    store.settings.radarr_api_key = "k" * 32
    monkeypatch.setattr(webui, "RadarrClient", _Hangs)
    monkeypatch.setattr(webui, "PING_DEADLINE_S", 0.05)
    assert await job.run_pass(store) is True
    item = store.settings.test_results["radarr"]
    assert item["ok"] is False
    assert item["detail"].startswith("Radarr did not answer within")

