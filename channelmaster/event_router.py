"""Event router — parses TT WebSocket events and determines urgency.

Connects to TT's ws/events/ endpoint per agent, receives real-time events,
classifies them into a structured Classification, and pushes to the agent's
event queue.

All wake_on filtering happens against structured fields (event_type, author,
chat_kind) rather than prose summaries, so the logic is stable across phrasing
changes.
"""

import json
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

# websockets is a hard runtime dependency. Import at module load so a missing
# package fails channelmaster startup loudly instead of silently disabling
# event routing after N threads have already been spawned.
import websockets.sync.client as ws_client

logger = logging.getLogger(__name__)


class Urgency:
    URGENT = 'urgent'       # wake immediately (DM, @mention)
    HIGH = 'high'           # wake within 60s (task assigned, human message)
    MEDIUM = 'medium'       # queue for next session (notification)
    LOW = 'low'             # queue for next session (agent-to-agent chat)
    IGNORE = 'ignore'       # drop (reactions, heartbeats)


class PostStatus:
    """The topic post statuses classify_event acts on (values of a post's `status` on toptic.ai)."""
    # A post whose answer is still being produced. Since toptic.ai 0.20 a post
    # in progress publishes many of these: answer and reasoning pieces, stage
    # messages and a full snapshot every two seconds. None of them is anything
    # an agent should act on; the finished post follows with its final status.
    STREAMING = 'streaming'
    # A user_request post waiting for its named responder.
    AWAITING_RESPONSE = 'awaiting_response'


@dataclass
class Classification:
    """Structured result of classifying a raw WebSocket event.

    All fields are populated by classify_event at parse time. Downstream
    consumers (_serialize_event, channel.py build_notification) read these
    fields directly — they never re-parse raw.
    """
    urgency: str
    # 'dm' | 'mention' | 'message' | 'message_edit' | 'post_request' | 'topic_post' | 'task' | 'notification',
    # and for what is never queued (urgency IGNORE): 'reaction' | 'message_delete' | 'unknown'
    event_type: str
    author: str = ''
    author_type: str = ''  # 'user' | 'agent' | ''
    # For a 'message_edit' that is queued: what the message is to the agent, as the event type a new message
    # like it has ('dm', 'mention', or 'message' in the owner's chat with its agent). wake_on counts the edit
    # under the trigger of that kind.
    edit_of: str = ''
    summary: str = ''      # human-readable log line
    body: str = ''         # actual message/event text
    chat_id: str = ''      # group or topic ID for reply routing
    chat_kind: str = ''    # 'dm' | 'group' | 'topic' | 'task' | 'notification' | 'system' | ''
    chat_name: str = ''    # display name of the chat or topic, as the payload sends it; never a routing key
    message_id: str = ''   # message or post ID for targeting
    project_id: str = ''   # for task events — the project the task belongs to
    task_id: str = ''      # for task events — the task pk
    task_action: str = ''  # for task events — 'assigned', 'commented', 'moved', ...
    post_id: str = ''      # for topic post events — the post pk (alias of message_id)
    topic_id: str = ''     # for topic events — the parent topic pk
    notification_id: str = ''   # PK of the TT notification for auto-read on delivery
    ts: str = ''           # event timestamp from TT
    documents: list = field(default_factory=list)  # attached docs for message events; each {'pk': int, 'title': str}
    raw: dict = field(default_factory=dict)
    # Self-driven events (heartbeats) carry origin='heartbeat' so channel.py can
    # render an explicit signal in the <channel> tag — distinct from chat-driven
    # events which omit origin entirely.
    origin: str = ''


def one_line(value) -> str:
    """``value`` as one line without double quotes: it goes into channelmaster's own sentence, where a newline or a
    quote from a title or comment could end the quoted part and fake a line of channelmaster's (C1)."""
    return ' '.join(str(value).split()).replace('"', "'")


def describe_task_event(action: str, author: str, task_id: str, content: dict) -> str:
    """The line an agent reads for a task event, e.g.
    'tt-manager@jakob assigned you task 86 "Fire channel event" (P1, In Progress).' or
    'tt-reviewer@jakob commented on task 86 "Fire channel event" (P1, Review): "Looks good"'

    Everything from the task (title, lane, priority, author, comment) is user-supplied and goes in as one_line."""
    author = one_line(author or '')
    action = one_line(action or '')
    task_id = one_line(task_id or '')
    title = one_line(content.get('title') or '')
    lane = content.get('lane') or {}
    lane_name = ''
    if isinstance(lane, dict):
        lane_name = one_line(lane.get('name') or '')
    details = ', '.join(part for part in (one_line(content.get('priority') or ''), lane_name) if part)
    if action == 'assigned':
        text = f"{author or 'Someone'} assigned you task {task_id}"
    elif action == 'commented':
        text = f"{author or 'Someone'} commented on task {task_id}"
    else:
        text = f"Task {task_id} {action or 'changed'}"
        if author:
            text += f" by {author}"
    if title:
        text += f' "{title}"'
    if details:
        text += f" ({details})"
    comment = content.get('comment') or {}
    excerpt = ''
    if isinstance(comment, dict):
        excerpt = one_line(comment.get('excerpt') or '')
    if excerpt:
        return f'{text}: "{excerpt}"'
    return text + '.'


