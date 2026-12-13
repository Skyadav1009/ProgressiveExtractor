import os
import shutil
import struct
import tempfile
import unittest
from pathlib import Path

from smartextract import engine, windows
from smartextract.archive import ExtractError, Interrupted


FIXTURES = Path(__file__).with_name("fixtures")
SOLID_TEXT = b"".join(f"{index:03d}\n".encode() for index in range(512))


@unittest.skipUnless(os.name == "nt", "Windows x64 UnRAR integration")
class RarTests(unittest.TestCase):
    def setUp(self):
        temp = Path(tempfile.gettempdir()).resolve()
        fixture = tempfile.TemporaryDirectory(prefix="flowdrop-rar-test-", dir=temp)
        self.root = Path(fixture.name).resolve()
        self.assertEqual(self.root.parent, temp)
        self.assertTrue(self.root.name.startswith("flowdrop-rar-test-"))
        self.addCleanup(fixture.cleanup)
        if windows.volume(self.root).filesystem != "NTFS":
            self.skipTest("The temporary drive is not NTFS.")
        self.output = self.root / "out"
        self.output.mkdir()
        self.jobs = self.root / "jobs"

    def copy(self, name):
        path = self.root / name
        shutil.copyfile(FIXTURES / name, path)
        return path

    def test_rar3_rar5_solid_and_blake2_verified_without_modifying_source(self):
        for name in ("rar3-solid.rar", "rar5-solid.rar", "rar5-blake.rar"):
            with self.subTest(name=name):
                source = self.copy(name)
                output = self.output / source.stem
                output.mkdir()
                original = source.read_bytes()
                report = engine.analyze(source, output)
                self.assertEqual(report.file_count, 2)
                self.assertEqual(report.extracted_bytes, 4096)
                self.assertEqual(report.estimated_reclaimed_bytes, 0)
                job, _ = engine.new_job(source, output, registry=self.jobs, reviewed_metadata=report.metadata_sha256)
                result = engine.run(job)
                self.assertEqual((result.completed, result.reclaimed), (2, 0))
                for member in ("stest1.txt", "stest2.txt"):
                    self.assertEqual((output / member).read_bytes(), SOLID_TEXT)
                self.assertEqual(source.read_bytes(), original)

    def test_rar_nested_unicode_entries_and_directories(self):
        source = self.copy("rar5-subdirs.rar")
        job, _ = engine.new_job(source, self.output, registry=self.jobs)
        engine.run(job)
        self.assertEqual((self.output / "sub" / "dir2" / "file2.txt").read_bytes(), b"file2\n")
        self.assertEqual((self.output / "sub" / "with space" / "long fn.txt").read_bytes(), b"long fn\n")
        unicode_directory = self.output / "sub" / "\u00fc\u0235\u0129\u00f6\u1e0b\u00e8"
        self.assertTrue((unicode_directory / "file.txt").is_file())
        self.assertTrue((self.output / "sub" / "empty").is_dir())

    def test_resume_replays_previous_solid_members(self):
        source = self.copy("rar5-solid.rar")
        job, _ = engine.new_job(source, self.output, registry=self.jobs)
        control = engine.Control()

        def cancel(state):
            if state.completed == 1:
                control.cancel()

        with self.assertRaises(Interrupted):
            engine.run(job, control=control, progress=cancel)
        first = self.output / "stest1.txt"
        before = first.stat().st_ino
        self.assertFalse((self.output / "stest2.txt").exists())
        self.assertEqual(engine.run(job).completed, 2)
        self.assertEqual(first.stat().st_ino, before)
        self.assertEqual((self.output / "stest2.txt").read_bytes(), SOLID_TEXT)

    def test_progressive_rar_is_refused_by_signature(self):
        source = self.root / "archive.zip"
        shutil.copyfile(FIXTURES / "rar5-solid.rar", source)
        original = source.read_bytes()
        with self.assertRaisesRegex(ExtractError, "RAR archives use safe extraction"):
            engine.new_job(source, self.output, progressive=True, confirmed=True, registry=self.jobs)
        self.assertEqual(source.read_bytes(), original)
        self.assertFalse(self.jobs.exists())

    def test_encrypted_rar_and_linked_entries_are_refused(self):
        cases = (("rar5-hpsw.rar", "Encrypted"), ("rar3-symlink-unix.rar", "Links"), ("rar5-dups.rar", "Links"))
        for name, reason in cases:
            with self.subTest(name=name), self.assertRaisesRegex(ExtractError, reason):
                engine.new_job(self.copy(name), self.output, registry=self.jobs)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_corrupted_compressed_rar_does_not_finalize_output(self):
        source = self.copy("rar3-solid.rar")
        corrupt = bytearray(source.read_bytes())
        # The signature and main header precede the first RAR3 file header.
        record = 7 + struct.unpack_from("<H", corrupt, 12)[0]
        self.assertEqual(corrupt[record + 2], 0x74)
        begin = record + struct.unpack_from("<H", corrupt, record + 5)[0]
        corrupt[begin + 10] ^= 0xFF
        source.write_bytes(corrupt)
        job, _ = engine.new_job(source, self.output, registry=self.jobs)
        with self.assertRaises(ExtractError):
            engine.run(job)
        self.assertFalse((self.output / "stest1.txt").exists())
        self.assertEqual(source.read_bytes(), corrupt)
