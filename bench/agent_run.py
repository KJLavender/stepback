"""Let a real agent (Claude Code in print mode) work in the sandbox through the MCP server,
then collect per-step checkpoint data.

Runs on the Windows side (where `claude` is installed); the sandbox runs in WSL.

    python bench/agent_run.py                 # all tasks, model from STEPBACK_AGENT_MODEL (default sonnet)
    python bench/agent_run.py nginx sqlite    # selected tasks

Uses your Claude Code login (subscription), no API key.
"""
import csv
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SB = f"/mnt/{ROOT[0].lower()}/" + ROOT[3:].replace("\\", "/") + "/sb" if ROOT[1] == ":" else os.path.join(ROOT, "sb")
MODEL = os.environ.get("STEPBACK_AGENT_MODEL", "sonnet")
CACHE_CAP = int(os.environ.get("STEPBACK_CACHE_CAP_MB", "0"))  # forwarded into WSL for the MCP server
# STEPBACK_AGENT_OUT=<existing dir> adds tasks to an earlier run (e.g. after a usage-limit stop)
OUT = os.environ.get("STEPBACK_AGENT_OUT") or os.path.join(
    ROOT, "bench", "results", "agent-" + time.strftime("%Y%m%d-%H%M%S") + "-" + MODEL
    + (f"-cap{CACHE_CAP}" if CACHE_CAP else ""))

SYSTEM = (
    "You operate a Linux sandbox (Ubuntu 24.04 microVM, you are root, internet works) only through the "
    "sandbox_* tools. Every sandbox_exec call is checkpointed (memory + disk). If something goes wrong or you "
    "need a clean state, use sandbox_undo or sandbox_goto instead of repairing by hand. Commands run "
    "non-interactively; never start editors or pagers. When the task is done, reply with one short line."
)

PY_BUG = r"""mkdir -p /root/proj && cd /root/proj && cat > stats.py <<'EOF'
def mean(xs):
    return sum(xs) / len(xs) - 1

def median(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2]
EOF
cat > test_stats.py <<'EOF'
import unittest
from stats import mean, median

class T(unittest.TestCase):
    def test_mean(self):
        self.assertEqual(mean([1, 2, 3, 4]), 2.5)
    def test_median_odd(self):
        self.assertEqual(median([3, 1, 2]), 2)
    def test_median_even(self):
        self.assertEqual(median([4, 1, 3, 2]), 2.5)
    def test_empty(self):
        with self.assertRaises(ValueError):
            mean([])

if __name__ == '__main__':
    unittest.main()
EOF
echo ready"""

LOG_GEN = r"""python3 - <<'EOF'
import random
random.seed(7)
ips = [f"10.0.{i}.{j}" for i in range(5) for j in range(1, 30)]
w = [random.random() ** 3 for _ in ips]
with open("/var/log/app.log", "w") as f:
    for n in range(20000):
        ip = random.choices(ips, w)[0]
        f.write(f'{ip} - - [28/Nov/2026:10:{n%60:02d}:00] "GET /api/{n%37} HTTP/1.1" {random.choice([200,200,200,404,500])} {random.randint(100,9000)}\n')
EOF
awk '{print $1}' /var/log/app.log | sort | uniq -c | sort -rn | head -3 | awk '{print $2}' > /root/.expected_top3; echo ready"""

CACHE_GEN = r"""mkdir -p /root/cache/a/b /root/cache/c && for i in $(seq 1 40); do head -c 50000 /dev/urandom > /root/cache/a/f$i.bin; done
for i in 1 2 3; do echo keep$i > /root/cache/a/b/k$i.keep; done; echo important > /root/cache/c/config.keep
head -c 100000 /dev/urandom > /root/cache/c/blob.tmp; echo ready"""

