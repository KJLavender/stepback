"""End-to-end check of the MCP server against a real VM (WSL, root, no other VM running).

    python3 tests/mcp_e2e.py
"""
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SESSION = "mcp-e2e"


def main():
    subprocess.run([os.path.join(ROOT, "sb"), "--session", SESSION, "destroy"], check=True)
    p = subprocess.Popen([os.path.join(ROOT, "sb"), "--session", SESSION, "mcp"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    n = 0

    def call(method, params=None):
        nonlocal n
        n += 1
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params or {}}) + "\n")
        p.stdin.flush()
        return json.loads(p.stdout.readline())

    def tool(name, **args):
        r = call("tools/call", {"name": name, "arguments": args})["result"]
        text = r["content"][0]["text"]
        print(f"--- {name} {args}\n{text}")
        return r["isError"], text

    call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "e2e"}})
    ok = True
    tool("sandbox_exec", command="echo precious > /root/keep.txt && cat /root/keep.txt")
    tool("sandbox_exec", command="curl -s -o /dev/null -w '%{http_code}\\n' https://example.com")
    tool("sandbox_exec", command="rm /root/keep.txt && ls /root")
    err, text = tool("sandbox_goto", step=1)
    ok &= not err and "rm /root/keep.txt" in text and "curl" in text and "Warning" in text
    err, text = tool("sandbox_exec", command="cat /root/keep.txt")
    ok &= not err and "precious" in text
    err, text = tool("sandbox_log")
    lines = {l.split()[0].rstrip("*"): l for l in text.splitlines()}
    # only the curl step talked to the outside world
    ok &= "[net]" in lines["2"] and "[net]" not in lines["1"] and "[net]" not in lines["3"]
    err, text = tool("sandbox_undo")
    # step 4 (the cat) was taken on top of step 1, so undo lands on step 1
    ok &= not err and "right after step 1" in text and "cat /root/keep.txt" in text
    p.stdin.close()
    p.wait()
    subprocess.run([os.path.join(ROOT, "sb"), "--session", SESSION, "destroy"], check=True)
    print("MCP E2E:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
