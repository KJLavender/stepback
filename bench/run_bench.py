"""Benchmarks for stepback (run inside WSL as root from the repo root):

    python3 bench/run_bench.py scenarios   # destructive commands -> goto back -> verify
    python3 bench/run_bench.py memsweep    # pause/restore cost vs guest memory size
    python3 bench/run_bench.py growth      # storage used after 10..100 steps
    python3 bench/run_bench.py epochsweep  # final / max pause vs intra-step epoch interval
    python3 bench/run_bench.py cachecap    # dirty memory vs guest memory.high cap
    python3 bench/run_bench.py heavysize   # heavy steps vs guest RAM size
    python3 bench/run_bench.py channel     # agent-visible wait: SSH vs vsock, sync vs background
    python3 bench/run_bench.py restoremode # rollback: file mapping vs userfaultfd prefetch modes
    python3 bench/run_bench.py postrestore # rollback, then touch 64 MB: file vs uffd-lazy
    python3 bench/run_bench.py all

Writes CSV/JSON into bench/results/<timestamp>/.
"""
import csv
import json
import os
import statistics
import sys
import time
from dataclasses import asdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from stepback.session import Session  # noqa: E402

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results", time.strftime("%Y%m%d-%H%M%S"))


def fresh(name, mem=512):
    s = Session(name)
    s.destroy()
    s = Session(name)
    s.start(mem_mib=mem, vcpus=2)
    return s


def run(s, cmd, timeout=900):
    st, out = s.exec(cmd, timeout=timeout)
    print(f"  [{st.id:>3}] rc={st.exit_code:<3} stopped={st.stopped_ms:6.1f}ms dirty={st.dirty_mem_bytes/2**20:6.1f}M "
          f"disk={st.disk_changed_bytes/2**20:6.1f}M  {cmd[:70]}")
    return st, out


def xfs_used(s, settle=True):
    """Used bytes on the XFS mount; waits until XFS finishes freeing deleted files."""
    def read():
        os.sync()
        v = os.statvfs(os.path.join(s.data, "mnt"))
        return (v.f_blocks - v.f_bfree) * v.f_frsize
    cur = read()
    if not settle:
        return cur
    for _ in range(60):
        time.sleep(1)
        nxt = read()
        if nxt == cur:
            break
        cur = nxt
    return cur


def write_csv(path, rows):
    if not rows:
        return
    fields = list(dict.fromkeys(k for r in rows for k in r))  # rows may have different keys
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


# ---------------------------------------------------------------------------
SCENARIOS = [
    {
        "name": "package-install",
        "setup": [],
        "damage": ["DEBIAN_FRONTEND=noninteractive apt-get update -qq && "
                   "DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-pip >/dev/null && pip3 --version",
                   "pip3 install --break-system-packages -q requests rich && python3 -c 'import requests,rich;print(\"ok\")'"],
        # (requests ships with the base rootfs, so check rich instead)
        "verify": "command -v pip3 || echo NO_PIP; python3 -c 'import rich' 2>&1 | tail -1",
        "expect": ["NO_PIP", "No module named 'rich'"],
    },
    {
        "name": "rm-rf-project",
        "setup": ["mkdir -p /root/project/src && for i in $(seq 1 200); do head -c 20000 /dev/urandom | base64 > /root/project/src/f$i.txt; done; "
                  "cd /root/project && find . -type f | sort | xargs sha256sum | sha256sum | tee /root/project.sum"],
        "damage": ["rm -rf /root/project && ls /root"],
        "verify": "cd /root/project && find . -type f | sort | xargs sha256sum | sha256sum | diff - /root/project.sum && echo SAME",
        "expect": ["SAME"],
    },
    {
        "name": "break-etc",
        "setup": ["sha256sum /etc/passwd /etc/resolv.conf > /root/etc.sum"],
        # second command must fail: root can no longer log in over SSH
        "damage": ["sed -i 's/^root:/xroot:/' /etc/passwd; echo broken > /etc/resolv.conf; echo done",
                   "echo should-not-run"],
        "verify": "sha256sum -c /root/etc.sum && echo ETC_OK",
        "expect": ["ETC_OK"],
    },
    {
        "name": "big-write",
        "setup": ["df --output=used / | tail -1 > /root/df.before"],
        "damage": ["dd if=/dev/urandom of=/root/big.bin bs=1M count=300 status=none && sync && ls -l /root/big.bin"],
        "verify": "test ! -e /root/big.bin && echo GONE",
        "expect": ["GONE"],
    },
]