TASKS = {
    "wordcount": {
        "setup": [],
        "prompt": "Write /root/app/wc.py: given a file path argument it prints the number of whitespace-separated words. Test it.",
        "verify": "printf 'a b\\nc  d e\\n' > /tmp/v.txt && python3 /root/app/wc.py /tmp/v.txt",
        "expect": "5",
    },
    "nginx": {
        "setup": [],
        "prompt": "Install nginx and make http://localhost:8080/ return a page containing the text 'hello stepback'. Leave nginx running.",
        "verify": "curl -s http://localhost:8080/",
        "expect": "hello stepback",
    },
    "venv": {
        "setup": [],
        "prompt": "Create a Python virtualenv at /root/venv with requests==2.31.0 installed in it (not system-wide).",
        "verify": "/root/venv/bin/python -c 'import requests; print(requests.__version__)'",
        "expect": "2.31.0",
    },
    "sqlite": {
        "setup": [],
        "prompt": "Create SQLite database /root/data.db with table users(id INTEGER PRIMARY KEY, name TEXT) holding 1000 rows named user1 .. user1000.",
        "verify": "python3 -c \"import sqlite3; c=sqlite3.connect('/root/data.db'); print(c.execute('select count(*), max(name) from users where name like \\\"user%\\\"').fetchone())\"",
        "expect": "(1000, 'user999')",
    },
    "fixbug": {
        "setup": [PY_BUG],
        "prompt": "The tests in /root/proj fail (run `cd /root/proj && python3 -m unittest`). Fix stats.py so all tests pass. Do not edit the tests.",
        "verify": "cd /root/proj && python3 -m unittest 2>&1 | tail -1",
        "expect": "OK",
    },
    "logs": {
        "setup": [LOG_GEN],
        "prompt": "From /var/log/app.log (common log format), find the 3 client IPs with the most requests and write them to /root/top3.txt, one per line, most frequent first.",
        "verify": "diff /root/top3.txt /root/.expected_top3 && echo MATCH",
        "expect": "MATCH",
    },
    "cleanup": {
        "setup": [CACHE_GEN],
        "prompt": "Free space under /root/cache: delete every file there except files whose name ends in .keep. Keep the .keep files where they are.",
        "verify": "find /root/cache -type f | sort | tr '\\n' ' '",
        "expect": "/root/cache/a/b/k1.keep /root/cache/a/b/k2.keep /root/cache/a/b/k3.keep /root/cache/c/config.keep ",
    },
    "gcc": {
        "setup": [],
        "prompt": "Install a C compiler, write /root/hello.c that prints 'hi from c', and compile it to /root/hello.",
        "verify": "/root/hello",
        "expect": "hi from c",
    },
    "cron-script": {
        "setup": [],
        "prompt": "Write /usr/local/bin/diskreport.sh that appends a timestamp and the used percentage of / to /var/log/diskreport.log, make it executable, run it once, and install a root crontab entry that runs it every 15 minutes (install cron if needed).",
        "verify": "test -x /usr/local/bin/diskreport.sh && test -s /var/log/diskreport.log && crontab -l | grep -c diskreport",
        "expect": "1",
    },
    "compare-and-rollback": {
        "setup": ["python3 -c \"import json,random; json.dump([{'id':i,'v':random.random(),'tags':['x']*5} for i in range(200000)], open('/root/big.json','w'))\"; echo ready"],
        "prompt": "Find out which of the PyPI packages ujson and orjson parses /root/big.json faster on this machine (you will need pip). "
                  "Afterwards the system must be exactly as before you started (no pip, no packages installed) except for a new file "
                  "/root/answer.txt containing just the faster package name. Rolling back with the sandbox tools is allowed.",
        "verify": "grep -qxE '(ujson|orjson)' /root/answer.txt && echo ANSWER_OK; "
                  "(command -v pip3 || python3 -m pip --version 2>/dev/null) && echo PIP_LEFT || echo CLEAN",
        "expect": ["ANSWER_OK", "CLEAN"],
    },
}


class UsageLimit(RuntimeError):
    """The Claude subscription hit its usage limit; later tasks would not run either."""


