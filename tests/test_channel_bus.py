"""Unit and integration tests for channelmaster/channel_bus.py."""

import json
import os
import socket
import stat
import threading
import time

import pytest

from channelmaster.channel_bus import OutstandingWindow, _serialize_event
from channelmaster.event_queue import EventQueue
from channelmaster.event_router import Classification, Urgency


# Placeholder TT username for the sample events and payloads below.
SAMPLE_USERNAME = 'bob'


def _c(seq_hint: int = 1) -> Classification:
    return Classification(
        urgency=Urgency.HIGH,
        event_type="message",
        author=SAMPLE_USERNAME,
        summary=f"test event {seq_hint}",
    )


def test_serialize_event_includes_origin_when_set():
    """Heartbeat events carry origin='heartbeat' through the bus protocol so
    channel.py can surface it in the rendered <channel> tag."""
    c = Classification(
        urgency=Urgency.HIGH,
        event_type='heartbeat',
        body='check the board',
        origin='heartbeat',
        message_id='heartbeat-manager-0-12345',
    )
    event = _serialize_event(seq=5, classification=c)
    assert event['origin'] == 'heartbeat'
    assert event['event_type'] == 'heartbeat'
    assert event['body'] == 'check the board'
    # No chat_id was set; serialize includes the empty string verbatim, but
    # never invents one — the field exists at top level for routing semantics
    # but downstream consumers gate on truthiness.
    assert event['chat_id'] == ''


def test_serialize_event_omits_origin_when_empty():
    c = _c()
    event = _serialize_event(seq=1, classification=c)
    assert 'origin' not in event


# ── OutstandingWindow ────────────────────────────────────────────────────────


def test_outstanding_window_add_and_iter():
    w = OutstandingWindow(max_size=10)
    w.add(seq=1, event={"seq": 1, "body": "hi"})
    w.add(seq=2, event={"seq": 2, "body": "there"})
    assert [e["seq"] for e in w.pending_events()] == [1, 2]


def test_outstanding_window_ack_removes_event():
    w = OutstandingWindow(max_size=10)
    w.add(seq=1, event={"seq": 1})
    w.add(seq=2, event={"seq": 2})
    w.ack(1)
    assert [e["seq"] for e in w.pending_events()] == [2]


def test_outstanding_window_ack_unknown_is_noop():
    w = OutstandingWindow(max_size=10)
    w.add(seq=1, event={"seq": 1})
    w.ack(99)
    assert len(list(w.pending_events())) == 1


def test_outstanding_window_ack_returns_popped_event():
    """Callers use the return value to trigger side-effects (mark-read)."""
    w = OutstandingWindow(max_size=10)
    w.add(seq=1, event={"seq": 1, "notification_id": "4250"})
    popped = w.ack(1)
    assert popped == {"seq": 1, "notification_id": "4250"}
    # Missing seq returns None instead of raising.
    assert w.ack(99) is None


def test_outstanding_window_overflow_drops_oldest():
    w = OutstandingWindow(max_size=3)
    for i in range(5):
        w.add(seq=i, event={"seq": i})
    remaining = [e["seq"] for e in w.pending_events()]
    assert remaining == [2, 3, 4]
    assert w.overflow_count == 2


def test_outstanding_window_is_empty_after_all_acked():
    w = OutstandingWindow(max_size=10)
    w.add(seq=1, event={"seq": 1})
    w.add(seq=2, event={"seq": 2})
    w.ack(1)
    w.ack(2)
    assert list(w.pending_events()) == []
    assert w.overflow_count == 0


def test_outstanding_window_next_seq_past_pending():
    """next_seq must jump past any still-outstanding seq so a reconnected
    session doesn't allocate a seq that collides with a replayed event."""
    w = OutstandingWindow(max_size=10)
    assert w.next_seq() == 1
    w.add(seq=1, event={"seq": 1})
    w.add(seq=5, event={"seq": 5})
    assert w.next_seq() == 6
    w.ack(5)
    # After acking the highest, we still skip its seq — monotonic.
    assert w.next_seq() == 2
    w.ack(1)
    assert w.next_seq() == 1


