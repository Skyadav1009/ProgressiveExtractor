"""Small Win32 layer for exclusive access and measured NTFS deallocation."""

import ctypes
import os
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

from .archive import ExtractError


READ = 0x80000000
WRITE = 0x40000000
DELETE = 0x10000
READ_ATTRIBUTES = 0x80
SHARE_READ = 1
SHARE_WRITE = 2
CREATE_NEW = 1
OPEN_EXISTING = 3
OPEN_ALWAYS = 4
DIRECTORY = 0x10
REPARSE_POINT = 0x400
COMPRESSED = 0x800
ENCRYPTED = 0x4000
OPEN_REPARSE_POINT = 0x00200000
BACKUP_SEMANTICS = 0x02000000
SUPPORTS_SPARSE_FILES = 0x40
SET_SPARSE = 0x900C4
SET_ZERO_DATA = 0x980C8
QUERY_ALLOCATED_RANGES = 0x940CF
INVALID_HANDLE = ctypes.c_void_p(-1).value


class FileRange(ctypes.Structure):
    _fields_ = [("offset", ctypes.c_int64), ("length", ctypes.c_int64)]


class AttributeTag(ctypes.Structure):
    _fields_ = [("attributes", wintypes.DWORD), ("tag", wintypes.DWORD)]


if os.name == "nt":
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)

    def bind(name, result, *arguments):
        function = getattr(kernel, name)
        function.argtypes = arguments
        function.restype = result
        return function

    handle, string, dword = wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD
    pdword = ctypes.POINTER(dword)
    pointer, boolean = ctypes.c_void_p, wintypes.BOOL
    CreateFile = bind("CreateFileW", handle, string, dword, dword, pointer, dword, dword, handle)
    CloseHandle = bind("CloseHandle", boolean, handle)
    GetFileInfo = bind("GetFileInformationByHandleEx", boolean, handle, ctypes.c_int, pointer, dword)
    SetFileInfo = bind("SetFileInformationByHandle", boolean, handle, ctypes.c_int, pointer, dword)
    DeviceControl = bind("DeviceIoControl", boolean, handle, dword, pointer, dword, pointer, dword, pdword, pointer)
    VolumePath = bind("GetVolumePathNameW", boolean, string, wintypes.LPWSTR, dword)
    VolumeName = bind("GetVolumeNameForVolumeMountPointW", boolean, string, wintypes.LPWSTR, dword)
    DriveType = bind("GetDriveTypeW", dword, string)
    VolumeInfo = bind("GetVolumeInformationW", boolean, string, wintypes.LPWSTR, dword, pdword, pdword,
                      pdword, wintypes.LPWSTR, dword)
    DiskSpace = bind("GetDiskFreeSpaceW", boolean, string, pdword, pdword, pdword, pdword)
    CompressedSize = bind("GetCompressedFileSizeW", dword, string, pdword)
    MoveFile = bind("MoveFileExW", boolean, string, string, dword)


def require_windows():
    if os.name != "nt":
        raise ExtractError("The SmartExtract disk engine requires Windows.")


def local_path(value):
    require_windows()
    path = Path(os.path.abspath(value))
    if len(path.drive) != 2 or not path.drive[0].isascii() or not path.drive[0].isalpha() or path.drive[1] != ":":
        raise ExtractError("Choose a path on a local Windows drive.")
    if any(":" in part or part.endswith((".", " ")) for part in path.parts[1:]):
        raise ExtractError("Choose a standard local path without alternate streams or trailing dots or spaces.")
    return path


def native(path):
    return "\\\\?\\" + os.fspath(path)


def checked(ok):
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())


def open_handle(path, access, share, disposition, flags):
    result = CreateFile(native(path), access, share, None, disposition, flags | OPEN_REPARSE_POINT, None)
    if result == INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error(), f"Cannot open {path}: {ctypes.FormatError(ctypes.get_last_error())}")
    return result


def attributes(handle_value):
    info = AttributeTag()
    checked(GetFileInfo(handle_value, 9, ctypes.byref(info), ctypes.sizeof(info)))  # FileAttributeTagInfo
    return info.attributes


def assert_regular(handle_value, path):
    if attributes(handle_value) & (DIRECTORY | REPARSE_POINT):
        raise ExtractError(f"Expected a regular file, without a junction or reparse point: {path}")


@contextmanager
def file(path, *, writable=False, create=False, removable=False):
    access = READ | (WRITE if writable else 0) | (DELETE if removable else 0)
    opened = open_handle(path, access, SHARE_READ, CREATE_NEW if create else OPEN_EXISTING, 0)
    try:
        assert_regular(opened, path)
        fd = msvcrt.open_osfhandle(opened, os.O_BINARY | (os.O_RDWR if writable else os.O_RDONLY))
    except BaseException:
        CloseHandle(opened)
        raise
    with os.fdopen(fd, "r+b" if writable else "rb", buffering=0) as result:
        yield result


