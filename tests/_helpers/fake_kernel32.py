"""The few Windows calls `src/held_path.py` makes, answered from this host's own files."""
from __future__ import annotations

import contextlib
import ctypes
import errno
import os
import stat
import types
from unittest import mock


class NtOs:
    """`os` as Windows spells it; everything not named here is the host's."""
    name = "nt"
    supports_fd = frozenset()

    def __init__(self, without=()):
        self.without = without

    def __getattr__(self, key):
        if key in self.without:
            raise AttributeError(key)
        return getattr(os, key)


class Kernel32:
    """`kernel32` over ordinary files: a handle is a number, and what was opened is remembered."""

    def __init__(self, drive="NTFS", root="", busy=0):
        self.drive, self.root, self.busy = drive, root, busy
        self.open, self.error, self.last = {}, 0, 100

    def fail(self, error: OSError):
        self.error = {errno.ENOENT: 2, errno.EACCES: 5, errno.EISDIR: 5}.get(error.errno, 87)
        return None

    def CreateFileW(self, path, access, share, _security, how, flags, _template):
        path = os.fspath(path).removeprefix(self.root)
        if self.busy:
            self.busy -= 1
            self.error = 32
            return ctypes.c_void_p(-1).value
        try:
            if how == 4:
                os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o644))
            seen = os.lstat(path) if flags & 0x00200000 else os.stat(path)
            if stat.S_ISDIR(seen.st_mode) and not flags & 0x02000000:
                raise IsADirectoryError(errno.EISDIR, "a folder", path)
            if access == 0x80000000 and not os.access(path, os.R_OK):
                raise PermissionError(errno.EACCES, "no right to read", path)
            fd = os.open(path, os.O_RDWR) if access == 0xC0000000 else None
            folder, name = os.path.split(path.rstrip("/"))
            real = os.path.join(os.path.realpath(folder), name) if flags & 0x00200000 else os.path.realpath(path)
        except OSError as e:
            return self.fail(e)
        self.last += 1
        self.open[self.last] = (path, seen, fd, real)
        return self.last

    def CloseHandle(self, handle):
        fd = self.open.pop(handle)[2]
        if fd is not None:
            os.close(fd)
        return 1

    def GetFileInformationByHandleEx(self, handle, what, answer, size):
        seen = self.open[handle][1]
        link, folder = stat.S_ISLNK(seen.st_mode), stat.S_ISDIR(seen.st_mode)
        raw = ((0x400 if link else 0x10 if folder else 0x80).to_bytes(4, "little")
               + (0xA000000C if link else 0).to_bytes(4, "little")) if what == 9 else (
            (seen.st_dev & 0xFFFFFFFF).to_bytes(8, "little") + seen.st_ino.to_bytes(16, "little"))
        answer.raw = raw.ljust(size, b"\0")
        return 1

    def GetFinalPathNameByHandleW(self, handle, text, _size, _flags):
        text.value = self.root + self.open[handle][3]
        return len(text.value)

    def GetVolumeInformationByHandleW(self, _handle, _n, _ns, _serial, _max, _flags, name, _size):
        name.value = self.drive
        return 1


@contextlib.contextmanager
def windows_files(module=None, **kw):
    """`held_path` (or a copy of it) on a stand-in kernel; yields it. On Windows the real one answers and None is yielded."""
    if os.name == "nt" and not kw:
        yield None
        return
    import held_path
    held_path = module or held_path
    k32 = Kernel32(**kw)

    def descriptor(handle, _flags):
        return k32.open.pop(handle)[2]

    def error(path):
        number = {2: errno.ENOENT, 5: errno.EACCES}.get(k32.error, errno.EBUSY)
        return OSError(number, "stand-in", str(path))
    with mock.patch.object(held_path, "_kernel32", lambda: k32), mock.patch.object(held_path, "_error", error), \
            mock.patch.object(ctypes, "get_last_error", lambda: k32.error, create=True), \
            mock.patch.dict("sys.modules", msvcrt=types.SimpleNamespace(open_osfhandle=descriptor)):
        yield k32
