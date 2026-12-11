"""Tests for channelmaster/console_publisher.py."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from channelmaster.console_publisher import (
    ConsolePublisher,
    DEFAULT_IDLE_THRESHOLD_SEC,
    PaneCapture,
    _env_idle_threshold,
)


class _StubTokenManager:
    def get_token(self, agent_name):
        return f"tt_live_stub_{agent_name}"


class _FakeWS:
    """Minimal websockets.sync.client stand-in.

    `inbox` is a FIFO of raw messages to hand out via recv(). When empty,
    recv(timeout=0) raises TimeoutError (matching the real library).
    `sent` captures everything written via send().
    """

    def __init__(self, inbox=None):
        self.inbox = list(inbox or [])
        self.sent: list[str] = []

    def recv(self, timeout=None):
        if not self.inbox:
            raise TimeoutError('no message')
        return self.inbox.pop(0)

    def send(self, msg):
        self.sent.append(msg)


def _role(**kw):
    base = {
        'runtime': 'claude-code',
        'mode': 'channels',
        'console_stream': True,
    }
    base.update(kw)
    return base


def _publisher(roles, **kw):
    return ConsolePublisher(
        roles=roles,
        token_manager=_StubTokenManager(),
        ws_url_base='ws://tt.example',
        **kw,
    )


def test_enabled_agents_respects_console_stream_flag():
    pub = _publisher({
        'dev': _role(),
        'manager': _role(console_stream=False),
        'reporter': _role(mode='on_demand'),
        'python-agent': _role(runtime='python'),
    })
    assert pub._enabled_agents() == ['dev']


def test_start_with_no_enabled_agents_is_noop():
    pub = _publisher({'dev': _role(console_stream=False)})
    pub.start()
    assert pub._threads == {}
    pub.stop()


def test_publish_url_uses_agent_name_in_path():
    pub = _publisher({'dev': _role()})
    assert pub._publish_url('dev') == 'ws://tt.example/ws/agents/dev/console-publish/'


def test_publish_url_strips_trailing_slash_from_base():
    pub = ConsolePublisher(
        roles={'dev': _role()},
        token_manager=_StubTokenManager(),
        ws_url_base='ws://tt.example/',
    )
    assert pub._publish_url('dev') == 'ws://tt.example/ws/agents/dev/console-publish/'


def test_capture_pane_returns_none_on_timeout(monkeypatch):
    import subprocess
    def _raise(*a, **kw):
        raise subprocess.TimeoutExpired(cmd='tmux', timeout=5)
    monkeypatch.setattr(subprocess, 'run', _raise)
    pub = _publisher({'dev': _role()})
    assert pub._capture_pane('dev') is None


def test_capture_pane_returns_none_when_tmux_missing_session(monkeypatch):
    import subprocess
    fake_result = subprocess.CompletedProcess(
        args=['tmux'], returncode=1, stdout='', stderr='no session',
    )
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: fake_result)
    pub = _publisher({'dev': _role()})
    assert pub._capture_pane('dev') is None


def test_capture_pane_returns_width_and_joined_text_on_success(monkeypatch):
    import subprocess
    fake_result = subprocess.CompletedProcess(
        args=['tmux'], returncode=0, stdout='120\nhello world\n', stderr='',
    )
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: fake_result)
    pub = _publisher({'dev': _role()})
    assert pub._capture_pane('dev') == PaneCapture(120, 'hello world\n')


def test_tmux_session_name_matches_session_py_convention():
    """Must match session.py's `cm-{agent_name}` format (see session.py:195)."""
    pub = _publisher({'dev': _role()})
    assert pub._tmux_session_name('dev') == 'cm-dev'
    assert pub._tmux_session_name('tt-manager') == 'cm-tt-manager'


def test_env_idle_threshold_uses_default_without_env(monkeypatch):
    monkeypatch.delenv('CONSOLE_IDLE_THRESHOLD_SEC', raising=False)
    assert _env_idle_threshold() == float(DEFAULT_IDLE_THRESHOLD_SEC)


def test_env_idle_threshold_reads_env(monkeypatch):
    monkeypatch.setenv('CONSOLE_IDLE_THRESHOLD_SEC', '120')
    assert _env_idle_threshold() == 120.0


def test_env_idle_threshold_rejects_junk_and_non_positive(monkeypatch):
    monkeypatch.setenv('CONSOLE_IDLE_THRESHOLD_SEC', 'abc')
    assert _env_idle_threshold() == float(DEFAULT_IDLE_THRESHOLD_SEC)
    monkeypatch.setenv('CONSOLE_IDLE_THRESHOLD_SEC', '0')
    assert _env_idle_threshold() == float(DEFAULT_IDLE_THRESHOLD_SEC)
    monkeypatch.setenv('CONSOLE_IDLE_THRESHOLD_SEC', '-5')
    assert _env_idle_threshold() == float(DEFAULT_IDLE_THRESHOLD_SEC)