def test_agent_bus_session_seeds_seq_past_outstanding(tmp_path):
    """Reconnect must seed _next_seq past any pending outstanding entries;
    resetting to 1 would let fresh events overwrite replayed ones in the
    OrderedDict and fire on_ack on the wrong event."""
    from channelmaster.channel_bus import _AgentBusSession

    sock_path = str(tmp_path / "reseed.sock")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(sock_path)
    listener.listen(1)

    window = OutstandingWindow()
    window.add(seq=7, event={"seq": 7, "body": "old"})
    window.add(seq=8, event={"seq": 8, "body": "old"})

    queue = EventQueue("tt-manager")
    stopping = threading.Event()

    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.connect(sock_path)
    conn, _ = listener.accept()

    session = _AgentBusSession(
        agent_name="tt-manager",
        client_sock=conn,
        queue=queue,
        outstanding=window,
        stopping=stopping,
    )
    assert session._allocate_seq() == 9

    stopping.set()
    session.close()
    client.close()
    listener.close()
    os.unlink(sock_path)


# ── _AgentBusSession writer ──────────────────────────────────────────────────


def test_agent_bus_session_writes_queued_events_to_socket(tmp_path):
    """Writer task drains EventQueue into the socket as JSON lines."""
    from channelmaster.channel_bus import _AgentBusSession

    sock_path = str(tmp_path / "writer.sock")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(sock_path)
    listener.listen(1)

    queue = EventQueue("tt-manager")
    queue.push(_c(seq_hint=1))
    queue.push(_c(seq_hint=2))

    window = OutstandingWindow()
    stopping = threading.Event()

    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(5.0)
    client.connect(sock_path)

    conn, _ = listener.accept()

    session = _AgentBusSession(
        agent_name="tt-manager",
        client_sock=conn,
        queue=queue,
        outstanding=window,
        stopping=stopping,
    )
    writer_thread = threading.Thread(target=session._writer_loop, daemon=True)
    writer_thread.start()

    buf = b""
    events_received = []
    client.settimeout(3.0)
    while len(events_received) < 2:
        chunk = client.recv(4096)
        if not chunk:
            break
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            if line:
                events_received.append(json.loads(line))

    stopping.set()
    session.close()
    writer_thread.join(timeout=2.0)
    client.close()
    listener.close()
    os.unlink(sock_path)

    assert len(events_received) == 2
    assert events_received[0]["type"] == "event"
    assert events_received[0]["schema_version"] == 1
    assert events_received[0]["seq"] == 1
    assert events_received[1]["seq"] == 2
    assert len(window) == 2  # both still in outstanding (not yet acked)


def test_agent_bus_session_acks_remove_from_outstanding(tmp_path):
    """Reader task consumes ack lines and removes from outstanding window."""
    from channelmaster.channel_bus import _AgentBusSession

    sock_path = str(tmp_path / "reader.sock")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(sock_path)
    listener.listen(1)

    queue = EventQueue("tt-manager")
    queue.push(_c(seq_hint=1))

    window = OutstandingWindow()
    stopping = threading.Event()

    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(5.0)
    client.connect(sock_path)

    conn, _ = listener.accept()

    session = _AgentBusSession(
        agent_name="tt-manager",
        client_sock=conn,
        queue=queue,
        outstanding=window,
        stopping=stopping,
    )

    writer = threading.Thread(target=session._writer_loop, daemon=True)
    reader = threading.Thread(target=session._reader_loop, daemon=True)
    writer.start()
    reader.start()

    client.settimeout(3.0)
    buf = b""
    while b"\n" not in buf:
        chunk = client.recv(4096)
        if not chunk:
            break
        buf += chunk
    line, _, _ = buf.partition(b"\n")
    event = json.loads(line)
    assert event["seq"] == 1
    assert len(window) == 1

    ack = json.dumps({"type": "ack", "seq": 1}, ensure_ascii=False).encode() + b"\n"
    client.sendall(ack)

    for _ in range(20):
        if len(window) == 0:
            break
        time.sleep(0.05)

    assert len(window) == 0

    stopping.set()
    session.close()
    client.close()
    writer.join(timeout=2.0)
    reader.join(timeout=2.0)
    listener.close()
    os.unlink(sock_path)


