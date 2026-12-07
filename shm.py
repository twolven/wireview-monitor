"""Tiny shared-memory JSON channel (RAM only; nothing touches disk).

Layout of the named mapping (SIZE bytes): magic 'WVSM' | uint32 seq | uint32 length | JSON bytes.
The writer makes seq odd while copying and even when done (a seqlock), so readers never see a
half-written record.  The mapping lives as long as its writer process; readers get None after that.

Names: 'Local\\WireViewStatus' (WireView Monitor, per-session) and 'Global\\CpuTempBridge'
(CPU temperature bridge running as SYSTEM; readable by every signed-in user).
"""
import ctypes as c
from ctypes import wintypes as w
import json
import struct

SIZE = 64 * 1024
MAGIC = 0x4D535657  # 'WVSM'
HEADER = struct.Struct('<III')
FILE_MAP_READ, FILE_MAP_WRITE = 4, 2
PAGE_READWRITE = 4
INVALID_HANDLE_VALUE = c.c_void_p(-1).value

_k = c.WinDLL('kernel32', use_last_error=True)
_k.CreateFileMappingW.restype = w.HANDLE
_k.CreateFileMappingW.argtypes = (w.HANDLE, c.c_void_p, w.DWORD, w.DWORD, w.DWORD, w.LPCWSTR)
_k.OpenFileMappingW.restype = w.HANDLE
_k.OpenFileMappingW.argtypes = (w.DWORD, w.BOOL, w.LPCWSTR)
_k.MapViewOfFile.restype = c.c_void_p
_k.MapViewOfFile.argtypes = (w.HANDLE, w.DWORD, w.DWORD, w.DWORD, c.c_size_t)
_k.UnmapViewOfFile.argtypes = (c.c_void_p,)
_k.CloseHandle.argtypes = (w.HANDLE,)


class _SecurityAttributes(c.Structure):
    _fields_ = [('nLength', w.DWORD), ('lpSecurityDescriptor', c.c_void_p), ('bInheritHandle', w.BOOL)]


def _security(sddl):
    if not sddl:
        return None
    sd = c.c_void_p()
    adv = c.WinDLL('advapi32', use_last_error=True)
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, c.byref(sd), None):
        raise OSError(c.get_last_error(), 'bad SDDL')
    return _SecurityAttributes(c.sizeof(_SecurityAttributes), sd, False)


class Writer:
    """Create (or reuse) the mapping and publish JSON-serialisable values into it."""

    def __init__(self, name, sddl=None):
        self._sa = _security(sddl)
        self.handle = _k.CreateFileMappingW(INVALID_HANDLE_VALUE, c.byref(self._sa) if self._sa else None,
                                            PAGE_READWRITE, 0, SIZE, name)
        if not self.handle:
            raise OSError(c.get_last_error(), f'CreateFileMapping {name}')
        self.view = _k.MapViewOfFile(self.handle, FILE_MAP_WRITE | FILE_MAP_READ, 0, 0, SIZE)
        if not self.view:
            raise OSError(c.get_last_error(), f'MapViewOfFile {name}')
        self.seq = 0

    def publish(self, value):
        data = json.dumps(value, separators=(',', ':')).encode('utf-8')
        if len(data) > SIZE - HEADER.size:
            raise ValueError('record too large')
        self.seq += 1  # odd: write in progress
        c.memmove(self.view, HEADER.pack(MAGIC, self.seq, 0), HEADER.size)
        c.memmove(self.view + HEADER.size, data, len(data))
        self.seq += 1  # even: complete
        c.memmove(self.view, HEADER.pack(MAGIC, self.seq, len(data)), HEADER.size)

    def close(self):
        if self.view:
            _k.UnmapViewOfFile(self.view)
        if self.handle:
            _k.CloseHandle(self.handle)
        self.view = self.handle = None


def read(name):
    """Latest value published under `name`, or None if no writer is running."""
    handle = _k.OpenFileMappingW(FILE_MAP_READ, False, name)
    if not handle:
        return None
    try:
        view = _k.MapViewOfFile(handle, FILE_MAP_READ, 0, 0, 0)
        if not view:
            return None
        try:
            for _ in range(5):
                magic, seq, length = HEADER.unpack(c.string_at(view, HEADER.size))
                if magic != MAGIC or seq % 2 or not 0 < length <= SIZE - HEADER.size:
                    continue
                data = c.string_at(view + HEADER.size, length)
                if HEADER.unpack(c.string_at(view, HEADER.size))[1] == seq:
                    return json.loads(data)
            return None
        finally:
            _k.UnmapViewOfFile(view)
    finally:
        _k.CloseHandle(handle)
