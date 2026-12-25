"""Tests for event classification and wake_on matching."""

import pytest

from channelmaster.event_router import (
    Urgency,
    classify_event,
    matches_wake_on,
)


# Placeholder TT username for the sample events and payloads below.
SAMPLE_USERNAME = 'bob'


def _evt(content_type, **content):
    """Build a raw WebSocket event envelope in TT's shape."""
    return {
        'type': 'event',
        'data': {
            'type': content_type,
            'content': content,
        },
    }


def _msg(text, author='alice'):
    return _evt('message',
                message=text,
                author_information={'username': author})


# classify_event


def _msg_with_mentions(text, mentions, author='alice'):
    """A message as toptic.ai sends it: with the usernames it found mentioned."""
    return _evt('message', message=text, author_information={'username': author}, mentions=mentions)


def test_classify_mention_is_urgent():
    classification = classify_event('tt-manager', _msg_with_mentions('hey @tt-manager look at this',
                                                                     mentions=['tt-manager']))
    assert classification.urgency == Urgency.URGENT
    assert classification.event_type == 'mention'


def test_the_servers_mentions_decide_when_present():
    # Both texts contain '@tt-manager', but as part of a longer name or an address
    for text in ('@tt-manager2 only', 'mail x@tt-manager.example.com'):
        classification = classify_event('tt-manager', _msg_with_mentions(text, mentions=[]))
        assert classification.event_type == 'message', text
        assert classification.urgency == Urgency.HIGH, text


def test_a_mention_the_server_found_is_urgent_whatever_the_case():
    classification = classify_event('tt-reviewer@jakob',
                                    _msg_with_mentions('@TT-REVIEWER@JAKOB, please', mentions=['tt-reviewer@jakob']))
    assert classification.urgency == Urgency.URGENT
    assert classification.event_type == 'mention'


def test_without_mentions_the_text_alone_is_no_mention():
    """The text is never searched for the name: a message without `mentions` mentions nobody."""
    assert classify_event('tt-manager', _msg('hey @tt-manager look')).event_type == 'message'
    malformed = _evt('message', message='hey @tt-manager look', author_information={'username': 'alice'},
                     mentions='tt-manager')
    assert classify_event('tt-manager', malformed).event_type == 'message'


def test_classify_message_is_high():
    # All messages (human or agent) are HIGH. The agent sees the author in the
    # channel tag and decides for itself whether to care.
    classification = classify_event('tt-manager', _msg('hello there', author=SAMPLE_USERNAME))
    assert classification.urgency == Urgency.HIGH
    assert classification.event_type == 'message'
    assert classification.author == SAMPLE_USERNAME


def test_classify_agent_message_also_high():
    # No special-casing for agent authors — same as human messages.
    classification = classify_event('tt-manager', _msg('done', author='tt-developer'))
    assert classification.urgency == Urgency.HIGH


def test_classify_message_extracts_documents():
    """Document attachments propagate through to the Classification so the
    bus event (and ultimately the channel.py [Documents attached] block)
    can surface them to the agent."""
    docs = [
        {'pk': 1293, 'title': 'LEGACY_AGENT_BRANCHES.md'},
        {'pk': 1294, 'title': 'OLD_AGENT_WORK.md'},
    ]
    evt = _evt('message',
               message='here are the briefing docs',
               documents=docs,
               author_information={'username': SAMPLE_USERNAME})
    classification = classify_event('tt-manager', evt)
    assert classification.documents == docs


def test_classify_message_with_no_documents_yields_empty_list():
    classification = classify_event('tt-manager', _msg('plain message'))
    assert classification.documents == []


def test_classify_message_coerces_non_list_documents_to_empty():
    """Defensive: a malformed payload (string/None/dict) becomes []."""
    evt = _evt('message',
               message='broken payload',
               documents='not-a-list',
               author_information={'username': SAMPLE_USERNAME})
    classification = classify_event('tt-manager', evt)
    assert classification.documents == []


def test_classify_dm_is_urgent_when_group_type_is_friendship():
    """group_type=friendship → chat_kind=dm → URGENT even without @mention."""
    evt = _evt('message',
               message='hey just wanted to check in',
               group_type='friendship',
               author_information={'username': SAMPLE_USERNAME})
    classification = classify_event('tt-manager', evt)
    assert classification.urgency == Urgency.URGENT
    assert classification.event_type == 'dm'
    assert classification.chat_kind == 'dm'