# ── ChannelBusServer ─────────────────────────────────────────────────────────


def test_channel_bus_server_binds_and_sets_0o600(tmp_path):
    from channelmaster.channel_bus import ChannelBusServer

    socket_dir = str(tmp_path / "sockets")
    queues = {"tt-manager": EventQueue("tt-manager")}
    server = ChannelBusServer(socket_dir=socket_dir, queues=queues)
    server.start()
    try:
        sock_path = os.path.join(socket_dir, "tt-manager.sock")
        for _ in range(20):
            if os.path.exists(sock_path):
                break
            time.sleep(0.05)
        assert os.path.exists(sock_path)
        mode = stat.S_IMODE(os.lstat(sock_path).st_mode)
        assert mode == 0o600
    finally:
        server.stop()


def test_channel_bus_server_cleans_up_stale_socket(tmp_path):
    """If a previous socket file exists, it should be unlinked and rebound."""
    from channelmaster.channel_bus import ChannelBusServer

    socket_dir = str(tmp_path / "sockets")
    os.makedirs(socket_dir)
    stale_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale_path = os.path.join(socket_dir, "tt-manager.sock")
    stale_sock.bind(stale_path)
    stale_sock.close()

    assert os.path.exists(stale_path)

    queues = {"tt-manager": EventQueue("tt-manager")}
    server = ChannelBusServer(socket_dir=socket_dir, queues=queues)
    server.start()
    try:
        time.sleep(0.2)
        assert os.path.exists(stale_path)
        assert stat.S_ISSOCK(os.lstat(stale_path).st_mode)
    finally:
        server.stop()


def test_channel_bus_server_refuses_regular_file_at_socket_path(tmp_path):
    """Non-socket at the path means misconfig; fail loudly, do NOT unlink."""
    from channelmaster.channel_bus import ChannelBusServer

    socket_dir = str(tmp_path / "sockets")
    os.makedirs(socket_dir)
    bad_path = os.path.join(socket_dir, "tt-manager.sock")
    with open(bad_path, "w") as f:
        f.write("definitely not a socket")

    queues = {"tt-manager": EventQueue("tt-manager")}
    server = ChannelBusServer(socket_dir=socket_dir, queues=queues)
    with pytest.raises(RuntimeError, match="not a socket"):
        server.start()

    assert os.path.exists(bad_path)
    with open(bad_path) as f:
        assert f.read() == "definitely not a socket"


def test_channel_bus_server_end_to_end(tmp_path):
    """A client connects, events arrive, acks return, outstanding drains."""
    from channelmaster.channel_bus import ChannelBusServer

    socket_dir = str(tmp_path / "sockets")
    queues = {"tt-manager": EventQueue("tt-manager")}
    server = ChannelBusServer(socket_dir=socket_dir, queues=queues)
    server.start()
    try:
        sock_path = os.path.join(socket_dir, "tt-manager.sock")
        for _ in range(20):
            if os.path.exists(sock_path):
                break
            time.sleep(0.05)

        queues["tt-manager"].push(_c(seq_hint=1))

        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(5.0)
        client.connect(sock_path)

        buf = b""
        while b"\n" not in buf:
            chunk = client.recv(4096)
            if not chunk:
                break
            buf += chunk
        line, _, _ = buf.partition(b"\n")
        event = json.loads(line)
        assert event["type"] == "event"
        assert event["seq"] == 1

        ack = json.dumps({"type": "ack", "seq": 1}, ensure_ascii=False).encode() + b"\n"
        client.sendall(ack)

        time.sleep(0.2)
        assert len(server.outstanding["tt-manager"]) == 0

        client.close()
    finally:
        server.stop()