@contextmanager
def job_lock(path):
    opened = open_handle(path, READ | WRITE, 0, OPEN_ALWAYS, 0)
    try:
        assert_regular(opened, path)
        yield
    finally:
        CloseHandle(opened)


@contextmanager
def locked_directory(path, *, create=False):
    """Pin each ancestor against renaming and reject junctions before proceeding."""
    with ExitStack() as stack:
        for directory in (*reversed(path.parents), path):
            if create and directory != Path(directory.anchor):
                try:
                    directory.mkdir()
                except FileExistsError:
                    pass
            opened = open_handle(directory, READ_ATTRIBUTES, SHARE_READ | SHARE_WRITE, OPEN_EXISTING, BACKUP_SEMANTICS)
            stack.callback(CloseHandle, opened)
            flags = attributes(opened)
            if not flags & DIRECTORY or flags & REPARSE_POINT:
                raise ExtractError(f"Expected a local folder without junctions or reparse points: {directory}")
        yield


@dataclass(frozen=True)
class Volume:
    root: str
    identifier: str
    filesystem: str
    cluster: int
    sparse: bool


def volume(path):
    mount = ctypes.create_unicode_buffer(32768)
    checked(VolumePath(os.fspath(path), mount, len(mount)))
    if DriveType(mount.value) not in (2, 3):  # removable or fixed
        raise ExtractError("Choose a local disk. Network and virtual device paths are unsupported.")
    identifier, fs = ctypes.create_unicode_buffer(256), ctypes.create_unicode_buffer(64)
    supported = wintypes.DWORD()
    checked(VolumeName(mount.value, identifier, len(identifier)))
    checked(VolumeInfo(mount.value, None, 0, None, None, ctypes.byref(supported), fs, len(fs)))
    sectors, bytes_per_sector, free, total = (wintypes.DWORD() for _ in range(4))
    checked(DiskSpace(mount.value, ctypes.byref(sectors), ctypes.byref(bytes_per_sector),
                      ctypes.byref(free), ctypes.byref(total)))
    return Volume(mount.value, identifier.value, fs.value, sectors.value * bytes_per_sector.value,
                  bool(supported.value & SUPPORTS_SPARSE_FILES))


def identity(open_file):
    details = os.fstat(open_file.fileno())
    return [details.st_dev, details.st_ino, details.st_size]


def handle_for(open_file):
    return msvcrt.get_osfhandle(open_file.fileno())


def mark_sparse(open_file):
    opened = handle_for(open_file)
    if attributes(opened) & (ENCRYPTED | COMPRESSED):
        raise ExtractError("Progressive extraction requires a ZIP without NTFS compression or EFS encryption.")
    checked(DeviceControl(opened, SET_SPARSE, None, 0, None, 0, ctypes.byref(wintypes.DWORD()), None))


def allocated_bytes(open_file, start, end):
    """Sum allocation reported for the requested span, including fragmented ranges."""
    if start >= end:
        return 0
    size = ctypes.sizeof(FileRange)
    buffer = (FileRange * 256)()
    cursor, allocated = start, 0
    while cursor < end:
        requested, count = FileRange(cursor, end - cursor), wintypes.DWORD()
        success = DeviceControl(handle_for(open_file), QUERY_ALLOCATED_RANGES, ctypes.byref(requested), size,
                                buffer, ctypes.sizeof(buffer), ctypes.byref(count), None)
        if not success and ctypes.get_last_error() != 234:  # ERROR_MORE_DATA
            checked(False)
        if count.value % size or count.value > ctypes.sizeof(buffer):
            raise ExtractError("NTFS returned an invalid allocation report.")
        next_cursor = cursor
        for index in range(count.value // size):
            item = buffer[index]
            last = min(end, item.offset + item.length)
            allocated += max(0, last - max(next_cursor, item.offset))
            next_cursor = max(next_cursor, last)
        if success:
            return allocated
        if next_cursor == cursor:
            raise ExtractError("NTFS allocation query did not advance.")
        cursor = next_cursor
    return allocated


def allocated_file_size(path):
    high = wintypes.DWORD()
    ctypes.set_last_error(0)
    low = CompressedSize(native(path), ctypes.byref(high))
    if low == 0xFFFFFFFF and ctypes.get_last_error():
        checked(False)
    return (high.value << 32) | low


def reclaim(open_file, start, end):
    if end > start:
        # FILE_ZERO_DATA_INFORMATION contains two absolute offsets, unlike FileRange queries.
        zero_range = FileRange(start, end)
        checked(DeviceControl(handle_for(open_file), SET_ZERO_DATA, ctypes.byref(zero_range),
                              ctypes.sizeof(zero_range), None, 0, ctypes.byref(wintypes.DWORD()), None))
        os.fsync(open_file.fileno())


def finalize(staged, target):
    checked(MoveFile(native(staged), native(target), 0x8))  # MOVEFILE_WRITE_THROUGH, without replace


def delete_open_file(open_file):
    pending = ctypes.c_ubyte(1)
    checked(SetFileInfo(handle_for(open_file), 4, ctypes.byref(pending), ctypes.sizeof(pending)))  # FileDispositionInfo
