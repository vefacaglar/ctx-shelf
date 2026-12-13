"""Unit tests for ctx_shelf.runner (command capture, ANSI strip, summaries, timeout kill)."""

from __future__ import annotations

import shlex
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from ctx_shelf.runner import run_captured, strip_ansi
from ctx_shelf.store import ShelfStore


class TestRunner(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.store = ShelfStore(db_path=self.tmp_dir / "runner.db", ttl_hours=24.0)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_exit_zero_and_nonzero_with_ansi_stripping(self) -> None:
        py = shlex.quote(sys.executable)
        cmd_ok = f"{py} -c \"print('\\x1b[32mOK\\x1b[0m: build green')\""
        res_ok = run_captured(self.store, cmd_ok)
        self.assertEqual(res_ok["exit_code"], 0)
        self.assertFalse(res_ok["timed_out"])
        self.assertIn("[s1] exit=0", res_ok["summary"])
        self.assertIn("OK: build green", res_ok["summary"])
        self.assertNotIn("\x1b[", res_ok["summary"])

        cmd_fail = f"{py} -c \"import sys; print('boom error', file=sys.stderr); sys.exit(7)\""
        res_fail = run_captured(self.store, cmd_fail)
        self.assertEqual(res_fail["exit_code"], 7)
        self.assertIn("[s2] exit=7", res_fail["summary"])
        self.assertIn("boom error", res_fail["summary"])

    def test_large_output_extracts_errors_head_tail_and_caps_summary(self) -> None:
        py = shlex.quote(sys.executable)
        script = (
            "for i in range(1, 201):\n"
            "    if i == 77:\n"
            "        print('ERROR: synthetic failure at step 77')\n"
            "    elif i == 142:\n"
            "        print('WARNING: deprecated hook detected')\n"
            "    else:\n"
            "        print(f'processing item {i:03d} ' + ('x' * 50))\n"
        )
        res = run_captured(self.store, f"{py} -c {shlex.quote(script)}", max_chars=1800)
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["line_count"], 200)
        self.assertLessEqual(len(res["summary"]), 1800)
        self.assertIn("L77: ERROR: synthetic failure at step 77", res["summary"])
        self.assertIn("L142: WARNING: deprecated hook detected", res["summary"])
        self.assertIn("Head (L1-L8):", res["summary"])
        self.assertIn("Tail (L189-L200):", res["summary"])
        self.assertIn("search_output", res["summary"])

        # Full output must still be retrievable via read_slice
        sl = self.store.read_slice(res["source_id"], start_line=77, end_line=77)
        self.assertIn("L77: ERROR: synthetic failure at step 77", sl["text"])

    def test_query_filters_output_immediately(self) -> None:
        py = shlex.quote(sys.executable)
        script = (
            "for i in range(1, 121):\n"
            "    if i == 63:\n"
            "        print('target_token_alpha found here')\n"
            "    else:\n"
            "        print(f'noise line {i} ' + ('y' * 40))\n"
        )
        res = run_captured(
            self.store,
            f"{py} -c {shlex.quote(script)}",
            query="target_token_alpha",
            max_chars=1500,
        )
        self.assertIn("L63: target_token_alpha found here", res["summary"])
        self.assertLessEqual(len(res["summary"]), 1500)

    def test_cwd_validation_and_execution(self) -> None:
        sub = self.tmp_dir / "work"
        sub.mkdir()
        py = shlex.quote(sys.executable)
        res = run_captured(self.store, f"{py} -c \"import os; print(os.getcwd())\"", cwd=str(sub))
        self.assertEqual(res["exit_code"], 0)
        self.assertIn(str(sub.resolve()), res["summary"])

        with self.assertRaises(ValueError):
            run_captured(self.store, "echo hi", cwd=str(self.tmp_dir / "missing_dir"))

    def test_timeout_kills_process_group_promptly(self) -> None:
        # Spawn a shell with a background child sleep that inherits stdout;
        # without process-group kill, communicate() would hang for 30s.
        cmd = "echo before_timeout; sleep 30 & wait"
        t0 = time.monotonic()
        res = run_captured(self.store, cmd, timeout_s=0.4)
        elapsed = time.monotonic() - t0

        self.assertTrue(res["timed_out"])
        self.assertEqual(res["exit_code"], -1)
        self.assertLess(elapsed, 4.0, f"Timeout cleanup took too long: {elapsed:.2f}s")
        self.assertIn("TIMED OUT", res["summary"])
        self.assertIn("before_timeout", res["summary"])
        # Ensure partial output was not duplicated across timeout communicate calls.
        stored = self.store.get_source(res["source_id"])
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored["content"].count("before_timeout"), 1)

    def test_strip_ansi_variants(self) -> None:
        sample = "\x1b[1;31mFAIL\x1b[0m \x1b]0;title\x07plain"
        self.assertEqual(strip_ansi(sample), "FAIL plain")


if __name__ == "__main__":
    unittest.main()
