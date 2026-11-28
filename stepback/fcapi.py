"""Minimal Firecracker API client over a unix socket (stdlib only)."""
import http.client
import json
import socket
import time


class FirecrackerError(RuntimeError):
    pass


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, sock_path, timeout=60):
        super().__init__("localhost", timeout=timeout)
        self.sock_path = sock_path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self.sock_path)
        self.sock = s


class FirecrackerAPI:
    def __init__(self, sock_path):
        self.sock_path = sock_path

    def request(self, method, path, body=None):
        conn = _UnixHTTPConnection(self.sock_path)
        try:
            payload = json.dumps(body) if body is not None else None
            headers = {"Content-Type": "application/json", "Accept": "application/json"}
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            data = resp.read().decode()
            if resp.status >= 300:
                raise FirecrackerError(f"{method} {path} -> {resp.status}: {data}")
            return json.loads(data) if data else None
        finally:
            conn.close()

    def wait_ready(self, timeout=5.0):
        deadline = time.monotonic() + timeout
        while True:
            try:
                return self.request("GET", "/")
            except (FileNotFoundError, ConnectionRefusedError):
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.005)

    # thin wrappers -------------------------------------------------------
    def put(self, path, body):
        return self.request("PUT", path, body)

    def pause(self):
        self.request("PATCH", "/vm", {"state": "Paused"})

    def resume(self):
        self.request("PATCH", "/vm", {"state": "Resumed"})

    def snapshot_create(self, snapshot_type, snapshot_path, mem_file_path, sync=False):
        self.put("/snapshot/create", {
            "snapshot_type": snapshot_type,
            "snapshot_path": snapshot_path,
            "mem_file_path": mem_file_path,
            "sync_snapshot_files": sync,
        })

    def snapshot_load(self, snapshot_path, mem_path, resume=True):
        self.put("/snapshot/load", {
            "snapshot_path": snapshot_path,
            "mem_backend": {"backend_type": "File", "backend_path": mem_path},
            "track_dirty_pages": True,
            "resume_vm": resume,
            "clock_realtime": True,
        })
