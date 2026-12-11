"""Stream each channels-mode agent's tmux pane to TT via WebSocket.

One publisher thread per role with `console_stream: true`. Each thread
captures the agent's tmux pane every INTERVAL seconds and sends changed
frames to /ws/agents/<name>/console-publish/ on TT, authenticated with
the agent's TT token via the first-message handshake.

When no viewers are watching, the publisher pauses: it holds the WS
connection open but stops capturing and sending frames. TT forwards
browser keepalive/resume messages as `viewer_keepalive`/`viewer_resume`;
each arrival refreshes the per-connection activity timestamp. If no
signal arrives within `idle_threshold` seconds, the publisher transitions
to paused and sends `{type:'paused'}` to notify viewers. The first
signal after that transitions back and sends `{type:'resumed'}`.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time

from dataclasses import dataclass

try:
    from websockets.sync.client import connect as ws_connect
    _HAS_WEBSOCKETS = True
except ImportError:  # pragma: no cover — websockets is a soft dep
    _HAS_WEBSOCKETS = False

logger = logging.getLogger(__name__)


DEFAULT_INTERVAL_SEC = 1.0
DEFAULT_TMUX_COLS = 120
DEFAULT_TMUX_ROWS = 40
DEFAULT_IDLE_THRESHOLD_SEC = 3 * 60  # 3 minutes — ~3 missed keepalives

# Exponential backoff with cap. Attempt n waits min(2^(n-1), MAX_DELAY).
# Reaches the cap after 4-5 failed tries; keeps us polite to TT during
# long outages without adding per-attempt jitter complexity.
RECONNECT_MAX_DELAY = 15

# What a frame must not show its viewers (channelmaster audit, finding 10): an agent that prints `env` or a credentials
# file streams it to everyone watching the Agent Console. Secrets in these shapes, and the known values below, become
# REDACTED before a frame leaves channelmaster.
REDACTED = '[redacted]'
SECRET_PATTERNS = (
    re.compile(r'tt_live_[A-Za-z0-9]{16,}'),                       # toptic.ai API tokens
    re.compile(r'sk-ant-[A-Za-z0-9_\-]{20,}'),                      # Anthropic keys and Claude login tokens
    re.compile(r'sk-[A-Za-z0-9_\-]{20,}'),                          # OpenAI-style keys
    re.compile(r'hvs\.[A-Za-z0-9_\-]{20,}'),                         # OpenBao / Vault tokens
    re.compile(r'(?i)(?<=bearer )[A-Za-z0-9._\-]{16,}'),            # Authorization headers
    re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)', re.DOTALL),
)
# Environment variables whose values are secrets, by name; shorter values are left alone (too many false hits)
SECRET_ENV_NAME = re.compile(r'TOKEN|SECRET|PASSWORD|API_KEY|PRIVATE_KEY', re.IGNORECASE)
MIN_KNOWN_SECRET_LENGTH = 12


def known_secrets(role_token: str, environ) -> list[str]:
    """The role's own token and every secret-named environment value long enough to be one, longest first."""
    values = {role_token} | {value for name, value in environ.items() if SECRET_ENV_NAME.search(name)}
    return sorted((v for v in values if v and len(v) >= MIN_KNOWN_SECRET_LENGTH), key=len, reverse=True)


def redact_secrets(text: str, known: list[str]) -> str:
    """``text`` with every known secret value and every SECRET_PATTERNS match replaced by REDACTED."""
    for value in known:
        text = text.replace(value, REDACTED)
    for pattern in SECRET_PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


@dataclass(frozen=True)
class PaneCapture:
    """A pane's text with its wrapped rows joined, one logical line per line, and the pane's width."""
    width: int
    text: str


def wrap_to_width(text: str, width: int) -> str:
    """``text`` cut into rows of at most ``width`` characters, as the pane wraps it, trailing spaces trimmed.

    Counts characters, not cells: a line with wide characters (CJK, emoji) is cut a little later than tmux cuts it."""
    rows = []
    for line in text.split('\n'):
        pieces = [line[start:start + width] for start in range(0, len(line), width)] or ['']
        rows.extend(piece.rstrip(' ') for piece in pieces)
    return '\n'.join(rows)


def pane_frame(capture: PaneCapture, known: list[str]) -> str:
    """The frame viewers see: redacted on the joined lines, so a secret the pane wrapped is still found whole,
    then wrapped back to the pane's width."""
    return wrap_to_width(redact_secrets(capture.text, known), capture.width)


VIEWER_SIGNAL_TYPES = frozenset({'viewer_keepalive', 'viewer_resume'})
VIEWER_DISCONNECT_TYPE = 'viewer_disconnect'


