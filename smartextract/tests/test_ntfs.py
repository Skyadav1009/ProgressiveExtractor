import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from smartextract import archive, engine, windows
from smartextract.journal import Journal
from smartextract.tests.test_archive import zip_bytes


@unittest.skipUnless(os.name == "nt", "Windows NTFS integration")
class NtfsTests(unittest.TestCase):
    def setUp(self):
        temp = Path(tempfile.gettempdir()).resolve()
        directory = tempfile.TemporaryDirectory(prefix="flowdrop-ntfs-test-", dir=temp)
        self.root = Path(directory.name).resolve()
        self.assertEqual(self.root.parent, temp)
        self.assertTrue(self.root.name.startswith("flowdrop-ntfs-test-"))
        self.addCleanup(directory.cleanup)
        if windows.volume(self.root).filesystem != "NTFS":
            self.skipTest("The temporary drive is not NTFS.")
        self.source = self.root / "source.zip"
        self.output = self.root / "out"
        self.output.mkdir()
        self.jobs = self.root / "jobs"
        self.content = bytes(range(256)) * 8192
        self.source.write_bytes(zip_bytes([("folder/a.bin", self.content), ("b.bin", self.content)]))

    def job(self, progressive=True):
        return engine.new_job(self.source, self.output, progressive=progressive,
                              confirmed=progressive, registry=self.jobs)[0]

    def assert_output(self):
        self.assertEqual((self.output / "folder/a.bin").read_bytes(), self.content)
        self.assertEqual((self.output / "b.bin").read_bytes(), self.content)

    def test_actual_reclamation_and_explicit_archive_deletion(self):
        before = windows.allocated_file_size(self.source)
        length = self.source.stat().st_size
        path = self.job()
        with self.assertRaisesRegex(archive.ExtractError, "Confirm"):
            engine.run(path)
        result = engine.run(path, confirmed=True)
        self.assert_output()
        self.assertEqual(self.source.stat().st_size, length)
        self.assertGreater(result.reclaimed, 0)
        self.assertLess(windows.allocated_file_size(self.source), before)
        self.assertEqual(engine.run(path, confirmed=True).reclaimed, result.reclaimed)
        with self.assertRaisesRegex(archive.ExtractError, "confirmation"):
            engine.delete_consumed(path)
        self.assertTrue(self.source.exists())
        engine.delete_consumed(path, confirmed=True)
        self.assertFalse(self.source.exists())
        self.assert_output()

    def test_safe_mode_and_existing_output(self):
        original = self.source.read_bytes()
        path = self.job(progressive=False)
        self.assertEqual(engine.run(path).reclaimed, 0)
        self.assert_output()
        self.assertEqual(self.source.read_bytes(), original)
        with self.assertRaisesRegex(archive.ExtractError, "already exists"):
            self.job()

    def test_changed_archive_requires_a_new_dry_run(self):
        report = engine.analyze(self.source, self.output, progressive=True)
        original = zip_bytes([("other.bin", self.content)])
        self.source.write_bytes(original)
        with self.assertRaisesRegex(archive.ExtractError, "changed after the dry-run"):
            engine.new_job(self.source, self.output, progressive=True, confirmed=True,
                           registry=self.jobs, reviewed_metadata=report.metadata_sha256)
        self.assertFalse(self.jobs.exists())
        self.assertEqual(self.source.read_bytes(), original)

    def test_insufficient_space_and_unsupported_volume_leave_source_intact(self):
        original = self.source.read_bytes()
        real_volume = windows.volume(self.root)
        with patch.object(windows, "volume", return_value=replace(real_volume, filesystem="exFAT")):
            with self.assertRaisesRegex(archive.ExtractError, "NTFS"):
                engine.analyze(self.source, self.output, progressive=True)
        disk = shutil.disk_usage(self.output)
        with patch.object(engine.shutil, "disk_usage", return_value=disk._replace(free=1024)):
            self.assertFalse(engine.analyze(self.source, self.output, progressive=True).fits)
            with self.assertRaisesRegex(archive.ExtractError, "needs"):
                self.job()
        self.assertEqual(original, self.source.read_bytes())
        self.assertFalse(self.jobs.exists())

    def test_crc_error_leaves_bad_entry_and_unread_entries_intact(self):
        original = bytearray(self.source.read_bytes())
        with self.source.open("rb") as opened:
            entry = archive.inspect(opened).entries[0]
        original[entry.data_offset + 17] ^= 0xFF
        self.source.write_bytes(original)
        path = self.job()
        with self.assertRaisesRegex(archive.ExtractError, "CRC"), patch.object(windows, "reclaim") as reclaim:
            engine.run(path, confirmed=True)
        reclaim.assert_not_called()
        self.assertEqual(self.source.read_bytes(), original)
        self.assertFalse((self.output / "folder/a.bin").exists())

    def test_cancel_preserves_stage_then_resumes(self):
        original = self.source.read_bytes()
        path = self.job()
        control = engine.Control()

        def cancel(state):
            if state.state == "Verifying":
                control.cancel()

        with self.assertRaises(archive.Interrupted):
            engine.run(path, confirmed=True, control=control, progress=cancel)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertTrue(list(self.output.glob(".flowdrop-work-*/*.part")))
        engine.run(path, confirmed=True)
        self.assert_output()

    def test_crash_after_move_resumes_without_reextracting_prepared_file(self):
        path = self.job()
        self.crash(path, "after_move")
        with Journal(path) as journal:
            self.assertEqual(journal.entry(0)["phase"], "prepared")
        result = engine.run(path, confirmed=True)
        self.assert_output()
        self.assertEqual(result.completed, 2)

    def test_crash_while_writing_preserves_partial_output_and_intact_zip(self):
        original = self.source.read_bytes()
        path = self.job()
        self.crash(path, "partial_output")
        with Journal(path) as journal:
            self.assertEqual(journal.entry(0)["phase"], "pending")
        temporary = list(self.output.glob(".flowdrop-work-*/*.part"))
        self.assertEqual([file.stat().st_size for file in temporary], [1024])
        self.assertEqual(self.source.read_bytes(), original)
        engine.run(path, confirmed=True)
        self.assert_output()

    def test_crash_during_reclamation_reconciles_the_actual_hole(self):
        path = self.job()
        before = windows.allocated_file_size(self.source)
        self.crash(path, "after_reclaim")
        self.assertLess(windows.allocated_file_size(self.source), before)
        with Journal(path) as journal:
            self.assertEqual(journal.entry(0)["phase"], "reclaiming")
        result = engine.run(path, confirmed=True)
        self.assert_output()
        self.assertGreater(result.reclaimed, 0)

    def test_recovery_rejects_a_changed_output_before_reclamation(self):
        path = self.job()
        logical = self.source.read_bytes()
        self.crash(path, "before_reclaim")
        with (self.output / "folder/a.bin").open("r+b") as output:
            output.write(b"changed")
        with patch.object(windows, "reclaim") as reclaim, self.assertRaisesRegex(archive.ExtractError, "checksum"):
            engine.run(path, confirmed=True)
        reclaim.assert_not_called()
        self.assertEqual(self.source.read_bytes(), logical)

    def test_source_lock_blocks_another_writer(self):
        with windows.file(self.source, writable=True):
            with self.assertRaises(OSError), windows.file(self.source, writable=True):
                self.fail("Another process could acquire write access during extraction.")

    def test_destination_reparse_point_is_rejected(self):
        outside = self.root / "outside"
        outside.mkdir()
        try:
            (self.output / "folder").symlink_to(outside, target_is_directory=True)
        except OSError as error:
            if error.winerror != 1314:
                raise
            subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                            "New-Item -ItemType Junction -Path $env:FLOWDROP_TEST_JUNCTION "
                            "-Target $env:FLOWDROP_TEST_TARGET | Out-Null"],
                           env={**os.environ, "FLOWDROP_TEST_JUNCTION": str(self.output / "folder"),
                                "FLOWDROP_TEST_TARGET": str(outside)}, check=True, timeout=15)
        with self.assertRaisesRegex(archive.ExtractError, "unsafe"):
            self.job()
        self.assertEqual(list(outside.iterdir()), [])

    def crash(self, path, point):
        result = subprocess.run([sys.executable, "-c", """
import os
import sys
from smartextract import engine, windows

point = sys.argv[2]
if point == 'partial_output':
    def write_and_exit(source, entry, destination, checkpoint):
        source.seek(entry.data_offset)
        destination.write(source.read(1024))
        os.fsync(destination.fileno())
        os._exit(73)
    engine.extract_entry = write_and_exit
else:
    name = 'finalize' if point == 'after_move' else 'reclaim'
    original = getattr(windows, name)
    def crash(*args):
        if point != 'before_reclaim':
            original(*args)
        os._exit(73)
    setattr(windows, name, crash)
engine.run(sys.argv[1], confirmed=True)
""", str(path), point], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 73, result.stderr)
