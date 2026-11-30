"""Host side of the guest channel over Firecracker's hybrid vsock (see guest_agent.py).

Firecracker exposes the guest's vsock as a unix socket: connect to it, send
"CONNECT <port>\\n", read "OK <n>\\n", then talk to the guest listener.
"""
import itertools
import json
import os
import socket
import threading
import time

PORT = 5005
_ids = itertools.count(int(time.time() * 1000) % 10**9)


class ChannelError(RuntimeError):
    pass


class VsockChannel:
    def __init__(self, uds_path, port=PORT):
        self.uds_path = uds_path
        self.port = port
        self._open = set()
        self._lock = threading.Lock()

    def reset_connections(self):
        """Call after taking a snapshot of the running VM.

        Firecracker resets the guest's vsock on snapshot/create, but the host end
        of an open connection is not closed; it just never gets a reply. Shut
        those sockets down so their callers reconnect right away.
        """
        with self._lock:
            socks = list(self._open)
        for s in socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _call_once(self, req, timeout):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        with self._lock:
            self._open.add(s)
        try:
            s.connect(self.uds_path)
            s.sendall(f"CONNECT {self.port}\n".encode())
            f = s.makefile("rwb")
            ack = f.readline()
            if not ack.startswith(b"OK "):
                raise ConnectionError(f"vsock handshake failed: {ack!r}")
            f.write((json.dumps(req) + "\n").encode())
            f.flush()
            line = f.readline()
            if not line:
                raise ConnectionError("vsock connection closed before a reply")
            return json.loads(line)
        finally:
            with self._lock:
                self._open.discard(s)
            s.close()

    def call(self, req, timeout=10.0, retry_for=10.0):
        """Send one request, reconnecting while the guest is unreachable (boot, snapshot reset)."""
        deadline = time.monotonic() + retry_for
        while True:
            try:
                resp = self._call_once(req, timeout)
                if "error" in resp:
                    raise ChannelError(resp["error"])
                return resp
            except (OSError, ValueError) as e:
                if time.monotonic() > deadline:
                    raise ChannelError(f"guest agent unreachable: {e}") from e
                time.sleep(0.002)

    def ping(self, retry_for=60.0):
        self.call({"op": "ping"}, timeout=2.0, retry_for=retry_for)

    def run(self, cmd, timeout=None):
        """Run cmd in the guest; returns (exit_code, output). exit_code 124 on timeout."""
        job = next(_ids)
        self.call({"op": "run", "id": job, "cmd": cmd})
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            wait = 30.0 if deadline is None else max(0.0, min(30.0, deadline - time.monotonic()))
            resp = self.call({"op": "wait", "id": job, "timeout": wait}, timeout=wait + 10, retry_for=30.0)
            if resp.get("done"):
                self.call({"op": "reap", "id": job})
                out = resp["out"]
                if resp.get("truncated"):
                    out = "...(output truncated)...\n" + out
                return resp["rc"], out
            if deadline is not None and time.monotonic() >= deadline:
                self.call({"op": "kill", "id": job})
                resp = self.call({"op": "wait", "id": job, "timeout": 10}, timeout=20, retry_for=30.0)
                self.call({"op": "reap", "id": job})
                return 124, f"timeout after {timeout}s\n" + resp.get("out", "")
