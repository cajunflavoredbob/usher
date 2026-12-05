"""The Bazarr page's Languages for every title section: Always get and Default
for users. Reuses the language panel's Bazarr mock and app."""
from __future__ import annotations

from settings import Settings
from tests.test_bazarr_languages_panel import (  # noqa: F401 (fixtures)
    CSRF, FakeUsers, _cookies, env)


async def _save(c, always=(), default="", csrf=CSRF):
    return await c.post("/admin/bazarr/defaults", cookies=_cookies(),
                        data={"csrf_token": csrf, "always": list(always),
                              "default": default})


async def test_the_page_shows_always_get_and_default_for_users(env):
    env.bazarr.enabled = {"en", "fr"}
    env.store.settings.bazarr_always_get = ["fr"]
    env.store.settings.bazarr_default_language = "en"
    html = await (await env.get("/admin/bazarr", cookies=_cookies())).text()
    assert "Always get" in html and "Default for users" in html
    assert 'name="always" value="fr" checked' in html
    assert 'name="always" value="en">' in html
    assert '<option value="en" selected>' in html
    assert 'name="always" value="de"' not in html


async def test_saving_stores_both_settings_and_writes_nothing_to_bazarr(env):
    env.bazarr.enabled = {"en", "fr"}
    r = await _save(env, ["fr", "en"], "fr")
    assert r.status == 200
    assert "Saved." in await r.text()
    assert env.store.settings.bazarr_always_get == ["en", "fr"]
    assert env.store.settings.bazarr_default_language == "fr"
    assert env.bazarr.posts() == []
    reloaded = Settings.from_dict(env.store.settings.to_dict())
    assert reloaded.bazarr_always_get == ["en", "fr"]
    assert reloaded.bazarr_default_language == "fr"


async def test_always_get_may_be_empty_and_the_default_may_be_none(env):
    env.store.settings.bazarr_always_get = ["en"]
    env.store.settings.bazarr_default_language = "en"
    r = await _save(env, [], "")
    assert r.status == 200
    assert env.store.settings.bazarr_always_get == []
    assert env.store.settings.bazarr_default_language == ""


async def test_a_language_bazarr_has_not_enabled_is_refused(env):
    env.bazarr.enabled = {"en"}
    for always, default in ((["de"], ""), ([], "de"), (["xx"], "")):
        r = await _save(env, always, default)
        assert r.status == 400
    assert env.store.settings.bazarr_always_get == []


async def test_a_saved_language_bazarr_switched_off_can_be_kept_or_cleared(env):
    env.bazarr.enabled = {"en"}
    env.store.settings.bazarr_always_get = ["fr"]
    html = await (await env.get("/admin/bazarr", cookies=_cookies())).text()
    assert "French (not enabled in Bazarr)" in html
    assert (await _save(env, ["fr"], "")).status == 200
    assert (await _save(env, [], "")).status == 200
    assert env.store.settings.bazarr_always_get == []


async def test_a_bad_csrf_token_is_refused_and_nothing_changes(env):
    r = await _save(env, ["en"], "en", csrf="wrong")
    assert r.status == 403
    assert env.store.settings.bazarr_always_get == []


async def test_a_signed_out_post_changes_nothing(env):
    r = await env.post("/admin/bazarr/defaults", allow_redirects=False,
                       data={"csrf_token": CSRF, "always": ["en"]})
    assert r.status in (302, 303, 401, 403)
    assert env.store.settings.bazarr_always_get == []


async def test_with_bazarr_down_the_section_says_so_and_the_save_is_refused(env):
    env.bazarr.down = True
    html = await (await env.get("/admin/bazarr", cookies=_cookies())).text()
    assert "Could not read Bazarr" in html
    assert "Languages for every title" not in html
    r = await _save(env, ["en"], "en")
    assert r.status == 502
    assert env.store.settings.bazarr_always_get == []


async def test_the_connection_form_still_saves_with_bazarr_down(env):
    env.bazarr.down = True
    r = await env.post("/admin/bazarr", cookies=_cookies(), data={
        "csrf_token": CSRF, "bazarr_url": "http://bazarr.test",
        "bazarr_api_key": "k", "bazarr_searches_per_pass": "5"})
    assert r.status == 200
    assert env.store.settings.bazarr_searches_per_pass == 5


def test_hand_edited_settings_with_junk_language_values_load_as_empty():
    s = Settings.from_dict({"bazarr_always_get": "en",
                            "bazarr_default_language": 5})
    assert s.bazarr_always_get == [] and s.bazarr_default_language == ""
