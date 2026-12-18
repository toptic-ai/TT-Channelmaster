"""Per-agent Unix socket bus for channels-mode agents.

Owns one Unix socket per channels-mode agent, accepts connections from
the `toptic_mcp/channel.py` subprocess spawned by Claude Code, and
forwards events from the per-agent EventQueue as newline-delimited JSON.

Uses a lightweight ack protocol: channelmaster keeps a bounded outstanding
window of sent-but-unacked events, replays them on channel.py reconnect,
and drains them from the window only after the corresponding
{"type": "ack", "seq": N} line comes back. Gives at-least-once delivery
semantics from TT to the Claude Code session.

On each successful ack, ChannelBusServer invokes an optional on_ack callback
with the acked event so side-effects (notably: marking the corresponding TT
notification as read — see notification_marker.py) stay decoupled from the
bus protocol itself.
"""
from __future__ import annotations

import json
import logging
import os
import select
import socket
import stat
import struct
import threading

from collections import OrderedDict
from typing import Iterable

logger = logging.getLogger(__name__)


SCHEMA_VERSION = 1

# Per-agent outstanding window cap. Matches EventQueue cap; if the channel.py
# has been disconnected long enough to fill this, we're in a degenerate
# state and dropping oldest is the right behavior.
DEFAULT_OUTSTANDING_MAX = 100

# Write deadline for socket sends. A slow Claude Code must not stall the bus.
DEFAULT_WRITE_TIMEOUT = 30.0


class OutstandingWindow:
    """Bounded ordered buffer of sent-but-unacked events.

    Thread-safe. The channels-mode bus consumer adds events here as it
    writes them to the socket, and removes them when the matching ack
    line comes back from channel.py. On reconnect, all remaining events
    are replayed in seq order before any fresh events are sent.
    """

    def __init__(self, max_size: int = DEFAULT_OUTSTANDING_MAX):
        self._max = max_size
        self._lock = threading.Lock()
        self._entries: OrderedDict[int, dict] = OrderedDict()
        self.overflow_count = 0

    def add(self, seq: int, event: dict) -> None:
        with self._lock:
            self._entries[seq] = event
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)
                self.overflow_count += 1

    def ack(self, seq: int) -> dict | None:
        """Remove the acked event from the window and return it (or None).

        Callers use the return value to trigger side-effects — most notably
        marking the corresponding TT notification read now that we know it
        was successfully pushed into the Claude Code session.
        """
        with self._lock:
            return self._entries.pop(seq, None)

    def pending_events(self) -> Iterable[dict]:
        """Return a snapshot list of pending events in seq order."""
        with self._lock:
            return list(self._entries.values())

    def next_seq(self) -> int:
        """Seq number safe to allocate for a new event.

        One past the highest outstanding seq — ensures replayed events and
        fresh events from a reconnected session never collide in the window.
        """
        with self._lock:
            return (max(self._entries.keys()) + 1) if self._entries else 1

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


def _serialize_event(seq: int, classification) -> dict:
    """Translate a Classification into the bus-protocol event dict.

    Reads directly from Classification fields — never re-parses raw.
    classify_event already extracted everything at parse time.
    """
    event: dict = {
        "type": "event",
        "schema_version": SCHEMA_VERSION,
        "seq": seq,
        "event_type": classification.event_type,
        "urgency": classification.urgency,
        "chat_id": classification.chat_id,
        "author": {"username": classification.author},
        "message_id": classification.message_id,
        "ts": classification.ts,
        "body": classification.body or classification.summary,
    }
    # Optional fields — include only when populated so channel.py hint-building
    # can branch on presence without always-empty defaults cluttering the tag.
    for attr in ("chat_kind", "chat_name", "topic_id", "post_id", "project_id", "task_id",
                 "notification_id", "documents", "origin"):
        value = getattr(classification, attr, '')
        if value:
            event[attr] = value
    return event


