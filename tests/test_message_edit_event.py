"""An edited chat message reaches an agent only where the message is addressed to it.

toptic.ai publishes an edit as 'message_edit' with the message as it is now. An agent gets it as an event of its
own type, with the new text and the id of the message it replaces, when the message mentions the agent or the
chat is one-to-one (a DM, or the owner's own chat with its agent, toptic.ai's group type 'agent'): an edit can
add the mention, or change what was asked. Any other edit in a group is not queued; the agent reads the text as
it is now whenever it looks at the chat.
"""
import json

import pytest

from channelmaster.channel_bus import _serialize_event
from channelmaster.event_queue import EventQueue
from channelmaster.event_router import EventRouter, Urgency, classify_event, matches_wake_on
from toptic_mcp import channel

AGENT = 'tt-developer@owner'
FIRST_EDIT = '2026-12-25T10:00:00+00:00'
SECOND_EDIT = '2026-12-25T10:00:05+00:00'


def edit(text='the new text', group_type='explicit', mentions=(), author='alice', pk=7, edited_at=FIRST_EDIT,
         content_type='message_edit'):
    content = {'pk': pk, 'group': 40, 'group_type': group_type, 'group_name': 'Team', 'text': text,
               'author_information': {'username': author, 'type': 'user'}, 'mentions': list(mentions),
               'created': '2026-12-25T09:00:00+00:00', 'edited_at': edited_at, 'is_deleted': False}
    return {'type': 'event', 'data': json.dumps({'type': content_type, 'content': content})}


def test_an_edit_in_a_dm_is_an_urgent_event_with_the_new_text_and_the_messages_id():
    classification = classify_event(AGENT, edit(group_type='friendship'))

    assert (classification.event_type, classification.urgency) == ('message_edit', Urgency.URGENT)
    assert (classification.body, classification.message_id, classification.chat_kind) == ('the new text', '7', 'dm')
    assert classification.author == 'alice'


def test_an_edit_that_mentions_the_agent_is_an_urgent_event():
    classification = classify_event(AGENT, edit(text=f'@{AGENT} now with your name', mentions=[AGENT]))

    assert (classification.event_type, classification.urgency) == ('message_edit', Urgency.URGENT)
    assert classification.chat_kind == 'group'


@pytest.mark.parametrize('mentions', [[], ['somebody-else@owner']], ids=['no mention', 'mentions another'])
def test_any_other_edit_in_a_group_is_not_an_event(mentions):
    classification = classify_event(AGENT, edit(mentions=mentions))

    assert (classification.event_type, classification.urgency) == ('message_edit', Urgency.IGNORE)
    assert matches_wake_on(classification, None) is False
    assert 'the new text' not in classification.summary


def test_an_edit_that_takes_the_mention_away_is_not_an_event():
    # The agent got the message as a mention; the text it now has no longer addresses it
    assert classify_event(AGENT, edit(text='never mind', mentions=[])).urgency == Urgency.IGNORE


def test_the_time_of_the_event_is_when_it_was_edited():
    assert classify_event(AGENT, edit(group_type='friendship')).ts == FIRST_EDIT


@pytest.mark.parametrize('group_type, mentions, trigger, other', [
    ('friendship', [], 'dm_received', 'mention'),
    ('explicit', [AGENT], 'mention', 'dm_received'),
    # As for the message itself: a mention in a DM is a mention
    ('friendship', [AGENT], 'mention', 'dm_received'),
])
def test_wake_on_counts_an_edit_under_the_trigger_of_its_kind(group_type, mentions, trigger, other):
    classification = classify_event(AGENT, edit(group_type=group_type, mentions=mentions))

    assert matches_wake_on(classification, [trigger]) is True
    assert matches_wake_on(classification, [other]) is False
    assert matches_wake_on(classification, ['message_received', 'task_any']) is False
    assert matches_wake_on(classification, None) is True


def test_an_edit_in_the_owners_own_chat_with_the_agent_arrives_as_a_new_message_there_does():
    # Every direct chat between an owner and their agents is of this kind, not a 'friendship'
    written = classify_event(AGENT, edit(group_type='agent', content_type='message'))
    edited = classify_event(AGENT, edit(group_type='agent'))

    assert (written.event_type, written.urgency, written.chat_kind) == ('message', Urgency.HIGH, 'agent')
    assert (edited.event_type, edited.urgency, edited.chat_kind) == ('message_edit', Urgency.HIGH, 'agent')
    assert (edited.edit_of, edited.body, edited.message_id) == ('message', 'the new text', '7')
    assert edited.ts == FIRST_EDIT


def test_an_edit_counts_as_the_kind_of_message_it_is_in_every_chat_kind():
    kinds = {'friendship': 'dm', 'agent': 'message', 'explicit': '', 'project': '', '': ''}
    for group_type, edit_of in kinds.items():
        plain = classify_event(AGENT, edit(group_type=group_type))
        mentioning = classify_event(AGENT, edit(group_type=group_type, mentions=[AGENT]))

        assert plain.edit_of == edit_of, group_type
        assert (plain.urgency == Urgency.IGNORE) == (edit_of == ''), group_type
        assert (mentioning.edit_of, mentioning.urgency) == ('mention', Urgency.URGENT), group_type


