"""PTB handler test harness.

Builds fake Update + CallbackContext objects with the shape real handlers
expect. Doesn't attempt to mock the full PTB Application; that's heavy and
not what handler tests need. Just the surface area handlers actually touch.

Usage:
    from tests._handler_harness import make_update, make_ctx

    upd = make_update(callback_data="tkr:42", user_id=999)
    ctx = make_ctx(admin_id=999)
    await some_handler(upd, ctx)
    assert upd.callback_query.edits[0]["text"].startswith("Ticket #42")
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock

from telegram.error import BadRequest

from seerr import Quota, QuotaBucket
from sonarr import FixScope, SonarrEpisode, SonarrSeries
from http_util import TransientAPIError
from store import Link


# --- Telegram object fakes --------------------------------------------------

def make_message(text: str = "", message_id: int = 100, chat_id: int = 100):
    """Fake telegram.Message. Records reply_text + edit_message_text calls.
    Like real PTB, reply_text returns the newly sent Message (a fresh fake
    with its own message_id) and edit_message_text returns the edited
    message itself, so handlers that record the result (button-gate
    bookkeeping) see realistic objects."""
    reply_calls: list[dict] = []
    edit_calls: list[dict] = []

    async def reply_text(text, **kwargs):
        reply_calls.append({"text": text, **kwargs})
        return make_message(message_id=message_id + len(reply_calls),
                            chat_id=chat_id)

    msg = SimpleNamespace(
        text=text,
        message_id=message_id,
        chat_id=chat_id,
        reply_text=reply_text,
        reply_calls=reply_calls,
        edit_calls=edit_calls,
        delete=AsyncMock(),
    )

    async def edit_message_text(text, **kwargs):
        edit_calls.append({"text": text, **kwargs})
        return msg

    msg.edit_message_text = edit_message_text
    return msg


def make_scope(*, season: Optional[int] = 1) -> FixScope:
    """A whole-scope Fix's scope holding one episode file (the one-file
    count line "1 episode file across 1 season")."""
    episode = SonarrEpisode(id=1, season=1, episode=1, title="Pilot",
                            has_file=True, episode_file_id=9)
    return FixScope(series=SonarrSeries(id=8, title="Show"), season=season,
                    episodes=[episode])


def make_callback_query(data: str, *, user_id: int, chat_id: int = 100,
                       message_id: int = 200):
    """Fake telegram.CallbackQuery. Records answer/edit_message_text/
    edit_message_reply_markup calls."""
    answers: list[tuple[str, bool]] = []
    edits: list[dict] = []
    markup_edits: list[Any] = []

    async def answer(text: str = "", show_alert: bool = False):
        # Set query.one_answer_only to make a second answer fail as
        # Telegram's does (BadRequest).
        if query.one_answer_only and answers:
            raise BadRequest("Query is already answered")
        answers.append((text, show_alert))

    msg = make_message(message_id=message_id, chat_id=chat_id)

    async def edit_message_text(text, **kwargs):
        edits.append({"text": text, **kwargs})
        # Real PTB returns the edited Message (same id as the source).
        return msg

    async def edit_message_reply_markup(reply_markup=None, **kwargs):
        markup_edits.append(reply_markup)
    query = SimpleNamespace(
        data=data,
        from_user=SimpleNamespace(id=user_id),
        message=msg,
        one_answer_only=False,
        answer=answer,
        edit_message_text=edit_message_text,
        edit_message_reply_markup=edit_message_reply_markup,
        answers=answers,
        edits=edits,
        markup_edits=markup_edits,
    )
    return query


def make_update(*, text: Optional[str] = None, callback_data: Optional[str] = None,
                user_id: int = 42, chat_id: int = 100, message_id: int = 100):
    """Fake telegram.Update.

    Either `text` (for a MessageHandler-style update) or `callback_data`
    (for a CallbackQueryHandler-style update); not both.
    """
    eff_user = SimpleNamespace(id=user_id)
    eff_chat = SimpleNamespace(id=chat_id, type="private")
    if callback_data is not None:
        q = make_callback_query(callback_data, user_id=user_id, chat_id=chat_id,
                                message_id=message_id)
        return SimpleNamespace(
            callback_query=q, effective_user=eff_user, effective_chat=eff_chat,
            effective_message=q.message, message=q.message,
        )
    msg = make_message(text=text or "", message_id=message_id, chat_id=chat_id)
    return SimpleNamespace(
        callback_query=None, effective_user=eff_user, effective_chat=eff_chat,
        effective_message=msg, message=msg,
    )


# --- Context fakes ----------------------------------------------------------

def make_link(*, telegram_id: int = 42, plex_token: str = "plex-abc",
                 plex_username: str = "user1plex",
                 decrypt_failed: bool = False, seerr_id: int = 7,
                 plex_account_id: Optional[int] = None) -> Link:
    return Link(
        telegram_id=telegram_id,
        seerr_id=seerr_id,
        seerr_display="User1",
        plex_token=None if decrypt_failed else plex_token,
        plex_uuid="uuid-abc",
        plex_username=plex_username,
        plex_token_decrypt_failed=decrypt_failed,
        plex_account_id=plex_account_id,
    )


def make_tv_quota(limit: int, days: int = 30) -> Quota:
    """A Quota whose series bucket holds `limit` seasons per `days` days and
    whose movie bucket has no limit."""
    none = QuotaBucket(days=0, limit=0, used=0, remaining=None,
                       restricted=False)
    return Quota(movie=none, tv=QuotaBucket(
        days=days, limit=limit, used=0, remaining=limit, restricted=False))


def make_ctx(*, admin_id: int = 999, user_data: Optional[dict] = None,
             bot_data_overrides: Optional[dict] = None,
             link: Optional[Link] = None):
    """Fake CallbackContext with sensible bot_data defaults.

    seerr/radarr/sonarr clients are SimpleNamespaces of AsyncMocks so tests
    can override return values via `ctx.bot_data["seerr"].get_issue.return_value = ...`
    or use `.side_effect = SomeException`.

    `link` (if provided) is what `store.get(telegram_id)` returns; default
    None means "user is unlinked."
    """
    seerr = SimpleNamespace(
        get_issue=AsyncMock(),
        get_media_title=AsyncMock(return_value=("Movie Title", "2026")),
        get_media_result=AsyncMock(return_value=None),
        get_media_url=AsyncMock(return_value=None),
        get_requester_ids=AsyncMock(return_value=set()),
        get_media_rating_key=AsyncMock(return_value=None),
        get_tv_seasons=AsyncMock(return_value=([], 12345)),
        list_issues=AsyncMock(return_value=([], 0)),
        add_issue_comment=AsyncMock(),
        resolve_issue=AsyncMock(),
        search=AsyncMock(return_value=[]),
        create_request=AsyncMock(),
        list_requests=AsyncMock(return_value=([], 0)),
        delete_request=AsyncMock(),
        get_tv_season_availability=AsyncMock(return_value=[]),
        # Unlimited by default: a bare AsyncMock here once rendered MagicMock
        # reprs into the user-visible quota line without any test noticing.
        get_quota=AsyncMock(return_value=Quota(
            movie=QuotaBucket(days=0, limit=0, used=0, remaining=None,
                              restricted=False),
            tv=QuotaBucket(days=0, limit=0, used=0, remaining=None,
                           restricted=False))),
        get_my_permissions=AsyncMock(return_value=0),
        discover=AsyncMock(return_value=[]),
        genres=AsyncMock(return_value=[]),
        discover_genre=AsyncMock(return_value=[]),
        similar_titles=AsyncMock(return_value=[]),
        # Default: id-based requester resolution is "unavailable" so handler
        # tests exercise the username fallback unless they stub these.
        get_request=AsyncMock(side_effect=RuntimeError("not stubbed")),
        get_admin_user_id=AsyncMock(return_value=None),
        public_url="http://seerr.example",
    )
    radarr = SimpleNamespace(
        auto_fix=AsyncMock(),
        mark_failed=AsyncMock(),
        movie_has_file=AsyncMock(return_value=False),
        get_movie_by_tmdb=AsyncMock(return_value=None),
        get_queue_progress=AsyncMock(return_value=None),
    )
    sonarr = SimpleNamespace(
        auto_fix_episode=AsyncMock(),
        mark_failed_episode=AsyncMock(),
        episode_has_file=AsyncMock(return_value=False),
        get_series_by_tvdb=AsyncMock(return_value=None),
        get_queue_progress=AsyncMock(return_value=None),
        describe_episode=AsyncMock(return_value=""),
        describe_scope=AsyncMock(return_value=""),
        read_scope=AsyncMock(),
        auto_fix_scope=AsyncMock(),
        mark_failed_scope=AsyncMock(),
    )
    store = SimpleNamespace(
        get=AsyncMock(return_value=link),
        find_by_seerr_id=AsyncMock(return_value=None),
        set_plex_account_id=AsyncMock(return_value=True),
        saved_plex_account_ids=AsyncMock(return_value=set()),
        add_subscription=AsyncMock(return_value=True),
        set_subscription_label=AsyncMock(),
        remove_subscription=AsyncMock(return_value=True),
        has_subscription=AsyncMock(return_value=False),
        remove_subscription_for_title=AsyncMock(return_value=False),
        list_subscriptions=AsyncMock(return_value=[]),
        pop_subscribers=AsyncMock(return_value=[]),
        is_following=AsyncMock(return_value=False),
        add_follow=AsyncMock(return_value=True),
        set_follow_info=AsyncMock(),
        remove_follow=AsyncMock(return_value=True),
        remove_follow_by_id=AsyncMock(return_value=True),
        list_follows=AsyncMock(return_value=[]),
        add_progress_card=AsyncMock(return_value=1),
        list_progress_cards=AsyncMock(return_value=[]),
        find_progress_cards=AsyncMock(return_value=[]),
        update_progress_card=AsyncMock(),
        restart_progress_card_timeout=AsyncMock(),
        delete_progress_card=AsyncMock(),
        set_autofix_message=AsyncMock(),
        set_autofix_progress=AsyncMock(),
        mark_autofix_bumped=AsyncMock(),
        add_pending_autofix=AsyncMock(return_value=1),
        log_autofix=AsyncMock(),
        release_autofix=AsyncMock(),
        recent_fix_event=AsyncMock(return_value=None),
        mark_autofix_repeat=AsyncMock(),
        find_by_plex_username=AsyncMock(return_value=None),
        upsert_failed_retry=AsyncMock(return_value="2099-01-01 00:00:00"),
        count_autofix_24h=AsyncMock(return_value=0),
        unlink=AsyncMock(return_value=True),
        get_share_expiry=AsyncMock(return_value=None),
        list_share_expiries=AsyncMock(return_value=[]),
        set_share_expiry=AsyncMock(),
        clear_share_expiry=AsyncMock(return_value=False),
        get_ticket_followup=AsyncMock(return_value=None),
        mark_ticket_followup_answered=AsyncMock(),
        clear_ticket_followup_answered=AsyncMock(),
        mark_ticket_followup_closed=AsyncMock(),
    )
    bot_data: dict = {
        "admin_id": admin_id,
        "store": store,
        "seerr": seerr,
        "radarr": radarr,
        "sonarr": sonarr,
        "http_port": 8765,
        "allowlist": {admin_id},
        "settings_store": SimpleNamespace(
            settings=SimpleNamespace(daily_autofix_limit=3,
                                     autofix_add_new_linked=False,
                                     allowed_autofix_telegram_ids=[],
                                     sabnzbd_boost="off",
                                     tg_notify_requester=True,
                                     tg_notify_admin_requests=True,
                                     tg_notify_admin_failed=True,
                                     tg_notify_issues=True,
                                     tg_notify_subscriptions=True,
                                     tg_notify_follows=True,
                                     digest_enabled=False,
                                     coming_soon_enabled=False,
                                     daily_on=True,
                                     daily_hour=18,
                                     weekly_on=True,
                                     weekly_day=6,
                                     weekly_hour=18,
                                     monthly_on=True,
                                     monthly_when="start",
                                     monthly_hour=18,
                                     time_zone="",
                                     auto_retry_failed=False,
                                     auto_retry_tries=3,
                                     seerr_public_url=""),
        ),
        "sabnzbd": None,
        # invite/uninvite tests stub return values per-test; a default here
        # keeps handlers from KeyErroring when they reach for the client.
        "plex": AsyncMock(),
    }
    # A Link's own token gets no answer from plex.tv unless a test sets one, so
    # a Link with no account id is matched by name.
    bot_data["plex"].get_user.side_effect = TransientAPIError("unreachable")
    if bot_data_overrides:
        bot_data.update(bot_data_overrides)

    bot = SimpleNamespace(send_message=AsyncMock(), send_photo=AsyncMock(),
                          edit_message_text=AsyncMock())
    application = SimpleNamespace(bot_data=bot_data, bot=bot)
    return SimpleNamespace(
        bot_data=bot_data,
        user_data=user_data if user_data is not None else {},
        application=application,
        bot=bot,
    )
