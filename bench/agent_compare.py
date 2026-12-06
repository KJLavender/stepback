"""Compare several agent runs side by side:

    python bench/agent_compare.py bench/results/agent-A bench/results/agent-B ...
"""
import json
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


def load(d):
    runs = []
    for f in sorted(os.listdir(d)):
        if f.endswith(".json"):
            with open(os.path.join(d, f), encoding="utf-8") as fh:
                runs.append(json.load(fh))
    return runs


def summarize(d):
    runs = load(d)
    steps, wall, rollbacks = [], 0.0, 0
    for r in runs:
        ag = [x for x in r["state"]["steps"] if x["id"] >= r["first_agent_step"]]
        steps += ag
        wall += r["wall_s"] * 1000
        rollbacks += len(r["state"]["restores"])
    dirty = [x["dirty_mem_bytes"] / 2**20 for x in steps]
    stop = [x["stopped_ms"] for x in steps]
    wait = [x.get("checkpoint_ms", 0) for x in steps]  # 0 for runs recorded before this field existed
    return {
        "run": os.path.basename(d.rstrip("/\\")),
        "channel": runs[0]["state"].get("channel", "ssh") if runs else "",
        "tasks": len(runs),
        "passed": sum(r["pass"] for r in runs),
        "cost_usd": round(sum(r["cost_usd"] or 0 for r in runs), 3),
        "turns": sum(r["turns"] or 0 for r in runs),
        "steps": len(steps),
        "steps_per_task": round(len(steps) / max(1, len(runs)), 1),
        "rollbacks": rollbacks,
        "failed_cmds": sum(1 for x in steps if x["exit_code"] not in (0, None)),
        "dirty_p50_mib": round(pct(dirty, 50), 1),
        "dirty_max_mib": round(max(dirty, default=0), 1),
        "pause_p50_ms": round(pct(stop, 50), 1),
        "pause_p90_ms": round(pct(stop, 90), 1),
        "checkpoint_p50_ms": round(pct(wait, 50), 1) if any(wait) else None,
        "paused_share": f"{sum(stop) / wall:.1%}" if wall else "",
        "net_steps": sum(1 for x in steps if x.get("egress_bytes", 0) > 0),
        "wall_s": round(wall / 1000),
    }


def main(dirs):
    rows = [summarize(d) for d in dirs]
    keys = list(rows[0])
    width = max(len(k) for k in keys)
    for k in keys:
        print(f"{k:>{width}}  " + "  ".join(f"{str(r[k]):>28}" for r in rows))
    print()
    for d in dirs:
        print(os.path.basename(d.rstrip("/\\")))
        for r in load(d):
            st = r["state"]
            ag = [x for x in st["steps"] if x["id"] >= r["first_agent_step"]]
            print(f"  {r['task']:<22} pass={str(r['pass']):<5} turns={r['turns']!s:>3} steps={len(ag):>2} "
                  f"rollbacks={len(st['restores'])} cost={r['cost_usd']}")


if __name__ == "__main__":
    main(sys.argv[1:])
