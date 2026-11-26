"""End-to-end integration test for the channels pipeline.

Exercises:
    EventQueue.push() →
    ChannelBusServer _AgentBusSession writer →
    Unix socket →
    (fake channel.py client that sends acks) →
    OutstandingWindow drain

No real Claude Code subprocess, no real MCP stdio — but everything
below that layer runs for real, on a real Unix socket in a tmpdir.
"""

import json
import os
import socket
import time

from channelmaster.channel_bus import ChannelBusServer
from channelmaster.event_queue import EventQueue
from channelmaster.event_router import Classification, Urgency


# Placeholder TT username for the sample events and payloads below.
SAMPLE_USERNAME = 'bob'


def _c(summary: str = "test") -> Classification:
    return Classification(
        urgency=Urgency.HIGH,
        event_type="message",
        author=SAMPLE_USERNAME,
        summary=summary,
    )


def test_full_pipeline_push_deliver_ack_drain(tmp_path):
    socket_dir = str(tmp_path / "sockets")
    queue = EventQueue("tt-manager")
    server = ChannelBusServer(socket_dir=socket_dir, queues={"tt-manager": queue})
    server.start()
    try:
        sock_path = os.path.join(socket_dir, "tt-manager.sock")
        for _ in range(30):
            if os.path.exists(sock_path):
                break
            time.sleep(0.05)

        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(5.0)
        client.connect(sock_path)

        queue.push(_c("one"))
        queue.push(_c("two"))
        queue.push(_c("three"))

        received = []
        buf = b""
        while len(received) < 3:
            chunk = client.recv(4096)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if line:
                    received.append(json.loads(line))

        assert len(received) == 3
        assert [e["type"] for e in received] == ["event", "event", "event"]
        assert [e["seq"] for e in received] == [1, 2, 3]

        # Ack in reverse order — outstanding window should handle non-contiguous drains
        for seq in [3, 1, 2]:
            ack = json.dumps({"type": "ack", "seq": seq}).encode() + b"\n"
            client.sendall(ack)

        for _ in range(30):
            if len(server.outstanding["tt-manager"]) == 0:
                break
            time.sleep(0.05)
        assert len(server.outstanding["tt-manager"]) == 0

        client.close()
    finally:
        server.stop()


def test_full_pipeline_disconnect_reconnect_replays_outstanding(tmp_path):
    socket_dir = str(tmp_path / "sockets")
    queue = EventQueue("tt-manager")
    server = ChannelBusServer(socket_dir=socket_dir, queues={"tt-manager": queue})
    server.start()
    try:
        sock_path = os.path.join(socket_dir, "tt-manager.sock")
        for _ in range(30):
            if os.path.exists(sock_path):
                break
            time.sleep(0.05)

        # First client connects, receives events, disconnects BEFORE acking
        client1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client1.settimeout(5.0)
        client1.connect(sock_path)
        queue.push(_c("a"))
        queue.push(_c("b"))

        buf = b""
        received = []
        while len(received) < 2:
            chunk = client1.recv(4096)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if line:
                    received.append(json.loads(line))
        assert len(received) == 2
        client1.close()

        time.sleep(0.3)
        assert len(server.outstanding["tt-manager"]) == 2

        # Reconnect — fresh client should get outstanding events replayed
        client2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client2.settimeout(5.0)
        client2.connect(sock_path)

        buf = b""
        replayed = []
        while len(replayed) < 2:
            chunk = client2.recv(4096)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if line:
                    replayed.append(json.loads(line))

        assert len(replayed) == 2
        assert [e["seq"] for e in replayed] == [1, 2]

        for seq in [1, 2]:
            ack = json.dumps({"type": "ack", "seq": seq}).encode() + b"\n"
            client2.sendall(ack)

        for _ in range(30):
            if len(server.outstanding["tt-manager"]) == 0:
                break
            time.sleep(0.05)
        assert len(server.outstanding["tt-manager"]) == 0

        client2.close()
    finally:
        server.stop()
