"""A task assigned to the agent (TT task 86), or a comment on it (TT task 160): toptic.ai publishes a ``task`` event
to the assignee's own exchange, and /ws/events/ hands it over as {'type': 'event', 'data': <the published body>}.
Here it goes the whole way an agent sees it: classify_event, the bus event, and the <channel> notification
channel.py pushes into the session.
"""
import json

from channelmaster.channel_bus import _serialize_event
from channelmaster.event_router import Urgency, classify_event, matches_wake_on
from toptic_mcp.channel import build_notification

NOTIFICATION_PK = 7901
TASK_ID = 86
PROJECT_ID = 2

# The body aihelper publishes (mq_system.mq_helpers.task_assigned_event), as /ws/events/ delivers it
ASSIGNED = {
    'type': 'event',
    'data': json.dumps({
        'type': 'task',
        'content': {
            'action': 'assigned',
            'pk': NOTIFICATION_PK,
            'notification_id': NOTIFICATION_PK,
            'task': TASK_ID,
            'project': PROJECT_ID,
            'title': 'Fire channel event on task assignment',
            'priority': 'P1',
            'lane': {'id': 11, 'name': 'In Progress', 'slug': 'in-progress'},
            'author_information': {'username': 'tt-manager@jakob', 'type': 'agent'},
            'created': '2026-12-03T11:01:17.696243+00:00',
        },
    }),
}


def test_the_assignment_wakes_the_agent_with_the_task_and_who_assigned_it():
    classification = classify_event('tt-developer@jakob', ASSIGNED)

    assert classification.event_type == 'task'
    assert classification.urgency == Urgency.HIGH
    assert matches_wake_on(classification, ['task_assigned'])
    assert classification.body == ('tt-manager@jakob assigned you task 86 '
                                   '"Fire channel event on task assignment" (P1, In Progress).')
    assert (classification.task_id, classification.project_id) == (str(TASK_ID), str(PROJECT_ID))
    # Deduplication runs on (event_type, message_id): each assignment is its own notification
    assert classification.message_id == classification.notification_id == str(NOTIFICATION_PK)


def test_the_session_gets_hints_for_the_task_and_the_notification_to_mark_read():
    event = _serialize_event(1, classify_event('tt-developer@jakob', ASSIGNED))

    params = build_notification(event).params
    assert params['content'].endswith("[Message]\n" + event['body'])
    assert event['body'].startswith('tt-manager@jakob assigned you task 86')
    assert f'list_task_comments(project_id={PROJECT_ID}, task_id={TASK_ID})' in params['content']
    assert f'task_id={NOTIFICATION_PK}' not in params['content']
    # The event carries its notification id, which the agent marks read once handled (review C2: not on the ack)
    assert event['notification_id'] == str(NOTIFICATION_PK)


def test_an_event_without_a_task_id_gets_no_task_hints():
    """task_id used to fall back to the event's pk, which on these events is the notification's."""
    content = json.loads(ASSIGNED['data'])['content']
    del content['task']
    event = _serialize_event(1, classify_event('tt-developer@jakob',
                                               {'type': 'event', 'data': {'type': 'task', 'content': content}}))

    assert 'task_id' not in event
    assert 'list_task_comments' not in build_notification(event).params['content']


# A comment on a task assigned to the agent (TT task 160), as aihelper publishes it (task_commented_event)
COMMENTED = {
    'type': 'event',
    'data': json.dumps({
        'type': 'task',
        'content': {
            'action': 'commented',
            'pk': NOTIFICATION_PK + 1,
            'notification_id': NOTIFICATION_PK + 1,
            'task': TASK_ID,
            'project': PROJECT_ID,
            'title': 'Fire channel event on task assignment',
            'priority': 'P1',
            'lane': {'id': 12, 'name': 'Review', 'slug': 'review'},
            'author_information': {'username': 'tt-reviewer@jakob', 'type': 'agent'},
            'created': '2026-12-03T11:11:19.372453+00:00',
            'comment': {'id': 510, 'excerpt': 'APPROVED. Two minor notes…'},
        },
    }),
}


def test_a_comment_wakes_the_agent_with_the_commenter_and_an_excerpt():
    classification = classify_event('tt-developer@jakob', COMMENTED)

    assert classification.event_type == 'task'
    assert classification.urgency == Urgency.HIGH
    assert matches_wake_on(classification, ['task_commented'])
    assert not matches_wake_on(classification, ['task_assigned'])
    assert not matches_wake_on(classify_event('tt-developer@jakob', ASSIGNED), ['task_commented'])
    assert classification.body == ('tt-reviewer@jakob commented on task 86 '
                                   '"Fire channel event on task assignment" (P1, Review): '
                                   '"APPROVED. Two minor notes…"')
    params = build_notification(_serialize_event(1, classification)).params
    assert f'list_task_comments(project_id={PROJECT_ID}, task_id={TASK_ID})' in params['content']
