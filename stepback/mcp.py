"""stdio MCP server exposing the sandbox to an agent (JSON-RPC 2.0, one message per line).

Register with Claude Code on Windows, e.g.:
    claude mcp add stepback -- wsl -u root -e /mnt/c/<path>/sb mcp
"""
import json
import os
import sys
import traceback

from .session import Session

TOOLS = [
    {
        "name": "sandbox_exec",
        "description": "Run a shell command as root inside the isolated microVM sandbox. "
                       "A checkpoint of memory + disk is taken after every command, so any step can be undone.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "bash command line"},
                "timeout": {"type": "number", "description": "seconds (default 600)"},
            },
            "required": ["command"],
        },
    },
    {
        "name": "sandbox_undo",
        "description": "Roll the whole sandbox (files, installed packages, running processes) back by one step.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "sandbox_goto",
        "description": "Roll the sandbox back (or forward on another branch) to the state right after step N. "
                       "Use sandbox_log to see step numbers.",
        "inputSchema": {
            "type": "object",
            "properties": {"step": {"type": "integer"}},
            "required": ["step"],
        },
    },
    {
        "name": "sandbox_log",
        "description": "List checkpointed steps: id, parent, exit code, command. '*' marks the current state.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class Server:
    def __init__(self, session_name):
        self.session_name = session_name

    def session(self):
        s = Session(self.session_name)
        # build each step's memory file in the background while the agent thinks;
        # the next exec/goto waits for it (across Session objects via a file lock)
        s.async_finish = os.environ.get("STEPBACK_ASYNC", "1") != "0"
        return s

    # ---- tools -------------------------------------------------------------
    def t_exec(self, command, timeout=600):
        s = self.session()
        with s.lock():
            if s.state.head is None:
                s.start()
            elif s.fc_pid() is None:
                s.goto(s.state.head)
            st, out = s.exec(command, timeout=timeout,
                             epoch_ms=int(os.environ.get("STEPBACK_EPOCH_MS", "0")),
                             cache_cap_mb=int(os.environ.get("STEPBACK_CACHE_CAP_MB", "0")))
        tail = out if len(out) <= 20000 else "...(truncated)...\n" + out[-20000:]
        note = " (sent data outside the sandbox; undo will not reverse that)" if st.egress_bytes != 0 else ""
        return f"{tail}\n[step {st.id}, exit code {st.exit_code}{note}]"

    def _goto(self, s, rec):
        undone = [i for i in s.ancestors(rec["from"]) if i not in set(s.ancestors(rec["to"]))] if rec["from"] is not None else []
        lines = [f"Sandbox restored to the state right after step {rec['to']} ({rec['total_ms']:.0f} ms)."]
        if undone:
            lines.append("These commands are no longer in effect:")
            for i in reversed(undone):
                x = s.step(i)
                lines.append(f"  step {i} (exit {x.exit_code}): {x.cmd[:200]}")
        if rec["external_effects_kept"]:
            lines.append(f"Warning: steps {rec['external_effects_kept']} sent data outside the sandbox. "
                         "Anything they changed on remote systems was NOT rolled back.")
        return "\n".join(lines)

    def t_undo(self):
        s = self.session()
        with s.lock():
            return self._goto(s, s.undo())

    def t_goto(self, step):
        s = self.session()
        with s.lock():
            return self._goto(s, s.goto(int(step)))

    def t_log(self):
        s = self.session()
        if not s.state.steps:
            return "no steps yet"
        rows = []
        for x in s.state.steps:
            mark = "*" if x.id == s.state.head else " "
            net = " [net]" if x.egress_bytes != 0 else ""
            rows.append(f"{x.id}{mark} parent={x.parent} exit={x.exit_code}{net}  {x.cmd[:200]}")
        return "\n".join(rows)

    # ---- JSON-RPC ------------------------------------------------------------
    def handle(self, msg):
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "initialize":
            return {
                "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "stepback", "version": "0.1.0"},
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            fn = {"sandbox_exec": self.t_exec, "sandbox_undo": self.t_undo,
                  "sandbox_goto": self.t_goto, "sandbox_log": self.t_log}.get(name)
            if fn is None:
                raise ValueError(f"unknown tool {name}")
            try:
                text, err = fn(**args), False
            except Exception as e:  # report tool failures to the agent, not as protocol errors
                text, err = f"{type(e).__name__}: {e}", True
            return {"content": [{"type": "text", "text": text}], "isError": err}
        raise LookupError(method)

    def serve(self, fin=sys.stdin, fout=sys.stdout):
        for line in fin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "id" not in msg:  # notification
                continue
            try:
                resp = {"jsonrpc": "2.0", "id": msg["id"], "result": self.handle(msg)}
            except LookupError as e:
                resp = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": f"method not found: {e}"}}
            except Exception as e:
                traceback.print_exc(file=sys.stderr)
                resp = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": str(e)}}
            fout.write(json.dumps(resp) + "\n")
            fout.flush()


def main(session_name="default"):
    Server(session_name).serve()