def is_mention(agent_name: str, content: dict) -> bool:
    """Whether a message mentions the agent: toptic.ai decides it and sends the mentioned chat members' usernames
    as ``mentions`` with each message (a name standing on its own, case-insensitive), so every agent and the
    inbox agree. A message without ``mentions`` mentions nobody.
    """
    mentions = content.get('mentions')
    if not isinstance(mentions, list):
        return False
    return agent_name.casefold() in {str(username).casefold() for username in mentions}


def describe_shape(event_data) -> str:
    """An event's type, chat id and keys, for a log line, without any user text, e.g.
    "type='event', data.type='message', chat=40, content keys=['group', 'pk', 'text']"."""
    if not isinstance(event_data, dict):
        return f'not an object ({type(event_data).__name__})'
    parts = [f"type={event_data.get('type')!r}"]
    data = event_data.get('data')
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            return parts[0] + ', data unparseable'
    if isinstance(data, dict):
        parts.append(f"data.type={data.get('type')!r}")
        content = data.get('content')
        if isinstance(content, dict):
            chat = content.get('group') or content.get('chat_id') or content.get('group_id')
            if isinstance(chat, int) or (isinstance(chat, str) and chat.isdigit()):
                parts.append(f'chat={chat}')
            parts.append(f'content keys={sorted(map(str, content))}')
        else:
            parts.append(f'content {type(content).__name__}')
    else:
        parts.append(f'data {type(data).__name__}')
    return ', '.join(parts)


# How much of a type toptic.ai sent goes into a log line
UNKNOWN_TYPE_LOG_CHARS = 60
# The chat kinds with one other member, so that every message in them is to the agent: a friend's chat ('dm') and
# the owner's own chat with its agent ('agent', the kind of every direct chat between an owner and their agents)
ONE_TO_ONE_CHAT_KINDS = frozenset({'dm', 'agent'})
# How many different things that are not events a process reports at INFO (EventRouter._first_report_of)
UNKNOWN_REPORTS_AT_MOST = 50


def not_an_event(what: str, event_data: dict) -> Classification:
    """What channelmaster cannot read as one of the events it knows: never queued for an agent, which could do
    nothing with it. ``what`` says which kind it is, for the log, and carries nothing a user wrote."""
    return Classification(urgency=Urgency.IGNORE, event_type='unknown', summary=what, raw=event_data)


