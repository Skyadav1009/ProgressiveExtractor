"""Read single-volume RAR archives using RARLAB's UnRAR DLL v10 interface."""

import ctypes
import json
import os
import stat
import sys
from ctypes import wintypes
from hashlib import sha256
from pathlib import Path

from .archive import BLOCK, MAX_ENTRIES, Archive, Entry, ExtractError, path_parts, register_path


SIGNATURE = b"Rar!\x1a\x07"
MAX_DICTIONARY_KIB = 512 * 1024
LIST, EXTRACT = 0, 1
SKIP, TEST = 0, 1
END_ARCHIVE = 10
DllCallback = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(
    ctypes.c_int, ctypes.c_uint32, ctypes.c_ssize_t, ctypes.c_ssize_t, ctypes.c_ssize_t,
)
UInt = ctypes.c_uint32


class OpenData(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("archive_a", ctypes.c_char_p), ("archive_w", ctypes.c_wchar_p), ("mode", UInt), ("result", UInt),
        ("comment_a", ctypes.c_void_p), ("comment_capacity", UInt), ("comment_size", UInt), ("comment_state", UInt),
        ("flags", UInt), ("callback", DllCallback), ("user_data", ctypes.c_ssize_t), ("options", UInt),
        ("comment_w", ctypes.c_void_p), ("mark_of_the_web", ctypes.c_void_p), ("reserved", UInt * 23),
    ]


class Header(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("archive_a", ctypes.c_char * 1024), ("archive_w", ctypes.c_wchar * 1024),
        ("name_a", ctypes.c_char * 1024), ("name_w", ctypes.c_wchar * 1024), ("flags", UInt),
        ("packed", UInt), ("packed_high", UInt), ("unpacked", UInt), ("unpacked_high", UInt),
        ("host_os", UInt), ("crc", UInt), ("file_time", UInt), ("unpack_version", UInt),
        ("method", UInt), ("attributes", UInt), ("comment", ctypes.c_void_p), ("comment_capacity", UInt),
        ("comment_size", UInt), ("comment_state", UInt), ("dictionary_kib", UInt), ("hash_type", UInt),
        ("hash", ctypes.c_ubyte * 32), ("redirect_type", UInt), ("redirect_name", ctypes.c_void_p),
        ("redirect_capacity", UInt), ("directory_target", UInt), ("times", UInt * 6),
        ("archive_ex", ctypes.c_void_p), ("archive_ex_capacity", UInt), ("name_ex", ctypes.c_void_p),
        ("name_ex_capacity", UInt), ("reserved", UInt * 982),
    ]


def load_decoder():
    if sys.platform != "win32":
        raise ExtractError("RAR extraction requires the Windows x64 build of SmartExtract.")
    decoder = Path(__file__).resolve().parent / "_unrar" / "UnRAR64.dll"
    if not decoder.is_file():
        raise ExtractError("UnRAR is missing. Use the full Windows release or run python -m smartextract.prepare_unrar.")
    try:
        dll = ctypes.WinDLL(str(decoder))
        dll.RARGetDllVersion.argtypes = []
        dll.RARGetDllVersion.restype = ctypes.c_int
        if dll.RARGetDllVersion() != 10:
            raise ExtractError("The UnRAR decoder version does not match this SmartExtract build.")
    except (OSError, AttributeError) as error:
        raise ExtractError("The bundled UnRAR x64 decoder could not be loaded.") from error
    for name, result, arguments in (
        ("RAROpenArchiveEx", wintypes.HANDLE, (ctypes.POINTER(OpenData),)),
        ("RARReadHeaderEx", ctypes.c_int, (wintypes.HANDLE, ctypes.POINTER(Header))),
        ("RARProcessFileW", ctypes.c_int, (wintypes.HANDLE, ctypes.c_int, ctypes.c_wchar_p, ctypes.c_wchar_p)),
        ("RARCloseArchive", ctypes.c_int, (wintypes.HANDLE,)),
    ):
        call = getattr(dll, name)
        call.argtypes, call.restype = arguments, result
    return dll


