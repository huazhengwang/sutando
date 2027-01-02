#!/usr/bin/env python3
"""A folder or lock file held open on Windows, so its real path keeps leading to the same object.

POSIX code works below an open directory's descriptor, which Windows does not have. What is held here
shares no delete access, so neither it nor a folder above it can be renamed or removed until `close`.
Only NTFS is accepted, where that was checked. Whatever cannot be proven raises OSError. Windows only."""
from __future__ import annotations

import ctypes
import errno
import functools
import os
import time

_LIST_FOLDER, _ATTRIBUTES_ONLY, _READ, _READ_WRITE = 0x1, 0x80, 0x80000000, 0xC0000000
_SHARE_NO_DELETE, _SHARE_ALL = 0x3, 0x7
_OPEN_EXISTING, _OPEN_ALWAYS = 3, 4
_FOLDERS_TOO, _THE_LINK_ITSELF = 0x02000000, 0x00200000
_ATTRIBUTE_TAG_INFO, _FILE_ID_INFO = 9, 18
_IS_FOLDER, _IS_REPARSE_POINT, _NAMES_ANOTHER = 0x10, 0x400, 0x20000000
_IN_USE = 32
_INVALID = ctypes.c_void_p(-1).value
_TRIES = 6  # another program's short hold of the same folder is waited out


@functools.lru_cache(maxsize=None)
def _kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    dword, handle, text = ctypes.c_uint32, ctypes.c_void_p, ctypes.c_wchar_p
    k32.CreateFileW.argtypes = [text, dword, dword, handle, dword, dword, handle]
    k32.CreateFileW.restype = handle
    k32.CloseHandle.argtypes = [handle]
    k32.GetFileInformationByHandleEx.argtypes = [handle, ctypes.c_int, handle, dword]
    k32.GetFinalPathNameByHandleW.argtypes = [handle, text, dword, dword]
    k32.GetFinalPathNameByHandleW.restype = dword
    k32.GetVolumeInformationByHandleW.argtypes = [handle, text, dword, handle, handle, handle, text, dword]
    return k32


def _error(path: str) -> OSError:
    code = ctypes.get_last_error()
    return OSError(None, ctypes.FormatError(code).strip(), path, code)


def _open(path: str, access: int, share: int, how: int = _OPEN_EXISTING,
          flags: int = _FOLDERS_TOO | _THE_LINK_ITSELF) -> int:
    for left in reversed(range(_TRIES)):
        handle = _kernel32().CreateFileW(path, access, share, None, how, flags, None)
        if handle not in (None, _INVALID):
            return handle
        if not left or ctypes.get_last_error() != _IN_USE:
            raise _error(path)
        time.sleep(0.05)
    raise AssertionError("unreachable")


def _ask(handle: int, what: int, size: int, path: str) -> bytes:
    answer = ctypes.create_string_buffer(size)
    if not _kernel32().GetFileInformationByHandleEx(handle, what, answer, size):
        raise _error(path)
    return answer.raw


def _is_folder(handle: int, path: str) -> bool:
    """Whether a folder is open; a link or junction is refused, whatever it leads to."""
    said = _ask(handle, _ATTRIBUTE_TAG_INFO, 8, path)
    attributes, tag = (int.from_bytes(said[at:at + 4], "little") for at in (0, 4))
    if attributes & _IS_REPARSE_POINT and tag & _NAMES_ANOTHER:
        raise OSError(errno.ELOOP, "is a link to another place", path)
    return bool(attributes & _IS_FOLDER)


def _real_path(handle: int, path: str) -> str:
    text = ctypes.create_unicode_buffer(32768)
    if not 0 < _kernel32().GetFinalPathNameByHandleW(handle, text, len(text), 0) < len(text):
        raise _error(path)
    return text.value


def _require_ntfs(handle: int, path: str) -> None:
    name = ctypes.create_unicode_buffer(64)
    if not _kernel32().GetVolumeInformationByHandleW(handle, None, 0, None, None, None, name, len(name)):
        raise _error(path)
    # A network share names the file system of the computer it is on.
    kind = "a network drive" if _real_path(handle, path).startswith("\\\\?\\UNC\\") else name.value
    if kind != "NTFS":
        raise OSError(errno.EOPNOTSUPP, f"this drive isn't supported yet ({kind or 'unknown file system'}); "
                                     "worker folders need a local NTFS drive", path)