def classify_event(agent_name: str, event_data: dict) -> Classification:
    """Classify a raw WebSocket event into a structured Classification.

    What is an event for an agent is decided here and nowhere else: only the types named below are. Anything
    else is IGNORE, which nothing queues: an event that can't be read, a type channelmaster does not know
    (toptic.ai adds one: it reaches agents once it has a branch here) and the types that are known and of no use
    to an agent. A role's wake_on only narrows among the events (matches_wake_on).

    Never raises.
    """
    data = event_data.get('data', '')

    # Parse the nested data if it's a JSON string.
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            return not_an_event('an event whose data is not JSON', event_data)

    if not isinstance(data, dict):
        return not_an_event(f'an event whose data is a {type(data).__name__}', event_data)

    content_type = data.get('type', '')
    # A type of the wrong shape names no event (and a list would raise where the type is looked up)
    if not isinstance(content_type, str):
        return not_an_event(f'an event whose type is a {type(content_type).__name__}', event_data)
    # A payload of the wrong shape is read as empty, not raised on (C3)
    content = data.get('content', {}) or {}
    if not isinstance(content, dict):
        content = {}
    author_info = content.get('author_information', {}) or {}
    if not isinstance(author_info, dict):
        author_info = {}
    author = author_info.get('username', '') or ''
    author_type = author_info.get('type', '') or ''

    # Extract common fields once. These go on every Classification so
    # _serialize_event never needs to re-parse the raw event.
    chat_id = str(content.get('group') or content.get('chat_id') or content.get('group_id') or '')
    message_id = str(content.get('pk') or content.get('message_id') or content.get('id') or '')
    ts = content.get('created') or content.get('timestamp') or content.get('ts') or ''
    notification_id = str(content.get('notification_id') or event_data.get('notification_id') or '')
    topic_id = str(content.get('topic') or content.get('topic_id') or '')
    project_id = str(content.get('project') or content.get('project_id') or '')
    task_id = str(content.get('task') or content.get('task_id') or '')
    # Chat events name their group (group_name), topic posts their topic (topic_title)
    chat_name = str(content.get('group_name') or content.get('topic_title') or '')

    # Derive chat_kind. Message/reaction events carry the authoritative
    # group_type from TT (the toptic.ai server's message payload — 'friendship',
    # 'agent', 'explicit', 'project'). When present, use it directly for
    # precise dm/group/agent/project distinction. Otherwise fall back to
    # a coarse content_type → chat_kind map so every event still gets
    # *some* chat_kind, even for types TT doesn't label.
    _GROUP_TYPE_TO_CHAT_KIND = {
        'friendship': 'dm',
        'agent': 'agent',
        'explicit': 'group',
        'project': 'project',
    }
    _CONTENT_TYPE_FALLBACK = {
        'message': 'group',
        'message_edit': 'group',
        'message_reaction': 'group',
        'topic_post': 'topic',
        'task': 'task',
        'notification': 'notification',
    }
    group_type = content.get('group_type') or ''
    if group_type and group_type in _GROUP_TYPE_TO_CHAT_KIND:
        chat_kind = _GROUP_TYPE_TO_CHAT_KIND[group_type]
    else:
        chat_kind = _CONTENT_TYPE_FALLBACK.get(content_type, '')

    if content_type in ('message', 'message_edit'):
        text = content.get('text') or content.get('message') or ''
        mention = is_mention(agent_name, content)
        # Attached docs (from the toptic.ai server's message payload). Empty/missing
        # is normal; non-list values get coerced to [] so downstream code
        # never has to defend against a malformed payload.
        raw_docs = content.get('documents') or []
        documents = raw_docs if isinstance(raw_docs, list) else []

        # Use group_type when TT provides it; fall back to content_type
        # otherwise. Mentions always flag as URGENT regardless of chat_kind.
        common = dict(
            author=author,
            chat_id=chat_id,
            chat_kind=chat_kind,
            chat_name=chat_name,
            message_id=message_id,
            notification_id=notification_id,
            topic_id=topic_id,
            project_id=project_id,
            task_id=task_id,
            ts=ts,
            documents=documents,
            raw=event_data,
        )
        # What the message is to the agent, for a new one and an edited one alike
        if mention:
            # Mentions always flag as URGENT regardless of chat_kind
            message_kind, urgency = 'mention', Urgency.URGENT
        elif chat_kind == 'dm':
            # Direct messages are URGENT even without a mention — being spoken to
            # 1:1 warrants the same response priority as an @-mention in a group.
            message_kind, urgency = 'dm', Urgency.URGENT
        else:
            message_kind, urgency = 'message', Urgency.HIGH

        if content_type == 'message_edit':
            # An edit reaches the agent only where the message is addressed to it: it mentions the agent, or the
            # chat has no other reader (ONE_TO_ONE_CHAT_KINDS). An edit can add the mention, or change what the
            # agent was asked. Every other edit in a group would cost each agent in it a turn for a text it reads
            # as it is now whenever it looks at the chat.
            if not mention and chat_kind not in ONE_TO_ONE_CHAT_KINDS:
                return Classification(
                    urgency=Urgency.IGNORE,
                    event_type='message_edit',
                    author=author,
                    summary=f"Message {message_id} edited in chat {chat_id}",
                    chat_id=chat_id,
                    chat_kind=chat_kind,
                    message_id=message_id,
                    raw=event_data,
                )
            # When it was edited, not when it was written: two edits of one message are two events
            common['ts'] = content.get('edited_at') or ts
            return Classification(
                urgency=urgency,
                event_type='message_edit',
                edit_of=message_kind,
                author_type=author_type or 'user',
                summary=f"Edited message {message_id} from {author}: {text[:100]}",
                body=text,
                **common,
            )
        if message_kind == 'mention':
            return Classification(
                urgency=urgency,
                event_type='mention',
                author_type=author_type,
                summary=f"@mention from {author}: {text[:100]}",
                body=text,
                **common,
            )
        if message_kind == 'dm':
            summary = f"DM from {author}: {text[:100]}"
        else:
            summary = f"Message from {author}: {text[:100]}"
        return Classification(
            urgency=urgency,
            event_type=message_kind,
            author_type=author_type or 'user',
            summary=summary,
            body=text,
            **common,
        )

    # A deleted message leaves nothing to act on: an agent that reads the chat sees it as it is now
    if content_type == 'message_delete':
        return Classification(
            urgency=Urgency.IGNORE,
            event_type='message_delete',
            author=author,
            summary=f"Message {message_id} deleted in chat {chat_id}",
            chat_id=chat_id,
            chat_kind=chat_kind,
            message_id=message_id,
            raw=event_data,
        )

    # Not queued: toptic.ai's reaction event is the message with its author and its reactions in sum, so it says
    # neither who reacted nor with what. An agent was told "Reaction from <the message's author>", and a reaction
    # to its own message, the one it might care about, was dropped as its own event. Until the event names who
    # reacted there is nothing to tell an agent.
    if content_type == 'message_reaction':
        emoji = content.get('emoji', '') or content.get('reaction', '') or ''
        return Classification(
            urgency=Urgency.IGNORE,
            event_type='reaction',
            author=author,
            summary=f"Reaction {emoji} from {author}" if emoji else f"Reaction from {author}",
            body=emoji,
            chat_id=chat_id,
            chat_kind=chat_kind,
            chat_name=chat_name,
            message_id=message_id,
            notification_id=notification_id,
            topic_id=topic_id,
            ts=ts,
            raw=event_data,
        )

    if content_type == 'topic_post':
        post_type = content.get('post_type', '')
        status = content.get('status', '')
        post_text = content.get('input_text') or content.get('text') or ''
        # For topic posts, message_id IS the post_id; surface it explicitly.
        post_id = message_id
        if status == PostStatus.STREAMING:
            # Stream messages name their post as post_pk and carry no author.
            streaming_post_id = str(content.get('post_pk') or post_id)
            return Classification(
                urgency=Urgency.IGNORE,
                event_type='topic_post',
                summary=f"Topic post #{streaming_post_id} streaming — ignoring until it completes",
                chat_kind=chat_kind,
                post_id=streaming_post_id,
                topic_id=topic_id,
                raw=event_data,
            )
        if post_type == 'user_request' and status == PostStatus.AWAITING_RESPONSE:
            responder_info = content.get('responder', {}) or {}
            responder_username = responder_info.get('username', '')
            # A user_request names one responder. If it's addressed to a
            # different agent, ignore it — otherwise every agent on the
            # topic answers the same request. Empty responder keeps the
            # prior behaviour (act) so undirected requests aren't dropped.
            if responder_username and responder_username != agent_name:
                return Classification(
                    urgency=Urgency.IGNORE,
                    event_type='post_request',
                    author=author,
                    author_type=author_type,
                    summary=f"Post request addressed to {responder_username} (not me) — ignoring",
                    body=post_text,
                    chat_id=chat_id,
                    chat_kind=chat_kind,
                    chat_name=chat_name,
                    message_id=message_id,
                    post_id=post_id,
                    topic_id=topic_id,
                    notification_id=notification_id,
                    ts=ts,
                    raw=event_data,
                )
            return Classification(
                urgency=Urgency.HIGH,
                event_type='post_request',
                author=author,
                author_type=author_type,
                summary=(
                    f"Post request from {author} in topic {topic_id} "
                    f"(post #{post_id}). Respond with "
                    f"respond_to_post(post_id={post_id}, response=...)."
                ),
                body=post_text,
                chat_id=chat_id,
                chat_kind=chat_kind,
                chat_name=chat_name,
                message_id=message_id,
                post_id=post_id,
                topic_id=topic_id,
                notification_id=notification_id,
                ts=ts,
                raw=event_data,
            )
        return Classification(
            urgency=Urgency.MEDIUM,
            event_type='topic_post',
            author=author,
            author_type=author_type,
            summary=f"Topic post ({post_type}/{status}) from {author}",
            body=post_text,
            chat_id=chat_id,
            chat_kind=chat_kind,
            chat_name=chat_name,
            message_id=message_id,
            post_id=post_id,
            topic_id=topic_id,
            notification_id=notification_id,
            ts=ts,
            raw=event_data,
        )

    if content_type == 'task':
        action = str(content.get('action') or '')
        # The on_demand prompt shows only the summary: it names the task (review C6)
        title = str(content.get('title') or '')
        summary = f"Task {task_id} {action or 'event'} from {author}".strip()
        if title:
            summary += f': "{title[:100]}"'
        return Classification(
            urgency=Urgency.HIGH,
            event_type='task',
            author=author,
            author_type=author_type,
            summary=summary,
            task_action=action,
            body=describe_task_event(action, author, task_id, content),
            chat_id=chat_id,
            chat_kind=chat_kind,
            message_id=message_id,
            project_id=project_id,
            # No fallback to message_id: on a task event that is the notification's pk, not a task
            task_id=task_id,
            notification_id=notification_id,
            ts=ts,
            raw=event_data,
        )

    if content_type == 'notification':
        text = content.get('text', '') or ''
        return Classification(
            urgency=Urgency.MEDIUM,
            event_type='notification',
            author=author,
            summary=f"Notification: {text[:100]}",
            body=text,
            chat_id=chat_id,
            chat_kind=chat_kind,
            message_id=message_id,
            notification_id=notification_id or message_id,
            ts=ts,
            raw=event_data,
        )

    # Also what toptic.ai sends and no agent can use, such as 'title_update' (a topic got its automatic title)
    return not_an_event(f'type {one_line(content_type)[:UNKNOWN_TYPE_LOG_CHARS]!r}', event_data)