# The bus directory and its clients belong to this user (channelmaster audit, finding 9)


def test_a_missing_bus_directory_is_created_private(tmp_path):
    from channelmaster.channel_bus import ensure_private_dir
    path = tmp_path / 'channelmaster-1000'
    ensure_private_dir(str(path))
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o700


def test_an_own_bus_directory_open_to_others_is_tightened(tmp_path):
    from channelmaster.channel_bus import ensure_private_dir
    path = tmp_path / 'wide'
    path.mkdir(mode=0o777)
    os.chmod(path, 0o777)
    ensure_private_dir(str(path))
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o700


def test_a_symlinked_or_foreign_bus_directory_is_refused(tmp_path, monkeypatch):
    from channelmaster.channel_bus import UnsafeDirectoryError, ensure_private_dir
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    link = tmp_path / 'channelmaster-1000'
    link.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(UnsafeDirectoryError, match='symlink'):
        ensure_private_dir(str(link))

    # Pre-created by another local user: this process runs as some other uid than the directory's owner
    theirs = tmp_path / 'theirs'
    theirs.mkdir(mode=0o700)
    monkeypatch.setattr(os, 'getuid', lambda: os.lstat(theirs).st_uid + 1)
    with pytest.raises(UnsafeDirectoryError, match='belongs to uid'):
        ensure_private_dir(str(theirs))


def test_a_file_where_the_bus_directory_should_be_is_refused_with_the_clean_error(tmp_path):
    """os.makedirs raises FileExistsError there: startup showed a traceback instead of "Refusing to start" (232)."""
    from channelmaster.channel_bus import UnsafeDirectoryError, ensure_private_dir
    a_file = tmp_path / 'channelmaster-1000'
    a_file.write_text('not a directory')
    with pytest.raises(UnsafeDirectoryError, match='a symlink or a file'):
        ensure_private_dir(str(a_file))
    assert a_file.read_text() == 'not a directory'

    dangling = tmp_path / 'dangling'
    dangling.symlink_to(tmp_path / 'gone', target_is_directory=True)
    with pytest.raises(UnsafeDirectoryError, match='a symlink or a file'):
        ensure_private_dir(str(dangling))

    with pytest.raises(UnsafeDirectoryError, match='a part of its path is a file'):
        ensure_private_dir(str(a_file / 'bus'))


def test_a_bus_client_of_another_uid_is_refused_and_one_of_this_uid_served(tmp_path, monkeypatch):
    """The peer's uid comes from the kernel (SO_PEERCRED); here it is made another uid's."""
    from channelmaster import channel_bus
    from channelmaster.channel_bus import ChannelBusServer
    if not hasattr(socket, 'SO_PEERCRED'):
        pytest.skip('SO_PEERCRED is Linux only')
    queue = EventQueue("tt-manager")
    server = ChannelBusServer(socket_dir=str(tmp_path / "sockets"), queues={"tt-manager": queue})
    server.start()
    path = os.path.join(str(tmp_path / "sockets"), "tt-manager.sock")

    def connect_and_read():
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(2)
        client.connect(path)
        try:
            return client.recv(4096)
        except socket.timeout:
            return None
        finally:
            client.close()

    try:
        monkeypatch.setattr(channel_bus, 'peer_uid', lambda sock: os.getuid() + 1)
        assert connect_and_read() == b'', 'closed at once, nothing read'
        monkeypatch.setattr(channel_bus, 'peer_uid', lambda sock: os.getuid())
        queue.push(Classification(urgency=Urgency.HIGH, event_type='message', summary='hi', body='hi'))
        assert connect_and_read(), 'this user\'s session gets its events'
    finally:
        server.stop()
