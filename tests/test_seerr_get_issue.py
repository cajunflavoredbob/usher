"""Tests for SeerrClient.get_issue comment-thread parsing (v0.11.23).

Seerr stores the original report as comments[0] and the reply thread as the
rest. get_issue must split them: comments[0] -> description, the rest ->
the `comments` list (author/message/timestamp). Previously the whole thread
after comments[0] was discarded, so the ticket view never showed replies.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import seerr
from seerr import SeerrClient


def _client(monkeypatch, payload: dict) -> SeerrClient:
    """SeerrClient whose execute() returns `payload` as the issue JSON."""
    c = SeerrClient("http://seerr.example:5056", "api-key", timeout=10.0)

    async def fake_execute(*args, **kwargs):
        return SimpleNamespace(json=lambda: payload)

    monkeypatch.setattr(seerr, "execute", fake_execute)
    return c


def _payload(comments):
    return {
        "id": 42,
        "issueType": 1,
        "status": 1,
        "createdAt": "2026-06-16T00:00:00.000Z",
        "media": {"tmdbId": 123, "mediaType": "movie"},
        "createdBy": {"displayName": "User2", "plexUsername": "user2"},
        "comments": comments,
    }


async def test_first_comment_is_description_rest_is_thread(monkeypatch):
    c = _client(monkeypatch, _payload([
        {"message": "Michael won't play", "user": {"displayName": "User2"},
         "createdAt": "2026-06-16T00:00:00.000Z"},
        {"message": "looking into it", "user": {"displayName": "User1"},
         "createdAt": "2026-06-16T01:00:00.000Z"},
        {"message": "any update?", "user": {"displayName": "User2"},
         "createdAt": "2026-06-16T02:00:00.000Z"},
    ]))
    issue = await c.get_issue(42)
    assert issue.description == "Michael won't play"
    assert [(x.author, x.message) for x in issue.comments] == [
        ("User1", "looking into it"),
        ("User2", "any update?"),
    ]
    # Timestamps preserved, oldest-first (Seerr order).
    assert issue.comments[0].created_at == "2026-06-16T01:00:00.000Z"


async def test_plex_username_fallback_for_author(monkeypatch):
    c = _client(monkeypatch, _payload([
        {"message": "report", "user": {"displayName": "User2"}},
        {"message": "reply", "user": {"plexUsername": "user1_plex"}},
    ]))
    issue = await c.get_issue(42)
    assert issue.comments[0].author == "user1_plex"


async def test_missing_user_yields_question_mark(monkeypatch):
    c = _client(monkeypatch, _payload([
        {"message": "report"},
        {"message": "reply with no user"},
    ]))
    issue = await c.get_issue(42)
    assert issue.comments[0].author == "?"


async def test_empty_thread_comments_skipped(monkeypatch):
    c = _client(monkeypatch, _payload([
        {"message": "report", "user": {"displayName": "User2"}},
        {"message": "   ", "user": {"displayName": "User1"}},   # whitespace-only
        {"message": "real reply", "user": {"displayName": "User1"}},
    ]))
    issue = await c.get_issue(42)
    assert [x.message for x in issue.comments] == ["real reply"]


async def test_no_comments_means_empty(monkeypatch):
    c = _client(monkeypatch, _payload([]))
    issue = await c.get_issue(42)
    assert issue.description == ""
    assert issue.comments == []


async def test_only_original_report_no_replies(monkeypatch):
    c = _client(monkeypatch, _payload([
        {"message": "just the report", "user": {"displayName": "User2"}},
    ]))
    issue = await c.get_issue(42)
    assert issue.description == "just the report"
    assert issue.comments == []


async def test_keeps_reporter_and_newest_commenter_ids(monkeypatch):
    p = _payload([
        {"message": "broken", "user": {"id": 5, "displayName": "User2"}},
        {"message": "on it", "user": {"id": 1, "displayName": "Admin"}},
    ])
    p["createdBy"] = {"id": 5, "displayName": "User2"}
    issue = await _client(monkeypatch, p).get_issue(42)
    assert issue.created_by_id == 5
    assert issue.last_comment_user_id == 1


async def test_ids_are_none_when_seerr_omits_them(monkeypatch):
    issue = await _client(monkeypatch, _payload([
        {"message": "broken", "user": {"displayName": "User2"}},
    ])).get_issue(42)
    assert issue.created_by_id is None
    assert issue.last_comment_user_id is None


async def test_every_comment_keeps_its_writer_id_and_trimmed_text_original_report_first(monkeypatch):
    issue = await _client(monkeypatch, _payload([
        {"message": " broken ", "user": {"id": 5}},
        {"message": "on it", "user": {"id": 1}},
        {"message": "no user"},
        {"message": "   ", "user": {"id": 7}},
    ])).get_issue(42)
    assert issue.comment_writers == [
        (5, "broken"), (1, "on it"), (None, "no user"), (7, "")]