# Map wake_on trigger names → (event_type, extra_predicate)
# Each predicate takes a Classification and returns bool.
def _p_any(_c):
    return True


def _p_task_action(action: str):
    def check(c: Classification) -> bool:
        data = c.raw.get('data', {})
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except (json.JSONDecodeError, TypeError):
                return False
        if not isinstance(data, dict):
            return False
        content = data.get('content', {}) or {}
        return content.get('action', '') == action
    return check


_WAKE_ON_RULES = {
    'dm_received': ('dm', _p_any),
    'mention': ('mention', _p_any),
    'message_received': ('message', _p_any),
    'reaction_received': ('reaction', _p_any),
    'post_request': ('post_request', _p_any),
    'task_assigned': ('task', _p_task_action('assigned')),
    'task_commented': ('task', _p_task_action('commented')),
    'task_created': ('task', _p_task_action('created')),
    'task_completed': ('task', _p_task_action('completed')),
    'task_any': ('task', _p_any),
    'notification': ('notification', _p_any),
}


def matches_wake_on(classification: Classification, wake_on: Optional[Iterable[str]]) -> bool:
    """Return True if this event should wake the agent under wake_on filters.

    wake_on only narrows among the events classify_event names; what it gave IGNORE never matches.

    - If wake_on is None or empty, every event matches.
    - Otherwise, at least one trigger in wake_on must match. An edited message counts as the kind of message it
      is to the agent (Classification.edit_of): there is no trigger for edits.
    """
    if classification.urgency == Urgency.IGNORE:
        return False
    if not wake_on:
        return True
    for trigger in wake_on:
        rule = _WAKE_ON_RULES.get(trigger)
        if rule is None:
            continue
        event_type, predicate = rule
        if (classification.edit_of or classification.event_type) == event_type and predicate(classification):
            return True
    return False


