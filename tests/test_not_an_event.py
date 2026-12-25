"""What channelmaster does not know as an event never reaches an agent.

classify_event names the events; everything else is IGNORE and is never queued: an event that can't be read, a
type toptic.ai sends that channelmaster does not know (a new one, or one no agent can use, such as the automatic
title of a topic), and a deleted chat message. They used to be queued as 'unknown' at low urgency: in channels
mode the agent got a turn with the text "(unknown)", and an on_demand role without wake_on started a run.
A role's wake_on only narrows among the events.
"""
import json
import logging

import pytest

from channelmaster.event_queue import EventQueue
from channelmaster.event_router import (
    UNKNOWN_REPORTS_AT_MOST, EventRouter, Urgency, classify_event, matches_wake_on,
)

AGENT = 'tt-developer@owner'
SECRET_TEXT = 'what the user wrote'


def envelope(content_type, as_text=True, **content):
    """An event as /ws/events/ sends it: the published body as a JSON string under ``data``."""
    data = {'type': content_type, 'content': content}
    if as_text:
        data = json.dumps(data)
    return {'type': 'event', 'data': data}


def chat_message(content_type, pk=7, author='alice', **content):
    return envelope(content_type, pk=pk, group=40, group_type='explicit', text=SECRET_TEXT,
                    author_information={'username': author, 'type': 'user'}, mentions=[], **content)


# What toptic.ai publishes today that is no event for an agent, and what it might publish tomorrow
NOT_EVENTS = {
    'a type added to toptic.ai later': envelope('topic_post_deleted', pk=3, topic=7),
    "a topic's automatic title": envelope('title_update', status='title_update', title=SECRET_TEXT, topic_pk=7),
    'a deleted chat message': chat_message('message_delete', is_deleted=True),
    'no type at all': envelope('', pk=3),
    'a type that is not a string': {'type': 'event', 'data': {'type': ['message'], 'content': {}}},
    'data that is not JSON': {'type': 'event', 'data': '{not json'},
    'data that is a list': {'type': 'event', 'data': [1, 2]},
    'no data': {'type': 'event'},
}


@pytest.mark.parametrize('name', NOT_EVENTS)
def test_what_is_not_an_event_is_ignored_and_matches_no_wake_on(name):
    classification = classify_event(AGENT, NOT_EVENTS[name])

    assert classification.urgency == Urgency.IGNORE
    assert matches_wake_on(classification, None) is False
    assert matches_wake_on(classification, []) is False
    assert matches_wake_on(classification, ['message_received', 'notification', 'task_any']) is False


@pytest.mark.parametrize('name', NOT_EVENTS)
def test_its_log_line_carries_nothing_a_user_wrote(name):
    assert SECRET_TEXT not in classify_event(AGENT, NOT_EVENTS[name]).summary


def test_an_unknown_type_is_named_in_its_summary_shortened_and_on_one_line():
    classification = classify_event(AGENT, envelope('brand_new\ntype' + 'x' * 500))

    assert classification.event_type == 'unknown'
    assert 'brand_new type' in classification.summary
    assert '\n' not in classification.summary
    assert len(classification.summary) < 100


def test_a_deleted_message_is_known_by_its_name_not_as_unknown():
    classification = classify_event(AGENT, chat_message('message_delete'))

    assert classification.event_type == 'message_delete'
    assert (classification.chat_id, classification.message_id) == ('40', '7')


def test_an_edited_message_is_known_by_its_name_and_not_queued():
    classification = classify_event(AGENT, chat_message('message_edit', edited_at='2026-12-25T10:00:00+00:00'))

    assert (classification.event_type, classification.urgency) == ('message_edit', Urgency.IGNORE)
    assert SECRET_TEXT not in classification.summary


def test_a_reaction_to_the_agents_own_message_or_anybody_elses_is_not_queued_and_not_reported_as_unknown(caplog):
    # As toptic.ai sends it: the message, under its author, with the reactions in sum
    own = chat_message('message_reaction', author=AGENT, reactions=[{'emoji': '👍', 'count': 1}])
    others = chat_message('message_reaction', author='alice', reactions=[{'emoji': '👍', 'count': 1}])
    with caplog.at_level(logging.INFO, logger='channelmaster.event_router'):
        _, queue = routed([own, others])

    assert queue.size == 0
    assert [record for record in caplog.records if 'ignoring' in record.getMessage()] == []


def test_a_config_that_names_the_reaction_trigger_still_loads():
    from channelmaster.config import _VALID_WAKE_ON
    assert 'reaction_received' in _VALID_WAKE_ON