def test_classify_explicit_group_message_stays_high():
    """group_type=explicit → chat_kind=group → HIGH (not URGENT)."""
    evt = _evt('message',
               message='team meeting at 3',
               group_type='explicit',
               author_information={'username': SAMPLE_USERNAME})
    classification = classify_event('tt-manager', evt)
    assert classification.urgency == Urgency.HIGH
    assert classification.event_type == 'message'
    assert classification.chat_kind == 'group'


def test_classify_agent_group_sets_agent_chat_kind():
    """group_type=agent → chat_kind=agent (agent-owner conversation)."""
    evt = _evt('message',
               message='please handle ticket 42',
               group_type='agent',
               author_information={'username': SAMPLE_USERNAME})
    classification = classify_event('tt-manager', evt)
    assert classification.chat_kind == 'agent'


def test_classify_reaction_is_low():
    # Reactions are visible to agents at LOW urgency.
    classification = classify_event('tt-manager',
                                    _evt('message_reaction',
                                         emoji='👍',
                                         author_information={'username': SAMPLE_USERNAME}))
    assert classification.urgency == Urgency.LOW
    assert classification.event_type == 'reaction'
    assert '👍' in classification.summary


def test_classify_task_is_high():
    classification = classify_event('tt-developer',
                                    _evt('task',
                                         author_information={'username': SAMPLE_USERNAME}))
    assert classification.urgency == Urgency.HIGH
    assert classification.event_type == 'task'


def test_classify_notification_is_medium():
    classification = classify_event('tt-manager',
                                    _evt('notification', text='kanban board updated'))
    assert classification.urgency == Urgency.MEDIUM


def test_classify_malformed_does_not_raise():
    bad = {'type': 'event', 'data': 'not-a-json-string'}
    classification = classify_event('tt-manager', bad)
    assert classification.urgency == Urgency.IGNORE


def test_classify_post_request_is_high():
    # Topic post where someone assigned the agent as responder.
    evt = _evt('topic_post',
               post_type='user_request',
               status='awaiting_response',
               pk='99',
               topic='42',
               author_information={'username': SAMPLE_USERNAME},
               responder={'username': 'tt-manager'})
    classification = classify_event('tt-manager', evt)
    assert classification.urgency == Urgency.HIGH
    assert classification.event_type == 'post_request'
    # The summary names the requester and carries the topic/post IDs plus the
    # respond_to_post hint, so the agent can reply directly (commit baee2a4).
    assert SAMPLE_USERNAME in classification.summary
    assert 'topic 42' in classification.summary
    assert 'post #99' in classification.summary
    assert 'respond_to_post(post_id=99' in classification.summary


def _stream_evt(**part):
    """A message toptic.ai 0.20 sends while a reply is streaming: post_pk,
    status 'streaming' and post_type, plus one part; no pk, no author.
    `data` is a JSON string, as /ws/events/ sends it."""
    import json as _json
    content = {'post_pk': 99, 'status': 'streaming', 'post_type': 'ai_response', **part}
    return {'type': 'event', 'data': _json.dumps({'type': 'topic_post', 'content': content})}


# The shapes a post in progress publishes, one per kind of streamed part.
_STREAM_PARTS = {
    'answer delta': {'delta': 'Hel', 'seq': 1},
    'answer delta with due snapshot': {'delta': 'lo', 'seq': 2, 'snapshot': 'Hello'},
    'reasoning delta': {'reasoning': {'delta': 'Let me', 'seq': 1}},
    'reasoning replaced': {'reasoning': {'delta': '', 'seq': 2, 'snapshot': 'Rethinking'}},
    'stage': {'stage': 'thinking'},
    'machine stage': {'stage': 'machine_model_not_in_memory',
                      'machine_owner': {'username': 'alice', 'display_name': 'Alice'}},
    # The periodic snapshot: the full state on its own while the provider is silent.
    'heartbeat snapshot': {'seq': 2, 'snapshot': 'Hello',
                           'reasoning': {'seq': 2, 'snapshot': 'Rethinking'}},
}


def test_classify_topic_post_streaming_is_ignored():
    # A model streaming a response — never something to act on; the
    # completed post follows with its final status.
    evt = _evt('topic_post',
               post_type='ai_response',
               status='streaming',
               author_information={'username': 'system'})
    classification = classify_event('tt-manager', evt)
    assert classification.urgency == Urgency.IGNORE
    assert classification.event_type == 'topic_post'