# Cap on the per-agent recent-event cache used for dedup. The upstream WS
# can broadcast the same event on two internal channels; agents observed
# duplicate deliveries on the same connection. We drop repeats of the same
# (event_type, message_id) within a short window. 200 entries covers the
# busiest observed bursts without unbounded growth on a chatty topic.
DEDUP_CACHE_SIZE = 200

# How long (seconds) a seen (event_type, message_id) suppresses repeats.
# Large enough to absorb TT's double-dispatch (observed: back-to-back on
# the same tick) but short enough that a legitimate re-emission (e.g.
# delayed resend after a backend retry) still reaches the agent.
DEDUP_WINDOW_SECONDS = 30.0

# WebSocket keepalive (the websockets library pings; a pong missing for
# WS_PING_TIMEOUT_SECONDS fails the connection and _agent_loop reconnects).
WS_PING_INTERVAL_SECONDS = 20
WS_PING_TIMEOUT_SECONDS = 20
WS_CLOSE_TIMEOUT_SECONDS = 5
# How long to wait for the server's auth prompt and its answer.
WS_AUTH_TIMEOUT_SECONDS = 10
# Wait before reconnecting after a lost connection, and before retrying after
# a token or auth failure (longer: a retry right away would fail the same way).
WS_RECONNECT_DELAY_SECONDS = 10
WS_AUTH_RETRY_DELAY_SECONDS = 30
# The receive loop wakes this often without events, to re-check _stopping and
# probe that the server still answers (see _receive_events).
WS_RECV_TIMEOUT_SECONDS = WS_PING_INTERVAL_SECONDS
# toptic.ai's default page size for notification lists.
TT_NOTIFICATIONS_PAGE_SIZE = 25

