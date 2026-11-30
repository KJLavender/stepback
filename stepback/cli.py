import argparse
import json
import os
import sys

from .session import Session


def _mb(n):
    return f"{n / 1048576:.1f}M"


def print_log(s):
    st = s.state
    print(f"{'step':>4} {'par':>3} {'rc':>3} {'exec':>8} {'stopped':>8} {'snap':>7} {'disk':>6} "
          f"{'mat':>7} {'dirtyMem':>9} {'diskChg':>8} {'net':>3}  cmd")
    for x in st.steps:
        mark = "*" if x.id == st.head else " "
        rc = "" if x.exit_code is None else str(x.exit_code)
        par = "" if x.parent is None else str(x.parent)
        print(f"{x.id:>3}{mark} {par:>3} {rc:>3} {x.exec_ms:>7.0f}ms {x.stopped_ms:>6.1f}ms "
              f"{x.snap_ms:>5.1f}ms {x.disk_ms:>4.1f}ms {x.materialize_ms:>5.0f}ms "
              f"{_mb(x.dirty_mem_bytes):>9} {_mb(x.disk_changed_bytes):>8} {'out' if x.egress_bytes > 0 else '?' if x.egress_bytes < 0 else '':>3}  {x.cmd[:60]}")


def main(argv=None):
    p = argparse.ArgumentParser(prog="stepback", description="per-step checkpoint/rollback for a Firecracker microVM sandbox")
    p.add_argument("--session", default="default")
    sub = p.add_subparsers(dest="op", required=True)
    sp = sub.add_parser("start", help="boot a VM and take the base (Full) snapshot as step 0")
    sp.add_argument("--mem", type=int, default=512, help="guest memory in MiB")
    sp.add_argument("--vcpus", type=int, default=2)
    sp.add_argument("--channel", choices=["vsock", "ssh"],
                    help="how commands reach the guest (default: vsock if the guest agent is installed)")
    se = sub.add_parser("exec", help="run a command in the guest, then checkpoint")
    se.add_argument("cmd")
    se.add_argument("--timeout", type=float)
    se.add_argument("--epoch-ms", type=int, default=int(os.environ.get("STEPBACK_EPOCH_MS", "0")),
                    help="while the command runs, drain dirty memory every N ms so the final pause stays short (0 = off)")
    se.add_argument("--cache-cap", type=int, default=int(os.environ.get("STEPBACK_CACHE_CAP_MB", "0")),
                    help="run the command in a guest cgroup with memory.high=N MiB to bound page-cache churn (0 = off)")
    sk = sub.add_parser("peek", help="run a command in the guest WITHOUT taking a checkpoint (for checks)")
    sk.add_argument("cmd")
    sub.add_parser("log", help="list steps")
    sg = sub.add_parser("goto", help="restore memory + disk to step N")
    sg.add_argument("step", type=int)
    sub.add_parser("undo", help="restore the parent of the current step")
    sub.add_parser("status")
    sub.add_parser("stop", help="kill the VM (steps are kept)")
    sub.add_parser("destroy", help="kill the VM and delete all steps")
    sub.add_parser("dump", help="print state.json")
    sub.add_parser("mcp", help="serve the sandbox as an MCP server on stdio")
    a = p.parse_args(argv)

    if a.op == "mcp":
        from .mcp import main as mcp_main
        mcp_main(a.session)
        return 0

    s = Session(a.session)
    with s.lock():
        if a.op == "start":
            st = s.start(mem_mib=a.mem, vcpus=a.vcpus, channel=a.channel)
            print(f"step 0 ready over {s.state.channel} (Full snapshot, guest stopped {st.stopped_ms:.1f} ms)")
        elif a.op == "exec":
            st, out = s.exec(a.cmd, timeout=a.timeout, epoch_ms=a.epoch_ms, cache_cap_mb=a.cache_cap)
            sys.stdout.write(out)
            ep = f" epochs={st.epochs} (max stop {st.epoch_stop_max_ms:.1f}ms)" if st.epochs else ""
            print(f"[step {st.id}] rc={st.exit_code} stopped={st.stopped_ms:.1f}ms{ep} "
                  f"dirtyMem={_mb(st.dirty_mem_bytes)} diskChg={_mb(st.disk_changed_bytes)}", file=sys.stderr)
            return st.exit_code or 0
        elif a.op == "peek":
            rc, out = s.guest_run(a.cmd)
            sys.stdout.write(out)
            return rc
        elif a.op == "log":
            print_log(s)
        elif a.op in ("goto", "undo"):
            rec = s.goto(a.step) if a.op == "goto" else s.undo()
            print(f"now at step {rec['to']} (restore {rec['total_ms']:.0f} ms: "
                  f"load {rec['load_ms']:.1f} ms, guest ready {rec['ready_ms']:.0f} ms)")
            if rec["external_effects_kept"]:
                print(f"warning: steps {rec['external_effects_kept']} sent data outside the VM; "
                      "whatever they did out there was not rolled back", file=sys.stderr)
        elif a.op == "status":
            running = s.fc_pid() is not None
            print(f"session={a.session} head={s.state.head} steps={len(s.state.steps)} vm={'running' if running else 'stopped'}")
        elif a.op == "stop":
            s.stop()
        elif a.op == "destroy":
            s.destroy()
        elif a.op == "dump":
            print(json.dumps(json.load(open(s.state_path)), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
