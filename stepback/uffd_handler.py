"""Userfaultfd page server for Firecracker snapshot restore (experimental, REAP-style).

Firecracker restored with the "Uffd" memory backend leaves guest memory empty
and sends us a userfaultfd; every first touch of a page then waits for us to
copy it in from the step's memory file. Modes:

    eager   copy the whole memory file before the VM resumes
    ws      copy the recorded working set before the VM resumes, then fill the
            rest in the background while serving faults first
    record  serve faults on demand for --record-ms after resume and write the
            faulting pages to --ws (that working set is then used by "ws"),
            then fill the rest

    lazy    like ws, but never bulk-fills: it serves faults until the VM exits

In eager/ws/record the handler fills all remaining pages and then exits: once
every page is present no more faults can occur, so closing the userfaultfd is
safe. In lazy mode it must live as long as the VM.

Session starts it ahead of time as a standby (Python startup is ~50 ms we do
not want inside a rollback):
    python3 -m stepback.uffd_handler --sock S --target T --ws W
and right before loading a snapshot writes T = {"mem": ..., "mode": ..., "ready": ...}.
"""
import argparse
import ctypes
import json
import mmap
import os
import select
import socket
import struct
import sys
import time

UFFDIO_COPY = 0xC028AA03
UFFD_EVENT_PAGEFAULT = 0x12
MSG_SIZE = 32
FILL_CHUNK = 2 << 20
FAULT_AROUND = int(os.environ.get("STEPBACK_UFFD_FAULT_AROUND", str(256 << 10)))

libc = ctypes.CDLL(None, use_errno=True)
libc.ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p]


class UffdioCopy(ctypes.Structure):
    _fields_ = [("dst", ctypes.c_uint64), ("src", ctypes.c_uint64), ("len", ctypes.c_uint64),
                ("mode", ctypes.c_uint64), ("copy", ctypes.c_int64)]