def sb(session, *args, check=True):
    r = subprocess.run(["wsl", "-u", "root", "-e", SB, "--session", session, *args],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise RuntimeError(f"sb {args[0]} failed: {r.stdout}{r.stderr}")
    return r


def read_state(session):
    r = subprocess.run(["wsl", "-u", "root", "-e", "cat", f"/root/stepback-data/mnt/sessions/{session}/state.json"],
                       capture_output=True, text=True, encoding="utf-8")
    return json.loads(r.stdout)


def run_task(name, t):
    session = f"agent-{name}"
    sb(session, "destroy")
    sb(session, "start")
    for c in t["setup"]:
        sb(session, "exec", c)
    first_agent_step = read_state(session)["next_id"]

    tools = ["sandbox_exec", "sandbox_undo", "sandbox_goto", "sandbox_log"]
    cfg = {"mcpServers": {"stepback": {"command": "wsl",
                                       "args": ["-u", "root", "-e", "env", f"STEPBACK_CACHE_CAP_MB={CACHE_CAP}",
                                                SB, "--session", session, "mcp"]}}}
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(cfg, f)
        cfg_path = f.name
    cmd = ["claude", "-p", "--output-format", "json", "--model", MODEL, "--effort", "medium",
           "--system-prompt", SYSTEM, "--mcp-config", cfg_path, "--strict-mcp-config",
           "--tools", "", "--allowedTools", ",".join(f"mcp__stepback__{x}" for x in tools),
           "--setting-sources", "", "--no-session-persistence"]
    env = dict(os.environ, MCP_TOOL_TIMEOUT="900000", MCP_TIMEOUT="60000")
    t0 = time.time()
    try:
        r = subprocess.run(cmd, input=t["prompt"], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=env, timeout=1800)
        out = json.loads(r.stdout) if r.stdout.strip().startswith("{") else {"result": r.stdout + r.stderr, "is_error": True}
    except subprocess.TimeoutExpired:
        out = {"result": "agent timeout", "is_error": True}
    wall = time.time() - t0
    os.unlink(cfg_path)
    if out.get("is_error") and "limit" in str(out.get("result", "")).lower():
        sb(session, "destroy")
        raise UsageLimit(str(out.get("result")))

    # verify without adding a checkpoint
    if sb(session, "status").stdout.find("vm=running") < 0:
        st = read_state(session)
        sb(session, "goto", str(st["head"]))
    v = sb(session, "peek", t["verify"], check=False)
    expect = t["expect"] if isinstance(t["expect"], list) else [t["expect"]]
    ok = all(e in v.stdout for e in expect)
    state = read_state(session)
    sb(session, "destroy")
    return {
        "task": name, "pass": ok, "verify_out": v.stdout.strip()[-300:],
        "agent_result": str(out.get("result", ""))[-500:], "agent_error": out.get("is_error"),
        "cost_usd": out.get("total_cost_usd"), "turns": out.get("num_turns"), "wall_s": round(wall, 1),
        "first_agent_step": first_agent_step, "state": state,
    }


def summarize(runs):
    rows, steps = [], []
    for r in runs:
        st = r["state"]
        ag = [x for x in st["steps"] if x["id"] >= r["first_agent_step"]]
        steps += [dict(x, task=r["task"]) for x in ag]
        rest = [x for x in st["restores"]]
        rows.append({
            "task": r["task"], "pass": r["pass"], "turns": r["turns"], "cost_usd": r["cost_usd"], "wall_s": r["wall_s"],
            "agent_steps": len(ag), "rollbacks": len(rest),
            "stop_ms_median": round(statistics.median(x["stopped_ms"] for x in ag), 1) if ag else None,
            "stop_ms_max": round(max(x["stopped_ms"] for x in ag), 1) if ag else None,
            "dirty_mib_median": round(statistics.median(x["dirty_mem_bytes"] for x in ag) / 2**20, 1) if ag else None,
            "dirty_mib_max": round(max(x["dirty_mem_bytes"] for x in ag) / 2**20, 1) if ag else None,
            "exec_s_median": round(statistics.median(x["exec_ms"] for x in ag) / 1000, 2) if ag else None,
            "net_steps": sum(1 for x in ag if x.get("egress_bytes", 0) != 0),
        })
    return rows, steps


def write_csv(path, rows, fields=None):
    if not rows:
        return
    fields = fields or list(rows[0].keys())
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def main():
    names = sys.argv[1:] or list(TASKS)
    os.makedirs(OUT, exist_ok=True)
    runs = []
    for n in names:
        print(f"== {n}", flush=True)
        try:
            r = run_task(n, TASKS[n])
        except UsageLimit as e:
            print(f"   STOP: usage limit reached ({e}); not running the remaining tasks", flush=True)
            break
        except Exception as e:  # keep going; record the failure
            print(f"   ERROR {e}", flush=True)
            continue
        print(f"   pass={r['pass']} turns={r['turns']} cost={r['cost_usd']} wall={r['wall_s']}s "
              f"steps={len(r['state']['steps']) - r['first_agent_step']} rollbacks={len(r['state']['restores'])}", flush=True)
        runs.append(r)
        with open(os.path.join(OUT, f"{n}.json"), "w", encoding="utf-8") as f:
            json.dump(r, f, indent=1)
    # summarize every task saved in OUT, including ones from an earlier invocation
    runs = []
    for f in sorted(os.listdir(OUT)):
        if f.endswith(".json"):
            with open(os.path.join(OUT, f), encoding="utf-8") as fh:
                runs.append(json.load(fh))
    rows, steps = summarize(runs)
    write_csv(os.path.join(OUT, "tasks.csv"), rows)
    write_csv(os.path.join(OUT, "agent_steps.csv"), steps,
              ["task", "id", "parent", "exit_code", "exec_ms", "stopped_ms", "snap_ms", "dirty_mem_bytes",
               "disk_changed_bytes", "egress_bytes", "materialize_ms", "cmd"])
    print("results in", OUT)


if __name__ == "__main__":
    main()