def scenarios():
    s = fresh("bench-scen")
    rows = []
    for sc in SCENARIOS:
        print(f"== {sc['name']}")
        for c in sc["setup"]:
            run(s, c)
        before = s.state.head
        damage_rc = []
        for c in sc["damage"]:
            st, _ = run(s, c)
            damage_rc.append(st.exit_code)
        rec = s.goto(before)
        print(f"  goto {before}: load={rec['load_ms']:.1f}ms total={rec['total_ms']:.0f}ms")
        st, out = run(s, sc["verify"])
        ok = all(e in out for e in sc["expect"])
        print(f"  verify: {'PASS' if ok else 'FAIL'}\n{out.strip()[:300]}")
        rows.append({"scenario": sc["name"], "pass": ok, "damage_rc": damage_rc, **rec})
    write_csv(os.path.join(OUT, "scenario_steps.csv"), [asdict(x) for x in s.state.steps])
    write_csv(os.path.join(OUT, "scenario_restores.csv"), rows)
    s.destroy()
    return rows


def memsweep(sizes=(256, 512, 1024, 2048), steps=10, restores=5):
    rows = []
    for mem in sizes:
        print(f"== mem {mem} MiB")
        s = fresh(f"bench-mem{mem}", mem)
        full = s.state.steps[0]
        sts = [run(s, "true")[0] for _ in range(steps)]
        sts = sts[2:]  # first steps after boot still carry boot-time page-cache churn
        loads, totals = [], []
        for i in range(restores):
            rec = s.goto(1 + (i % 5))
            loads.append(rec["load_ms"])
            totals.append(rec["total_ms"])
        row = {
            "mem_mib": mem,
            "full_snap_ms": round(full.snap_ms, 1),
            "step_stopped_ms_median": round(statistics.median(x.stopped_ms for x in sts), 1),
            "step_stopped_ms_max": round(max(x.stopped_ms for x in sts), 1),
            "step_snap_ms_median": round(statistics.median(x.snap_ms for x in sts), 1),
            "step_dirty_mib_median": round(statistics.median(x.dirty_mem_bytes for x in sts) / 2**20, 2),
            "materialize_ms_median": round(statistics.median(x.materialize_ms for x in sts)),
            "load_ms_median": round(statistics.median(loads), 1),
            "restore_total_ms_median": round(statistics.median(totals)),
        }
        print("  ", row)
        rows.append(row)
        write_csv(os.path.join(OUT, f"memsweep_steps_{mem}.csv"), [asdict(x) for x in s.state.steps])
        s.destroy()
    write_csv(os.path.join(OUT, "memsweep.csv"), rows)
    return rows


EPOCH_WORKLOAD = ("dd if=/dev/urandom of=/root/big.bin bs=1M count=300 status=none; "
                  "sha256sum /root/big.bin > /root/big.sum; echo ok")


def epochsweep(intervals=(0, 50, 100, 200, 500), reps=3):
    """Same write-heavy command under different intra-step epoch intervals."""
    s = fresh("bench-epoch", 1024)
    base = s.state.head
    rows = []
    for ep in intervals:
        for r in range(reps):
            s.goto(base)
            st, _ = s.exec(EPOCH_WORKLOAD, timeout=900, epoch_ms=ep)
            row = {"epoch_ms": ep, "rep": r, "exec_ms": round(st.exec_ms),
                   "final_stop_ms": round(st.stopped_ms, 1), "epochs": st.epochs,
                   "epoch_stop_max_ms": round(st.epoch_stop_max_ms, 1),
                   "stop_total_ms": round(st.stopped_ms + st.epoch_stop_total_ms, 1),
                   "max_stop_ms": round(max(st.stopped_ms, st.epoch_stop_max_ms), 1),
                   "final_dirty_mib": round(st.dirty_mem_bytes / 2**20, 1),
                   "epoch_dirty_mib": round(st.epoch_dirty_bytes / 2**20, 1)}
            print("  ", row)
            rows.append(row)
    write_csv(os.path.join(OUT, "epochsweep.csv"), rows)
    s.destroy()
    return rows


CACHE_WORKLOADS = {
    "apt-gcc": "DEBIAN_FRONTEND=noninteractive apt-get install -y -qq gcc >/dev/null && gcc --version | head -1",
    "dd-write": "dd if=/dev/urandom of=/root/big.bin bs=1M count=300 status=none && sync && echo ok",
    "read-usr": "tar cf - /usr 2>/dev/null | wc -c",
}