def test_the_events_agents_do_get_are_still_events():
    message = classify_event(AGENT, chat_message('message'))
    task = classify_event(AGENT, envelope('task', action='assigned', task=5, project=2,
                                          author_information={'username': 'manager'}))
    post = classify_event(AGENT, envelope('topic_post', pk=3, topic=7, status='completed', post_type='comment',
                                          author_information={'username': 'alice'}))

    assert [c.event_type for c in (message, task, post)] == ['message', 'task', 'topic_post']
    for classification in (message, task, post):
        assert matches_wake_on(classification, None) is True


class FakeSocket:
    """A connection that delivers ``events`` and then stays quiet; the router stops at the first quiet read."""

    def __init__(self, router, events):
        self.router = router
        self.messages = [json.dumps(event) for event in events]

    def recv(self, timeout=None):
        if self.messages:
            return self.messages.pop(0)
        self.router._stopping = True
        raise TimeoutError


def routed(events, role=None, agent='developer'):
    """The router and the agent's queue after the connection delivered ``events``."""
    queue = EventQueue(agent)
    role = {'tt_username': AGENT, **(role or {})}
    router = EventRouter(ws_url='ws://localhost', roles={agent: role}, token_manager=None,
                         event_queues={agent: queue})
    router._receive_events(agent, FakeSocket(router, events))
    return router, queue


def queued_types(queue) -> list:
    return [event.event_type for event in queue.take_snapshot().events]


@pytest.mark.parametrize('role', [{}, {'wake_on': []}, {'mode': 'on_demand'}],
                         ids=['no wake_on', 'empty wake_on', 'on_demand without wake_on'])
def test_nothing_that_is_not_an_event_is_queued_whatever_the_role(role):
    _, queue = routed(list(NOT_EVENTS.values()), role)

    assert queue.size == 0
    assert queue.should_trigger() is False


def test_the_events_around_them_are_queued_in_order():
    events = [chat_message('message', pk=1), NOT_EVENTS["a topic's automatic title"],
              chat_message('message_delete', pk=1), chat_message('message', pk=2),
              NOT_EVENTS['a type added to toptic.ai later']]

    _, queue = routed(events)

    assert [(event.event_type, event.message_id) for event in queue.take_snapshot().events] == \
        [('message', '1'), ('message', '2')]


def test_an_unknown_type_is_reported_at_info_once_per_process_then_at_debug(caplog):
    title = NOT_EVENTS["a topic's automatic title"]
    other = NOT_EVENTS['a type added to toptic.ai later']
    with caplog.at_level(logging.DEBUG, logger='channelmaster.event_router'):
        routed([title, title, other, title])

    reports = [(record.levelno, record.getMessage()) for record in caplog.records if 'ignoring unknown' in record.getMessage()]
    assert [level for level, _ in reports] == [logging.INFO, logging.DEBUG, logging.INFO, logging.DEBUG]
    assert "'title_update'" in reports[0][1]
    assert "'topic_post_deleted'" in reports[2][1]


def test_the_report_is_once_for_all_agents_of_the_process(caplog):
    queues = {name: EventQueue(name) for name in ('developer', 'reviewer')}
    router = EventRouter(ws_url='ws://localhost', roles={name: {} for name in queues}, token_manager=None,
                         event_queues=queues)
    with caplog.at_level(logging.INFO, logger='channelmaster.event_router'):
        for agent in queues:
            router._stopping = False
            router._receive_events(agent, FakeSocket(router, [NOT_EVENTS["a topic's automatic title"]]))

    assert len([record for record in caplog.records if 'ignoring unknown' in record.getMessage()]) == 1


def test_a_deleted_message_is_never_reported_at_info(caplog):
    with caplog.at_level(logging.INFO, logger='channelmaster.event_router'):
        routed([chat_message('message_delete')])

    assert [record for record in caplog.records if 'ignoring' in record.getMessage()] == []


def test_a_server_that_sends_ever_new_types_is_not_reported_without_end(caplog):
    events = [envelope(f'type_{number}') for number in range(UNKNOWN_REPORTS_AT_MOST + 25)]
    with caplog.at_level(logging.INFO, logger='channelmaster.event_router'):
        router, queue = routed(events)

    assert len([record for record in caplog.records if 'ignoring unknown' in record.getMessage()]) == UNKNOWN_REPORTS_AT_MOST
    assert len(router._reported_unknown) == UNKNOWN_REPORTS_AT_MOST
    assert queue.size == 0