class Reader:
    def __init__(self, path, mode=EXTRACT):
        self.dll = load_decoder()
        self.handle = None
        self.callback_error = None
        self.stream = None
        self.callback = DllCallback(self.on_data)
        self.params = OpenData(archive_w=os.fspath(path), mode=mode, callback=self.callback, options=2)
        self.next_index = 0

    def __enter__(self):
        self.handle = self.dll.RAROpenArchiveEx(ctypes.byref(self.params))
        try:
            if self.params.flags & 0x81:
                raise ExtractError("Multi-volume and encrypted RAR archives are unsupported.")
            if not self.handle or self.params.result:
                self.check(self.params.result or 15, "open the archive")
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *exc):
        if self.handle:
            self.dll.RARCloseArchive(self.handle)
            self.handle = None

    def check(self, result, action):
        if self.callback_error is not None:
            raise self.callback_error
        if result in (22, 24):
            raise ExtractError("Encrypted RAR archives are unsupported.")
        if result:
            raise ExtractError(f"UnRAR could not {action} (error {result}). Check whether the archive is intact.")

    def on_data(self, message, _user, address, count):
        if message != 1:  # Reject volume switches, password requests and larger dictionaries.
            return -1
        try:
            if self.stream:
                self.stream(address, count)
        except BaseException as error:
            self.callback_error = error
            return -1
        return 1

    def header(self):
        name = ctypes.create_unicode_buffer(32768)
        header = Header(name_ex=ctypes.addressof(name), name_ex_capacity=len(name))
        result = self.dll.RARReadHeaderEx(self.handle, ctypes.byref(header))
        if result == END_ARCHIVE:
            return None
        self.check(result, "read an entry header")
        is_dir = bool(header.flags & 0x20)
        raw_name = (name.value or header.name_w).replace("\\", "/")
        if is_dir:
            raw_name = raw_name.removesuffix("/")
        unix_type = stat.S_IFMT(header.attributes) if header.host_os == 3 else 0
        reparse = header.host_os != 3 and header.attributes & 0x400
        if header.flags & 7 or header.redirect_type or reparse or unix_type not in (0, stat.S_IFREG, stat.S_IFDIR):
            raise ExtractError(f"Unsupported RAR entry: {raw_name!r}. Links, split files and encryption are unsupported.")
        if header.dictionary_kib > MAX_DICTIONARY_KIB:
            raise ExtractError(f"RAR dictionary exceeds 512 MiB for {raw_name!r}.")
        size = header.unpacked | (header.unpacked_high << 32)
        packed = header.packed | (header.packed_high << 32)
        if (is_dir and size) or (size and header.hash_type not in (1, 2)):
            raise ExtractError(f"The RAR entry has unsupported size or checksum metadata: {raw_name!r}.")
        parts = path_parts(raw_name + "/" if is_dir else raw_name, is_dir)
        entry = Entry(self.next_index, parts, is_dir, 0, packed, size, header.method, header.crc)
        return entry, (header.flags, header.hash_type, bytes(header.hash).hex())

    def process(self, operation, action):
        self.check(self.dll.RARProcessFileW(self.handle, operation, None, None), action)
        self.next_index += 1

    def extract(self, entry, destination, checkpoint):
        # Solid entries share a decoder dictionary. Replay preceding entries in archive order on resume.
        while self.next_index < entry.index:
            if self.header() is None:
                raise ExtractError("RAR ended while resuming a previous job.")
            self.stream = lambda _address, _count: checkpoint(0)
            try:
                self.process(SKIP, "restore the solid RAR dictionary")
            finally:
                self.stream = None
        header = self.header()
        if header is None or header[0] != entry:
            raise ExtractError("RAR entry order or metadata changed since inspection.")

        digest = sha256()
        written = 0

        def receive(address, count):
            nonlocal written
            if count < 0 or written + count > entry.size:
                raise ExtractError(f"Expanded size exceeds the RAR declaration for {entry.name}.")
            while count:
                checkpoint(written)
                length = min(count, BLOCK)
                data = ctypes.string_at(address, length)
                if destination is not None and destination.write(data) != length:
                    raise ExtractError(f"Incomplete disk write for {entry.name}.")
                digest.update(data)
                address += length
                count -= length
                written += length

        self.stream = receive
        try:
            # TEST streams bytes through the callback and verifies the archive checksum without writing paths.
            self.process(TEST, f"verify and decode {entry.name}")
        finally:
            self.stream = None
        if written != entry.size:
            raise ExtractError(f"Size verification failed for {entry.name}.")
        checkpoint(written)
        return digest.hexdigest()


def inspect_rar(path, size):
    entries, paths, packed_total = [], {}, 0
    metadata = sha256(b"FlowDrop RAR metadata\0")
    with Reader(path, LIST) as reader:
        while (header := reader.header()) is not None:
            entry, checksum = header
            packed_total += entry.compressed_size
            if len(entries) >= MAX_ENTRIES or packed_total > size:
                raise ExtractError("Unsupported RAR entry count or packed size.")
            register_path(paths, entry.parts, entry.is_dir)
            metadata.update(json.dumps([entry.name, entry.is_dir, entry.size, entry.compressed_size,
                                        entry.method, entry.crc, checksum]).encode() + b"\0")
            entries.append(entry)
            reader.process(SKIP, "skip the RAR entry during inspection")
    return Archive(tuple(entries), size, metadata.hexdigest(), "rar")