class Held(str):
    """The real path of what is held open. `fd` is a lock file's descriptor."""
    fd = None
    _handle = None

    def confirm(self) -> None:
        """Raise unless the path still leads to the very object held (volume and file id)."""
        again = _open(self, _ATTRIBUTES_ONLY, _SHARE_ALL)
        try:
            _is_folder(again, self)
            if _ask(again, _FILE_ID_INFO, 24, self) != self._id:
                raise OSError(errno.ESTALE, "another file or folder is at this path now", str(self))
        finally:
            _kernel32().CloseHandle(again)

    def close(self) -> None:
        fd, handle, self.fd, self._handle = self.fd, self._handle, None, None
        if fd is not None:
            os.close(fd)  # the descriptor owns the handle
        elif handle is not None:
            _kernel32().CloseHandle(handle)


def _hold(handle: int, path: str) -> Held:
    held = Held(_real_path(handle, path))
    held._handle, held._id = handle, _ask(handle, _FILE_ID_INFO, 24, path)
    held.confirm()
    return held


def folder(path) -> Held:
    """Hold an existing folder that is no link. The caller closes it."""
    path = str(path)
    handle = _open(path, _LIST_FOLDER, _SHARE_NO_DELETE)
    try:
        if not _is_folder(handle, path):
            raise NotADirectoryError(errno.ENOTDIR, "is not a folder", path)
        _require_ntfs(handle, path)
        return _hold(handle, path)
    except BaseException:
        _kernel32().CloseHandle(handle)
        raise


def lock_file(path) -> Held:
    """Hold a regular file that is no link, made when absent, with `fd` open to read and write."""
    import msvcrt
    path = str(path)
    handle = _open(path, _READ_WRITE, _SHARE_NO_DELETE, _OPEN_ALWAYS, _THE_LINK_ITSELF)
    try:
        if _is_folder(handle, path):
            raise OSError(errno.EINVAL, "is not a regular file", path)
        held = _hold(handle, path)
        held.fd = msvcrt.open_osfhandle(handle, os.O_RDWR | getattr(os, "O_BINARY", 0))
        return held
    except BaseException:
        _kernel32().CloseHandle(handle)
        raise


def is_own_file(path, above: int = 0) -> bool:
    """Whether a regular file is at `path`, judged on one open that follows no link. OSError (ELOOP) for a
    link there, or in the `above` folders over it: those must lead to the very file opened. Holds nothing."""
    path = os.path.abspath(path)
    names = path.split(os.sep)
    root, below = os.sep.join(names[:-1 - above]) + os.sep, [""] + names[-1 - above:]
    for _ in range(3):  # a file replaced while it was open has no name to compare
        base = _open(root, _ATTRIBUTES_ONLY, _SHARE_ALL, flags=_FOLDERS_TOO)
        try:
            here = _real_path(base, root).rstrip("\\/")
        finally:
            _kernel32().CloseHandle(base)
        handle = _open(path, _READ, _SHARE_ALL)
        try:
            regular = not _is_folder(handle, path)
            if _real_path(handle, path) == here + os.sep.join(below):  # exact: a folder can tell case apart
                return regular
        finally:
            _kernel32().CloseHandle(handle)
    raise OSError(errno.ELOOP, "a folder above it is a link to another place", path)


def require_supported(path) -> None:
    """Raise when `path`, or the nearest folder above it that exists, is on a drive `folder` refuses."""
    path = os.path.abspath(path)
    while not os.path.exists(path) and os.path.dirname(path) != path:
        path = os.path.dirname(path)
    handle = _open(path, _ATTRIBUTES_ONLY, _SHARE_ALL, flags=_FOLDERS_TOO)
    try:
        _require_ntfs(handle, path)
    finally:
        _kernel32().CloseHandle(handle)