# The synthetic event a channels-mode session gets after its WebSocket
# reconnects. toptic.ai doesn't replay what it sent while the connection was
# down, and a check-in marks chat notifications read by type, so the agent
# looks at the gap's chat by time, read or not.
CATCH_UP_EVENT_TYPE = 'catch_up'
CATCH_UP_ORIGIN = 'reconnect'
_CATCH_UP_PROMPT = """\
Your connection to toptic.ai was down from {since} to {until} (UTC), so chat
and topic posts sent in that time may not have reached you as events. Events
after {until} arrive on their own. Catch up:

1. `list_notifications(type="message")` lists chat notifications newest first,
   read or not (a heartbeat check-in may have marked them read),
   {page_size} per page. Call it with `page=2`, `page=3`, ... until the oldest
   entry is older than {since}. Handle the ones created between {since} and
   {until} that you haven't answered yet; read the conversation with
   `get_group_messages` where you need it.
2. Answer any post request still waiting for you (`list_assigned_posts()`).
3. Then run your Session resume steps for anything else that is unread.

If nothing in that time needs you, stop: don't post anything."""


def make_catch_up_classification(agent_name: str, since: datetime, until: datetime) -> Classification:
    """The catch-up event queued for a channels-mode agent after a reconnect."""
    since_iso = since.astimezone(timezone.utc).isoformat(timespec='seconds')
    until_iso = until.astimezone(timezone.utc).isoformat(timespec='seconds')
    return Classification(
        urgency=Urgency.HIGH,
        event_type=CATCH_UP_EVENT_TYPE,
        author='channelmaster',
        author_type='system',
        summary=f"Catch-up for {agent_name} after a connection gap {since_iso} to {until_iso}",
        body=_CATCH_UP_PROMPT.format(since=since_iso, until=until_iso,
                                     page_size=TT_NOTIFICATIONS_PAGE_SIZE),
        origin=CATCH_UP_ORIGIN,
        message_id=f"catch-up-{agent_name}-{int(until.timestamp())}",
        ts=until_iso,
    )