def test_drain_incoming_reports_viewer_keepalive_as_signal():
    pub = _publisher({'dev': _role()})
    ws = _FakeWS(inbox=[json.dumps({'type': 'viewer_keepalive'})])
    assert pub._drain_incoming(ws, 'dev', {'paused': False, 'last_activity': 0, 'last_frame': None}) is True


def test_drain_incoming_reports_viewer_resume_as_signal():
    pub = _publisher({'dev': _role()})
    ws = _FakeWS(inbox=[json.dumps({'type': 'viewer_resume'})])
    assert pub._drain_incoming(ws, 'dev', {'paused': False, 'last_activity': 0, 'last_frame': None}) is True


def test_drain_incoming_viewer_signal_drops_last_frame_to_force_fresh_send():
    """Any viewer signal (keepalive or resume) drops last_frame so the next
    tick sends a fresh frame. Without this, a viewer attaching to an
    already-active publisher sees a blank pane until tmux output changes."""
    pub = _publisher({'dev': _role()})

    for msg in ('viewer_keepalive', 'viewer_resume'):
        state = {'paused': False, 'last_activity': 0, 'last_frame': 'held-frame', 'secrets': []}
        ws = _FakeWS(inbox=[json.dumps({'type': msg})])
        pub._drain_incoming(ws, 'dev', state)
        assert state['last_frame'] is None, f"{msg} must drop last_frame"


def test_drain_incoming_ignores_unknown_types():
    pub = _publisher({'dev': _role()})
    ws = _FakeWS(inbox=[json.dumps({'type': 'something_else'})])
    assert pub._drain_incoming(ws, 'dev', {'paused': False, 'last_activity': 0, 'last_frame': None}) is False


def test_drain_incoming_skips_malformed_payloads_without_raising():
    pub = _publisher({'dev': _role()})
    ws = _FakeWS(inbox=['not-json', json.dumps(['not', 'a', 'dict']),
                        json.dumps({'type': 'viewer_keepalive'})])
    # Malformed entries don't stop the loop; the real signal still registers.
    assert pub._drain_incoming(ws, 'dev', {'paused': False, 'last_activity': 0, 'last_frame': None}) is True


def test_drain_incoming_empty_inbox_returns_false():
    pub = _publisher({'dev': _role()})
    ws = _FakeWS(inbox=[])
    assert pub._drain_incoming(ws, 'dev', {'paused': False, 'last_activity': 0, 'last_frame': None}) is False


def test_drain_incoming_drains_all_pending_messages():
    pub = _publisher({'dev': _role()})
    ws = _FakeWS(inbox=[
        json.dumps({'type': 'viewer_keepalive'}),
        json.dumps({'type': 'viewer_keepalive'}),
        json.dumps({'type': 'viewer_resume'}),
    ])
    pub._drain_incoming(ws, 'dev', {'paused': False, 'last_activity': 0, 'last_frame': None})
    assert ws.inbox == []


def test_drain_incoming_viewer_disconnect_pauses_immediately():
    pub = _publisher({'dev': _role()})
    ws = _FakeWS(inbox=[json.dumps({'type': 'viewer_disconnect'})])
    state = {'paused': False, 'last_activity': 100.0, 'last_frame': 'some-frame', 'secrets': []}
    result = pub._drain_incoming(ws, 'dev', state)
    assert result is False  # disconnect is not a keepalive signal
    assert state['paused'] is True
    types = [json.loads(m).get('type') for m in ws.sent]
    assert 'paused' in types


def test_drain_incoming_viewer_disconnect_noop_when_already_paused():
    pub = _publisher({'dev': _role()})
    ws = _FakeWS(inbox=[json.dumps({'type': 'viewer_disconnect'})])
    state = {'paused': True, 'last_activity': 100.0, 'last_frame': None, 'secrets': []}
    pub._drain_incoming(ws, 'dev', state)
    assert state['paused'] is True
    assert ws.sent == []  # no duplicate paused message


def test_publisher_accepts_explicit_idle_threshold_override():
    pub = _publisher({'dev': _role()}, idle_threshold=7.5)
    assert pub.idle_threshold == 7.5


def test_publisher_falls_back_to_env_when_threshold_not_passed(monkeypatch):
    monkeypatch.setenv('CONSOLE_IDLE_THRESHOLD_SEC', '42')
    pub = _publisher({'dev': _role()})
    assert pub.idle_threshold == 42.0


def _make_tick_pub(monkeypatch, *, frame='screen-v1', idle_threshold=100.0):
    pub = _publisher({'dev': _role()}, idle_threshold=idle_threshold)
    monkeypatch.setattr(pub, '_capture_pane', lambda _name: PaneCapture(120, frame))
    return pub