def test_classify_every_0_20_stream_shape_is_ignored():
    for name, part in _STREAM_PARTS.items():
        classification = classify_event('tt-manager', _stream_evt(**part))
        assert classification.urgency == Urgency.IGNORE, name
        assert classification.event_type == 'topic_post', name
        assert classification.post_id == '99', name
        assert matches_wake_on(classification, None) is False, name


def test_classify_streaming_user_request_is_ignored():
    # The streaming status wins over the post type: a stream message is never a request.
    classification = classify_event('tt-manager', _stream_evt(post_type='user_request'))
    assert classification.urgency == Urgency.IGNORE


def test_classify_completed_topic_post_is_medium():
    # The finished post carries pk, topic and author.
    evt = _evt('topic_post',
               post_type='ai_response',
               status='completed',
               pk=99,
               topic=42,
               total_seq=2,
               author_information={'username': SAMPLE_USERNAME})
    classification = classify_event('tt-manager', evt)
    assert classification.urgency == Urgency.MEDIUM
    assert classification.event_type == 'topic_post'
    assert classification.post_id == '99'
    assert classification.topic_id == '42'
    assert classification.author == SAMPLE_USERNAME


# matches_wake_on


def test_wake_on_task_assigned_fires_on_task():
    classification = classify_event('tt-developer',
                                    _evt('task',
                                         action='assigned',
                                         author_information={'username': SAMPLE_USERNAME}))
    assert matches_wake_on(classification, ['task_assigned']) is True


def test_wake_on_task_action_survives_json_string_raw_data():
    """Real TT events carry `data` as a JSON string, not a dict — the raw
    field on Classification is the original envelope, so _p_task_action must
    decode it defensively instead of assuming a dict."""
    import json as _json
    envelope = {
        'type': 'event',
        'data': _json.dumps({
            'type': 'task',
            'content': {'action': 'assigned',
                        'author_information': {'username': SAMPLE_USERNAME}},
        }),
    }
    classification = classify_event('tt-developer', envelope)
    assert matches_wake_on(classification, ['task_assigned']) is True
    assert matches_wake_on(classification, ['task_completed']) is False


def test_wake_on_task_action_with_broken_json_returns_false():
    """Malformed raw.data must not crash matches_wake_on."""
    envelope = {'type': 'event', 'data': '{not valid json'}
    classification = classify_event('tt-developer', envelope)
    # classify_event itself returns 'unknown' for unparseable data, so the
    # event_type won't match 'task' anyway. Belt and braces: even if raw.data
    # were broken for a task-typed event, the predicate returns False.
    assert matches_wake_on(classification, ['task_assigned']) is False
    assert matches_wake_on(classification, None) is False


def test_wake_on_message_received_fires_on_human_message():
    classification = classify_event('tt-manager', _msg('hey', author=SAMPLE_USERNAME))
    assert matches_wake_on(classification, ['message_received']) is True


def test_wake_on_empty_list_matches_everything_non_ignore():
    classification = classify_event('tt-manager', _msg('hey', author=SAMPLE_USERNAME))
    assert matches_wake_on(classification, None) is True
    assert matches_wake_on(classification, []) is True


def test_wake_on_reaction_received():
    classification = classify_event('tt-manager',
                                    _evt('message_reaction',
                                         emoji='👍',
                                         author_information={'username': SAMPLE_USERNAME}))
    assert matches_wake_on(classification, ['reaction_received']) is True
    # Without reaction_received in wake_on, LOW events still match empty/None filters.
    assert matches_wake_on(classification, None) is True
    # But if wake_on is set to something else, reactions don't match.
    assert matches_wake_on(classification, ['task_assigned']) is False


def test_wake_on_post_request():
    evt = _evt('topic_post',
               post_type='user_request',
               status='awaiting_response',
               author_information={'username': SAMPLE_USERNAME},
               responder={'username': 'tt-manager'})
    classification = classify_event('tt-manager', evt)
    assert matches_wake_on(classification, ['post_request']) is True


# EventRouter dedup — TT occasionally broadcasts the same event on two
# internal channels; the router collapses repeats within a short window.


