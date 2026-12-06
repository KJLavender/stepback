"""A single sandbox session: one Firecracker microVM plus a tree of checkpoints.

Layout under <data>/mnt/sessions/<name>/ (all on the reflink-capable XFS mount):
    state.json              step tree, head pointer, restore history
    live/rootfs.ext4        the disk the running VM uses
    run/                    fc.sock, v.sock (vsock), fc.log, console.log, fc.pid
    steps/<id>/vmstate      Firecracker device/vCPU state
    steps/<id>/mem          full guest memory (step 0: Full snapshot;
                            later steps: reflink of parent mem + rebased diff)
    steps/<id>/disk.ext4    reflink of live/rootfs.ext4 at checkpoint time

Checkpoint = state *after* a command. Step 0 is the freshly booted VM.
goto N always restores from a fully materialized memory file, so restore cost
does not grow with the number of steps.

A checkpoint has a short critical part (pause, snapshot, disk reflink, resume)
and a longer follow-up (measure, build the step's memory file, flush). With
async_finish the follow-up runs in a background thread while the agent thinks
about its next move; the next checkpoint or goto waits for it first.

Commands reach the guest over vsock (guest_agent.py) when the base rootfs has
the agent installed, otherwise over SSH.
"""
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, asdict

from . import diskstat
from .fcapi import FirecrackerAPI
from .vsock import VsockChannel

FICLONE = 0x40049409

DATA = os.environ.get("STEPBACK_DATA", "/root/stepback-data")
TAP = os.environ.get("STEPBACK_TAP", "sbtap0")
HOST_IP = "172.16.0.1"
GUEST_IP = "172.16.0.2"
GUEST_MAC = "06:00:AC:10:00:02"
PRE_FLUSH = os.environ.get("STEPBACK_PRE_FLUSH", "1") != "0"
# how goto loads guest memory: "file" (Firecracker maps the memory file) or,
# experimental, "uffd-eager" / "uffd-ws" / "uffd-record" (see uffd_handler.py)
RESTORE_MODE = os.environ.get("STEPBACK_RESTORE", "file")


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
    bg_wait_ms: float = 0.0    # waiting for the previous step's follow-up work before this checkpoint
    checkpoint_ms: float = 0.0  # command finished -> checkpoint returned (what the caller waits for)
    pending: bool = False      # follow-up work (memory file, measurements) not done yet
    pending_diffs: list = field(default_factory=list)
    snapshot_type: str = "Diff"


