"""End-to-end checks against a real VM (WSL, root, no other VM running):

    python3 tests/vm_e2e.py

Covers the cases that broke during development:
- epochs over vsock (Firecracker resets vsock connections on every snapshot)
- a command that fails after epoch diffs were taken (those diffs must still be
  applied, or the restored memory is wrong and the guest kernel panics)
- background follow-up work (async_finish) followed by goto
After every restore it checks file contents that live only in the guest page
cache, a background process, and that the guest kernel logged no BUG/Oops.
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from stepback.session import Session  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(f"  {'ok  ' if cond else 'FAIL'} {name} {detail}")
    if not cond:
        FAILS.append(name)


def healthy(s, label):
    # not plain "panic": the kernel command line (panic=1) is in dmesg too
    rc, out = s.guest_run("dmesg | grep -cE 'BUG:|Oops:|Kernel panic|list_add corruption|general protection' ; true")
    check(f"{label}: guest kernel clean", out.strip().splitlines()[0] == "0", out.strip()[:80])


def main():
    s = Session("vm-e2e")
    s.destroy()
    s = Session("vm-e2e")
    s.async_finish = True
    s.start()
    print(f"channel: {s.state.channel}")

    # 1. data only in page cache + a background process, written with epochs on
    st, out = s.exec("dd if=/dev/urandom of=/root/a.bin bs=1M count=120 status=none; sha256sum /root/a.bin > /root/a.sum;"
                     " nohup sleep 7000 >/dev/null 2>&1 & echo ok", epoch_ms=100)
    check("epoch exec over the channel", st.exit_code == 0 and "ok" in out, f"epochs={st.epochs}")
    good = st.id

    # 2. the channel fails mid-command after epoch diffs were taken
    real = s.guest_run

    def flaky(cmd, timeout=None):
        real("dd if=/dev/urandom of=/root/b.bin bs=1M count=80 status=none")
        time.sleep(0.3)
        raise ConnectionError("simulated channel failure")

    s.guest_run = flaky
    try:
        s.exec("ignored", epoch_ms=100)
        check("failure is reported", False)
    except ConnectionError:
        check("failure is reported", True)
    s.guest_run = real
    failed = s.state.head
    check("failed command still recorded as a step", s.step(failed).exit_code == -1 and s.step(failed).epochs > 0,
          f"epochs={s.step(failed).epochs}")
    check("no epoch diffs left behind", s.state.carry_diffs == [])

    # 3. more work, then go back to each step and verify
    s.exec("rm -f /root/a.bin /root/a.sum /root/b.bin; pkill sleep; echo wiped")
    for target, expect_b in ((failed, True), (good, False)):
        rec = s.goto(target)
        print(f"  goto {target}: load {rec['load_ms']:.1f} ms, ready {rec['ready_ms']:.1f} ms, total {rec['total_ms']:.0f} ms")
        healthy(s, f"step {target}")
        rc, out = s.guest_run("sha256sum -c /root/a.sum; echo procs=$(ps -eo args | grep -c '^sleep 7000$');"
                              " test -e /root/b.bin && echo HAS_B || echo NO_B")
        check(f"step {target}: page-cache data and process intact", "a.bin: OK" in out and "procs=1" in out,
              out.strip().replace("\n", " | "))
        check(f"step {target}: b.bin present={expect_b}", ("HAS_B" in out) == expect_b)

    # 4. timeout kills the command in the guest
    st, out = s.exec("sleep 30; echo SHOULD_NOT_PRINT", timeout=2)
    rc, ps = s.guest_run("echo left=$(ps -eo args | grep -c '^sleep 30$')")
    check("timeout", st.exit_code == 124 and "SHOULD_NOT_PRINT" not in out and "left=0" in ps, ps.strip())

    s.destroy()
    print("VM E2E:", "PASS" if not FAILS else f"FAIL {FAILS}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