def _dedup_router():
    from channelmaster.event_router import EventRouter
    return EventRouter(
        ws_url='ws://localhost',
        roles={'manager': {}},
        token_manager=None,
        event_queues={'manager': None},
    )


def test_is_duplicate_blocks_back_to_back_repeat_within_window():
    from channelmaster.event_router import classify_event
    router = _dedup_router()
    evt = _msg('hello', author='tt-developer')
    # Give it a stable message_id so dedup has a key to remember.
    evt['data']['content']['pk'] = 1092

    c = classify_event('tt-manager', evt)
    assert router._is_duplicate('manager', c) is False
    assert router._is_duplicate('manager', c) is True


def test_is_duplicate_passes_through_events_without_message_id():
    """Events we can't key (no message_id) must never be deduped —
    otherwise a single unknown-shape event would suppress all later ones."""
    from channelmaster.event_router import Classification
    router = _dedup_router()
    c = Classification(urgency='low', event_type='unknown', message_id='')
    assert router._is_duplicate('manager', c) is False
    assert router._is_duplicate('manager', c) is False


def test_is_duplicate_allows_repeat_after_window_expires(monkeypatch):
    from channelmaster import event_router as er
    router = _dedup_router()
    evt = _msg('hello', author='tt-developer')
    evt['data']['content']['pk'] = 1092
    c = er.classify_event('tt-manager', evt)

    clock = [1000.0]
    monkeypatch.setattr(er.time, 'monotonic', lambda: clock[0])

    assert router._is_duplicate('manager', c) is False
    clock[0] += er.DEDUP_WINDOW_SECONDS + 1
    assert router._is_duplicate('manager', c) is False


def test_is_duplicate_evicts_cache_beyond_size_cap(monkeypatch):
    """Cache is bounded so a long-lived agent doesn't leak memory."""
    from channelmaster import event_router as er
    router = _dedup_router()
    cache = router._dedup_cache['manager']

    for msg_id in range(er.DEDUP_CACHE_SIZE + 50):
        evt = _msg(f'm{msg_id}', author='tt-developer')
        evt['data']['content']['pk'] = msg_id
        c = er.classify_event('tt-manager', evt)
        router._is_duplicate('manager', c)

    assert len(cache) <= er.DEDUP_CACHE_SIZE + 1


# EventRouter receive loop — logging of ignored events


class _FakeWebSocket:
    """Serves the auth handshake and then `events`, then stops the router."""

    def __init__(self, router, events):
        import json as _json
        self._router = router
        self._frames = [_json.dumps({'type': 'auth_required'}),
                        _json.dumps({'type': 'auth_ok', 'username': 'tt-manager'})]
        self._frames += [_json.dumps(e) for e in events]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def send(self, _frame):
        pass

    def recv(self, timeout=None):
        if self._frames:
            return self._frames.pop(0)
        self._router._stopping = True
        raise TimeoutError


def test_streaming_events_stay_out_of_the_info_log(monkeypatch, caplog):
    """A streaming reply sends a message per chunk; logging each one at INFO
    floods the log, so ignored events are dropped before the INFO line."""
    import logging
    from unittest.mock import MagicMock

    from channelmaster import event_router

    queue = MagicMock()
    token_manager = MagicMock()
    token_manager.get_token.return_value = 'test-token'
    router = event_router.EventRouter(
        ws_url='ws://localhost', roles={'manager': {'tt_username': 'tt-manager'}},
        token_manager=token_manager, event_queues={'manager': queue},
    )
    events = [_stream_evt(**part) for part in _STREAM_PARTS.values()]
    monkeypatch.setattr(event_router.ws_client, 'connect',
                        lambda *a, **kw: _FakeWebSocket(router, events))

    with caplog.at_level(logging.DEBUG, logger=event_router.logger.name):
        router._connect_and_listen('manager')

    info_lines = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    assert not any('topic_post' in line for line in info_lines), info_lines
    debug_lines = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
    assert sum('ignoring topic_post' in line for line in debug_lines) == len(events)
    queue.push.assert_not_called()