@dataclass
class State:
    mem_mib: int = 512
    vcpus: int = 2
    channel: str = "ssh"  # how commands reach the guest: "vsock" or "ssh"
    head: int | None = None
    next_id: int = 0
    carry_diffs: list = field(default_factory=list)  # epoch diffs the next checkpoint must apply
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
        self.vsock_path = os.path.join(self.run, "v.sock")
        self.key = os.path.join(self.base, "id_ed25519")
        self.state_path = os.path.join(self.root, "state.json")
        self.api = FirecrackerAPI(self.sock)
        self.vsock = VsockChannel(self.vsock_path)
        self.state = self._load_state()
        self.async_finish = False  # run checkpoint follow-up work in a background thread
        self._bg = None
        self._bg_error = None
        self._mu = threading.RLock()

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
        with self._mu:
            raw = asdict(self.state)
            tmp = self.state_path + f".tmp{threading.get_ident()}"
            with open(tmp, "w") as f:
                json.dump(raw, f, indent=1)
            os.replace(tmp, self.state_path)

    @contextmanager
    def _bg_lock(self):
        """Held while a step's follow-up work runs, across threads and processes."""
        with open(os.path.join(self.root, ".bg.lock"), "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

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
        self._ensure_egress_table()

    def _net_ready(self):
        """True if the tap is up and forwarding is on; then goto can skip _setup_tap (~35 ms of ip/iptables/nft)."""
        try:
            with open(f"/sys/class/net/{TAP}/flags") as f:
                up = int(f.read(), 16) & 0x1
            with open("/proc/sys/net/ipv4/ip_forward") as f:
                return bool(up) and f.read().strip() == "1"
        except (OSError, ValueError):
            return False

    def _ensure_egress_table(self):
        # Counting rule for bytes the guest sends to the outside world (traffic to
        # the host is not forwarded). It lives in its own nftables table, because tools
        # such as kube-router rewrite the iptables FORWARD chain and reset counters.
        if subprocess.run(["nft", "list", "table", "ip", "stepback"], capture_output=True).returncode != 0:
            subprocess.run(["nft", "-f", "-"], capture_output=True, text=True, input=(
                "table ip stepback {\n"
                "  chain sbfwd {\n"
                "    type filter hook forward priority -5; policy accept;\n"
                f"    iifname \"{TAP}\" counter comment \"egress\"\n"
                "  }\n"
                "}\n"))

    def egress_bytes(self, _retry=True):
        """Total bytes forwarded from the guest to non-host destinations, or -1 if unknown."""
        r = subprocess.run(["nft", "-j", "list", "chain", "ip", "stepback", "sbfwd"], capture_output=True, text=True)
        try:
            for item in json.loads(r.stdout)["nftables"]:
                for expr in item.get("rule", {}).get("expr", []):
                    if "counter" in expr:
                        return int(expr["counter"]["bytes"])
        except (ValueError, KeyError):
            pass
        if _retry:  # table missing (e.g. host rebooted since start): create it, read again
            self._ensure_egress_table()
            return self.egress_bytes(_retry=False)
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
        for p in (self.sock, self.vsock_path):  # Firecracker binds both and fails if they exist
            if os.path.exists(p):
                os.unlink(p)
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
        # the page server of a userfaultfd-restored VM has nothing left to serve
        try:
            with open(os.path.join(self.run, "uffd-active.pid")) as f:
                os.kill(int(f.read()), signal.SIGKILL)
            os.unlink(os.path.join(self.run, "uffd-active.pid"))
        except (OSError, ValueError):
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

    def guest_run(self, cmd, timeout=None):
        """Run cmd as root in the guest; returns (exit_code, output). 124 on timeout."""
        if self.state.channel == "vsock":
            return self.vsock.run(cmd, timeout=timeout)
        try:
            r = self.ssh(cmd, timeout=timeout)
            return r.returncode, r.stdout + r.stderr
        except subprocess.TimeoutExpired as e:
            out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
            return 124, f"timeout after {timeout}s\n{out}"

    def wait_guest(self, timeout=60.0):
        if self.state.channel == "vsock":
            self.vsock.ping(retry_for=timeout)
        else:
            self.wait_ssh(timeout)

    @staticmethod
    def has_guest_agent(base):
        return os.path.exists(os.path.join(base, "guest-agent.sha256"))

    # ---- lifecycle -------------------------------------------------------
    def start(self, mem_mib=512, vcpus=2, channel=None):
        if self.state.steps:
            raise RuntimeError(f"session already exists at {self.root}; run `destroy` first")
        channel = channel or os.environ.get("STEPBACK_CHANNEL") or (
            "vsock" if self.has_guest_agent(self.base) else "ssh")
        if channel == "vsock" and not self.has_guest_agent(self.base):
            raise RuntimeError("vsock needs the guest agent; run scripts/install-guest-agent.sh")
        self.state.channel = channel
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
        if channel == "vsock":
            api.put("/vsock", {"guest_cid": 3, "uds_path": self.vsock_path})
        api.put("/actions", {"action_type": "InstanceStart"})
        self.wait_guest()
        self.guest_run(f"ip route add default via {HOST_IP} dev eth0 2>/dev/null; "
                       "printf 'nameserver 8.8.8.8\\noptions single-request-reopen\\n' > /etc/resolv.conf; sync")
        self.state.mem_mib, self.state.vcpus = mem_mib, vcpus
        return self.checkpoint(cmd="<boot>", snapshot_type="Full")

    def epoch_snapshot(self):
        """Intra-step epoch: drain dirty pages into a memory-only diff while the command runs.

        These diffs are never restored on their own; they are rebased into the
        next step's memory before its final diff, so only the final pause has to
        cover pages dirtied since the last epoch.

        Every diff snapshot also clears Firecracker's dirty bitmap. A diff that
        is not applied to the next step therefore leaves that step's memory
        silently wrong (we saw the restored guest kernel panic). So the path is
        recorded in the session state right away, and the next checkpoint
        always consumes every recorded diff, even if the command failed.
        """
        sid = self.state.next_id
        k = len(self.state.carry_diffs)
        d = self.step_dir(sid)
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"epoch-{k:04d}.diff")
        t0 = now_ms()
        self.api.pause()
        self.api.snapshot_create("Diff", os.path.join(d, f"epoch-{k:04d}.vmstate"), path, sync=False)
        self.api.resume()
        stop = now_ms() - t0
        with self._mu:
            self.state.carry_diffs.append(path)
        self.save()
        self.vsock.reset_connections()  # the snapshot reset the guest's vsock; reconnect now
        return stop

    def _drop_carry(self):
        """The running VM is being replaced, so its unapplied epoch diffs are meaningless."""
        for p in self.state.carry_diffs:
            for f in (p, p[:-len(".diff")] + ".vmstate"):
                if os.path.exists(f):
                    os.unlink(f)
        with self._mu:
            self.state.carry_diffs = []
        self.save()

    def checkpoint(self, cmd, exit_code=None, output_tail="", exec_ms=0.0, snapshot_type="Diff", egress_bytes=0,
                   epoch_stops=(), cache_cap_mb=0):
        tc = now_ms()
        # The previous step's follow-up writes to the same loop-mounted XFS; if it
        # were still running, Firecracker's fsync during the pause would flush it.
        tw = now_ms()
        self.finish_pending()
        bg_wait_ms = now_ms() - tw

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
        epoch_diffs = list(self.state.carry_diffs)
        if snapshot_type == "Full" and epoch_diffs:
            raise RuntimeError("unapplied epoch diffs before a Full snapshot")

        st = Step(id=sid, parent=parent, cmd=cmd, exit_code=exit_code, output_tail=output_tail,
                  created_at=time.time(), exec_ms=exec_ms, snapshot_type=snapshot_type, egress_bytes=egress_bytes,
                  cache_cap_mb=cache_cap_mb, pre_flush_ms=pre_flush_ms, bg_wait_ms=bg_wait_ms,
                  pause_ms=t1 - t0, snap_ms=t2 - t1, disk_ms=t3 - t2, resume_ms=t4 - t3, stopped_ms=t4 - t0,
                  epochs=len(epoch_diffs), epoch_stop_max_ms=max(epoch_stops, default=0.0),
                  epoch_stop_total_ms=sum(epoch_stops),
                  pending=True, pending_diffs=[*epoch_diffs, mem_out] if parent is not None else [])
        with self._mu:
            self.state.steps.append(st)
            self.state.head = sid
            self.state.next_id = sid + 1
            self.state.carry_diffs = []  # now owned by st.pending_diffs
        self.save()

        if self.async_finish:
            self._bg_error = None
            self._bg = threading.Thread(target=self._finish_bg, args=(st,), name=f"finish-{sid}")
            self._bg.start()  # not a daemon: interpreter exit waits for it, so no half-built step
        else:
            with self._bg_lock():
                self._finish(st)
        st.checkpoint_ms = now_ms() - tc
        self.save()
        return st

    def _finish_bg(self, st):
        try:
            with self._bg_lock():
                self._finish(st)
        except BaseException as e:  # surfaced by the next wait_bg()
            self._bg_error = e

    def _finish(self, st):
        """Follow-up work for a step: measure it, build its full memory file, flush.

        Safe to run again after a crash: the memory file is rebuilt from the
        parent's file and diffs are deleted only after all of them are applied.
        """
        d = self.step_dir(st.id)
        mem = os.path.join(d, "mem")
        diffs = list(st.pending_diffs)
        vals = {"dirty_mem_bytes": diskstat.data_bytes(diffs[-1] if diffs else mem)}
        if len(diffs) > 1:
            vals["epoch_dirty_bytes"] = sum(diskstat.data_bytes(p) for p in diffs[:-1])
        if st.parent is not None:
            pd = self.step_dir(st.parent)
            vals["disk_changed_bytes"] = diskstat.changed_bytes(os.path.join(d, "disk.ext4"),
                                                                os.path.join(pd, "disk.ext4"))
            t5 = now_ms()
            reflink(os.path.join(pd, "mem"), mem)
            for diff in diffs:  # order matters: oldest first
                subprocess.run([os.path.join(self.bin, "snapshot-editor"), "edit-memory", "rebase",
                                "--memory-path", mem, "--diff-path", diff], check=True, capture_output=True)
            for diff in diffs:
                os.unlink(diff)
                vs = diff[:-len(".diff")] + ".vmstate"
                if diff.endswith(".diff") and os.path.basename(diff).startswith("epoch-") and os.path.exists(vs):
                    os.unlink(vs)
            vals["materialize_ms"] = now_ms() - t5
        # Firecracker always fsyncs the block device file during snapshot/create.
        # On a loop-mounted XFS that flush drags every dirty page of the image
        # with it, so flush now (guest is running) to keep the next pause short.
        t6 = now_ms()
        fd = os.open(self.root, os.O_RDONLY)
        try:
            os.syncfs(fd) if hasattr(os, "syncfs") else os.sync()
        finally:
            os.close(fd)
        vals["flush_ms"] = now_ms() - t6
        with self._mu:
            for k, v in vals.items():
                setattr(st, k, v)
            st.pending, st.pending_diffs = False, []
        self.save()

    def wait_bg(self):
        if self._bg is not None:
            self._bg.join()
            self._bg = None
        if self._bg_error is not None:
            e, self._bg_error = self._bg_error, None
            raise RuntimeError(f"background checkpoint work failed: {e}") from e

    def finish_pending(self):
        """Make sure every step's memory file is built (ours, another process's, or a crashed one's)."""
        self.wait_bg()
        if not any(s.pending for s in self.state.steps):
            return
        with self._bg_lock():  # waits for another process that may still be on it
            self.state = self._load_state()
            for s in self.state.steps:
                if s.pending:
                    self._finish(s)

    def exec(self, cmd, timeout=None, epoch_ms=0, cache_cap_mb=0):
        if self.state.head is None:
            raise RuntimeError("no session; run `start` first")
        if self.fc_pid() is None:
            raise RuntimeError("VM is not running; run `goto <step>` to restore one")
        guest_cmd = wrap_cache_cap(cmd, cache_cap_mb) if cache_cap_mb > 0 else cmd
        eg0 = self.egress_bytes()
        epoch_stops = []
        result = {}

        def work():
            try:
                result["rc"], result["out"] = self.guest_run(guest_cmd, timeout=timeout)
            except BaseException as e:
                result["error"] = e

        t0 = now_ms()
        runner = threading.Thread(target=work, daemon=True)
        runner.start()
        while True:
            runner.join(None if epoch_ms <= 0 else epoch_ms / 1000.0)
            if not runner.is_alive():
                break
            # memory-only epoch diffs must not race the previous step's follow-up work
            self.finish_pending()
            epoch_stops.append(self.epoch_snapshot())
        exec_ms = now_ms() - t0
        eg1 = self.egress_bytes()
        egress = eg1 - eg0 if 0 <= eg0 <= eg1 else -1
        if "error" in result:
            # The guest may have changed, and epoch diffs may exist: record a step
            # anyway so nothing is lost, then report the failure.
            err = result["error"]
            self.checkpoint(cmd, exit_code=-1, output_tail=f"stepback error: {err}", exec_ms=exec_ms,
                            egress_bytes=egress, epoch_stops=epoch_stops, cache_cap_mb=cache_cap_mb)
            raise err
        rc, out = result["rc"], result["out"]
        st = self.checkpoint(cmd, exit_code=rc, output_tail=out[-2000:], exec_ms=exec_ms, egress_bytes=egress,
                             epoch_stops=epoch_stops, cache_cap_mb=cache_cap_mb)
        return st, out

    def goto(self, sid):
        tw = now_ms()
        self.finish_pending()  # the target's memory file must be complete
        bg_wait_ms = now_ms() - tw
        target = self.step(sid)
        d = self.step_dir(target.id)
        t0 = now_ms()
        mode = RESTORE_MODE
        if mode != "file" and self._uffd_standby() is None:
            self._start_uffd_standby()  # first userfaultfd rollback: no standby page server yet
        self.kill_fc()
        self._drop_carry()
        t1 = now_ms()
        reflink(os.path.join(d, "disk.ext4"), self.live_disk)
        t2 = now_ms()
        if self._net_ready():
            # still re-check NAT and the counter table, just not on the rollback's critical path
            threading.Thread(target=self._setup_tap, daemon=True).start()
        else:
            self._setup_tap()
        self._spawn_fc()
        t3 = now_ms()
        prefetch = {}
        if mode == "file":
            self.api.snapshot_load(os.path.join(d, "vmstate"), os.path.join(d, "mem"), resume=True)
        else:
            prefetch = self._load_uffd(d, mode.split("-", 1)[1])
        t4 = now_ms()
        self.wait_guest(timeout=30)
        t5 = now_ms()
        if mode != "file":
            open(prefetch["ready_path"] + ".guest", "w").close()  # page server: stop recording now
            # have a page server waiting for the next rollback (not a daemon: CLI exit waits for it)
            threading.Thread(target=self._start_uffd_standby).start()
        rec = {"to": sid, "from": self.state.head, "at": time.time(), "channel": self.state.channel,
               "restore_mode": mode, "prefetch": prefetch,
               "external_effects_kept": self.undone_with_egress(self.state.head, sid),
               "bg_wait_ms": bg_wait_ms, "kill_ms": t1 - t0, "disk_ms": t2 - t1, "spawn_ms": t3 - t2,
               "load_ms": t4 - t3, "ready_ms": t5 - t4, "total_ms": t5 - t0}
        with self._mu:
            self.state.restores.append(rec)
            self.state.head = sid
        self.save()
        return rec

    def _uffd_standby(self):
        """PID of a page server that is started and waiting for Firecracker, or None."""
        try:
            with open(os.path.join(self.run, "uffd-standby.pid")) as f:
                pid = int(f.read())
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                alive = b"uffd_handler" in f.read()
        except (OSError, ValueError):
            return None
        return pid if alive and os.path.exists(os.path.join(self.run, "uffd.sock")) else None

    def _start_uffd_standby(self):
        """Start a page server ahead of time (experimental, see uffd_handler.py).

        It binds run/uffd.sock and waits. Only when Firecracker connects does it
        read run/uffd.target to learn which step's memory to serve, so Python's
        startup time stays out of the rollback.
        """
        os.makedirs(self.run, exist_ok=True)
        uds = os.path.join(self.run, "uffd.sock")
        if os.path.exists(uds):
            os.unlink(uds)
        pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        log = open(os.path.join(self.run, "uffd.log"), "ab")
        proc = subprocess.Popen([sys.executable, "-m", "stepback.uffd_handler", "--sock", uds,
                                 "--target", os.path.join(self.run, "uffd.target"),
                                 "--ws", os.path.join(self.root, "uffd-ws.txt")],
                                env=dict(os.environ, PYTHONPATH=pkg_parent), stdin=subprocess.DEVNULL,
                                stdout=log, stderr=log, start_new_session=True)
        with open(os.path.join(self.run, "uffd-standby.pid"), "w") as f:
            f.write(str(proc.pid))

    def _stop_uffd_handlers(self):
        for name in ("uffd-standby.pid", "uffd-active.pid"):
            try:
                with open(os.path.join(self.run, name)) as f:
                    os.kill(int(f.read()), signal.SIGKILL)
            except (OSError, ValueError):
                pass

    def _load_uffd(self, d, how):
        """Load the snapshot with the Uffd backend; resume once the page server's prefetch is done.

        how: "eager" (copy all memory before resuming) or "ws" (copy the recorded
        working set first; the first use records it).
        """
        uds = os.path.join(self.run, "uffd.sock")
        ready = os.path.join(self.run, f"uffd.ready.{time.time_ns()}")
        deadline = time.monotonic() + 10
        while not os.path.exists(uds):
            if time.monotonic() > deadline:
                raise RuntimeError("uffd handler did not start; see run/uffd.log")
            time.sleep(0.001)
        tmp = os.path.join(self.run, "uffd.target.tmp")
        with open(tmp, "w") as f:
            json.dump({"mem": os.path.join(d, "mem"), "mode": how, "ready": ready}, f)
        os.replace(tmp, os.path.join(self.run, "uffd.target"))
        standby = os.path.join(self.run, "uffd-standby.pid")
        if os.path.exists(standby):  # this one is now in use
            os.replace(standby, os.path.join(self.run, "uffd-active.pid"))
        self.api.put("/snapshot/load", {
            "snapshot_path": os.path.join(d, "vmstate"),
            "mem_backend": {"backend_type": "Uffd", "backend_path": uds},
            "track_dirty_pages": True, "resume_vm": False, "clock_realtime": True})
        deadline = time.monotonic() + 30
        while not os.path.exists(ready):
            if time.monotonic() > deadline:
                raise RuntimeError("uffd handler did not finish its prefetch; see run/uffd.log")
            time.sleep(0.001)
        with open(ready) as f:
            info = json.load(f)
        self.api.resume()
        info["ready_path"] = ready
        return info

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
        self._stop_uffd_handlers()

    def destroy(self):
        try:
            self.wait_bg()
        except RuntimeError:
            pass  # deleting everything anyway
        self.kill_fc()
        self._stop_uffd_handlers()
        if os.path.isdir(self.root):
            shutil.rmtree(self.root)
        self.state = State()
