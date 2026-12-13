"""Inspect ZIP metadata and stream independently verifiable entries."""

import hashlib
import re
import stat
import struct
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass


BLOCK = 1024 * 1024
MAX_DIRECTORY_BYTES = 64 * BLOCK
MAX_ENTRIES = 100_000
MAX_PATH_DEPTH = 128
U32_MAX = 0xFFFFFFFF
EOCD = struct.Struct("<4s4H2LH")
ZIP64_END = struct.Struct("<4sQ2H2L4Q")
ZIP64_LOCATOR = struct.Struct("<4sLQL")
LOCAL = struct.Struct("<4s5H3L2H")
RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|CLOCK\$|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])", re.I)
INVALID = re.compile(r'[<>:"\\|?*\x00-\x1f]')


class ExtractError(Exception):
    """An archive, destination, or recovery check failed."""


class Interrupted(ExtractError):
    """Work stopped at a recoverable boundary."""


@dataclass(frozen=True)
class Entry:
    index: int
    parts: tuple[str, ...]
    is_dir: bool
    data_offset: int
    compressed_size: int
    size: int
    method: int
    crc: int

    @property
    def name(self):
        return "/".join(self.parts)


@dataclass(frozen=True)
class Archive:
    entries: tuple[Entry, ...]
    logical_size: int
    metadata_sha256: str
    kind: str = "zip"


def read_at(source, offset, length):
    if offset < 0 or length < 0:
        raise ExtractError("Invalid ZIP range.")
    source.seek(offset)
    value = source.read(length)
    if len(value) != length:
        raise ExtractError("Unexpected end of ZIP archive.")
    return value


def directory_range(source, size):
    start = max(0, size - (65535 + EOCD.size))
    tail = read_at(source, start, size - start)
    position = tail.rfind(b"PK\x05\x06")
    if position < 0 or position + EOCD.size > len(tail):
        raise ExtractError("ZIP end record is missing.")
    _, disk, directory_disk, local_count, count, length, offset, comment = EOCD.unpack_from(tail, position)
    end = position + start
    if position + EOCD.size + comment != len(tail) or disk or directory_disk or local_count != count:
        raise ExtractError("ZIP end record is invalid or the archive spans multiple disks.")
    boundary = end
    if end >= ZIP64_LOCATOR.size:
        locator = read_at(source, end - ZIP64_LOCATOR.size, ZIP64_LOCATOR.size)
        signature, first_disk, record, disks = ZIP64_LOCATOR.unpack(locator)
        if signature == b"PK\x06\x07":
            if first_disk or disks != 1 or record + ZIP64_END.size != end - ZIP64_LOCATOR.size:
                raise ExtractError("Unsupported ZIP64 end record layout.")
            sig, record_length, _, _, disk, directory_disk, local_count, count64, length64, offset64 = (
                ZIP64_END.unpack(read_at(source, record, ZIP64_END.size))
            )
            if sig != b"PK\x06\x06" or record_length != 44 or disk or directory_disk or local_count != count64:
                raise ExtractError("Invalid ZIP64 end record.")
            if any(value not in (actual, sentinel) for value, actual, sentinel in (
                (count, count64, 0xFFFF), (length, length64, U32_MAX), (offset, offset64, U32_MAX),
            )):
                raise ExtractError("ZIP and ZIP64 directory records disagree.")
            count, length, offset, boundary = count64, length64, offset64, record
    if offset + length != boundary or count > MAX_ENTRIES or length > MAX_DIRECTORY_BYTES:
        raise ExtractError("Unsupported central directory layout or size.")
    return offset, count


def path_parts(name, is_dir):
    parts = (name[:-1] if is_dir else name).split("/")
    if len(parts) > MAX_PATH_DEPTH:
        raise ExtractError("ZIP entry exceeds the supported Windows directory depth.")
    for part in parts:
        stem = part.split(".", 1)[0].rstrip(" ")
        if (not part or part in (".", "..") or part.endswith((" ", ".")) or INVALID.search(part)
                or RESERVED.fullmatch(stem) or len(part.encode("utf-16-le")) > 510
                or part.casefold().startswith(".flowdrop-work-")):
            raise ExtractError(f"Unsafe Windows entry path: {name!r}")
    return tuple(parts)


def register_path(tree, parts, is_dir):
    branch = tree
    for index, part in enumerate(parts):
        key = unicodedata.normalize("NFC", part).casefold()
        original, explicit, children = branch.setdefault(key, (part, None, {}))
        if original != part:
            raise ExtractError(f"Case or Unicode alias in output path: {'/'.join(parts)!r}")
        if index == len(parts) - 1:
            if explicit is not None or (children and not is_dir):
                raise ExtractError(f"Duplicate or conflicting Windows output path: {'/'.join(parts)!r}")
            branch[key] = (original, is_dir, children)
        elif explicit is False:
            raise ExtractError(f"An output file also appears as a parent folder: {'/'.join(parts)!r}")
        branch = children


def local_sizes(extra, size, compressed):
    zip64 = size == U32_MAX or compressed == U32_MAX
    if not zip64:
        return size, compressed, False
    position = 0
    while position + 4 <= len(extra):
        kind, length = struct.unpack_from("<HH", extra, position)
        position += 4
        end = position + length
        if end > len(extra):
            break
        if kind == 1:
            required = 8 * (int(size == U32_MAX) + int(compressed == U32_MAX))
            if length < required:
                break
            if size == U32_MAX:
                size = struct.unpack_from("<Q", extra, position)[0]
                position += 8
            if compressed == U32_MAX:
                compressed = struct.unpack_from("<Q", extra, position)[0]
            return size, compressed, True
        position = end
    raise ExtractError("Missing or invalid local ZIP64 size fields.")