def test_an_event_that_cannot_be_classified_is_dropped_and_the_next_one_still_arrives(monkeypatch, caplog):
    """One unreadable event must not end the connection: the reconnect would lose it and what came after (C3)."""
    import json
    import logging
    from unittest.mock import MagicMock

    from channelmaster import event_router

    queue = MagicMock()
    token_manager = MagicMock()
    token_manager.get_token.return_value = 'test-token'
    router = event_router.EventRouter(
        ws_url='ws://localhost', roles={'manager': {'tt_username': 'tt-manager'}},
        token_manager=token_manager, event_queues={'manager': queue},
    )
    real_classify = event_router.classify_event

    def classify(agent, event_data):
        if 'boom' in json.dumps(event_data):
            raise TypeError('unexpected shape')
        return real_classify(agent, event_data)

    monkeypatch.setattr(event_router, 'classify_event', classify)
    first, second = _msg('boom', author='tt-developer'), _msg('@tt-manager after', author='tt-developer')
    first['data']['content']['group'] = 40
    first['data']['content']['pk'], second['data']['content']['pk'] = 1, 2
    monkeypatch.setattr(event_router.ws_client, 'connect', lambda *a, **kw: _FakeWebSocket(router, [first, second]))

    with caplog.at_level(logging.ERROR, logger=event_router.logger.name):
        router._connect_and_listen('manager')

    assert [c.message_id for c in (call.args[0] for call in queue.push.call_args_list)] == ['2']
    logged = [r.getMessage() for r in caplog.records if 'could not be classified' in r.getMessage()]
    assert len(logged) == 1
    # The event's shape and chat, not the user's text (chats are private)
    assert 'boom' not in logged[0]
    assert "data.type='message'" in logged[0] and 'chat=40' in logged[0]


def test_auth_ok_corrects_a_role_name_that_stood_in_for_the_identity(monkeypatch):
    """GET /me/ failed at boot, so the role name stood in; the websocket's auth_ok says who the token is (audit 10)."""
    from unittest.mock import MagicMock

    from channelmaster import event_router

    token_manager = MagicMock()
    token_manager.get_token.return_value = 'test-token'
    roles = {'manager': {'tt_username': 'manager'}}
    router = event_router.EventRouter(ws_url='ws://localhost', roles=roles, token_manager=token_manager,
                                      event_queues={'manager': MagicMock()})
    monkeypatch.setattr(event_router.ws_client, 'connect', lambda *a, **kw: _FakeWebSocket(router, []))

    router._connect_and_listen('manager')

    assert roles['manager']['tt_username'] == 'tt-manager'


# EventRouter reconnect — a catch-up for the connection gap


def _catch_up_router(monkeypatch, role_config):
    from unittest.mock import MagicMock
    from channelmaster import event_router

    queue = MagicMock()
    token_manager = MagicMock()
    token_manager.get_token.return_value = 'test-token'
    router = event_router.EventRouter(
        ws_url='ws://localhost', roles={'manager': {'tt_username': 'tt-manager', **role_config}},
        token_manager=token_manager, event_queues={'manager': queue},
    )

    def connect(*a, **kw):
        router._stopping = False
        return _FakeWebSocket(router, [])

    monkeypatch.setattr(event_router.ws_client, 'connect', connect)
    return router, queue


def _pushed(queue):
    return [call.args[0] for call in queue.push.call_args_list]


def test_first_connect_queues_no_catch_up(monkeypatch):
    router, queue = _catch_up_router(monkeypatch, {})
    router._connect_and_listen('manager')
    assert _pushed(queue) == []


def test_reconnect_queues_one_catch_up_for_the_gap(monkeypatch):
    from channelmaster.event_router import CATCH_UP_EVENT_TYPE, CATCH_UP_ORIGIN
    router, queue = _catch_up_router(monkeypatch, {})
    router._connect_and_listen('manager')
    gap_start = router._disconnected_at['manager']

    router._connect_and_listen('manager')

    [event] = _pushed(queue)
    assert event.event_type == CATCH_UP_EVENT_TYPE
    assert event.origin == CATCH_UP_ORIGIN
    assert event.urgency == Urgency.HIGH
    assert gap_start.isoformat(timespec='seconds') in event.body
    assert 'list_notifications(type="message")' in event.body
    assert 'Session resume' in event.body


def test_reconnect_of_an_on_demand_role_queues_no_catch_up(monkeypatch):
    router, queue = _catch_up_router(monkeypatch, {'mode': 'on_demand'})
    router._connect_and_listen('manager')
    router._connect_and_listen('manager')
    assert _pushed(queue) == []