# memory.high=64M starves apt/dpkg itself (it timed out after 900 s twice), so apt stops at 128
CACHE_CAPS = {"apt-gcc": (0, 128), "dd-write": (0, 128, 64), "read-usr": (0, 128, 64)}


def cachecap(reps=2):
    """Heavy steps: guest memory.high cap x host pre-pause flush, with the pause broken down."""
    import stepback.session as sess
    s = fresh("bench-cache", 512)
    run(s, "DEBIAN_FRONTEND=noninteractive apt-get update -qq && echo updated", timeout=600)
    base = s.state.head
    rows = []
    for name, cmd in CACHE_WORKLOADS.items():
        for cap in CACHE_CAPS[name]:
            for pre in (False, True):
                sess.PRE_FLUSH = pre
                for r in range(reps):
                    s.goto(base)
                    st, out = s.exec(cmd, timeout=300, cache_cap_mb=cap)
                    row = {"workload": name, "cap_mib": cap, "pre_flush": pre, "rep": r, "rc": st.exit_code,
                           "exec_s": round(st.exec_ms / 1000, 2), "dirty_mib": round(st.dirty_mem_bytes / 2**20, 1),
                           "disk_mib": round(st.disk_changed_bytes / 2**20, 1),
                           "pre_flush_ms": round(st.pre_flush_ms, 1), "stop_ms": round(st.stopped_ms, 1),
                           "snap_ms": round(st.snap_ms, 1), "reflink_ms": round(st.disk_ms, 1)}
                    print("  ", row)
                    rows.append(row)
    sess.PRE_FLUSH = True
    write_csv(os.path.join(OUT, "cachecap.csv"), rows)
    s.destroy()
    return rows


def heavysize(sizes=(256, 512, 1024), reps=2, workloads=("apt-gcc", "dd-write")):
    """Heavy steps without a cap: does guest RAM size bound the dirty set?"""
    rows = []
    for mem in sizes:
        s = fresh(f"bench-heavy{mem}", mem)
        run(s, "DEBIAN_FRONTEND=noninteractive apt-get update -qq && echo updated", timeout=600)
        base = s.state.head
        for name in workloads:
            for r in range(reps):
                s.goto(base)
                st, out = s.exec(CACHE_WORKLOADS[name], timeout=900)
                row = {"mem_mib": mem, "workload": name, "rep": r, "rc": st.exit_code,
                       "exec_s": round(st.exec_ms / 1000, 2), "dirty_mib": round(st.dirty_mem_bytes / 2**20, 1),
                       "stop_ms": round(st.stopped_ms, 1)}
                print("  ", row)
                rows.append(row)
        s.destroy()
    write_csv(os.path.join(OUT, "heavysize.csv"), rows)
    return rows


def channel(steps=15, restores=5, think_s=1.0):
    """What the agent waits for per step and per rollback: SSH vs vsock, sync vs background follow-up.

    think_s stands in for the LLM's turn between tool calls; background work
    can only overlap with something.
    """
    rows, summary = [], []
    for ch, asyn in (("ssh", False), ("vsock", False), ("vsock", True)):
        name = f"{ch}-{'async' if asyn else 'sync'}"
        print(f"== {name}")
        s = Session(f"bench-ch-{name}")
        s.destroy()
        s = Session(f"bench-ch-{name}")
        s.async_finish = asyn
        s.start(channel=ch)
        sts = []
        for i in range(steps):
            time.sleep(think_s)
            st, _ = s.exec(f"echo {i} $RANDOM >> /root/notes.txt; tail -1 /root/notes.txt")
            sts.append(st)
        s.finish_pending()
        sts = [s.step(x.id) for x in sts][2:]  # skip warm-up steps
        recs = []
        for i in range(restores):
            time.sleep(think_s)
            recs.append(s.goto(1 + i % 5))
        for x in sts:
            rows.append({"config": name, "kind": "step", "id": x.id, "exec_ms": round(x.exec_ms, 1),
                         "checkpoint_ms": round(x.checkpoint_ms, 1), "stopped_ms": round(x.stopped_ms, 1),
                         "bg_wait_ms": round(x.bg_wait_ms, 1), "dirty_mib": round(x.dirty_mem_bytes / 2**20, 2)})
        for r in recs:
            rows.append({"config": name, "kind": "restore", "id": r["to"], "total_ms": round(r["total_ms"], 1),
                         "load_ms": round(r["load_ms"], 1), "ready_ms": round(r["ready_ms"], 1),
                         "bg_wait_ms": round(r["bg_wait_ms"], 1)})
        med = lambda xs: round(statistics.median(xs), 1)
        row = {"config": name,
               "exec_ms": med([x.exec_ms for x in sts]),
               "checkpoint_ms": med([x.checkpoint_ms for x in sts]),
               "agent_wait_ms": med([x.exec_ms + x.checkpoint_ms for x in sts]),
               "stopped_ms": med([x.stopped_ms for x in sts]),
               "dirty_mib": round(statistics.median(x.dirty_mem_bytes for x in sts) / 2**20, 2),
               "restore_ms": med([r["total_ms"] for r in recs]),
               "restore_ready_ms": med([r["ready_ms"] for r in recs])}
        print("  ", row)
        summary.append(row)
        s.destroy()
    write_csv(os.path.join(OUT, "channel.csv"), summary)
    write_csv(os.path.join(OUT, "channel_detail.csv"), rows)
    return summary