def _env_idle_threshold() -> float:
    raw = os.environ.get('CONSOLE_IDLE_THRESHOLD_SEC')
    if not raw:
        return float(DEFAULT_IDLE_THRESHOLD_SEC)
    try:
        value = float(raw)
    except ValueError:
        logger.warning(
            "CONSOLE_IDLE_THRESHOLD_SEC=%r is not a number, using default %d",
            raw, DEFAULT_IDLE_THRESHOLD_SEC,
        )
        return float(DEFAULT_IDLE_THRESHOLD_SEC)
    if value <= 0:
        return float(DEFAULT_IDLE_THRESHOLD_SEC)
    return value


class ConsolePublisher:
    """Per-agent tmux-capture → TT-WebSocket loop.

    start() spawns one daemon thread per enabled agent; each owns its own
    WS connection + retry loop so a stuck tmux call on one agent can't
    block others. stop() signals shutdown; threads exit on the next tick.
    """

    def __init__(self,
                 roles: dict,
                 token_manager,
                 ws_url_base: str,
                 interval: float = DEFAULT_INTERVAL_SEC,
                 idle_threshold: float | None = None):
        """
        Args:
            roles: role_name → role_config dict; `console_stream: true` opts in.
            token_manager: supplies `get_token(agent_name)` for WS auth.
            ws_url_base: "ws://host" or "wss://host" — same base EventRouter
                uses for /ws/events/.
            interval: seconds between capture ticks.
            idle_threshold: seconds without a viewer signal before pausing
                the stream. Falls back to CONSOLE_IDLE_THRESHOLD_SEC env var,
                then to DEFAULT_IDLE_THRESHOLD_SEC (3 min).
        """
        self.roles = roles
        self.token_manager = token_manager
        self.ws_url_base = ws_url_base.rstrip('/')
        self.interval = interval
        self.idle_threshold = (
            idle_threshold if idle_threshold is not None else _env_idle_threshold()
        )
        self._stopping = threading.Event()
        self._threads: dict[str, threading.Thread] = {}

    def _enabled_agents(self) -> list[str]:
        return [
            name for name, cfg in self.roles.items()
            if cfg.get('console_stream', False)
            and cfg.get('runtime', 'claude-code') == 'claude-code'
            and cfg.get('mode', 'channels') == 'channels'
        ]

    def start(self) -> None:
        agents = self._enabled_agents()
        if not agents:
            logger.info("console publisher: no agents opted in, not starting")
            return
        if not _HAS_WEBSOCKETS:
            logger.warning(
                "console publisher: websockets library not installed, "
                "stream disabled (pip install websockets)"
            )
            return

        self._stopping.clear()
        for name in agents:
            t = threading.Thread(
                target=self._loop,
                args=(name,),
                daemon=True,
                name=f"console-pub-{name}",
            )
            self._threads[name] = t
            t.start()
        logger.info(
            "console publisher started for %d agent(s): %s (idle_threshold=%ss)",
            len(agents), ', '.join(agents), int(self.idle_threshold),
        )

    def stop(self) -> None:
        self._stopping.set()
        # capture-pane has a 5s subprocess timeout; give threads enough
        # headroom to finish an in-flight capture before we return.
        for t in self._threads.values():
            t.join(timeout=6.0)

    def _tmux_session_name(self, agent_name: str) -> str:
        return f"cm-{agent_name}"

    def _tt_username(self, agent_name: str) -> str:
        """Resolve the TT username for a role. Falls back to role name."""
        return self.roles.get(agent_name, {}).get('tt_username', agent_name)

    def _publish_url(self, agent_name: str) -> str:
        tt_user = self._tt_username(agent_name)
        return f"{self.ws_url_base}/ws/agents/{tt_user}/console-publish/"

    def _capture_pane(self, agent_name: str) -> PaneCapture | None:
        session = self._tmux_session_name(agent_name)
        # -J joins the rows tmux wrapped; the width comes from the same tmux call, so it is the pane's width at that
        # moment (someone attached may have resized it)
        try:
            result = subprocess.run(
                ['tmux', 'display-message', '-p', '-t', session, '#{pane_width}', ';',
                 'capture-pane', '-p', '-J', '-t', session],
                capture_output=True, text=True, timeout=5,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError) as e:
            logger.warning("console publisher [%s]: capture-pane failed: %s", agent_name, e)
            return None
        if result.returncode != 0:
            return None
        width, _, text = result.stdout.partition('\n')
        if not width.isdigit() or int(width) == 0:
            return None
        return PaneCapture(int(width), text)

    def _drain_incoming(self, ws, agent_name: str, state: dict) -> bool:
        """Drain pending incoming messages non-blockingly.

        Returns True if at least one viewer_keepalive or viewer_resume
        arrived, meaning the idle clock should reset. Any viewer signal
        also drops `last_frame` so the next tick sends a fresh frame —
        otherwise a viewer attaching to an already-active publisher sees
        a blank pane until tmux output changes. viewer_disconnect pauses
        the stream right here.
        """
        saw_signal = False
        while True:
            try:
                raw = ws.recv(timeout=0)
            except TimeoutError:
                break
            try:
                data = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            msg_type = data.get('type')
            if msg_type in VIEWER_SIGNAL_TYPES:
                saw_signal = True
                state['last_frame'] = None
            elif msg_type == VIEWER_DISCONNECT_TYPE:
                if not state['paused']:
                    state['paused'] = True
                    ws.send(json.dumps({'type': 'paused'}))
                    logger.info(
                        "console publisher [%s]: paused (viewer disconnected)",
                        agent_name,
                    )
            else:
                logger.debug(
                    "console publisher [%s]: unknown incoming msg type=%r",
                    agent_name, msg_type,
                )
        return saw_signal

    def _tick(self, ws, agent_name: str, state: dict, now: float) -> None:
        """Run one pause/stream cycle against `ws`, mutating `state` in place.

        `state` keys:
          - paused (bool)
          - last_activity (monotonic seconds)
          - last_frame (str | None)
        """
        if self._drain_incoming(ws, agent_name, state):
            state['last_activity'] = now
            if state['paused']:
                state['paused'] = False
                state['last_frame'] = None
                ws.send(json.dumps({'type': 'resumed'}))
                logger.info(
                    "console publisher [%s]: resumed (viewer signal)",
                    agent_name,
                )

        if not state['paused']:
            idle_for = now - state['last_activity']
            if idle_for > self.idle_threshold:
                state['paused'] = True
                ws.send(json.dumps({'type': 'paused'}))
                logger.info(
                    "console publisher [%s]: paused (idle for %ds)",
                    agent_name, int(idle_for),
                )

        if not state['paused']:
            capture = self._capture_pane(agent_name)
            if capture is not None:
                frame = pane_frame(capture, state['secrets'])
                if frame != state['last_frame']:
                    ws.send(json.dumps({'type': 'frame', 'data': frame}))
                    state['last_frame'] = frame

    def _loop(self, agent_name: str) -> None:
        logger.info("console publisher [%s]: started", agent_name)
        attempt = 0

        while not self._stopping.is_set():
            try:
                token = self.token_manager.get_token(agent_name)
            except Exception as e:
                logger.warning("console publisher [%s]: no token, retrying: %s", agent_name, e)
                self._stopping.wait(self.interval)
                continue

            url = self._publish_url(agent_name)
            try:
                with ws_connect(url, close_timeout=5) as ws:
                    # Auth handshake: TT prompts `auth_required`, we send
                    # the agent's token, TT replies `auth_ok` or closes.
                    prompt = json.loads(ws.recv(timeout=10))
                    if prompt.get('type') == 'auth_required':
                        ws.send(json.dumps({'type': 'auth', 'token': token}))
                        resp = json.loads(ws.recv(timeout=10))
                        if resp.get('type') != 'auth_ok':
                            logger.error(
                                "console publisher [%s]: auth failed: %s",
                                agent_name, resp,
                            )
                            # Drop the cached token so the retry refetches —
                            # otherwise a server-side-rotated token keeps
                            # failing for up to TOKEN_CACHE_TTL. Mirrors what
                            # EventRouter does after a 401.
                            self.token_manager.invalidate(agent_name)
                            self._stopping.wait(30)
                            continue

                    logger.info("console publisher [%s]: authenticated, streaming", agent_name)
                    attempt = 0
                    # Start active: send frames immediately so viewers see content
                    # on connect. The idle threshold will pause the stream if no
                    # viewer keepalives arrive within idle_threshold seconds.
                    state = {
                        'paused': False,
                        'last_activity': time.monotonic(),
                        'last_frame': None,
                        'secrets': known_secrets(token, os.environ),
                    }
                    while not self._stopping.is_set():
                        self._tick(ws, agent_name, state, time.monotonic())
                        self._stopping.wait(self.interval)
            except Exception as e:
                attempt += 1
                delay = min(2 ** (attempt - 1), RECONNECT_MAX_DELAY)
                logger.warning(
                    "console publisher [%s]: WS error (%s) — reconnect in %ds",
                    agent_name, e, delay,
                )
                self._stopping.wait(delay)

        logger.info("console publisher [%s]: stopped", agent_name)
