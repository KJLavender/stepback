"""A single sandbox session: one Firecracker microVM plus a tree of checkpoints.

Layout under <data>/mnt/sessions/<name>/ (all on the reflink-capable XFS mount):
    state.json              step tree, head pointer, restore history
    live/rootfs.ext4        the disk the running VM uses
    run/                    fc.sock, fc.log, console.log, fc.pid
    steps/<id>/vmstate      Firecracker device/vCPU state
    steps/<id>/mem          full guest memory (step 0: Full snapshot;
                            later steps: reflink of parent mem + rebased diff)
    steps/<id>/disk.ext4    reflink of live/rootfs.ext4 at checkpoint time

Checkpoint = state *after* a command. Step 0 is the freshly booted VM.
goto N always restores from a fully materialized memory file, so restore cost
does not grow with the number of steps.
"""
import fcntl
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, asdict

from . import diskstat
from .fcapi import FirecrackerAPI

FICLONE = 0x40049409

DATA = os.environ.get("STEPBACK_DATA", "/root/stepback-data")
TAP = os.environ.get("STEPBACK_TAP", "sbtap0")
HOST_IP = "172.16.0.1"
GUEST_IP = "172.16.0.2"
GUEST_MAC = "06:00:AC:10:00:02"
PRE_FLUSH = os.environ.get("STEPBACK_PRE_FLUSH", "1") != "0"


def now_ms():
    return time.perf_counter() * 1000.0


def reflink(src, dst):
    """Clone src to dst with FICLONE (O(extents), no data copy)."""
    tmp = dst + ".tmp"
    with open(src, "rb") as s, open(tmp, "wb") as d:
        fcntl.ioctl(d.fileno(), FICLONE, s.fileno())
    os.replace(tmp, dst)


CAP_CGROUP = "/sys/fs/cgroup/stepback"


def wrap_cache_cap(cmd, cap_mb):
    """Run cmd inside a guest cgroup with memory.high = cap_mb.

    A diff snapshot holds every guest page written since the last step, and
    page-cache churn (package downloads, big writes, even big reads) is most
    of that. Under a memory.high limit the kernel keeps recycling the same
    frames, so the dirty set stays near the cap instead of filling the guest.
    The limit also applies to anonymous memory (memory.high throttles, it does
    not kill), so very memory-hungry commands get slower.
    """
    prefix = (f"mkdir -p {CAP_CGROUP} 2>/dev/null; echo {cap_mb}M > {CAP_CGROUP}/memory.high 2>/dev/null; "
              f"echo $$ > {CAP_CGROUP}/cgroup.procs 2>/dev/null")
    return prefix + "\n" + cmd


def _live_fc(pidfile):
    """PID from pidfile if that process is still a firecracker, else None."""
    try:
        with open(pidfile) as f:
            pid = int(f.read())
        with open(f"/proc/{pid}/comm") as f:
            return pid if f.read().strip().startswith("firecracker") else None
    except (OSError, ValueError):
        return None


@dataclass
class Step:
    id: int
    parent: int | None
    cmd: str
    exit_code: int | None = None
    output_tail: str = ""
    created_at: float = 0.0
    exec_ms: float = 0.0
    # guest-stopped window, split into parts
    pause_ms: float = 0.0
    snap_ms: float = 0.0
    disk_ms: float = 0.0
    resume_ms: float = 0.0
    stopped_ms: float = 0.0
    # work done after the guest resumed (can overlap with LLM think time)
    materialize_ms: float = 0.0
    flush_ms: float = 0.0
    dirty_mem_bytes: int = 0
    disk_changed_bytes: int = 0
    # bytes the guest sent to the outside world during this step; >0 means
    # rolling back this step does NOT undo whatever happened out there
    egress_bytes: int = 0
    # intra-step epochs (exec --epoch-ms): memory-only diffs taken while the command ran
    epochs: int = 0
    epoch_dirty_bytes: int = 0
    epoch_stop_max_ms: float = 0.0
    epoch_stop_total_ms: float = 0.0
    cache_cap_mb: int = 0
    pre_flush_ms: float = 0.0  # host fdatasync of the live disk before pausing (guest still running)
    snapshot_type: str = "Diff"


@dataclass
class State:
    mem_mib: int = 512
    vcpus: int = 2
    head: int | None = None
    next_id: int = 0
    steps: list = field(default_factory=list)
    restores: list = field(default_factory=list)