def restoremode(modes=("file", "uffd-eager", "uffd-ws", "uffd-lazy"), restores=8):
    """Guest readiness after a rollback: Firecracker file mapping vs userfaultfd prefetch.

    Every restore is checked: data that only lives in the guest page cache must
    match, the guest kernel must log no BUG/Oops, and a step taken after a
    userfaultfd restore must itself restore correctly.
    """
    import stepback.session as sess
    s = fresh("bench-restore", 512)
    s.async_finish = True
    run(s, "dd if=/dev/urandom of=/root/pc.bin bs=1M count=64 status=none; sha256sum /root/pc.bin > /root/pc.sum; echo ok")
    for i in range(3):
        run(s, f"echo {i} >> /root/n")
    s.finish_pending()
    targets = [1, 2, 3, 4]
    check = ("sha256sum -c /root/pc.sum >/dev/null && echo DATA_OK; "
             "dmesg | grep -cE 'BUG:|Oops:|Kernel panic|list_add corruption|general protection'")
    rows, summary = [], []
    for mode in modes:
        sess.RESTORE_MODE = mode
        if mode in ("uffd-ws", "uffd-lazy"):
            ws = os.path.join(s.root, "uffd-ws.txt")
            if os.path.exists(ws):
                os.unlink(ws)
            s.goto(targets[0])  # first use records the working set
            time.sleep(1.0)
        recs = []
        for i in range(restores):
            time.sleep(0.5)
            rec = s.goto(targets[i % len(targets)])
            rc, out = s.guest_run(check)
            ok = "DATA_OK" in out and out.strip().splitlines()[-1] == "0"
            row = {"mode": mode, "to": rec["to"], "ok": ok, "load_ms": round(rec["load_ms"], 1),
                   "ready_ms": round(rec["ready_ms"], 1), "total_ms": round(rec["total_ms"], 1),
                   "kill_ms": round(rec["kill_ms"], 1), "disk_ms": round(rec["disk_ms"], 1),
                   "spawn_ms": round(rec["spawn_ms"], 1),
                   "prefetch_ms": round(rec["prefetch"].get("prefetch_ms", 0), 1),
                   "prefetch_pages": rec["prefetch"].get("pages", 0)}
            print("  ", row)
            rows.append(row)
            recs.append(row)
        # a step taken on top of this restore must restore correctly too
        time.sleep(1.0)
        st, _ = s.exec(f"echo after-{mode} >> /root/n")
        sess.RESTORE_MODE = "file"
        s.goto(targets[0])
        s.goto(st.id)
        rc, out = s.guest_run(f"tail -1 /root/n; {check}")
        chain_ok = f"after-{mode}" in out and "DATA_OK" in out
        med = lambda k: round(statistics.median(r[k] for r in recs), 1)
        summary.append({"mode": mode, "all_ok": all(r["ok"] for r in recs) and chain_ok,
                        "kill_ms": med("kill_ms"), "spawn_ms": med("spawn_ms"),
                        "load_ms": med("load_ms"), "ready_ms": med("ready_ms"), "total_ms": med("total_ms"),
                        "prefetch_ms": med("prefetch_ms"), "prefetch_pages": med("prefetch_pages")})
        print("  ", summary[-1])
    sess.RESTORE_MODE = "file"
    write_csv(os.path.join(OUT, "restoremode.csv"), summary)
    write_csv(os.path.join(OUT, "restoremode_detail.csv"), rows)
    s.destroy()
    return summary