def descriptor(source, offset, boundary, info, zip64):
    data = read_at(source, offset, min(24, boundary - offset))
    sizes = ("<IQQ",) if zip64 else ("<III", "<IQQ")
    starts = (4, 0) if data.startswith(b"PK\x07\x08") else (0,)
    for begin in starts:
        for fmt in sizes:
            end = begin + struct.calcsize(fmt)
            if end <= len(data) and struct.unpack_from(fmt, data, begin) == (
                info.CRC, info.compress_size, info.file_size,
            ):
                return data[:end]
    raise ExtractError(f"Invalid data descriptor for {info.orig_filename!r}.")


def inspect(source):
    size = source.seek(0, 2)
    cd_start, expected_count = directory_range(source, size)
    fingerprint = hashlib.sha256(read_at(source, cd_start, size - cd_start))
    try:
        with zipfile.ZipFile(source) as archive:
            infos = sorted(archive.infolist(), key=lambda item: item.header_offset)
            if archive.start_dir != cd_start or len(infos) != expected_count:
                raise ExtractError("Central directory offsets or entry counts disagree.")
    except (zipfile.BadZipFile, ValueError, UnicodeError, struct.error, NotImplementedError) as error:
        raise ExtractError(f"Invalid ZIP directory: {error}") from error

    entries, paths = [], {}
    for index, info in enumerate(infos):
        offset = info.header_offset
        boundary = infos[index + 1].header_offset if index + 1 < len(infos) else cd_start
        mode = stat.S_IFMT(info.external_attr >> 16)
        is_dir = info.orig_filename.endswith("/")
        if (offset < 0 or (index == 0 and offset != 0) or offset + LOCAL.size > boundary
                or info.volume or info.flag_bits & ~0x080E or info.compress_type not in (0, 8)
                or info.external_attr & 0x400 or mode not in (0, stat.S_IFREG, stat.S_IFDIR)
                or (mode != 0 and is_dir != (mode == stat.S_IFDIR))
                or (is_dir and (info.file_size or info.CRC))
                or (info.compress_type == 0 and info.compress_size != info.file_size)):
            raise ExtractError(f"Unsupported or overlapping ZIP entry: {info.orig_filename!r}")
        parts = path_parts(info.orig_filename, is_dir)
        register_path(paths, parts, is_dir)

        header = read_at(source, offset, LOCAL.size)
        sig, _, flags, method, _, _, crc, compressed, output, name_bytes, extra_bytes = LOCAL.unpack(header)
        start = offset + LOCAL.size + name_bytes + extra_bytes
        end = start + info.compress_size
        if sig != b"PK\x03\x04" or flags != info.flag_bits or method != info.compress_type or end > boundary:
            raise ExtractError(f"Invalid local header or overlapping data for {info.orig_filename!r}.")
        variable = read_at(source, offset + LOCAL.size, name_bytes + extra_bytes)
        try:
            name = variable[:name_bytes].decode("utf-8" if flags & 0x800 else "cp437")
        except UnicodeError as error:
            raise ExtractError("Invalid local filename encoding.") from error
        output, compressed, zip64 = local_sizes(variable[name_bytes:], output, compressed)
        actual = (crc, compressed, output)
        expected = (info.CRC, info.compress_size, info.file_size)
        if name != info.orig_filename or (flags & 8 and any(a not in (0, b) for a, b in zip(actual, expected))) or (
            not flags & 8 and actual != expected
        ):
            raise ExtractError(f"Local and central metadata disagree for {info.orig_filename!r}.")
        fingerprint.update(header + variable)
        if flags & 8:
            fingerprint.update(descriptor(source, end, boundary, info, zip64))
        entries.append(Entry(index, parts, is_dir, start, info.compress_size, info.file_size, method, info.CRC))

    return Archive(tuple(entries), size, fingerprint.hexdigest())


def extract_entry(source, entry, destination, checkpoint):
    """Validate the complete compressed stream and every emitted byte before returning a digest."""
    source.seek(entry.data_offset)
    digest = hashlib.sha256()
    crc, written = 0, 0
    remaining = entry.compressed_size
    decoder = zlib.decompressobj(-zlib.MAX_WBITS) if entry.method == 8 else None

    def write(data):
        nonlocal written, crc
        if not data:
            return
        if written + len(data) > entry.size:
            raise ExtractError(f"Expanded size exceeds the ZIP declaration for {entry.name}.")
        if destination is not None:
            if destination.write(data) != len(data):
                raise ExtractError(f"Incomplete disk write for {entry.name}.")
        digest.update(data)
        crc = zlib.crc32(data, crc)
        written += len(data)
        checkpoint(written)

    try:
        while remaining:
            checkpoint(written)
            chunk = source.read(min(remaining, BLOCK))
            if not chunk:
                raise ExtractError(f"Compressed data ended early for {entry.name}.")
            remaining -= len(chunk)
            if decoder is None:
                write(chunk)
                continue
            while chunk:
                write(decoder.decompress(chunk, BLOCK))
                if decoder.unused_data or (decoder.eof and remaining):
                    raise ExtractError(f"Extra compressed bytes after the DEFLATE stream for {entry.name}.")
                chunk = decoder.unconsumed_tail
        if decoder is not None:
            while not decoder.eof:
                data = decoder.decompress(b"", BLOCK)
                if not data and not decoder.eof:
                    raise ExtractError(f"Incomplete DEFLATE stream for {entry.name}.")
                write(data)
    except zlib.error as error:
        raise ExtractError(f"Damaged DEFLATE stream for {entry.name}.") from error
    if written != entry.size or crc != entry.crc:
        raise ExtractError(f"Size or CRC verification failed for {entry.name}.")
    return digest.hexdigest()
