"""Tests for fast_find. Run: python -m unittest -v"""
from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fast_find as ff


class FastFindTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "data"
        self.db = Path(tmp.name) / "file_index.db"
        self.write("Annual_Report.TXT", "nothing here", mtime=1_000)
        self.write("docs/report_final.log", "ok\nERROR: Disk Full\n", mtime=3_000)
        self.write("docs/reportXfinal.py", "print('disk full')", mtime=2_000)
        self.write("100%.txt", "percent", mtime=500)
        self.write("node_modules/report.js", "skip me")
        self.write(".git/report", "skip me")

    def write(self, rel: str, text: str, mtime: int = 100,
              encoding: str = "utf-8") -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding=encoding)
        os.utime(path, (mtime, mtime))
        return path

    def index(self) -> ff.IndexStats:
        return ff.build_index(self.db, [self.root])

    def names(self, *args: object, **kwargs: object) -> list[str]:
        return [Path(r.path).name for r in ff.search(self.db, *args, **kwargs)]

    def test_index_creation_and_skipped_folders(self) -> None:
        self.assertEqual(self.index().files, 4)
        with contextlib.closing(ff.connect(self.db)) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            row = conn.execute(
                "SELECT name, ext, size, mtime FROM files WHERE name LIKE 'annual%'"
            ).fetchone()
        self.assertEqual(row, ("annual_report.txt", ".txt", 12, 1000.0))

    def test_batches_larger_than_batch_size(self) -> None:
        with mock.patch.object(ff, "BATCH_SIZE", 2):
            self.assertEqual(self.index().files, 4)
        self.assertEqual(len(self.names("")), 4)

    def test_substring_search_is_case_insensitive_newest_first(self) -> None:
        self.index()
        self.assertEqual(
            self.names("REPORT"),
            ["report_final.log", "reportXfinal.py", "Annual_Report.TXT"])
        self.assertEqual(self.names("report", limit=1), ["report_final.log"])

    def test_like_wildcards_are_literal(self) -> None:
        self.index()
        self.assertEqual(self.names("report_final"), ["report_final.log"])
        self.assertEqual(self.names("%"), ["100%.txt"])

    def test_extension_filter(self) -> None:
        self.index()
        self.assertEqual(self.names("report", exts=["PY"]), ["reportXfinal.py"])
        self.assertEqual(self.names("report", exts=["*.log,.txt"]),
                         ["report_final.log", "Annual_Report.TXT"])

    def test_grep_content(self) -> None:
        self.index()
        results = ff.search(self.db, "report", grep="disk full")
        self.assertEqual([r.line_no for r in results], [2, 1])
        self.assertEqual(results[0].line, "ERROR: Disk Full")
        # The limit counts content matches, not filename candidates.
        self.assertEqual(self.names("", grep="percent", limit=1), ["100%.txt"])

    def test_grep_skips_binary_large_and_deleted_files(self) -> None:
        (self.root / "blob.bin").write_bytes(b"needle\0\x01")
        self.write("big.txt", "needle" * 100)
        gone = self.write("gone.txt", "needle")
        self.index()
        gone.unlink()
        self.assertEqual(self.names("", grep="needle", max_grep_bytes=100), [])

    def test_grep_reads_utf16_logs(self) -> None:
        self.write("ps.log", "needle in UTF-16", encoding="utf-16")
        self.index()
        self.assertEqual(self.names("", grep="NEEDLE"), ["ps.log"])

    def test_reindex_removes_stale_rows_only_under_that_root(self) -> None:
        sibling = self.root.parent / "data2"  # shares the string prefix
        sibling.mkdir()
        (sibling / "keep.txt").write_text("x")
        ff.build_index(self.db, [self.root, sibling])
        (self.root / "Annual_Report.TXT").unlink()
        self.index()
        self.assertEqual(self.names("annual"), [])
        self.assertEqual(self.names("keep"), ["keep.txt"])

    def test_overlapping_roots_are_not_double_counted(self) -> None:
        stats = ff.build_index(self.db, [self.root / "docs", self.root, self.root])
        self.assertEqual(stats.files, 4)

    def test_unreadable_directory_does_not_crash(self) -> None:
        real_scandir = os.scandir

        def fake_scandir(path: str):  # works even when run as administrator
            if path.endswith("docs"):
                raise PermissionError(path)
            return real_scandir(path)

        with mock.patch.object(ff.os, "scandir", fake_scandir):
            stats = self.index()
        self.assertEqual((stats.files, stats.skipped), (2, 1))

    def test_broken_and_looping_symlinks(self) -> None:
        try:
            os.symlink(self.root / "missing", self.root / "broken")
            os.symlink(self.root, self.root / "loop", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("creating symlinks needs Developer Mode on Windows")
        self.assertEqual(self.index().files, 4)

    def test_system_folders_skipped_only_at_drive_root(self) -> None:
        drive = os.path.abspath(os.sep)
        self.assertTrue(ff.should_skip_dir("Windows", drive))
        self.assertTrue(ff.should_skip_dir("$Recycle.Bin", drive))
        self.assertFalse(ff.should_skip_dir("Windows", str(self.root)))

    def test_cli_output_and_exit_codes(self) -> None:
        def run(*argv: str) -> tuple[int, str]:
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = ff.main([*argv, "--db", str(self.db)])
            return code, out.getvalue()

        self.assertEqual(run("find", "report")[0], 2)  # no index yet
        self.assertEqual(run("index", "--roots", str(self.root))[0], 0)
        code, output = run("find", "annual")
        self.assertEqual(code, 0)
        self.assertIn("12 B", output)
        self.assertRegex(output, r"1 result\(s\) in \d+\.\d ms")
        self.assertEqual(run("find", "zzz")[0], 1)


if __name__ == "__main__":
    unittest.main()
