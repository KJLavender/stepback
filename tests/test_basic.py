"""Tests that do not need a running VM. Run inside WSL:  python3 -m unittest discover -s tests

diskstat tests need a reflink-capable filesystem; they use STEPBACK_DATA/mnt
(the XFS loop mount from scripts/setup.sh) and are skipped if it is missing.
"""
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from stepback import diskstat  # noqa: E402
from stepback.session import DATA, Session, Step, reflink  # noqa: E402
from stepback.mcp import Server  # noqa: E402

XFS = os.path.join(DATA, "mnt")


@unittest.skipUnless(os.path.ismount(XFS), "XFS mount not available")
class DiskStatTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=XFS)

    def tearDown(self):
        for f in os.listdir(self.dir):
            os.unlink(os.path.join(self.dir, f))
        os.rmdir(self.dir)

    def path(self, name):
        return os.path.join(self.dir, name)

    def test_sparse_data_bytes(self):
        p = self.path("sparse")
        with open(p, "wb") as f:
            f.truncate(64 << 20)
            f.seek(4096 * 10)
            f.write(b"x" * 4096)
            f.seek(32 << 20)
            f.write(b"y" * 8192)
        self.assertEqual(diskstat.data_bytes(p), 4096 * 3)

    def test_changed_bytes_after_reflink(self):
        a, b = self.path("a"), self.path("b")
        with open(a, "wb") as f:
            f.write(os.urandom(1 << 20))
            f.flush()
            os.fsync(f.fileno())
        reflink(a, b)
        self.assertEqual(diskstat.changed_bytes(b, a), 0)
        with open(b, "r+b") as f:
            f.seek(256 << 10)
            f.write(os.urandom(4096 * 2))
            f.flush()
            os.fsync(f.fileno())
        changed = diskstat.changed_bytes(b, a)
        self.assertGreaterEqual(changed, 8192)
        self.assertLess(changed, 1 << 20)


class TreeTest(unittest.TestCase):
    def make(self):
        s = Session.__new__(Session)
        from stepback.session import State
        s.state = State()
        # 0 -> 1 -> 2 -> 3 ; 1 -> 4 (branch)
        for sid, parent, eg in [(0, None, 0), (1, 0, 0), (2, 1, 500), (3, 2, 0), (4, 1, 0)]:
            s.state.steps.append(Step(id=sid, parent=parent, cmd=f"c{sid}", egress_bytes=eg))
        return s

    def test_ancestors(self):
        s = self.make()
        self.assertEqual(s.ancestors(3), [3, 2, 1, 0])
        self.assertEqual(s.ancestors(4), [4, 1, 0])

    def test_undone_with_egress(self):
        s = self.make()
        self.assertEqual(s.undone_with_egress(3, 1), [2])
        self.assertEqual(s.undone_with_egress(3, 4), [2])
        self.assertEqual(s.undone_with_egress(4, 3), [])
        self.assertEqual(s.undone_with_egress(3, 2), [])

    def test_unknown_egress_counts_as_external(self):
        s = self.make()
        s.state.steps.append(Step(id=5, parent=4, cmd="c5", egress_bytes=-1))
        self.assertEqual(s.undone_with_egress(5, 1), [5])


class McpProtocolTest(unittest.TestCase):
    def talk(self, *msgs):
        fin = io.StringIO("".join(json.dumps(m) + "\n" for m in msgs))
        fout = io.StringIO()
        Server("unit-test-never-started").serve(fin, fout)
        return [json.loads(l) for l in fout.getvalue().splitlines()]

    def test_handshake_and_list(self):
        out = self.talk(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "nope"},
        )
        self.assertEqual(len(out), 3)
        self.assertEqual(out[0]["result"]["serverInfo"]["name"], "stepback")
        names = {t["name"] for t in out[1]["result"]["tools"]}
        self.assertEqual(names, {"sandbox_exec", "sandbox_undo", "sandbox_goto", "sandbox_log"})
        self.assertEqual(out[2]["error"]["code"], -32601)

    def test_log_empty(self):
        out = self.talk({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": "sandbox_log", "arguments": {}}})
        self.assertEqual(out[0]["result"]["content"][0]["text"], "no steps yet")


if __name__ == "__main__":
    unittest.main()
