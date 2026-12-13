"""Unit tests for ctx_shelf.store (SQLite WAL + FTS5 shelf)."""

from __future__ import annotations

import contextlib
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from ctx_shelf.store import ShelfStore, chunk_lines


class TestShelfStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "shelf.db"
        self.store = ShelfStore(db_path=self.db_path, ttl_hours=24.0, max_sources=200)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_sequential_ids_and_wal_mode(self) -> None:
        m1 = self.store.put_source("alpha\nbeta\n", label="first")
        m2 = self.store.put_source("gamma\ndelta\n", label="second")
        self.assertEqual(m1["source_id"], "s1")
        self.assertEqual(m2["source_id"], "s2")
        self.assertEqual(m1["line_count"], 2)

        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")

    def test_chunking_exact_line_boundaries(self) -> None:
        lines = [f"line {i}: " + ("x" * 80) for i in range(1, 131)]
        chunks = chunk_lines(lines, max_lines=50, max_bytes=3000)
        self.assertGreater(len(chunks), 2)
        self.assertEqual(chunks[0][0], 1)
        self.assertEqual(chunks[-1][1], 130)
        for prev, curr in zip(chunks, chunks[1:]):
            self.assertEqual(prev[1] + 1, curr[0])

    def test_fts5_bm25_ranking_and_scope(self) -> None:
        self.store.put_source(
            "info: startup complete\ninfo: listening on port 8080\n",
            label="server-ok",
        )
        s2 = self.store.put_source(
            "step 1\nstep 2\nCRITICAL: database deadlock deadlock deadlock detected\nstep 4\n",
            label="db-log",
        )
        res = self.store.search("deadlock", limit=5, context_lines=1)
        self.assertGreaterEqual(res["total_hits"], 1)
        self.assertEqual(res["hits"][0]["source_id"], s2["source_id"])
        self.assertEqual(res["hits"][0]["line"], 3)
        self.assertIn("L2: step 2", res["text"])
        self.assertIn("> L3: CRITICAL: database deadlock", res["text"])
        self.assertIn("L4: step 4", res["text"])

        scoped_none = self.store.search("deadlock", source_id="s1")
        self.assertEqual(scoped_none["total_hits"], 0)

    def test_punctuation_paths_flags_and_substring_fallback(self) -> None:
        content = "\n".join(
            [
                "Running godot --headless --strict-types",
                "ERROR: res://features/combat/hit_resolver.gd:42 parse failure",
                "Pointer operator foo->bar::baz() returned -1",
                "Pure symbol marker ===>>><<<===",
            ]
        )
        s = self.store.put_source(content, label="build")

        for query, expected_line in [
            ("--strict-types", 1),
            ("features/combat/hit_resolver.gd:42", 2),
            ("ERROR:", 2),
            ("foo->bar::baz()", 3),
            ("===>>><<<===", 4),
        ]:
            res = self.store.search(query, source_id=s["source_id"])
            self.assertGreaterEqual(res["total_hits"], 1, f"Query failed: {query}")
            self.assertEqual(res["hits"][0]["line"], expected_line, f"Wrong line for {query}")

    def test_turkish_and_unicode_search(self) -> None:
        content = "\n".join(
            [
                "Bağlantı başlatıldı: İstanbul düğümü",
                "Uyarı: Türkçe karakterler şğiöüç test ediliyor",
                "Sonuç: Görev başarıyla tamamlandı",
            ]
        )
        s = self.store.put_source(content, label="tr-log")

        res1 = self.store.search("şğiöüç", source_id=s["source_id"])
        self.assertEqual(res1["total_hits"], 1)
        self.assertEqual(res1["hits"][0]["line"], 2)

        res2 = self.store.search("başarıyla", source_id=s["source_id"])
        self.assertEqual(res2["total_hits"], 1)
        self.assertEqual(res2["hits"][0]["line"], 3)

    def test_index_file_outline_binary_and_size_limit(self) -> None:
        md_file = self.tmp_dir / "sample.py"
        md_file.write_text(
            "# Module overview\n"
            "class Worker:\n"
            "    def run(self):\n"
            "        return 42\n"
            "\n"
            "def helper_fn(x):\n"
            "    return x + 1\n",
            encoding="utf-8",
        )
        indexed = self.store.index_file(md_file)
        self.assertEqual(indexed["source_id"], "s1")
        self.assertEqual(indexed["line_count"], 7)
        self.assertTrue(any("class Worker" in item for item in indexed["outline"]))
        self.assertTrue(any("def run" in item for item in indexed["outline"]))
        self.assertTrue(any("def helper_fn" in item for item in indexed["outline"]))

        # Binary rejection
        bin_file = self.tmp_dir / "blob.bin"
        bin_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
        with self.assertRaises(ValueError):
            self.store.index_file(bin_file)

        # Size limit enforcement
        big_file = self.tmp_dir / "big.txt"
        big_file.write_text("a" * 2048, encoding="utf-8")
        with self.assertRaises(ValueError):
            self.store.index_file(big_file, max_file_mb=0.001)

        # Missing file
        with self.assertRaises(FileNotFoundError):
            self.store.index_file(self.tmp_dir / "does-not-exist.txt")

    def test_read_slice_bounds_and_truncation(self) -> None:
        lines = [f"row-{i:03d}-" + ("z" * 40) for i in range(1, 51)]
        s = self.store.put_source("\n".join(lines), label="rows")

        # Clamping out-of-range start/end
        sl = self.store.read_slice(s["source_id"], start_line=0, end_line=3)
        self.assertEqual(sl["start_line"], 1)
        self.assertEqual(sl["end_line"], 3)
        self.assertFalse(sl["truncated"])
        self.assertIn("L1: row-001", sl["text"])
        self.assertIn("L3: row-003", sl["text"])
        self.assertNotIn("L4: row-004", sl["text"])

        # Truncation on max_chars
        sl_trunc = self.store.read_slice(s["source_id"], start_line=1, end_line=50, max_chars=300)
        self.assertTrue(sl_trunc["truncated"])
        self.assertLess(sl_trunc["actual_end_line"], 50)
        self.assertIn("truncated at L", sl_trunc["text"])

        # Unknown source
        with self.assertRaises(KeyError):
            self.store.read_slice("s999", start_line=1)

    def test_ttl_expiration_and_fts_integrity(self) -> None:
        now = time.time()
        old = self.store.put_source("ancient error log", label="old", created_at=now - 7200)
        fresh = self.store.put_source("fresh status log", label="fresh", created_at=now)

        deleted = self.store.purge_expired(ttl_hours=1.0, now=now)
        self.assertEqual(deleted, 1)
        self.assertIsNone(self.store.get_source(old["source_id"]))
        self.assertIsNotNone(self.store.get_source(fresh["source_id"]))

        # Old content must not remain searchable in FTS5
        res_old = self.store.search("ancient")
        self.assertEqual(res_old["total_hits"], 0)

        # SQLite FTS5 internal integrity check must pass cleanly after deletes
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES ('integrity-check')")

    def test_max_sources_cap(self) -> None:
        capped_db = self.tmp_dir / "capped.db"
        with ShelfStore(db_path=capped_db, ttl_hours=24.0, max_sources=3) as store:
            ids = [store.put_source(f"payload {i}", label=f"item-{i}")["source_id"] for i in range(5)]
            self.assertIsNone(store.get_source(ids[0]))
            self.assertIsNone(store.get_source(ids[1]))
            self.assertIsNotNone(store.get_source(ids[2]))
            self.assertIsNotNone(store.get_source(ids[3]))
            self.assertIsNotNone(store.get_source(ids[4]))


if __name__ == "__main__":
    unittest.main()