class _AgentBusSession:
    """One accepted client (channel.py subprocess).

    Owns the client socket, a writer thread that drains the EventQueue
    and replays the outstanding window, and a reader thread that consumes
    ack lines. Threads are plain daemon threads to match the existing
    channelmaster pattern (EventRouter's per-agent thread).
    """

    def __init__(self,
                 agent_name: str,
                 client_sock: socket.socket,
                 queue: "EventQueue",
                 outstanding: OutstandingWindow,
                 stopping: threading.Event,
                 write_timeout: float = DEFAULT_WRITE_TIMEOUT,
                 on_ack=None):

        self.agent_name = agent_name
        self.sock = client_sock
        self.queue = queue
        self.outstanding = outstanding
        self.stopping = stopping
        self.write_timeout = write_timeout
        self.on_ack = on_ack
        self.sock.settimeout(None)
        self._next_seq_lock = threading.Lock()
        # Seed past any still-outstanding seqs so a reconnect doesn't collide
        # with replayed entries in the OutstandingWindow OrderedDict.
        self._next_seq = self.outstanding.next_seq()
        self._closed = False

    def _allocate_seq(self) -> int:
        with self._next_seq_lock:
            seq = self._next_seq
            self._next_seq += 1
            return seq

    def _send_line(self, obj: dict) -> bool:
        """Write a single JSON line. Returns True on success."""
        try:
            line = json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n"
            _, ready, _ = select.select([], [self.sock.fileno()], [], self.write_timeout)
            if not ready:
                logger.warning(
                    "[%s] bus write timed out after %.0fs",
                    self.agent_name, self.write_timeout,
                )
                return False
            self.sock.sendall(line)
            return True
        except (BrokenPipeError, ConnectionResetError, OSError) as e:
            logger.warning("[%s] bus write failed: %s", self.agent_name, e)
            return False

    def _writer_loop(self) -> None:
        """Replay outstanding window, then drain EventQueue into the socket."""
        logger.info("[%s] bus writer started", self.agent_name)

        pending = list(self.outstanding.pending_events())
        if pending:
            logger.debug("[%s] replaying %d outstanding events", self.agent_name, len(pending))
        for event in pending:
            if self.stopping.is_set() or self._closed:
                return
            if not self._send_line(event):
                return

        while not self.stopping.is_set() and not self._closed:
            got = self.queue.wait_for_events(timeout=1.0)
            if not got:
                continue
            snapshot = self.queue.take_snapshot()
            if not snapshot.events:
                continue
            logger.debug("[%s] draining %d events from queue", self.agent_name, len(snapshot.events))
            for classification in snapshot.events:
                if self.stopping.is_set() or self._closed:
                    return
                seq = self._allocate_seq()
                event = _serialize_event(seq, classification)
                self.outstanding.add(seq=seq, event=event)
                logger.debug("[%s] sending seq=%d: %s", self.agent_name, seq, classification.summary[:80])
                if not self._send_line(event):
                    return
            self.queue.drain(snapshot)

    def _reader_loop(self) -> None:
        """Consume ack lines from the socket, remove from outstanding window.

        On ANY exit path that indicates the client is gone (peer-close,
        broken pipe, select error), call self.close() so the writer
        thread sees _closed=True on its next iteration and exits too.
        Without this, the accept loop would block forever on writer.join()
        because the writer has no direct visibility into socket state.
        """
        logger.info("[%s] bus reader started", self.agent_name)
        buf = bytearray()
        while not self.stopping.is_set() and not self._closed:
            try:
                ready, _, _ = select.select([self.sock.fileno()], [], [], 1.0)
            except (OSError, ValueError):
                self.close()
                return
            if not ready:
                continue
            try:
                chunk = self.sock.recv(4096)
            except (BrokenPipeError, ConnectionResetError, OSError) as e:
                logger.warning("[%s] bus reader lost: %s", self.agent_name, e)
                self.close()
                return
            if not chunk:
                logger.info("[%s] bus reader: peer closed", self.agent_name)
                self.close()
                return
            buf.extend(chunk)
            while b"\n" in buf:
                line, _, rest = buf.partition(b"\n")
                buf = bytearray(rest)
                if not line:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as e:
                    logger.warning(
                        "[%s] dropping non-JSON bus reader line: %s",
                        self.agent_name, e,
                    )
                    continue
                if msg.get("type") != "ack":
                    logger.debug("[%s] bus reader: non-ack message: %r", self.agent_name, msg.get("type"))
                    continue
                seq = msg.get("seq")
                if isinstance(seq, int):
                    acked_event = self.outstanding.ack(seq)
                    logger.debug("[%s] acked seq=%d (outstanding=%d)", self.agent_name, seq, len(self.outstanding))
                    if acked_event and self.on_ack:
                        try:
                            self.on_ack(self.agent_name, acked_event)
                        except Exception:
                            # Side-effect callbacks must never kill the reader
                            # loop — log and continue acking subsequent events.
                            logger.exception(
                                "[%s] on_ack callback raised for seq=%d",
                                self.agent_name, seq,
                            )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class UnsafeDirectoryError(RuntimeError):
    """The bus directory could be another local user's."""


def ensure_private_dir(path: str) -> None:
    """Make ``path`` a directory only this user can use: created 0700 if missing; an existing one must be a real
    directory (not a symlink) owned by this uid, and is tightened to 0700.

    Raises UnsafeDirectoryError otherwise: a local user who pre-created /tmp/channelmaster-<uid> (or linked it
    elsewhere) could plant the bus socket and feed forged events, or read the token env files kept there (audit
    finding 9).
    """
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
    except FileExistsError:
        # A file or a dangling symlink is in the way: the check below names it, instead of a traceback at startup
        pass
    except NotADirectoryError as e:
        raise UnsafeDirectoryError(f"{path} cannot be created: a part of its path is a file; remove that file") from e
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise UnsafeDirectoryError(f"{path} is not a directory of its own (a symlink or a file); remove it")
    if st.st_uid != os.getuid():
        raise UnsafeDirectoryError(f"{path} belongs to uid {st.st_uid}, not to this user ({os.getuid()}); remove it")
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(path, 0o700)


