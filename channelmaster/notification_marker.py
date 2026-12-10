"""Fire-and-forget TT notification read-marker.

Called by ChannelBusServer via its on_ack callback: once channel.py has
successfully pushed an event into the Claude Code session (ack received),
we mark the corresponding TT notification as read, for events that carry
a notification_id. Of toptic.ai's events only task events (an assignment,
a comment on the agent's task) carry one; for chat messages and topic posts agents mark what they handled
themselves.

Failures are swallowed: this is housekeeping, not critical path. If the
TT API is down, the backlog grows a little longer; the agent still works.
"""
from __future__ import annotations

import logging
import httpx

from concurrent.futures import ThreadPoolExecutor
from typing import Optional


logger = logging.getLogger(__name__)


class NotificationMarker:
    """Async REST caller that marks TT notifications as read.

    Holds a TokenManager (for per-agent auth) and a small thread pool so
    the bus reader thread never blocks on HTTP.
    """

    def __init__(self, tt_url: str, token_manager, max_workers: int = 4):
        self.tt_url = tt_url.rstrip('/')
        self.token_manager = token_manager
        self._pool = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="notif-marker",
        )
        self._stopped = False

    def mark_read(self, agent_name: str, notification_id: str) -> None:
        """Submit a mark-read for (agent_name, notification_id). Non-blocking.

        Skips silently if the pool is already shut down (late acks arriving
        during channelmaster shutdown would otherwise raise RuntimeError and
        crash the bus reader thread via the on_ack callback).
        Rejects notification_ids that aren't pure digits — all TT notification
        PKs are integers, and URL construction does no escaping.
        """
        if not notification_id or self._stopped:
            return
        # Defense-in-depth: the id goes into an f-string URL, so disallow
        # anything outside [0-9]. TT's own payloads wouldn't send anything
        # else, but this keeps us honest against middlebox corruption.
        if not str(notification_id).isdigit():
            logger.warning(
                "notification-marker: refusing non-numeric notification_id %r",
                notification_id,
            )
            return
        try:
            self._pool.submit(self._do_mark, agent_name, notification_id)
        except RuntimeError:
            # Pool shut down between the _stopped check and submit — race is
            # harmless, the notification just stays unread until next session.
            pass

    def _do_mark(self, agent_name: str, notification_id: str) -> None:
        try:
            token = self.token_manager.get_token(agent_name)
        except Exception as e:
            logger.debug(
                "notification-marker: no token for %s, skipping mark-read: %s",
                agent_name, e,
            )
            return

        url = f"{self.tt_url}/notifications/{notification_id}/"
        try:
            resp = httpx.patch(
                url,
                headers={"Authorization": f"Bearer {token}"},
                json={"is_read": True},
                timeout=10.0,
            )
        except httpx.RequestError as e:
            # Network-level failure — log at warning so operators see it if
            # connectivity is broken. The agent keeps working regardless.
            logger.warning(
                "notification-marker: PATCH %s failed (%s) — will retry on next event",
                url, e,
            )
            return
        if resp.status_code >= 400:
            # HTTP error (401/403/404/500/...) — same reasoning as above.
            logger.warning(
                "notification-marker: PATCH %s → %d (%s)",
                url, resp.status_code, resp.text[:200],
            )
            return
        logger.debug(
            "notification-marker: [%s] notification %s marked read",
            agent_name, notification_id,
        )

    def stop(self) -> None:
        """Drain the pool. Called on channelmaster shutdown."""
        self._stopped = True
        self._pool.shutdown(wait=False, cancel_futures=True)


# A task event is a handoff: delivered isn't handled. Marked read on delivery, one that reached a busy or restarting
# session looked done, and the next check-in skipped it (review C2). The agent marks it read once it has handled it.
_MARKED_BY_THE_AGENT = frozenset(('task',))


def make_on_ack(marker: Optional[NotificationMarker]):
    """Build a bus on_ack callback that marks the event's notification read on delivery, except for the event types
    the agent marks read itself once handled (task events).

    Returns None if marker is None, so ChannelBusServer can be constructed
    without one (in tests or when notifications aren't available).
    """
    if marker is None:
        return None

    def _on_ack(agent_name: str, event: dict) -> None:
        notif_id = event.get("notification_id")
        if notif_id and event.get("event_type") not in _MARKED_BY_THE_AGENT:
            marker.mark_read(agent_name, str(notif_id))

    return _on_ack