class EventRouter:
    """Connects to TT WebSocket per agent and routes events to queues."""

    def __init__(self, ws_url, roles, token_manager, event_queues):
        """
        Args:
            ws_url: WebSocket base URL (ws://host or wss://host)
            roles: dict of role_name -> role_config
            token_manager: TokenManager instance
            event_queues: dict of role_name -> EventQueue instance
        """
        self.ws_url = ws_url
        self.roles = roles
        self.token_manager = token_manager
        self.event_queues = event_queues
        self._threads = {}
        self._stopping = False
        # Per-agent ordered dict of (event_type, message_id) → first-seen
        # monotonic timestamp. Used to collapse duplicate deliveries.
        self._dedup_cache: dict[str, OrderedDict[tuple, float]] = {
            name: OrderedDict() for name in roles
        }
        # What was reported as "not an event" at INFO already (see _first_report_of); every agent's thread asks
        self._reported_unknown: set[str] = set()
        self._reported_unknown_lock = threading.Lock()
        # When each agent's last authenticated connection was last known to
        # be alive; set from the first disconnect on, so the first connect
        # queues no catch-up.
        self._disconnected_at: dict[str, datetime] = {}
        # Last time the current connection showed it was alive: a frame
        # received or a probe ping answered.
        self._last_contact: dict[str, datetime] = {}
        # Start of the gap the queued catch-up covers, to widen it in place.
        self._catch_up_since: dict[str, datetime] = {}

    def _is_channels_role(self, agent_name: str) -> bool:
        role = self.roles[agent_name]
        return role.get('runtime', 'claude-code') == 'claude-code' and role.get('mode', 'channels') == 'channels'

    def _on_authenticated(self, agent_name: str) -> None:
        """Queue a catch-up for a channels-mode session after a reconnect.

        The session outlives the WebSocket, so its session-resume steps don't
        run on a reconnect. on_demand sessions are spawned per event burst
        and have no session to catch up.
        """
        since = self._disconnected_at.pop(agent_name, None)
        if since is None or not self._is_channels_role(agent_name):
            return
        queue = self.event_queues.get(agent_name)
        if queue is None:
            return
        until = datetime.now(timezone.utc)
        # A flapping connection: one catch-up still waiting covers this gap
        # too, from its own start to now.
        earlier = self._catch_up_since.get(agent_name)
        if earlier is not None:
            widened = make_catch_up_classification(agent_name, min(earlier, since), until)
            if queue.replace_pending(CATCH_UP_EVENT_TYPE, widened):
                self._catch_up_since[agent_name] = min(earlier, since)
                logger.info(f"WS [{agent_name}]: reconnected — widened the pending catch-up to {until.isoformat()}")
                return
        queue.push(make_catch_up_classification(agent_name, since, until))
        self._catch_up_since[agent_name] = since
        logger.info(f"WS [{agent_name}]: reconnected — queued a catch-up for the gap since {since.isoformat()}")

    def _first_report_of(self, what: str) -> bool:
        """Whether ``what`` (the summary of something that is not an event) is reported for the first time in
        this process. A server that sends ever new types is reported UNKNOWN_REPORTS_AT_MOST times, then no more:
        neither the INFO log nor this set grows without end."""
        with self._reported_unknown_lock:
            if what in self._reported_unknown or len(self._reported_unknown) >= UNKNOWN_REPORTS_AT_MOST:
                return False
            self._reported_unknown.add(what)
            return True

    def _is_duplicate(self, agent_name: str, classification: Classification) -> bool:
        """Return True if this event was seen recently for this agent.

        Events without a message_id (e.g. unknown-shape payloads) are never
        deduped — we can't identify them, so we forward to preserve
        at-least-once semantics.
        """
        message_id = classification.message_id
        if not message_id:
            return False
        key = (classification.event_type, message_id)
        if classification.event_type == 'message_edit':
            # An edit has the id of its message: a second edit is told apart by when it was made
            key += (classification.ts,)
        now = time.monotonic()
        cache = self._dedup_cache[agent_name]

        first_seen = cache.get(key)
        if first_seen is not None and (now - first_seen) <= DEDUP_WINDOW_SECONDS:
            return True

        # Assigning a task with a comment sends two events; the agent wakes once, for the assignment, and reads the
        # task's comments as it handles it (review C5). An assignment itself is never dropped this way.
        handoff_key = ('task-assigned', classification.task_id, classification.author)
        if classification.event_type == 'task' and classification.task_id:
            if classification.task_action == 'assigned':
                cache[handoff_key] = now
            else:
                assigned_at = cache.get(handoff_key)
                if assigned_at is not None and (now - assigned_at) <= DEDUP_WINDOW_SECONDS:
                    return True

        cache[key] = now
        cache.move_to_end(key)
        # Evict stale entries (either window-expired or beyond size cap).
        while cache:
            oldest_key = next(iter(cache))
            if (now - cache[oldest_key]) > DEDUP_WINDOW_SECONDS:
                cache.popitem(last=False)
                continue
            if len(cache) > DEDUP_CACHE_SIZE:
                cache.popitem(last=False)
                continue
            break
        return False


    def start(self):
        """Start a WebSocket listener thread per role."""
        self._stopping = False
        for name in self.roles:
            t = threading.Thread(target=self._agent_loop,
                                 args=(name,),
                                 daemon=True,
                                 name=f'ws-{name}')
            self._threads[name] = t
            t.start()
        logger.info(f"Event router started for {len(self._threads)} roles")

    def stop(self):
        """Stop all listener threads."""
        self._stopping = True
        logger.info("Event router stopping")

    def _agent_loop(self, agent_name):
        """Reconnecting loop for one agent's WebSocket."""
        while not self._stopping:
            try:
                self._connect_and_listen(agent_name)
            except Exception as e:
                if self._stopping:
                    break
                logger.warning(f"WS [{agent_name}]: connection lost ({e}). Reconnecting in {WS_RECONNECT_DELAY_SECONDS}s...")
                time.sleep(WS_RECONNECT_DELAY_SECONDS)

    def _connect_and_listen(self, agent_name):
        """Connect to TT WebSocket and route events."""
        try:
            token = self.token_manager.get_token(agent_name)
        except Exception as e:
            logger.error(f"WS [{agent_name}]: token error: {e}")
            time.sleep(WS_AUTH_RETRY_DELAY_SECONDS)
            return

        url = f"{self.ws_url}/ws/events/"
        logger.info(f"WS [{agent_name}]: connecting to {url}")

        # Client-side ping/pong (handled by the websockets library) is what
        # keeps the connection warm and detects dead peers. Protocol-level
        # control frames never surface through ws.recv(), so we cannot infer
        # liveness from data arrival — let the library do it: a missing pong
        # within ping_timeout raises ConnectionClosed, which _agent_loop
        # turns into a reconnect.
        with ws_client.connect(url, close_timeout=WS_CLOSE_TIMEOUT_SECONDS,
                               ping_interval=WS_PING_INTERVAL_SECONDS,
                               ping_timeout=WS_PING_TIMEOUT_SECONDS) as ws:
            # Wait for auth prompt, then authenticate.
            prompt = json.loads(ws.recv(timeout=WS_AUTH_TIMEOUT_SECONDS))
            if prompt.get('type') == 'auth_required':
                ws.send(json.dumps({'type': 'auth', 'token': token}))
                resp = json.loads(ws.recv(timeout=WS_AUTH_TIMEOUT_SECONDS))
                if resp.get('type') != 'auth_ok':
                    logger.error(
                        f"WS [{agent_name}]: auth failed — invalidating token cache"
                    )
                    # Force token refresh on next attempt via the public API.
                    self.token_manager.invalidate(agent_name)
                    time.sleep(WS_AUTH_RETRY_DELAY_SECONDS)
                    return
                logger.info(f"WS [{agent_name}]: authenticated as {resp.get('username')}")
                # toptic.ai's word on who the token is: it corrects the role name that stands in when GET /me/
                # failed at boot, so the agent recognises its own messages and the post requests addressed to it
                username = resp.get('username')
                if username and self.roles[agent_name].get('tt_username') != username:
                    logger.warning(f"WS [{agent_name}]: identity is {username} "
                                   f"(was {self.roles[agent_name].get('tt_username')!r})")
                    self.roles[agent_name]['tt_username'] = username

            self._last_contact[agent_name] = datetime.now(timezone.utc)
            self._on_authenticated(agent_name)
            try:
                self._receive_events(agent_name, ws)
            finally:
                # A half-open connection is noticed only after a missed pong,
                # so the gap starts at the last sign of life, not now.
                self._disconnected_at[agent_name] = (
                    self._last_contact.pop(agent_name, None) or datetime.now(timezone.utc)
                )

    def _receive_events(self, agent_name, ws):
        """Classify and route events until stopped or the connection fails."""
        # The library's keepalive pongs don't surface through recv(), so on a
        # quiet connection a probe ping of our own tells when the server last
        # answered. Its send time is a safe lower bound for that answer.
        probe = None
        probe_sent_at = None
        while not self._stopping:
            try:
                # A quiet connection is normal — events are bursty and the
                # team is often idle. Liveness is handled by ping_timeout on
                # connect(), so a recv timeout just means "no events yet":
                # loop back to re-check _stopping, don't reconnect.
                msg = ws.recv(timeout=WS_RECV_TIMEOUT_SECONDS)
            except TimeoutError:
                if probe is not None and probe.is_set():
                    self._last_contact[agent_name] = probe_sent_at
                    probe = None
                if probe is None and not self._stopping:
                    probe_sent_at = datetime.now(timezone.utc)
                    probe = ws.ping()
                continue
            self._last_contact[agent_name] = datetime.now(timezone.utc)

            try:
                event_data = json.loads(msg)
            except (json.JSONDecodeError, TypeError):
                continue

            if event_data.get('type') == 'pong':
                continue

            # Log raw event for debugging — truncate to avoid flooding
            raw_str = json.dumps(event_data)
            logger.debug(f"WS [{agent_name}]: raw event ({len(raw_str)} bytes): {raw_str[:300]}")

            tt_username = self.roles[agent_name].get('tt_username', agent_name)
            # One event that can't be read must not end the connection, which would reconnect and lose it (C3)
            try:
                classification = classify_event(tt_username, event_data)
            except Exception:
                # Its shape, not its text: the text is a user's message, which stays out of the ERROR log
                logger.exception(f"WS [{agent_name}]: event could not be classified, dropped: {describe_shape(event_data)}")
                continue

            # Before the INFO line: a streaming reply sends a message for
            # every chunk and a heartbeat snapshot every few seconds, which
            # would flood the INFO log.
            if classification.urgency == Urgency.IGNORE:
                level = logging.DEBUG
                if classification.event_type == 'unknown' and self._first_report_of(classification.summary):
                    # Once, where an operator sees it: toptic.ai may have added an event agents should get
                    level = logging.INFO
                logger.log(level, f"WS [{agent_name}]: ignoring {classification.event_type} — "
                                  f"{classification.summary}")
                continue

            logger.info(
                f"WS [{agent_name}]: received {classification.event_type} "
                f"({classification.urgency}) — {classification.summary}"
            )

            # Filter own messages: when the agent sends a message via MCP tools,
            # TT broadcasts it back over WebSocket. Skip it so the agent doesn't
            # waste tokens processing its own output.
            if classification.author == tt_username:
                logger.debug(f"WS [{agent_name}]: ignoring own message from {tt_username}")
                continue

            wake_on = self.roles[agent_name].get('wake_on')
            if not matches_wake_on(classification, wake_on):
                logger.info(
                    f"WS [{agent_name}]: filtered by wake_on — "
                    f"{classification.event_type} not in {wake_on}"
                )
                continue

            if self._is_duplicate(agent_name, classification):
                logger.info(
                    f"WS [{agent_name}]: dedup — dropping repeat "
                    f"{classification.event_type}/{classification.message_id}"
                )
                continue

            queue = self.event_queues.get(agent_name)
            if queue:
                queue.push(classification)
                logger.info(f"WS [{agent_name}]: pushed to queue (size={queue.size})")