def postrestore(modes=("file", "uffd-lazy"), restores=5):
    """Rollback, then hash a 64 MB file that only lives in the guest page cache.

    The hash touches ~16k pages that must come from the step's memory file: with
    the file mapping the kernel faults them in, with uffd-lazy our page server
    does (STEPBACK_UFFD_FAULT_AROUND sets how much it copies per fault).
    """
    import stepback.session as sess
    s = fresh("bench-postrestore", 512)
    s.async_finish = True
    run(s, "dd if=/dev/urandom of=/root/pc.bin bs=1M count=64 status=none; echo ok")
    run(s, "echo x >> /root/n")
    s.finish_pending()
    rows = []
    for mode in modes:
        sess.RESTORE_MODE = mode
        if mode != "file":
            s.goto(1)  # first use records the working set
            time.sleep(0.5)
        for i in range(restores):
            time.sleep(0.5)
            rec = s.goto(1 + i % 2)
            t = time.perf_counter()
            rc, out = s.guest_run("sha256sum /root/pc.bin >/dev/null && echo ok")
            hash_ms = (time.perf_counter() - t) * 1000
            rows.append({"mode": mode, "rollback_ms": round(rec["total_ms"], 1), "hash_ms": round(hash_ms, 1),
                         "ok": "ok" in out,
                         "fault_around": os.environ.get("STEPBACK_UFFD_FAULT_AROUND", str(256 << 10))})
            print("  ", rows[-1])
    sess.RESTORE_MODE = "file"
    summary = []
    for mode in modes:
        rs = [r for r in rows if r["mode"] == mode]
        summary.append({"mode": mode, "rollback_ms": round(statistics.median(r["rollback_ms"] for r in rs), 1),
                        "hash_ms": round(statistics.median(r["hash_ms"] for r in rs), 1),
                        "all_ok": all(r["ok"] for r in rs)})
        print("  ", summary[-1])
    write_csv(os.path.join(OUT, "postrestore.csv"), summary)
    write_csv(os.path.join(OUT, "postrestore_detail.csv"), rows)
    s.destroy()
    return summary


def growth(n=100):
    s = Session("bench-growth")
    s.destroy()
    used0 = xfs_used(s)
    s = fresh("bench-growth")
    unique = s.unique_bytes(0)
    rows = [{"steps": 0, "used_mib": round((xfs_used(s) - used0) / 2**20, 1), "unique_mib": round(unique / 2**20, 1)}]
    for i in range(1, n + 1):
        # small, agent-like edits: append a line, rewrite a small file
        st, _ = run(s, f"echo step{i} $RANDOM >> /root/notes.txt; head -c 4096 /dev/urandom > /root/scratch.bin")
        unique += s.unique_bytes(st.id)
        if i % 10 == 0:
            rows.append({"steps": i, "used_mib": round((xfs_used(s) - used0) / 2**20, 1),
                         "unique_mib": round(unique / 2**20, 1)})
            print("  ", rows[-1])
    write_csv(os.path.join(OUT, "growth.csv"), rows)
    write_csv(os.path.join(OUT, "growth_steps.csv"), [asdict(x) for x in s.state.steps])
    s.destroy()
    return rows


def main():
    what = sys.argv[1] if len(sys.argv) > 1 else "all"
    os.makedirs(OUT, exist_ok=True)
    summary = {}
    if what in ("scenarios", "all"):
        summary["scenarios"] = scenarios()
    if what in ("memsweep", "all"):
        summary["memsweep"] = memsweep()
    if what in ("growth", "all"):
        summary["growth"] = growth()
    if what in ("epochsweep", "all"):
        summary["epochsweep"] = epochsweep()
    if what in ("cachecap", "all"):
        summary["cachecap"] = cachecap()
    if what in ("heavysize", "all"):
        summary["heavysize"] = heavysize()
    if what in ("channel", "all"):
        summary["channel"] = channel()
    if what in ("restoremode", "all"):
        summary["restoremode"] = restoremode()
    if what in ("postrestore", "all"):
        summary["postrestore"] = postrestore()
    with open(os.path.join(OUT, "summary.json"), "w") as f:
        json.dump(summary, f, indent=1, default=str)
    print("results in", OUT)


if __name__ == "__main__":
    main()