def peer_uid(sock: socket.socket) -> int | None:
    """The uid of the process at the other end of a Unix socket, where the platform tells (Linux), else None."""
    if not hasattr(socket, 'SO_PEERCRED'):
        return None
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
    _pid, uid, _gid = struct.unpack('3i', creds)
    return uid


class ChannelBusServer:
    """Manages per-agent Unix sockets and accept loops.

    One server instance per channelmaster daemon. Owns the socket_dir,
    a per-agent OutstandingWindow, and one accept-loop thread per agent.
    """

    def __init__(self,
                 socket_dir: str,
                 queues: dict,
                 outstanding_max: int = DEFAULT_OUTSTANDING_MAX,
                 on_ack=None):
        """
        Args:
            socket_dir: Where per-agent Unix sockets live.
            queues: role_name -> EventQueue.
            outstanding_max: Size of the per-agent at-least-once window.
            on_ack: Optional callback (agent_name, event_dict) invoked after
                every successful ack. Used for side-effects like marking the
                corresponding TT notification as read. Exceptions raised by
                the callback are swallowed (logged) so they can't wedge the
                reader thread.
        """
        self.socket_dir = os.path.abspath(socket_dir)
        self.queues = queues
        self.on_ack = on_ack
        self.outstanding: dict[str, OutstandingWindow] = {
            name: OutstandingWindow(max_size=outstanding_max) for name in queues
        }
        self._listeners: dict[str, socket.socket] = {}
        self._accept_threads: dict[str, threading.Thread] = {}
        self._active_sessions: dict[str, "_AgentBusSession | None"] = {
            name: None for name in queues
        }
        self._stopping = threading.Event()

    def start(self) -> None:
        ensure_private_dir(self.socket_dir)

        self._stopping.clear()

        for name in self.queues:
            path = os.path.join(self.socket_dir, f"{name}.sock")
            self._safe_unlink_stale(path)
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                listener.bind(path)
                os.chmod(path, 0o600)
                listener.listen(1)
            except Exception:
                listener.close()
                raise
            self._listeners[name] = listener
            t = threading.Thread(target=self._accept_loop,
                                 args=(name, listener),
                                 daemon=True,
                                 name=f"bus-accept-{name}")
            self._accept_threads[name] = t
            t.start()

        logger.info(
            "channel bus started: %d sockets in %s",
            len(self._listeners), self.socket_dir,
        )

    def _safe_unlink_stale(self, path: str) -> None:
        """Remove a stale socket file if present, refusing non-sockets."""
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return
        if stat.S_ISSOCK(st.st_mode):
            os.unlink(path)
            return
        raise RuntimeError(
            f"Refusing to unlink {path}: not a socket "
            f"(mode={oct(st.st_mode)}). Manual cleanup required."
        )

    def _accept_loop(self, name: str, listener: socket.socket) -> None:
        listener.settimeout(1.0)
        while not self._stopping.is_set():
            try:
                client_sock, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return

            peer = peer_uid(client_sock)
            if peer is not None and peer != os.getuid():
                # Only this user's own sessions may read the events (audit finding 9)
                logger.warning("[%s] bus client of uid %s refused", name, peer)
                client_sock.close()
                continue
            logger.info("[%s] bus client connected", name)
            session = _AgentBusSession(agent_name=name,
                                       client_sock=client_sock,
                                       queue=self.queues[name],
                                       outstanding=self.outstanding[name],
                                       stopping=self._stopping,
                                       on_ack=self.on_ack)

            self._active_sessions[name] = session

            writer = threading.Thread(target=session._writer_loop,
                                      daemon=True,
                                      name=f"bus-writer-{name}")

            reader = threading.Thread(target=session._reader_loop,
                                      daemon=True,
                                      name=f"bus-reader-{name}")
            writer.start()
            reader.start()
            writer.join()
            reader.join()
            session.close()
            self._active_sessions[name] = None
            logger.info("[%s] bus client disconnected; ready to reaccept", name)

    def stop(self) -> None:
        self._stopping.set()
        for name, session in self._active_sessions.items():
            if session is not None:
                session.close()
        for name, listener in self._listeners.items():
            try:
                listener.close()
            except OSError:
                pass
        for name, t in self._accept_threads.items():
            t.join(timeout=2.0)
        for name in self.queues:
            path = os.path.join(self.socket_dir, f"{name}.sock")
            try:
                if os.path.exists(path) and stat.S_ISSOCK(os.lstat(path).st_mode):
                    os.unlink(path)
            except OSError:
                pass
        logger.info("channel bus stopped")