def test_a_message_is_classified_as_before():
    dm = classify_event(AGENT, edit(group_type='friendship', content_type='message'))
    mention = classify_event(AGENT, edit(mentions=[AGENT], content_type='message'))
    plain = classify_event(AGENT, edit(content_type='message'))

    assert [(c.event_type, c.urgency, c.edit_of) for c in (dm, mention, plain)] == \
        [('dm', Urgency.URGENT, ''), ('mention', Urgency.URGENT, ''), ('message', Urgency.HIGH, '')]
    assert dm.ts == '2026-12-25T09:00:00+00:00'


class FakeSocket:

    def __init__(self, router, events):
        self.router = router
        self.messages = [json.dumps(event) for event in events]

    def recv(self, timeout=None):
        if self.messages:
            return self.messages.pop(0)
        self.router._stopping = True
        raise TimeoutError


def queued(events, role=None) -> list:
    queue = EventQueue('developer')
    router = EventRouter(ws_url='ws://localhost', roles={'developer': {'tt_username': AGENT, **(role or {})}},
                         token_manager=None, event_queues={'developer': queue})
    router._receive_events('developer', FakeSocket(router, events))
    return [(event.event_type, event.body) for event in queue.take_snapshot().events]


def test_two_edits_of_one_message_within_the_duplicate_window_both_arrive():
    events = [edit('first edit', group_type='friendship', edited_at=FIRST_EDIT),
              edit('second edit', group_type='friendship', edited_at=SECOND_EDIT)]

    assert queued(events) == [('message_edit', 'first edit'), ('message_edit', 'second edit')]


def test_the_same_edit_delivered_twice_arrives_once():
    same = edit('first edit', group_type='friendship')

    assert queued([same, same]) == [('message_edit', 'first edit')]


def test_a_message_and_its_edit_right_after_both_arrive():
    events = [edit('as written', group_type='friendship', content_type='message', edited_at=None),
              edit('as edited', group_type='friendship')]

    assert queued(events) == [('dm', 'as written'), ('message_edit', 'as edited')]


def test_the_agents_own_edit_and_a_group_edit_are_not_queued():
    events = [edit(group_type='friendship', author=AGENT), edit()]

    assert queued(events) == []


def test_an_edit_in_the_owners_chat_is_queued_and_counts_as_a_message_for_wake_on():
    events = [edit('asked again', group_type='agent')]

    assert queued(events) == [('message_edit', 'asked again')]
    assert queued(events, {'wake_on': ['message_received']}) == [('message_edit', 'asked again')]
    # As a new message in that chat, which is a 'message' and no 'dm' to wake_on
    assert queued(events, {'wake_on': ['dm_received']}) == []
    assert queued(events, {'wake_on': ['mention']}) == []


def test_a_role_that_wakes_on_messages_gets_no_edit_from_a_group():
    assert queued([edit('typo fixed')], {'wake_on': ['message_received']}) == []


def test_a_role_that_wakes_on_dms_only_gets_the_dm_edit_not_the_mention_edit():
    events = [edit('in the dm', group_type='friendship', pk=1), edit('with a mention', mentions=[AGENT], pk=2)]

    assert queued(events, {'wake_on': ['dm_received']}) == [('message_edit', 'in the dm')]


def tag_of(classification):
    note = channel.build_notification(_serialize_event(1, classification))
    return note.params['meta'], note.params['content']


def test_the_agent_is_told_that_the_text_replaces_the_message_it_got_and_how_to_answer_a_dm():
    meta, text = tag_of(classify_event(AGENT, edit(group_type='friendship')))

    assert (meta['event_type'], meta['message_id'], meta['urgency']) == ('message_edit', '7', 'urgent')
    assert 'this text replaces message 7 as you got it before' in text
    assert 'send_dm(username="alice", text=...)' in text
    assert 'send_group_message' not in text
    assert text.endswith('[Message]\nthe new text')


def test_an_edit_with_a_mention_in_a_group_names_the_group_reply():
    _, text = tag_of(classify_event(AGENT, edit(mentions=[AGENT])))

    assert 'send_group_message(group_id=40, text=...)' in text
    assert 'send_dm' not in text


def test_an_edit_in_the_owners_chat_names_the_reply_into_that_chat():
    meta, text = tag_of(classify_event(AGENT, edit(group_type='agent')))

    assert (meta['event_type'], meta['urgency'], meta['chat_kind']) == ('message_edit', 'high', 'agent')
    assert 'this text replaces message 7 as you got it before' in text
    assert 'send_group_message(group_id=40, text=...)' in text


def test_the_channels_instructions_say_what_a_message_edit_is():
    assert 'message_edit' in channel.INSTRUCTIONS