class _Clock:
    """Stands in for event_router.datetime so a test sets what now() returns."""

    def __init__(self, start):
        self.current = start

    def now(self, tz=None):
        return self.current

    def advance(self, **delta):
        from datetime import timedelta
        self.current += timedelta(**delta)


def _clocked_router(monkeypatch, connect):
    from datetime import datetime, timezone
    from unittest.mock import MagicMock
    from channelmaster import event_router
    from channelmaster.event_queue import EventQueue

    clock = _Clock(datetime(2026, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(event_router, 'datetime', clock)
    queue = EventQueue('manager')
    token_manager = MagicMock()
    token_manager.get_token.return_value = 'test-token'
    router = event_router.EventRouter(
        ws_url='ws://localhost', roles={'manager': {'tt_username': 'tt-manager'}},
        token_manager=token_manager, event_queues={'manager': queue},
    )
    monkeypatch.setattr(event_router.ws_client, 'connect', lambda *a, **kw: connect(router, clock))
    return router, queue, clock


def _catch_ups(queue):
    from channelmaster.event_router import CATCH_UP_EVENT_TYPE
    return [e for e in queue.take_snapshot().events if e.event_type == CATCH_UP_EVENT_TYPE]


def _iso(moment):
    return moment.isoformat(timespec='seconds')


def test_a_flapping_connection_widens_the_pending_catch_up(monkeypatch):
    def connect(router, clock):
        router._stopping = False
        clock.advance(minutes=1)
        return _FakeWebSocket(router, [])

    router, queue, clock = _clocked_router(monkeypatch, connect)
    router._connect_and_listen('manager')
    first_gap_start = clock.current
    router._connect_and_listen('manager')
    router._connect_and_listen('manager')

    [event] = _catch_ups(queue)
    assert queue.size == 1
    assert f"from {_iso(first_gap_start)} to {_iso(clock.current)}" in event.body


def test_a_drained_catch_up_is_not_widened(monkeypatch):
    def connect(router, clock):
        router._stopping = False
        clock.advance(minutes=1)
        return _FakeWebSocket(router, [])

    router, queue, clock = _clocked_router(monkeypatch, connect)
    router._connect_and_listen('manager')
    router._connect_and_listen('manager')
    queue.drain()
    gap_start = clock.current
    router._connect_and_listen('manager')

    [event] = _catch_ups(queue)
    assert f"from {_iso(gap_start)} to {_iso(clock.current)}" in event.body


class _HalfOpenWebSocket(_FakeWebSocket):
    """Authenticates, answers one probe ping, then goes silent and fails."""

    def __init__(self, router, clock):
        super().__init__(router, [])
        self._clock = clock
        self._quiet_polls = 0
        self.answered_probe_sent_at = None

    def ping(self):
        import threading
        pong = threading.Event()
        if self.answered_probe_sent_at is None:
            self.answered_probe_sent_at = self._clock.current
            pong.set()
        return pong

    def recv(self, timeout=None):
        if self._frames:
            return self._frames.pop(0)
        self._clock.advance(seconds=timeout)
        self._quiet_polls += 1
        if self._quiet_polls > 3:
            raise ConnectionError("keepalive ping timeout")
        raise TimeoutError


def test_a_half_open_gap_starts_at_the_last_answered_probe(monkeypatch):
    sockets = []

    def connect(router, clock):
        clock.advance(minutes=1)
        sockets.append(_HalfOpenWebSocket(router, clock))
        return sockets[-1]

    router, queue, clock = _clocked_router(monkeypatch, connect)
    with pytest.raises(ConnectionError):
        router._connect_and_listen('manager')

    assert router._disconnected_at['manager'] == sockets[0].answered_probe_sent_at
    assert router._disconnected_at['manager'] < clock.current


def test_the_catch_up_is_bounded_and_pages(monkeypatch):
    from datetime import datetime, timezone
    from channelmaster.event_router import TT_NOTIFICATIONS_PAGE_SIZE, make_catch_up_classification

    since = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
    until = datetime(2026, 1, 1, 10, 5, tzinfo=timezone.utc)
    # The prompt wraps its lines; compare as one line of text.
    body = ' '.join(make_catch_up_classification('manager', since, until).body.split())

    assert f"between {_iso(since)} and {_iso(until)}" in body
    assert 'page=2' in body
    assert f"{TT_NOTIFICATIONS_PAGE_SIZE} per page" in body
