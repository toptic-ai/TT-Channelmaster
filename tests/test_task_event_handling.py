"""Task events as handoffs (review C2, C5, C6 of task 190): a task notification stays unread until the agent has
handled it, an assignment that comes with a comment wakes the agent once, and an on_demand prompt names the task.
Also C7: a name in the <channel> tag can't carry bidi or zero-width characters.
"""
import json
from unittest.mock import MagicMock

from channelmaster import event_router as er
from channelmaster.channel_bus import _serialize_event
from channelmaster.notification_marker import make_on_ack
from toptic_mcp.channel import build_notification, sanitize_meta_value

AGENT = 'tt-developer@jakob'


def _task_event(action, notification_pk, task=86, author='tt-manager@jakob'):
    return {'type': 'event', 'data': json.dumps({'type': 'task', 'content': {
        'action': action, 'pk': notification_pk, 'notification_id': notification_pk, 'task': task, 'project': 2,
        'title': 'Fire channel event', 'priority': 'P1', 'lane': {'id': 11, 'name': 'In Progress'},
        'author_information': {'username': author, 'type': 'agent'}}})}


def _message_event(notification_pk):
    return {'type': 'event', 'data': json.dumps({'type': 'message', 'content': {
        'pk': 501, 'group': 40, 'group_type': 'explicit', 'text': 'hi', 'notification_id': notification_pk,
        'author_information': {'username': 'alice', 'type': 'user'}}})}


def _router():
    token_manager = MagicMock()
    return er.EventRouter(ws_url='ws://localhost', roles={'developer': {'tt_username': AGENT}},
                          token_manager=token_manager, event_queues={'developer': MagicMock()})


# C2: marked read on handling, not on delivery


def test_a_task_notification_stays_unread_on_delivery_and_the_hint_names_its_id():
    marker = MagicMock()
    on_ack = make_on_ack(marker)
    event = _serialize_event(1, er.classify_event(AGENT, _task_event('assigned', 7901)))

    on_ack('developer', event)

    marker.mark_read.assert_not_called()
    assert 'Once handled:    mark_notifications_read(ids=[7901])' in build_notification(event).params['content']


def test_other_notifications_are_still_marked_read_on_delivery():
    marker = MagicMock()
    event = _serialize_event(1, er.classify_event(AGENT, _message_event(7902)))

    make_on_ack(marker)('developer', event)

    marker.mark_read.assert_called_once_with('developer', '7902')


# C5: one wake for an assignment with a comment


def test_a_comment_right_after_an_assignment_by_the_same_person_doesnt_wake_the_agent_again(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(er.time, 'monotonic', lambda: clock[0])
    router = _router()
    assigned = er.classify_event(AGENT, _task_event('assigned', 1))
    commented = er.classify_event(AGENT, _task_event('commented', 2))

    assert router._is_duplicate('developer', assigned) is False
    clock[0] += 1
    assert router._is_duplicate('developer', commented) is True


def test_a_comment_is_its_own_wake_when_it_comes_first_later_or_from_someone_else(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(er.time, 'monotonic', lambda: clock[0])
    router = _router()

    # First the comment, then the assignment: the assignment is never dropped
    assert router._is_duplicate('developer', er.classify_event(AGENT, _task_event('commented', 1))) is False
    assert router._is_duplicate('developer', er.classify_event(AGENT, _task_event('assigned', 2))) is False
    # Someone else's comment on it, or a comment on another task
    reviewer = er.classify_event(AGENT, _task_event('commented', 3, author='tt-reviewer@jakob'))
    assert router._is_duplicate('developer', reviewer) is False
    assert router._is_duplicate('developer', er.classify_event(AGENT, _task_event('commented', 4, task=87))) is False
    # The assigner's comment after the window
    clock[0] += er.DEDUP_WINDOW_SECONDS + 1
    assert router._is_duplicate('developer', er.classify_event(AGENT, _task_event('commented', 5))) is False


# C6: the on_demand prompt names the task


def test_a_task_events_summary_names_the_task_and_its_title():
    summary = er.classify_event(AGENT, _task_event('assigned', 1)).summary
    assert summary == 'Task 86 assigned from tt-manager@jakob: "Fire channel event"'


# C7: the tag's attributes


def test_names_in_the_tag_lose_bidi_and_zero_width_characters():
    # "alice" with a right-to-left override, a zero-width space and a word joiner in it
    assert sanitize_meta_value('al‮ice​⁠⁦﻿') == 'al_ice____'
