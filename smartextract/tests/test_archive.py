import io
import itertools
import stat
import struct
import unittest
import zipfile
from dataclasses import replace
from unittest.mock import patch

from smartextract import archive, plan


def zip_bytes(entries, *, compression=zipfile.ZIP_STORED, unseekable=False):
    class Stream(io.BytesIO):
        def seek(self, *args):
            if unseekable:
                raise OSError("not seekable")
            return super().seek(*args)

    buffer = Stream()
    with zipfile.ZipFile(buffer, "w", compression=compression) as output:
        for name, data in entries:
            output.writestr(name, data)
    return buffer.getvalue()


class ArchiveTests(unittest.TestCase):
    def test_stored_and_deflated_with_independent_entries(self):
        content = b"01234567" * (512 * 1024)
        for method, descriptor in itertools.product((0, 8), (False, True)):
            with self.subTest(method=method, descriptor=descriptor):
                source = io.BytesIO(zip_bytes([("dir/", b""), ("dir/large.bin", content), ("zero", b"")],
                                               compression=method, unseekable=descriptor))
                metadata = archive.inspect(source)
                self.assertEqual([entry.name for entry in metadata.entries], ["dir", "dir/large.bin", "zero"])
                result = io.BytesIO()
                archive.extract_entry(source, metadata.entries[1], result, lambda _: None)
                self.assertEqual(result.getvalue(), content)

    def test_zip64_end_record_and_local_sizes(self):
        with patch.object(zipfile, "ZIP64_LIMIT", 1024):
            content = b"Z" * 4096
            source = io.BytesIO(zip_bytes([("zip64.bin", content)], unseekable=True))
        self.assertIn(b"PK\x06\x06", source.getvalue())
        entry = archive.inspect(source).entries[0]
        self.assertEqual(entry.size, len(content))
        output = io.BytesIO()
        archive.extract_entry(source, entry, output, lambda _: None)
        self.assertEqual(output.getvalue(), content)

    def test_windows_paths_and_collisions(self):
        invalid = ([(name, b"x")] for name in ("../escape", "/absolute", "C:/drive", "CON.txt",
                                             "file:stream", "dir./file", "x/../y", "COM¹.log", ".flowdrop-work-1/x"))
        for entries in itertools.chain(invalid, ([('A', b'x'), ('a', b'y')], [('a', b''), ('a/b', b'')])):
            with self.subTest(entries=entries), self.assertRaises(archive.ExtractError):
                archive.inspect(io.BytesIO(zip_bytes(entries)))
        # zipfile normalizes backslashes when writing on Windows. Inject the raw name in both headers.
        raw = zip_bytes([("dir/file", b"x")]).replace(b"dir/file", b"dir\\file")
        with self.assertRaises(archive.ExtractError):
            archive.inspect(io.BytesIO(raw))
        deep = "/".join(["dir"] * 129)
        with self.assertRaisesRegex(archive.ExtractError, "directory depth"):
            archive.inspect(io.BytesIO(zip_bytes([(deep, b"x")])))

    def test_symlink_and_unsupported_methods(self):
        link = zipfile.ZipInfo("a")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        with self.assertRaises(archive.ExtractError):
            archive.inspect(io.BytesIO(zip_bytes([(link, b"outside")])))
        with self.assertRaises(archive.ExtractError):
            archive.inspect(io.BytesIO(zip_bytes([("b", b"data")], compression=zipfile.ZIP_BZIP2)))

    def test_rejects_overlaps_and_bad_central_directory(self):
        source = bytearray(zip_bytes([("x", b"one"), ("y", b"two")]))
        first = source.index(b"PK\x01\x02")
        second = source.index(b"PK\x01\x02", first + 4)
        struct.pack_into("<I", source, second + 42, 0)
        with self.assertRaisesRegex(archive.ExtractError, "overlapping"):
            archive.inspect(io.BytesIO(source))
        with self.assertRaises(archive.ExtractError):
            archive.inspect(io.BytesIO(source[:-10]))

    def test_crc_and_declared_size_validation(self):
        source = bytearray(zip_bytes([("a", b"payload")]))
        entry = archive.inspect(io.BytesIO(source)).entries[0]
        source[entry.data_offset] ^= 1
        with self.assertRaisesRegex(archive.ExtractError, "CRC"):
            archive.extract_entry(io.BytesIO(source), entry, io.BytesIO(), lambda _: None)
        compressed = io.BytesIO(zip_bytes([("a", b"x" * (2 * archive.BLOCK))], compression=8))
        entry = replace(archive.inspect(compressed).entries[0], size=40)
        with self.assertRaisesRegex(archive.ExtractError, "Expanded size"):
            archive.extract_entry(compressed, entry, io.BytesIO(), lambda _: None)

    def test_storage_plan_single_large_entry_and_multiple_entries(self):
        gib = 1024 ** 3
        available = 100 * gib
        for sizes, fits in (([200 * gib], False), ([50 * gib] * 4, True)):
            entries = tuple(archive.Entry(index, (str(index),), False, index * sizes[0] + 30, size, size, 0, 0)
                            for index, size in enumerate(sizes))
            metadata = archive.Archive(entries, 200 * gib + 100, "unused")
            with patch("smartextract.windows.allocated_bytes", side_effect=lambda _, start, end: end - start):
                outcome = plan.storage_plan(metadata, None, available, 4096, progressive=True)
            self.assertEqual(outcome.fits, fits)

    def test_order_minimizes_required_space(self):
        steps = [plan.Step(index, name, needed, released, 0, 0)
                 for index, (name, needed, released) in enumerate((("a", 5, 6), ("b", 2, 8), ("c", 7, 1), ("d", 9, 4)))]

        def peak(sequence):
            used = highest = 0
            for step in sequence:
                highest = max(highest, used + step.output_bytes)
                used += step.output_bytes - step.reclaim_bytes
            return highest

        self.assertEqual(peak(plan.ordered_steps(steps)), min(map(peak, itertools.permutations(steps))))