def test_tick_starts_paused_no_frames_sent_without_viewer_signal(monkeypatch):
    pub = _make_tick_pub(monkeypatch)
    ws = _FakeWS()
    state = {'paused': True, 'last_activity': 100.0, 'last_frame': None, 'secrets': []}
    pub._tick(ws, 'dev', state, now=101.0)
    assert state['paused'] is True
    assert state['last_frame'] is None
    assert ws.sent == []


def test_tick_resumes_and_sends_frame_on_viewer_keepalive(monkeypatch):
    pub = _make_tick_pub(monkeypatch, frame='hello')
    ws = _FakeWS(inbox=[json.dumps({'type': 'viewer_keepalive'})])
    state = {'paused': True, 'last_activity': 100.0, 'last_frame': None, 'secrets': []}
    pub._tick(ws, 'dev', state, now=200.0)
    assert state['paused'] is False
    assert state['last_activity'] == 200.0
    assert state['last_frame'] == 'hello'
    types = [json.loads(m).get('type') for m in ws.sent]
    assert types == ['resumed', 'frame']


def test_tick_resumes_on_viewer_resume(monkeypatch):
    pub = _make_tick_pub(monkeypatch, frame='x')
    ws = _FakeWS(inbox=[json.dumps({'type': 'viewer_resume'})])
    state = {'paused': True, 'last_activity': 0.0, 'last_frame': None, 'secrets': []}
    pub._tick(ws, 'dev', state, now=10.0)
    assert state['paused'] is False


def test_tick_pauses_when_idle_exceeds_threshold(monkeypatch):
    pub = _make_tick_pub(monkeypatch, idle_threshold=30.0)
    ws = _FakeWS()
    state = {'paused': False, 'last_activity': 100.0, 'last_frame': 'prev', 'secrets': []}
    pub._tick(ws, 'dev', state, now=131.0)
    assert state['paused'] is True
    types = [json.loads(m).get('type') for m in ws.sent]
    assert types == ['paused']


def test_tick_does_not_pause_while_within_threshold(monkeypatch):
    pub = _make_tick_pub(monkeypatch, frame='same', idle_threshold=30.0)
    ws = _FakeWS()
    state = {'paused': False, 'last_activity': 100.0, 'last_frame': 'same', 'secrets': []}
    pub._tick(ws, 'dev', state, now=125.0)
    assert state['paused'] is False
    assert ws.sent == []  # same frame, nothing to send


def test_tick_sends_frame_only_when_changed(monkeypatch):
    pub = _make_tick_pub(monkeypatch, frame='v2')
    ws = _FakeWS()
    state = {'paused': False, 'last_activity': 100.0, 'last_frame': 'v1', 'secrets': []}
    pub._tick(ws, 'dev', state, now=101.0)
    assert state['last_frame'] == 'v2'
    assert len(ws.sent) == 1
    assert json.loads(ws.sent[0]) == {'type': 'frame', 'data': 'v2'}


def test_tick_skips_frame_when_capture_returns_none(monkeypatch):
    pub = _publisher({'dev': _role()}, idle_threshold=100.0)
    monkeypatch.setattr(pub, '_capture_pane', lambda _name: None)
    ws = _FakeWS()
    state = {'paused': False, 'last_activity': 100.0, 'last_frame': 'prev', 'secrets': []}
    pub._tick(ws, 'dev', state, now=101.0)
    assert state['last_frame'] == 'prev'
    assert ws.sent == []


def test_tick_signal_while_running_resets_activity_without_resume_msg(monkeypatch):
    """Signal arriving while already streaming should refresh the idle clock
    but NOT re-send a 'resumed' message — nothing changed for viewers."""
    pub = _make_tick_pub(monkeypatch, frame='same')
    ws = _FakeWS(inbox=[json.dumps({'type': 'viewer_keepalive'})])
    state = {'paused': False, 'last_activity': 10.0, 'last_frame': 'same', 'secrets': []}
    pub._tick(ws, 'dev', state, now=50.0)
    assert state['last_activity'] == 50.0
    types = [json.loads(m).get('type') for m in ws.sent]
    assert 'resumed' not in types


def test_tick_clears_last_frame_on_resume_to_force_next_send(monkeypatch):
    """After a pause/resume cycle, the next frame must be sent even if the
    tmux pane hasn't changed — otherwise the viewer's pane stays blank."""
    pub = _make_tick_pub(monkeypatch, frame='unchanged-pane')
    ws = _FakeWS(inbox=[json.dumps({'type': 'viewer_keepalive'})])
    state = {'paused': True, 'last_activity': 0.0, 'last_frame': 'unchanged-pane', 'secrets': []}
    pub._tick(ws, 'dev', state, now=1.0)
    assert state['last_frame'] == 'unchanged-pane'
    types = [json.loads(m).get('type') for m in ws.sent]
    assert types == ['resumed', 'frame']