class Session:
    def __init__(self, name="default", data=DATA):
        self.data = data
        self.bin = os.path.join(data, "bin")
        self.base = os.path.join(data, "mnt", "base")
        self.root = os.path.join(data, "mnt", "sessions", name)
        self.live_disk = os.path.join(self.root, "live", "rootfs.ext4")
        self.run = os.path.join(self.root, "run")
        self.sock = os.path.join(self.run, "fc.sock")
        self.key = os.path.join(self.base, "id_ed25519")
        self.state_path = os.path.join(self.root, "state.json")
        self.api = FirecrackerAPI(self.sock)
        self.state = self._load_state()

    # ---- persistence -----------------------------------------------------
    def _load_state(self):
        if not os.path.exists(self.state_path):
            return State()
        with open(self.state_path) as f:
            raw = json.load(f)
        st = State(**{k: v for k, v in raw.items() if k != "steps"})
        st.steps = [Step(**s) for s in raw.get("steps", [])]
        return st

    def save(self):
        raw = asdict(self.state)
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(raw, f, indent=1)
        os.replace(tmp, self.state_path)

    @contextmanager
    def lock(self):
        os.makedirs(self.root, exist_ok=True)
        with open(os.path.join(self.root, ".lock"), "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def step(self, sid):
        for s in self.state.steps:
            if s.id == sid:
                return s
        raise KeyError(f"no step {sid}")

    def step_dir(self, sid):
        return os.path.join(self.root, "steps", f"{sid:04d}")

    def unique_bytes(self, sid):
        """Bytes step `sid` adds on top of its parent (memory + disk + vmstate)."""
        x = self.step(sid)
        d = self.step_dir(sid)
        n = os.path.getsize(os.path.join(d, "vmstate"))
        if x.parent is None:
            return n + diskstat.data_bytes(os.path.join(d, "mem"))
        p = self.step_dir(x.parent)
        return (n + diskstat.changed_bytes(os.path.join(d, "mem"), os.path.join(p, "mem"))
                + diskstat.changed_bytes(os.path.join(d, "disk.ext4"), os.path.join(p, "disk.ext4")))

    # ---- host plumbing ---------------------------------------------------
    def _setup_tap(self):
        if subprocess.run(["ip", "link", "show", TAP], capture_output=True).returncode != 0:
            subprocess.run(["ip", "tuntap", "add", "dev", TAP, "mode", "tap"], check=True)
            subprocess.run(["ip", "addr", "add", f"{HOST_IP}/30", "dev", TAP], check=True)
        subprocess.run(["ip", "link", "set", "dev", TAP, "up"], check=True)
        # outbound internet for the guest (best effort)
        try:
            with open("/proc/sys/net/ipv4/ip_forward", "w") as f:
                f.write("1")
            out = subprocess.run(["ip", "-o", "route", "show", "default"], capture_output=True, text=True).stdout.split()
            if "dev" in out:
                iface = out[out.index("dev") + 1]
                rule = ["POSTROUTING", "-s", f"{HOST_IP}/30", "-o", iface, "-j", "MASQUERADE"]
                if subprocess.run(["iptables", "-t", "nat", "-C", *rule], capture_output=True).returncode != 0:
                    subprocess.run(["iptables", "-t", "nat", "-A", *rule], capture_output=True)
                subprocess.run(["iptables", "-P", "FORWARD", "ACCEPT"], capture_output=True)
        except OSError:
            pass
        # Counting rule for bytes the guest sends to the outside world (SSH to the
        # host is not forwarded). It lives in its own nftables table, because tools
        # such as kube-router rewrite the iptables FORWARD chain and reset counters.
        if subprocess.run(["nft", "list", "table", "ip", "stepback"], capture_output=True).returncode != 0:
            subprocess.run(["nft", "-f", "-"], capture_output=True, text=True, input=(
                "table ip stepback {\n"
                "  chain sbfwd {\n"
                "    type filter hook forward priority -5; policy accept;\n"
                f"    iifname \"{TAP}\" counter comment \"egress\"\n"
                "  }\n"
                "}\n"))

    def egress_bytes(self):
        """Total bytes forwarded from the guest to non-host destinations, or -1 if unknown."""
        r = subprocess.run(["nft", "-j", "list", "chain", "ip", "stepback", "sbfwd"], capture_output=True, text=True)
        try:
            for item in json.loads(r.stdout)["nftables"]:
                for expr in item.get("rule", {}).get("expr", []):
                    if "counter" in expr:
                        return int(expr["counter"]["bytes"])
        except (ValueError, KeyError):
            pass
        return -1

    def _other_running(self):
        """Sessions share one tap device and guest IP, so only one VM may run at a time."""
        sessions = os.path.dirname(self.root)
        if not os.path.isdir(sessions):
            return []
        return [name for name in os.listdir(sessions)
                if os.path.join(sessions, name) != self.root
                and _live_fc(os.path.join(sessions, name, "run", "fc.pid")) is not None]

    def _spawn_fc(self):
        busy = self._other_running()
        if busy:
            raise RuntimeError(f"session(s) {busy} already have a running VM; stop them first "
                               "(all sessions share one tap device)")
        self.kill_fc()
        os.makedirs(self.run, exist_ok=True)
        if os.path.exists(self.sock):
            os.unlink(self.sock)
        console = open(os.path.join(self.run, "console.log"), "ab")
        proc = subprocess.Popen(
            [os.path.join(self.bin, "firecracker"), "--api-sock", self.sock,
             "--log-path", os.path.join(self.run, "fc.log"), "--level", "Warning"],
            stdin=subprocess.DEVNULL, stdout=console, stderr=console, start_new_session=True)
        with open(os.path.join(self.run, "fc.pid"), "w") as f:
            f.write(str(proc.pid))
        if not os.path.exists(os.path.join(self.run, "fc.log")):
            open(os.path.join(self.run, "fc.log"), "a").close()
        self.api.wait_ready()
        return proc.pid

    def fc_pid(self):
        return _live_fc(os.path.join(self.run, "fc.pid"))

    def kill_fc(self):
        pid = self.fc_pid()
        if pid is None:
            return
        os.kill(pid, signal.SIGKILL)
        for _ in range(500):
            try:
                os.kill(pid, 0)
            except OSError:
                break
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass
            time.sleep(0.002)
        try:
            os.unlink(os.path.join(self.run, "fc.pid"))
        except FileNotFoundError:
            pass

    # ---- guest channel ---------------------------------------------------
    def ssh_argv(self, cmd, connect_timeout=5):
        return ["ssh", "-i", self.key, "-o", "StrictHostKeyChecking=no",
                "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
                "-o", f"ConnectTimeout={connect_timeout}", "-o", "BatchMode=yes",
                f"root@{GUEST_IP}", cmd]

    def ssh(self, cmd, timeout=None):
        return subprocess.run(self.ssh_argv(cmd), capture_output=True, text=True, timeout=timeout)

    def wait_ssh(self, timeout=60.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if self.ssh("true", timeout=10).returncode == 0:
                    return
            except subprocess.TimeoutExpired:
                pass
            time.sleep(0.2)
        raise TimeoutError("guest SSH did not come up")

    # ---- lifecycle -------------------------------------------------------
    def start(self, mem_mib=512, vcpus=2):
        if self.state.steps:
            raise RuntimeError(f"session already exists at {self.root}; run `destroy` first")
        os.makedirs(os.path.dirname(self.live_disk), exist_ok=True)
        os.makedirs(os.path.join(self.root, "steps"), exist_ok=True)
        # XFS preallocates 128 KiB of CoW space per write into a shared extent by
        # default; our writes are scattered 4 KiB pages, so that wastes ~5x space.
        for d in (self.root, os.path.join(self.root, "steps"), os.path.dirname(self.live_disk)):
            subprocess.run(["xfs_io", "-c", "cowextsize 4096", d], capture_output=True)
        reflink(os.path.join(self.base, "rootfs.ext4"), self.live_disk)
        self._setup_tap()
        self._spawn_fc()
        api = self.api
        api.put("/machine-config", {"vcpu_count": vcpus, "mem_size_mib": mem_mib, "track_dirty_pages": True})
        api.put("/boot-source", {"kernel_image_path": os.path.join(self.base, "vmlinux"),
                                 "boot_args": "console=ttyS0 reboot=k panic=1"})
        api.put("/drives/rootfs", {"drive_id": "rootfs", "path_on_host": self.live_disk,
                                   "is_root_device": True, "is_read_only": False})
        api.put("/network-interfaces/net1", {"iface_id": "net1", "guest_mac": GUEST_MAC, "host_dev_name": TAP})
        api.put("/actions", {"action_type": "InstanceStart"})
        self.wait_ssh()
        self.ssh(f"ip route add default via {HOST_IP} dev eth0 2>/dev/null; "
                 "printf 'nameserver 8.8.8.8\\noptions single-request-reopen\\n' > /etc/resolv.conf; sync")
        self.state.mem_mib, self.state.vcpus = mem_mib, vcpus
        return self.checkpoint(cmd="<boot>", snapshot_type="Full")

    def epoch_snapshot(self, sid, k):
        """Intra-step epoch: drain dirty pages into a memory-only diff while the command runs.

        These diffs are never restored on their own; they are rebased into the
        step's memory before the final diff, so only the final pause has to
        cover pages dirtied since the last epoch.
        """
        d = self.step_dir(sid)
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"epoch-{k:04d}.diff")
        t0 = now_ms()
        self.api.pause()
        self.api.snapshot_create("Diff", os.path.join(d, f"epoch-{k:04d}.vmstate"), path, sync=False)
        self.api.resume()
        return path, now_ms() - t0

    def checkpoint(self, cmd, exit_code=None, output_tail="", exec_ms=0.0, snapshot_type="Diff", egress_bytes=0,
                   epoch_diffs=(), epoch_stops=(), cache_cap_mb=0):
        sid = self.state.next_id
        parent = self.state.head
        d = self.step_dir(sid)
        os.makedirs(d, exist_ok=True)
        vmstate = os.path.join(d, "vmstate")
        mem = os.path.join(d, "mem")
        mem_out = mem if snapshot_type == "Full" else os.path.join(d, "mem.diff")
        disk = os.path.join(d, "disk.ext4")

        # snapshot/create always fsyncs the block device file. Flush it now, while
        # the guest still runs, so that fsync only has the last few writes left.
        tp = now_ms()
        if PRE_FLUSH:
            fd = os.open(self.live_disk, os.O_RDONLY)
            try:
                os.fdatasync(fd)
            finally:
                os.close(fd)
        pre_flush_ms = now_ms() - tp

        t0 = now_ms()
        self.api.pause()
        t1 = now_ms()
        self.api.snapshot_create(snapshot_type, vmstate, mem_out, sync=False)
        t2 = now_ms()
        reflink(self.live_disk, disk)
        t3 = now_ms()
        self.api.resume()
        t4 = now_ms()

        st = Step(id=sid, parent=parent, cmd=cmd, exit_code=exit_code, output_tail=output_tail,
                  created_at=time.time(), exec_ms=exec_ms, snapshot_type=snapshot_type, egress_bytes=egress_bytes,
                  cache_cap_mb=cache_cap_mb, pre_flush_ms=pre_flush_ms,
                  pause_ms=t1 - t0, snap_ms=t2 - t1, disk_ms=t3 - t2, resume_ms=t4 - t3, stopped_ms=t4 - t0)

        # ---- off the guest's critical path ----
        st.dirty_mem_bytes = diskstat.data_bytes(mem_out)
        st.epochs = len(epoch_diffs)
        st.epoch_dirty_bytes = sum(diskstat.data_bytes(p) for p in epoch_diffs)
        st.epoch_stop_max_ms = max(epoch_stops, default=0.0)
        st.epoch_stop_total_ms = sum(epoch_stops)
        if parent is not None:
            st.disk_changed_bytes = diskstat.changed_bytes(disk, os.path.join(self.step_dir(parent), "disk.ext4"))
            t5 = now_ms()
            reflink(os.path.join(self.step_dir(parent), "mem"), mem)
            for diff in [*epoch_diffs, mem_out]:  # order matters: oldest first
                subprocess.run([os.path.join(self.bin, "snapshot-editor"), "edit-memory", "rebase",
                                "--memory-path", mem, "--diff-path", diff], check=True, capture_output=True)
                os.unlink(diff)
            for p in epoch_diffs:
                vs = p[:-len(".diff")] + ".vmstate"
                if os.path.exists(vs):
                    os.unlink(vs)
            st.materialize_ms = now_ms() - t5
        # Firecracker always fsyncs the block device file during snapshot/create.
        # On a loop-mounted XFS that flush drags every dirty page of the image
        # with it, so flush now (guest is running) to keep the next pause short.
        t6 = now_ms()
        fd = os.open(self.root, os.O_RDONLY)
        try:
            os.syncfs(fd) if hasattr(os, "syncfs") else os.sync()
        finally:
            os.close(fd)
        st.flush_ms = now_ms() - t6

        self.state.steps.append(st)
        self.state.head = sid
        self.state.next_id = sid + 1
        self.save()
        return st

    def exec(self, cmd, timeout=None, epoch_ms=0, cache_cap_mb=0):
        if self.state.head is None:
            raise RuntimeError("no session; run `start` first")
        if self.fc_pid() is None:
            raise RuntimeError("VM is not running; run `goto <step>` to restore one")
        guest_cmd = wrap_cache_cap(cmd, cache_cap_mb) if cache_cap_mb > 0 else cmd
        eg0 = self.egress_bytes()
        epoch_diffs, epoch_stops = [], []
        t0 = now_ms()
        proc = subprocess.Popen(self.ssh_argv(guest_cmd), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        result = {}
        reader = threading.Thread(target=lambda: result.update(out=proc.communicate()[0]), daemon=True)
        reader.start()
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            wait = None if epoch_ms <= 0 else epoch_ms / 1000.0
            if deadline is not None:
                left = max(0.0, deadline - time.monotonic())
                wait = left if wait is None else min(wait, left)
            reader.join(wait)
            if not reader.is_alive():
                rc = proc.returncode
                break
            if deadline is not None and time.monotonic() >= deadline:
                proc.kill()
                reader.join()
                rc = 124
                result["out"] = f"timeout after {timeout}s\n" + (result.get("out") or "")
                break
            path, stop = self.epoch_snapshot(self.state.next_id, len(epoch_diffs))
            epoch_diffs.append(path)
            epoch_stops.append(stop)
        out = result.get("out") or ""
        exec_ms = now_ms() - t0
        eg1 = self.egress_bytes()
        st = self.checkpoint(cmd, exit_code=rc, output_tail=out[-2000:], exec_ms=exec_ms,
                             egress_bytes=eg1 - eg0 if 0 <= eg0 <= eg1 else -1,
                             epoch_diffs=epoch_diffs, epoch_stops=epoch_stops, cache_cap_mb=cache_cap_mb)
        return st, out

    def goto(self, sid):
        target = self.step(sid)
        d = self.step_dir(target.id)
        t0 = now_ms()
        self.kill_fc()
        t1 = now_ms()
        reflink(os.path.join(d, "disk.ext4"), self.live_disk)
        t2 = now_ms()
        self._setup_tap()
        self._spawn_fc()
        t3 = now_ms()
        self.api.snapshot_load(os.path.join(d, "vmstate"), os.path.join(d, "mem"), resume=True)
        t4 = now_ms()
        self.wait_ssh(timeout=30)
        t5 = now_ms()
        rec = {"to": sid, "from": self.state.head, "at": time.time(),
               "external_effects_kept": self.undone_with_egress(self.state.head, sid),
               "kill_ms": t1 - t0, "disk_ms": t2 - t1, "spawn_ms": t3 - t2,
               "load_ms": t4 - t3, "ssh_ready_ms": t5 - t4, "total_ms": t5 - t0}
        self.state.restores.append(rec)
        self.state.head = sid
        self.save()
        return rec

    def ancestors(self, sid):
        out = []
        while sid is not None:
            out.append(sid)
            sid = self.step(sid).parent
        return out

    def undone_with_egress(self, head, target):
        """Steps rolled back by head->target that talked to the outside world."""
        if head is None:
            return []
        keep = set(self.ancestors(target))
        return [i for i in self.ancestors(head) if i not in keep and self.step(i).egress_bytes != 0]  # -1 = unknown, assume it did

    def undo(self):
        cur = self.step(self.state.head)
        if cur.parent is None:
            raise RuntimeError("already at the first step")
        return self.goto(cur.parent)

    def stop(self):
        self.kill_fc()

    def destroy(self):
        self.kill_fc()
        if os.path.isdir(self.root):
            shutil.rmtree(self.root)
        self.state = State()