class Server:
    def __init__(self, uffd, regions, mem, conn=None):
        self.uffd = uffd
        self.conn = conn
        self.regions = regions  # [(host_base, size, file_offset)]
        self.page = regions[0][3] if len(regions[0]) > 3 else 4096
        self.mm = mem
        self.src_base = ctypes.addressof(ctypes.c_char.from_buffer(mem))
        self.total = sum(r[1] for r in regions)
        self.present = bytearray(self.total // self.page)  # by file page index
        self.copies = 0

    def _locate(self, addr):
        for base, size, off, *_ in self.regions:
            if base <= addr < base + size:
                return base, off
        raise ValueError(f"address {addr:#x} outside guest memory")

    def copy_file_range(self, file_off, length):
        """Copy [file_off, file_off+length) into guest memory, skipping pages already present."""
        page = self.page
        first, last = file_off // page, (file_off + length) // page
        i = first
        while i < last:
            if self.present[i]:
                i += 1
                continue
            j = i
            while j < last and not self.present[j]:
                j += 1
            self._copy_pages(i, j)
            i = j

    def _copy_pages(self, i, j):
        page = self.page
        off = i * page
        for base, size, roff, *_ in self.regions:
            if roff <= off < roff + size:
                break
        else:
            raise ValueError("offset outside regions")
        dst = base + (off - roff)
        length = (j - i) * page
        arg = UffdioCopy(dst, self.src_base + off, length, 0, 0)
        while length > 0:
            ret = libc.ioctl(self.uffd, UFFDIO_COPY, ctypes.byref(arg))
            done = max(arg.copy, 0)
            if ret == 0:
                break
            err = ctypes.get_errno()
            if err == 17:  # EEXIST: the next page is already there; skip it
                done += page
            elif err != 11:  # EAGAIN: retry
                raise OSError(err, os.strerror(err))
            arg.dst += done
            arg.src += done
            arg.len -= done
            length -= done
            arg.copy = 0
        for k in range(i, j):
            self.present[k] = 1
        self.copies += 1

    def serve_faults(self, timeout_ms, record=None):
        """Handle pending page faults; returns False once Firecracker has gone away.

        The userfaultfd itself does not report its owner's exit, so the
        connection Firecracker opened to us is watched too: EOF means it died.
        """
        p = select.poll()
        p.register(self.uffd, select.POLLIN)
        if self.conn is not None:
            p.register(self.conn.fileno(), select.POLLIN | select.POLLHUP)
        events = dict(p.poll(timeout_ms))
        if not events:
            return True
        if self.conn is not None and self.conn.fileno() in events:
            try:
                if not self.conn.recv(1, socket.MSG_DONTWAIT):
                    return False
            except BlockingIOError:
                pass
            except OSError:
                return False
        if events.get(self.uffd, 0) & (select.POLLHUP | select.POLLERR):
            return False
        if not events.get(self.uffd, 0) & select.POLLIN:
            return True
        try:
            data = os.read(self.uffd, MSG_SIZE * 64)
        except BlockingIOError:
            return True
        for k in range(0, len(data), MSG_SIZE):
            event = data[k]
            if event != UFFD_EVENT_PAGEFAULT:
                continue
            addr = struct.unpack_from("=Q", data, k + 16)[0] & ~(self.page - 1)
            base, roff = self._locate(addr)
            file_off = roff + (addr - base)
            if record is not None:
                record.add(file_off // self.page)
            # Fault-around: one Python round trip per page costs ~130 us, so fill the
            # aligned block around the fault (pages already present are skipped).
            # The recorded working set stays page-exact.
            block = FAULT_AROUND if record is None else self.page
            start = file_off - file_off % block
            self.copy_file_range(start, min(block, self.total - start))
        return True

    def fill_rest(self):
        """Fill every missing page, giving faults priority between chunks."""
        for off in range(0, self.total, FILL_CHUNK):
            if not self.serve_faults(0):
                return
            self.copy_file_range(off, min(FILL_CHUNK, self.total - off))


def receive(sock_path):
    if os.path.exists(sock_path):
        os.unlink(sock_path)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    srv.listen(1)
    conn, _ = srv.accept()
    msg, fds, _, _ = socket.recv_fds(conn, 4096, 1)
    regions = [(r["base_host_virt_addr"], r["size"], r["offset"], r.get("page_size", 4096))
               for r in json.loads(msg)]
    return conn, fds[0], regions


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sock", required=True)
    ap.add_argument("--target", required=True,
                    help="JSON file read after Firecracker connects: {mem, mode, ready}. The handler is "
                         "started ahead of time (standby) and learns which step to serve only then.")
    ap.add_argument("--ws", required=True, help="working-set file (page indexes, one per line)")
    # Short on purpose: pages seen here join the working set for every later
    # restore, and a longer window (300 ms) grew it to ~10k pages and 24 ms of prefetch.
    ap.add_argument("--record-ms", type=int, default=80,
                    help="after resume, serve (and record) faults only, for this long, before the bulk fill")
    a = ap.parse_args()

    conn, uffd, regions = receive(a.sock)
    with open(a.target) as f:
        target = json.load(f)
    a.mem, a.mode, a.ready = target["mem"], target["mode"], target["ready"]
    with open(a.mem, "rb") as f:
        mem = mmap.mmap(f.fileno(), 0, flags=mmap.MAP_PRIVATE, prot=mmap.PROT_READ | mmap.PROT_WRITE)
    s = Server(uffd, regions, mem, conn)
    t0 = time.perf_counter()

    if a.mode == "eager":
        s.copy_file_range(0, s.total)
    elif a.mode in ("ws", "lazy") and os.path.exists(a.ws):
        with open(a.ws) as f:
            pages = sorted(int(x) for x in f if x.strip())
        i = 0  # copy runs of consecutive pages with one ioctl each
        while i < len(pages):
            j = i
            while j + 1 < len(pages) and pages[j + 1] == pages[j] + 1:
                j += 1
            s.copy_file_range(pages[i] * s.page, (pages[j] - pages[i] + 1) * s.page)
            i = j + 1
    prefetch_ms = (time.perf_counter() - t0) * 1000
    write_atomic(a.ready, {"prefetch_ms": prefetch_ms, "pages": sum(s.present)})  # the VM may resume now

    # Right after resume the guest needs pages fast, so only serve faults for a
    # while (and remember them) before starting the bulk background fill. Pages
    # seen here are added to the working set, so it adapts across restores.
    # Recording stops as soon as Session.goto reports that the guest answered
    # (it creates <ready>.guest), so the set stays at what readiness needs.
    seen = set()
    deadline = time.perf_counter() + a.record_ms / 1000
    guest_ready = a.ready + ".guest"
    while time.perf_counter() < deadline and not os.path.exists(guest_ready):
        if not s.serve_faults(2, record=seen):
            return
    if a.mode != "eager" and seen:
        old = set()
        if os.path.exists(a.ws):
            with open(a.ws) as f:
                old = {int(x) for x in f if x.strip()}
        with open(a.ws + ".tmp", "w") as f:
            f.write("\n".join(str(p) for p in sorted(old | seen)))
        os.replace(a.ws + ".tmp", a.ws)

    if a.mode == "lazy":
        # No bulk fill: serve faults for as long as the VM lives. Fewer populated
        # pages also makes the next rollback's "stop the old VM" step cheaper.
        while s.serve_faults(1000):
            pass
        return
    s.fill_rest()
    write_atomic(a.ready + ".done", {"total_ms": (time.perf_counter() - t0) * 1000, "copies": s.copies})
    conn.close()


def write_atomic(path, obj):
    """Session.goto polls for this file, so it must never see it half written."""
    with open(path + ".tmp", "w") as f:
        f.write(json.dumps(obj))
    os.replace(path + ".tmp", path)


if __name__ == "__main__":
    sys.exit(main())