# What a frame may show (channelmaster audit, finding 10)

def test_a_frame_shows_no_token_key_or_private_key():
    from channelmaster.console_publisher import REDACTED, known_secrets, redact_secrets
    environ = {'TT_TOKEN_DEV': 'tt_live_' + 'a' * 40, 'ANTHROPIC_API_KEY': 'not-shaped-like-a-key-123',
               'BAO_TOKEN': 'hvs.' + 'b' * 30, 'HOME': '/home/claude', 'SHORT_TOKEN': 'abc'}
    screen = ('$ env\nTT_TOKEN_DEV=tt_live_' + 'a' * 40 + '\nANTHROPIC_API_KEY=not-shaped-like-a-key-123\n'
              'HOME=/home/claude\n$ cat ~/.claude/.credentials.json\n{"accessToken": "sk-ant-oat01-' + 'c' * 30 + '"}\n'
              'curl -H "Authorization: Bearer ' + 'd' * 24 + '"\n-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n')
    shown = redact_secrets(screen, known_secrets('tt_live_' + 'e' * 40, environ))
    for secret in ('a' * 40, 'not-shaped-like-a-key-123', 'c' * 30, 'd' * 24, 'abc\n'):
        assert secret not in shown, secret
    assert 'HOME=/home/claude' in shown
    assert shown.count(REDACTED) >= 5


def test_the_streamed_frame_is_the_redacted_one(monkeypatch):
    pub = _make_tick_pub(monkeypatch, frame='token tt_live_' + 'f' * 40 + ' here')
    ws = _FakeWS(inbox=[json.dumps({'type': 'viewer_keepalive'})])
    state = {'paused': True, 'last_activity': 100.0, 'last_frame': None, 'secrets': []}
    pub._tick(ws, 'dev', state, now=200.0)
    frames = [json.loads(m)['data'] for m in ws.sent if json.loads(m).get('type') == 'frame']
    assert frames == ['token [redacted] here']



# A secret the pane wrapped (task 224)

WRAP_WIDTH = 40


@pytest.fixture
def own_tmux_server(monkeypatch):
    """A tmux server of this test's own: TMUX_TMPDIR gives it its own socket and TMUX is unset, so no command reaches
    a server the test itself may run in."""
    import os
    import shutil
    import subprocess
    import tempfile
    if shutil.which('tmux') is None:
        pytest.skip('tmux is not installed')
    socket_dir = tempfile.mkdtemp(prefix='cm-tmux-', dir='/tmp')  # a unix socket path must stay short
    monkeypatch.delenv('TMUX', raising=False)
    monkeypatch.setenv('TMUX_TMPDIR', socket_dir)
    yield
    socket = os.path.join(socket_dir, f'tmux-{os.getuid()}', 'default')
    subprocess.run(['tmux', '-S', socket, 'kill-server'], capture_output=True)
    shutil.rmtree(socket_dir, ignore_errors=True)


def test_a_secret_wrapped_at_the_pane_width_is_redacted_whole(own_tmux_server):
    import subprocess
    import time
    from channelmaster.console_publisher import REDACTED, known_secrets, pane_frame
    token, known = 'tt_live_' + 'Q' * 40, 'K' * 30
    # Each starts a few characters before the edge: neither row holds enough of it to be recognised on its own
    shown = ['x' * (WRAP_WIDTH - 10) + ' ' + token, 'y' * (WRAP_WIDTH - 5) + ' ' + known]
    subprocess.run(['tmux', 'new-session', '-d', '-s', 'cm-dev', '-x', str(WRAP_WIDTH), '-y', '10',
                    f"printf '%s\\n%s\\n' '{shown[0]}' '{shown[1]}'; sleep 30"], check=True)
    pub = _publisher({'dev': _role()})
    deadline = time.monotonic() + 5
    capture = pub._capture_pane('dev')
    while (capture is None or known not in capture.text) and time.monotonic() < deadline:
        time.sleep(0.05)
        capture = pub._capture_pane('dev')

    frame = pane_frame(capture, known_secrets('', {'SOME_TOKEN': known}))

    assert capture.width == WRAP_WIDTH
    assert 'QQQQ' not in frame and 'KKKK' not in frame
    assert frame.replace('\n', '').count(REDACTED) == 2  # the marker itself may wrap
    assert frame.startswith('x' * (WRAP_WIDTH - 10) + ' [redacted')
    assert all(len(row) <= WRAP_WIDTH for row in frame.split('\n'))
