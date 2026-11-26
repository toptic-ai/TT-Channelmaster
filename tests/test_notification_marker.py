"""Tests for channelmaster/notification_marker.py."""

from __future__ import annotations

import threading
import time

import httpx

from channelmaster.notification_marker import NotificationMarker, make_on_ack


class _StubTokenManager:
    def __init__(self, token: str | None = "tok-123"):
        self._token = token

    def get_token(self, agent_name: str) -> str:
        if self._token is None:
            raise RuntimeError("no token")
        return self._token


def test_make_on_ack_returns_none_when_marker_is_none():
    assert make_on_ack(None) is None


def test_make_on_ack_ignores_events_without_notification_id():
    """No notification_id → no HTTP call."""
    called = threading.Event()

    class _Marker:
        def mark_read(self, agent_name, notification_id):
            called.set()

    cb = make_on_ack(_Marker())
    cb("agent", {"seq": 1, "event_type": "message"})
    # Give the (never-submitted) task a moment just in case.
    assert not called.wait(timeout=0.05)


def test_make_on_ack_forwards_notification_id():
    seen: list[tuple[str, str]] = []

    class _Marker:
        def mark_read(self, agent_name, notification_id):
            seen.append((agent_name, notification_id))

    cb = make_on_ack(_Marker())
    cb("researcher", {"seq": 1, "notification_id": "4250"})
    assert seen == [("researcher", "4250")]


def test_marker_fires_patch_against_tt_url(monkeypatch):
    """End-to-end: mark_read should PATCH /notifications/<id>/ with is_read=True."""
    captured: dict = {}

    def _fake_patch(url, headers=None, json=None, timeout=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        class _Resp:
            status_code = 200
            text = ""
        return _Resp()

    monkeypatch.setattr(httpx, "patch", _fake_patch)

    marker = NotificationMarker(
        tt_url="https://tt.example.com/api/v1",
        token_manager=_StubTokenManager(token="tok-abc"),
    )
    try:
        marker.mark_read("agent-x", "4250")
        # Wait for the thread-pool worker to run.
        for _ in range(50):
            if "url" in captured:
                break
            time.sleep(0.02)
    finally:
        marker.stop()

    assert captured["url"] == "https://tt.example.com/api/v1/notifications/4250/"
    assert captured["headers"] == {"Authorization": "Bearer tok-abc"}
    assert captured["json"] == {"is_read": True}


def test_marker_swallows_token_errors(monkeypatch):
    """Token-fetch failure must not propagate — marking read is housekeeping."""
    called = threading.Event()

    def _fake_patch(*a, **kw):
        called.set()
        class _Resp:
            status_code = 200
            text = ""
        return _Resp()

    monkeypatch.setattr(httpx, "patch", _fake_patch)

    marker = NotificationMarker(
        tt_url="https://tt.example.com/api/v1",
        token_manager=_StubTokenManager(token=None),
    )
    try:
        marker.mark_read("agent-x", "4250")
        # No token → no HTTP call.
        assert not called.wait(timeout=0.1)
    finally:
        marker.stop()


def test_marker_rejects_non_numeric_notification_id(monkeypatch):
    """URL construction does no escaping — only accept pure digits."""
    called = threading.Event()
    monkeypatch.setattr(
        httpx, "patch",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not call")),
    )
    marker = NotificationMarker(
        tt_url="https://tt.example.com/api/v1",
        token_manager=_StubTokenManager(),
    )
    try:
        marker.mark_read("agent-x", "../../../etc/passwd")
        marker.mark_read("agent-x", "123abc")
        marker.mark_read("agent-x", "10/extra")
        assert not called.wait(timeout=0.05)
    finally:
        marker.stop()


def test_marker_skips_submissions_after_stop(monkeypatch):
    """Late acks arriving during shutdown must not crash the reader thread."""
    called = threading.Event()
    monkeypatch.setattr(
        httpx, "patch",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not call")),
    )
    marker = NotificationMarker(
        tt_url="https://tt.example.com/api/v1",
        token_manager=_StubTokenManager(),
    )
    marker.stop()
    # Must not raise, must not submit.
    marker.mark_read("agent-x", "4250")
    assert not called.wait(timeout=0.05)


def test_marker_ignores_empty_notification_id(monkeypatch):
    called = threading.Event()
    monkeypatch.setattr(
        httpx, "patch",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not call")),
    )
    marker = NotificationMarker(
        tt_url="https://tt.example.com/api/v1",
        token_manager=_StubTokenManager(),
    )
    try:
        marker.mark_read("agent-x", "")
        assert not called.wait(timeout=0.05)
    finally:
        marker.stop()
