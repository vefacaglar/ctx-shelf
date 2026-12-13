"""End-to-end stdio JSON-RPC 2.0 tests driving bin/ctx-shelf as a real subprocess."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BIN_PATH = REPO_ROOT / "bin" / "ctx-shelf"


class TestMCPStdio(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "mcp.db"
        self.proc = subprocess.Popen(
            [sys.executable, str(BIN_PATH), "--db", str(self.db_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def tearDown(self) -> None:
        if self.proc.stdin and not self.proc.stdin.closed:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=2.0)
        if self.proc.stdout:
            self.proc.stdout.close()
        if self.proc.stderr:
            self.proc.stderr.close()
        self._tmp.cleanup()

    def _send(self, payload: dict[str, Any] | str) -> None:
        assert self.proc.stdin is not None
        if isinstance(payload, str):
            self.proc.stdin.write(payload + "\n")
        else:
            self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

    def _recv(self) -> dict[str, Any]:
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline()
        self.assertTrue(line, "Server closed stdout unexpectedly")
        return json.loads(line)

    def test_full_mcp_lifecycle_and_all_four_tools(self) -> None:
        # 1. initialize
        self._send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "test-client", "version": "1.0"},
                },
            }
        )
        init_resp = self._recv()
        self.assertEqual(init_resp["id"], 1)
        self.assertEqual(init_resp["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "ctx-shelf")
        self.assertIn("tools", init_resp["result"]["capabilities"])

        # 2. notifications/initialized (must produce NO response; verified by ping id=2)
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        # 3. ping
        self._send({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        ping_resp = self._recv()
        self.assertEqual(ping_resp["id"], 2)
        self.assertEqual(ping_resp["result"], {})

        # 4. tools/list -> exact 4 tools
        self._send({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        list_resp = self._recv()
        names = [t["name"] for t in list_resp["result"]["tools"]]
        self.assertEqual(names, ["run_captured", "index_file", "search_output", "read_slice"])

        # 5. tools/call -> run_captured
        py = shlex.quote(sys.executable)
        self._send(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "run_captured",
                    "arguments": {
                        "command": f"{py} -c \"print('line_one'); print('ERR: needle_xyz')\""
                    },
                },
            }
        )
        run_resp = self._recv()
        self.assertEqual(run_resp["id"], 4)
        self.assertFalse(run_resp["result"]["isError"])
        run_text = run_resp["result"]["content"][0]["text"]
        self.assertIn("[s1] exit=0", run_text)
        self.assertIn("needle_xyz", run_text)

        # 6. tools/call -> index_file
        sample = self.tmp_dir / "notes.md"
        sample.write_text("# Heading One\nalpha line\n## Section Two\nomega_marker here\n", encoding="utf-8")
        self._send(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "index_file",
                    "arguments": {"path": str(sample)},
                },
            }
        )
        idx_resp = self._recv()
        self.assertFalse(idx_resp["result"]["isError"])
        idx_text = idx_resp["result"]["content"][0]["text"]
        self.assertIn("[s2]", idx_text)
        self.assertIn("L1: # Heading One", idx_text)
        self.assertIn("L3: ## Section Two", idx_text)

        # 7. tools/call -> search_output
        self._send(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "search_output",
                    "arguments": {"query": "omega_marker", "source_id": "s2"},
                },
            }
        )
        search_resp = self._recv()
        self.assertFalse(search_resp["result"]["isError"])
        self.assertIn("L4: omega_marker here", search_resp["result"]["content"][0]["text"])

        # 8. tools/call -> read_slice
        self._send(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "read_slice",
                    "arguments": {"source_id": "s2", "start_line": 2, "end_line": 3},
                },
            }
        )
        slice_resp = self._recv()
        self.assertFalse(slice_resp["result"]["isError"])
        slice_text = slice_resp["result"]["content"][0]["text"]
        self.assertIn("L2: alpha line", slice_text)
        self.assertIn("L3: ## Section Two", slice_text)
        self.assertNotIn("L4:", slice_text)

        # 9. error tool call (unknown source_id -> isError=True)
        self._send(
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {
                    "name": "read_slice",
                    "arguments": {"source_id": "s999", "start_line": 1},
                },
            }
        )
        err_tool_resp = self._recv()
        self.assertTrue(err_tool_resp["result"]["isError"])
        self.assertIn("Unknown source_id", err_tool_resp["result"]["content"][0]["text"])

        # 10. invalid JSON recovery -> -32700 and server stays alive
        self._send("{not valid json")
        parse_err = self._recv()
        self.assertEqual(parse_err["error"]["code"], -32700)

        # 11. unknown method -> -32601
        self._send({"jsonrpc": "2.0", "id": 9, "method": "nonexistent/method"})
        method_err = self._recv()
        self.assertEqual(method_err["id"], 9)
        self.assertEqual(method_err["error"]["code"], -32601)

        # 12. confirm server still answers ping cleanly
        self._send({"jsonrpc": "2.0", "id": 10, "method": "ping"})
        final_ping = self._recv()
        self.assertEqual(final_ping["id"], 10)
        self.assertEqual(final_ping["result"], {})


if __name__ == "__main__":
    unittest.main()
