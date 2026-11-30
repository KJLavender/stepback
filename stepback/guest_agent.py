#!/usr/bin/env python3
"""stepback guest agent: runs commands for the host over vsock.

Installed into the guest rootfs as /usr/local/sbin/stepback-agent and started
by systemd. Every request is one JSON line on a fresh connection, answered by
one JSON line:

    {"op": "ping"}                              -> {"ok": true}
    {"op": "run",  "id": J, "cmd": "..."}       -> {"ok": true}
    {"op": "wait", "id": J, "timeout": 30}      -> {"done": false} or
                                                   {"done": true, "rc": N, "out": "...", "truncated": bool}
    {"op": "reap", "id": J}                     -> {"ok": true}   (forget a finished job)
    {"op": "kill", "id": J}                     -> {"ok": true}

Jobs are detached from the connection on purpose: Firecracker resets every
vsock connection when it takes a snapshot, so the host simply reconnects and
waits again. Output goes to a file, so nothing is lost across a reset.
"""
import json
import os
import signal
import socket
import subprocess
import threading

PORT = 5005
OUTDIR = "/run/stepback"
MAX_OUT = 4 << 20
ENV = {
    "HOME": "/root", "USER": "root", "LOGNAME": "root", "SHELL": "/bin/bash", "TERM": "dumb",
    "LANG": "C.UTF-8", "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
}
JOBS = {}
LOCK = threading.Lock()


def out_path(job_id):
    return os.path.join(OUTDIR, f"{job_id}.out")


def op_run(req):
    job_id = str(req["id"])
    with LOCK:  # the host resends "run" if a snapshot cut off our reply; start the job only once
        if job_id in JOBS:
            return {"ok": True}
        os.makedirs(OUTDIR, exist_ok=True)
        with open(out_path(job_id), "wb") as out:
            JOBS[job_id] = subprocess.Popen(["/bin/bash", "-c", req["cmd"]], stdin=subprocess.DEVNULL, stdout=out,
                                            stderr=subprocess.STDOUT, cwd="/root", env=ENV, start_new_session=True)
    return {"ok": True}


def op_wait(req):
    with LOCK:
        p = JOBS.get(str(req["id"]))
    if p is None:
        return {"error": "no such job"}
    try:
        rc = p.wait(float(req.get("timeout", 30)))
    except subprocess.TimeoutExpired:
        return {"done": False}
    if rc < 0:  # killed by a signal: report it the way a shell would
        rc = 128 - rc
    path = out_path(str(req["id"]))
    with open(path, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        if size > MAX_OUT:
            f.seek(size - MAX_OUT)
        data = f.read()
    return {"done": True, "rc": rc, "out": data.decode("utf-8", "replace"), "truncated": size > MAX_OUT}


def op_reap(req):
    job_id = str(req["id"])
    with LOCK:
        JOBS.pop(job_id, None)
    try:
        os.unlink(out_path(job_id))
    except FileNotFoundError:
        pass
    return {"ok": True}


def op_kill(req):
    with LOCK:
        p = JOBS.get(str(req["id"]))
    if p is not None and p.poll() is None:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    return {"ok": True}


OPS = {"ping": lambda req: {"ok": True}, "run": op_run, "wait": op_wait, "reap": op_reap, "kill": op_kill}


def serve(conn):
    with conn:
        f = conn.makefile("rwb")
        try:
            req = json.loads(f.readline())
            resp = OPS[req["op"]](req)
        except Exception as e:  # answer instead of dropping the connection
            resp = {"error": f"{type(e).__name__}: {e}"}
        try:
            f.write((json.dumps(resp) + "\n").encode())
            f.flush()
        except OSError:
            pass  # connection reset by a snapshot; the host will ask again


def main():
    s = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    s.bind((socket.VMADDR_CID_ANY, PORT))
    s.listen(64)
    while True:
        try:
            conn, _ = s.accept()
        except OSError:
            continue
        threading.Thread(target=serve, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    main()
