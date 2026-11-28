"""Summarize an agent run: python bench/agent_report.py bench/results/agent-<...>"""
import csv
import os
import statistics
import sys


def pct(xs, p):
    xs = sorted(xs)
    if not xs:
        return float("nan")
    k = (len(xs) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def main(d):
    tasks = list(csv.DictReader(open(os.path.join(d, "tasks.csv"), encoding="utf-8")))
    steps = list(csv.DictReader(open(os.path.join(d, "agent_steps.csv"), encoding="utf-8")))
    dirty = [int(s["dirty_mem_bytes"]) / 2**20 for s in steps]
    stop = [float(s["stopped_ms"]) for s in steps]
    execs = [float(s["exec_ms"]) / 1000 for s in steps]
    disk = [int(s["disk_changed_bytes"]) / 2**20 for s in steps]
    net = [int(s["egress_bytes"]) > 0 for s in steps]

    passed = sum(t["pass"] == "True" for t in tasks)
    cost = sum(float(t["cost_usd"] or 0) for t in tasks)
    print(f"tasks: {len(tasks)}, passed {passed}, total cost ${cost:.3f}, agent steps {len(steps)}, "
          f"rollbacks {sum(int(t['rollbacks']) for t in tasks)}")
    print(f"{'':>18} {'p10':>8} {'p50':>8} {'p90':>8} {'p99':>8} {'max':>8}")
    for name, xs, unit in [("dirty memory", dirty, "MiB"), ("guest pause", stop, "ms"),
                           ("command time", execs, "s"), ("disk changed", disk, "MiB")]:
        print(f"{name + ' (' + unit + ')':>18} " + " ".join(f"{pct(xs, p):8.1f}" for p in (10, 50, 90, 99, 100)))
    print(f"steps under 20 ms pause: {sum(s < 20 for s in stop) / len(stop):.0%}; "
          f"under 50 ms: {sum(s < 50 for s in stop) / len(stop):.0%}")
    print(f"steps with outbound traffic: {sum(net)}/{len(net)} ({sum(net) / len(net):.0%})")
    print(f"steps with zero dirty memory: {sum(x == 0 for x in dirty)}")
    # pause cost per MiB of dirty memory (least squares)
    if len(dirty) > 2 and statistics.pvariance(dirty) > 0:
        slope, icpt = statistics.linear_regression(dirty, stop)
        print(f"pause ~= {icpt:.1f} ms + {slope:.2f} ms/MiB * dirty  (r={statistics.correlation(dirty, stop):.2f})")
    # pause vs think time: how much of the pause could hide behind the LLM's next turn
    print("\nper task:")
    for t in tasks:
        print(f"  {t['task']:<22} pass={t['pass']:<5} turns={t['turns']:>3} steps={t['agent_steps']:>3} "
              f"rollbacks={t['rollbacks']} pause p50/max={t['stop_ms_median']}/{t['stop_ms_max']} ms "
              f"dirty p50/max={t['dirty_mib_median']}/{t['dirty_mib_max']} MiB net={t['net_steps']}")


if __name__ == "__main__":
    main(sys.argv[1])
