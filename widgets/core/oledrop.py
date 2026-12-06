"""
oledrop.py
==========
A drop target of our own, for the Shelf island's window (SHELF.md).

Qt's drag and drop can't read what a browser hands over. A picture dragged
from a web page arrives as a virtual file: a ``FileGroupDescriptorW`` naming
it and ``FileContents`` holding its bytes, with no path anywhere. Qt asks for
``FileContents`` with ``lindex`` -1, and Chromium and Explorer only answer for
the file's own index, so Qt gets nothing - the drag test found exactly that on
a real desk. So the island skips Qt here: ``DropTarget`` is an ``IDropTarget``
written in plain ctypes and registered on the island's window, and
``DataObject`` reads the formats itself.

Every answer this target gives is Copy, or Link where Copy isn't offered,
never Move: Explorer deletes the originals after a drop answered with Move.

``make_data_object`` builds a data object the way a drag source would, so the
selftest can push paths and a virtual file through the real target.
"""
from __future__ import annotations

import ctypes
import os
import struct
import sys
import traceback
import uuid
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

WINDOWS = sys.platform == "win32"

# DROPEFFECT
NONE, COPY, MOVE, LINK = 0, 1, 2, 4

#: The most of one virtual file read into memory: a browser's picture is far
#: smaller, and anything this big shouldn't be held in the board's memory.
CONTENTS_LIMIT = 64 * 1024 * 1024

S_OK = 0
S_FALSE = 1
E_NOINTERFACE = ctypes.c_long(0x80004002).value
E_FAIL = ctypes.c_long(0x80004005).value

TYMED_HGLOBAL = 1
TYMED_ISTREAM = 4
DVASPECT_CONTENT = 1
DATADIR_GET = 1
CF_HDROP = 15
_GMEM_MOVEABLE = 0x0002

_FD_SIZE = 592                # sizeof(FILEDESCRIPTORW)
_FD_ATTRIBUTES = 0x04
_FD_FILESIZE = 0x40
_FILE_ATTRIBUTE_DIRECTORY = 0x10

_STANDARD = {1: "CF_TEXT", 2: "CF_BITMAP", 3: "CF_METAFILEPICT", 7: "CF_OEMTEXT",
             8: "CF_DIB", 13: "CF_UNICODETEXT", 14: "CF_ENHMETAFILE", 15: "CF_HDROP",
             16: "CF_LOCALE", 17: "CF_DIBV5"}

_IID_IUNKNOWN = uuid.UUID("00000000-0000-0000-c000-000000000046").bytes_le
_IID_IDROPTARGET = uuid.UUID("00000122-0000-0000-c000-000000000046").bytes_le
_IID_IDATAOBJECT = uuid.UUID("0000010e-0000-0000-c000-000000000046").bytes_le

if WINDOWS:
    import ctypes.wintypes as wt

    HRESULT = ctypes.c_long

    # Libraries of our own, so the argument types set here can't change how
    # another module's calls are made.
    _ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _shell32 = ctypes.WinDLL("shell32", use_last_error=True)

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD),
                    ("Data4", ctypes.c_ubyte * 8)]

    class FORMATETC(ctypes.Structure):
        _fields_ = [("cfFormat", wt.WORD), ("ptd", ctypes.c_void_p),
                    ("dwAspect", wt.DWORD), ("lindex", wt.LONG), ("tymed", wt.DWORD)]

    class STGMEDIUM(ctypes.Structure):
        # tymed, then a union of handles and interface pointers, then the
        # object that frees it - all a handle wide, so one void* stands in.
        _fields_ = [("tymed", wt.DWORD), ("handle", ctypes.c_void_p),
                    ("pUnkForRelease", ctypes.c_void_p)]

    _ole32.OleInitialize.argtypes = [ctypes.c_void_p]
    _ole32.OleInitialize.restype = HRESULT
    _ole32.RegisterDragDrop.argtypes = [wt.HWND, ctypes.c_void_p]
    _ole32.RegisterDragDrop.restype = HRESULT
    _ole32.RevokeDragDrop.argtypes = [wt.HWND]
    _ole32.RevokeDragDrop.restype = HRESULT
    _ole32.ReleaseStgMedium.argtypes = [ctypes.POINTER(STGMEDIUM)]
    _ole32.ReleaseStgMedium.restype = None
    _ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    _ole32.CoTaskMemFree.restype = None
    _user32.RegisterClipboardFormatW.argtypes = [wt.LPCWSTR]
    _user32.RegisterClipboardFormatW.restype = wt.UINT
    _user32.GetClipboardFormatNameW.argtypes = [wt.UINT, wt.LPWSTR, ctypes.c_int]
    _user32.GetClipboardFormatNameW.restype = ctypes.c_int
    _kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    _kernel32.GlobalLock.restype = ctypes.c_void_p
    _kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    _kernel32.GlobalUnlock.restype = wt.BOOL
    _kernel32.GlobalSize.argtypes = [ctypes.c_void_p]
    _kernel32.GlobalSize.restype = ctypes.c_size_t
    _kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
    _kernel32.GlobalAlloc.restype = ctypes.c_void_p
    _kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    _kernel32.GlobalFree.restype = ctypes.c_void_p
    _shell32.DragQueryFileW.argtypes = [ctypes.c_void_p, wt.UINT, wt.LPWSTR, wt.UINT]
    _shell32.DragQueryFileW.restype = wt.UINT
    _shell32.SHCreateDataObject.argtypes = [ctypes.c_void_p, wt.UINT, ctypes.c_void_p,
                                            ctypes.c_void_p, ctypes.c_void_p,
                                            ctypes.POINTER(ctypes.c_void_p)]
    _shell32.SHCreateDataObject.restype = HRESULT

    # IDropTarget, as Windows calls it. POINTL arrives by value: eight bytes,
    # which every calling convention Windows uses passes as a 64-bit integer.
    _QI = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.c_void_p,
                             ctypes.POINTER(ctypes.c_void_p))
    _REF = ctypes.WINFUNCTYPE(wt.ULONG, ctypes.c_void_p)
    _ENTER = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.c_void_p, wt.DWORD,
                                ctypes.c_uint64, ctypes.POINTER(wt.DWORD))
    _OVER = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, wt.DWORD, ctypes.c_uint64,
                               ctypes.POINTER(wt.DWORD))
    _LEAVE = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p)

    class _VTABLE(ctypes.Structure):
        _fields_ = [("QueryInterface", _QI), ("AddRef", _REF), ("Release", _REF),
                    ("DragEnter", _ENTER), ("DragOver", _OVER), ("DragLeave", _LEAVE),
                    ("Drop", _ENTER)]

    class _OBJECT(ctypes.Structure):
        _fields_ = [("vtable", ctypes.POINTER(_VTABLE))]

    def _format(name: str) -> int:
        return int(_user32.RegisterClipboardFormatW(name))

    CF_FILEDESCRIPTORW = _format("FileGroupDescriptorW")
    CF_FILECONTENTS = _format("FileContents")
    CF_URLW = _format("UniformResourceLocatorW")
else:                                   # pragma: no cover - Windows only
    CF_FILEDESCRIPTORW = CF_FILECONTENTS = CF_URLW = 0


def _method(ptr, slot: int, restype, *argtypes):
    """Slot ``slot`` of a COM object's vtable, callable with the object first."""
    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtable[slot])


def release(ptr) -> None:
    """IUnknown::Release."""
    if ptr:
        _method(ptr, 2, ctypes.c_ulong)(ptr)


def pick_effect(allowed: int) -> int:
    """What to answer a drag that allows ``allowed``: Copy, else Link, never
    Move."""
    if allowed & COPY:
        return COPY
    if allowed & LINK:
        return LINK
    return NONE


def format_name(cf: int) -> str:
    if cf in _STANDARD:
        return _STANDARD[cf]
    if not WINDOWS:
        return str(cf)
    buf = ctypes.create_unicode_buffer(256)
    n = _user32.GetClipboardFormatNameW(cf, buf, 256)
    return buf.value if n else f"#{cf}"


# --------------------------------------------------------------------------- #
#  What a drag carries
# --------------------------------------------------------------------------- #
@dataclass
class Virtual:
    """One file of a FILEGROUPDESCRIPTORW."""
    index: int                  # its lindex for FileContents
    name: str
    size: Optional[int] = None  # None when the source doesn't say
    folder: bool = False


def parse_descriptors(blob: bytes) -> List[Virtual]:
    """The files a FILEGROUPDESCRIPTORW describes.

    A count, then one 592-byte FILEDESCRIPTORW per file: flags at 0, the
    attributes at 36, the size at 64 (when the flags say so), the name at 72
    in UTF-16, up to 260 characters. A name with a backslash is inside a
    folder that is itself in the group.
    """
    out: List[Virtual] = []
    if len(blob) < 4:
        return out
    (count,) = struct.unpack_from("<I", blob, 0)
    for i in range(min(count, 4096)):
        off = 4 + i * _FD_SIZE
        if off + _FD_SIZE > len(blob):
            break
        (flags,) = struct.unpack_from("<I", blob, off)
        (attrs,) = struct.unpack_from("<I", blob, off + 36)
        high, low = struct.unpack_from("<II", blob, off + 64)
        name = blob[off + 72:off + _FD_SIZE].decode("utf-16-le", "replace").split("\x00", 1)[0]
        folder = bool(flags & _FD_ATTRIBUTES and attrs & _FILE_ATTRIBUTE_DIRECTORY)
        out.append(Virtual(i, name, (high << 32 | low) if flags & _FD_FILESIZE else None,
                           folder))
    return out


def descriptor_blob(files: Sequence[Tuple[str, Optional[int]]]) -> bytes:
    """A FILEGROUPDESCRIPTORW for (name, size) pairs - what a browser writes."""
    out = bytearray(struct.pack("<I", len(files)))
    for name, size in files:
        fd = bytearray(_FD_SIZE)
        if size is not None:
            struct.pack_into("<I", fd, 0, _FD_FILESIZE)
            struct.pack_into("<II", fd, 64, size >> 32, size & 0xFFFFFFFF)
        raw = name[:259].encode("utf-16-le")
        fd[72:72 + len(raw)] = raw
        out += fd
    return bytes(out)


def dropfiles_blob(paths: Sequence[str]) -> bytes:
    """A CF_HDROP block: DROPFILES, then the paths, wide, double-terminated."""
    head = struct.pack("<IiiII", 20, 0, 0, 0, 1)      # pFiles, pt, fNC, fWide
    return head + ("\x00".join(paths) + "\x00\x00").encode("utf-16-le")


def _global_bytes(handle, limit: int) -> bytes:
    size = int(_kernel32.GlobalSize(handle))
    ptr = _kernel32.GlobalLock(handle)
    if not ptr:
        return b""
    try:
        return ctypes.string_at(ptr, min(size, limit))
    finally:
        _kernel32.GlobalUnlock(handle)


def _stream_bytes(stream, limit: int) -> bytes:
    """All of an IStream, from the start, up to ``limit`` bytes."""
    seek = _method(stream, 5, HRESULT, ctypes.c_longlong, wt.DWORD, ctypes.c_void_p)
    read = _method(stream, 3, HRESULT, ctypes.c_void_p, wt.ULONG, ctypes.POINTER(wt.ULONG))
    seek(stream, 0, 0, None)                # STREAM_SEEK_SET; a stream may refuse
    chunk = 1 << 16
    buf = ctypes.create_string_buffer(chunk)
    parts, total = [], 0
    while total < limit:
        got = wt.ULONG(0)
        hr = read(stream, buf, chunk, ctypes.byref(got))
        if hr < 0 or not got.value:
            break
        parts.append(buf.raw[:got.value])
        total += got.value
    return b"".join(parts)[:limit]


class DataObject:
    """An IDataObject handed to the drop target, read in the formats the Shelf
    understands. Only good during the call that handed it over."""

    def __init__(self, ptr) -> None:
        self.ptr = ptr
        self._get = _method(ptr, 3, HRESULT, ctypes.POINTER(FORMATETC), ctypes.POINTER(STGMEDIUM))
        self._query = _method(ptr, 5, HRESULT, ctypes.POINTER(FORMATETC))
        self._enum = _method(ptr, 8, HRESULT, wt.DWORD, ctypes.POINTER(ctypes.c_void_p))

    def _medium(self, cf: int, lindex: int = -1,
                tymed: int = TYMED_HGLOBAL) -> Optional["STGMEDIUM"]:
        fe = FORMATETC(cf, None, DVASPECT_CONTENT, lindex, tymed)
        med = STGMEDIUM()
        try:
            if self._get(self.ptr, ctypes.byref(fe), ctypes.byref(med)) != S_OK:
                return None
        except OSError:
            return None
        return med

    def has(self, cf: int) -> bool:
        fe = FORMATETC(cf, None, DVASPECT_CONTENT, -1, TYMED_HGLOBAL | TYMED_ISTREAM)
        try:
            return self._query(self.ptr, ctypes.byref(fe)) == S_OK
        except OSError:
            return False

    def formats(self) -> List[str]:
        """Every format on offer, by name: for the log, not for decisions."""
        names: List[str] = []
        enum = ctypes.c_void_p()
        try:
            if self._enum(self.ptr, DATADIR_GET, ctypes.byref(enum)) != S_OK or not enum:
                return names
        except OSError:
            return names
        try:
            nxt = _method(enum, 3, HRESULT, wt.ULONG, ctypes.POINTER(FORMATETC),
                          ctypes.POINTER(wt.ULONG))
            fe, got = FORMATETC(), wt.ULONG()
            for _ in range(256):
                if nxt(enum, 1, ctypes.byref(fe), ctypes.byref(got)) != S_OK or not got.value:
                    break
                if fe.ptd:
                    _ole32.CoTaskMemFree(fe.ptd)
                name = format_name(fe.cfFormat)
                if name not in names:
                    names.append(name)
        finally:
            release(enum)
        return names

    def blob(self, cf: int, limit: int = 1 << 20) -> bytes:
        med = self._medium(cf)
        if med is None:
            return b""
        try:
            return _global_bytes(med.handle, limit) if med.tymed == TYMED_HGLOBAL else b""
        finally:
            _ole32.ReleaseStgMedium(ctypes.byref(med))

    def paths(self) -> List[str]:
        """The real paths, from CF_HDROP."""
        med = self._medium(CF_HDROP)
        if med is None:
            return []
        try:
            if med.tymed != TYMED_HGLOBAL or not med.handle:
                return []
            out = []
            for i in range(_shell32.DragQueryFileW(med.handle, 0xFFFFFFFF, None, 0)):
                length = _shell32.DragQueryFileW(med.handle, i, None, 0)
                buf = ctypes.create_unicode_buffer(length + 1)
                _shell32.DragQueryFileW(med.handle, i, buf, length + 1)
                if buf.value:
                    out.append(buf.value)
            return out
        finally:
            _ole32.ReleaseStgMedium(ctypes.byref(med))

    def virtual(self) -> List[Virtual]:
        """The virtual files, from FileGroupDescriptorW."""
        return parse_descriptors(self.blob(CF_FILEDESCRIPTORW, 4 + 4096 * _FD_SIZE))

    def contents(self, item: Virtual, limit: int = CONTENTS_LIMIT) -> Optional[bytes]:
        """One virtual file's bytes, asked for by its own index, as a block of
        memory or as a stream - whichever the source gives. None if it gives
        neither, or more than ``limit``."""
        if item.size is not None and item.size > limit:
            return None
        med = self._medium(CF_FILECONTENTS, item.index, TYMED_HGLOBAL | TYMED_ISTREAM)
        if med is None:
            return None
        try:
            if med.tymed == TYMED_HGLOBAL:
                data = _global_bytes(med.handle, limit + 1)
            elif med.tymed == TYMED_ISTREAM:
                data = _stream_bytes(med.handle, limit + 1)
            else:
                return None
        finally:
            _ole32.ReleaseStgMedium(ctypes.byref(med))
        if len(data) > limit:
            return None
        # A block of memory can be longer than what was put in it.
        return data[:item.size] if item.size is not None else data

    def url(self) -> str:
        raw = self.blob(CF_URLW, 16384)
        return raw.decode("utf-16-le", "replace").split("\x00", 1)[0].strip()


@dataclass
class Offer:
    """What a drag carries, as the Shelf decides on it.

    Real paths win: Explorer offers each of its files as a virtual one too,
    with the same name and size, and keeping both would copy what should only
    be remembered. Virtual files count only when there is no path.
    """
    paths: List[str] = field(default_factory=list)
    virtual: List[Virtual] = field(default_factory=list)
    url: str = ""

    @property
    def has_files(self) -> bool:
        return bool(self.paths or self.virtual)

    @property
    def names(self) -> List[str]:
        if self.paths:
            return [os.path.basename(p.rstrip("\\/")) or p for p in self.paths]
        return [v.name for v in self.virtual]


def read_offer(data: DataObject) -> Offer:
    """The Offer in a data object: cheap enough for every DragEnter."""
    offer = Offer(paths=data.paths())
    if not offer.paths:
        # Files at the top of the group only: a folder dragged out of a zip
        # arrives as its tree, which the Shelf has nowhere to keep yet.
        offer.virtual = [v for v in data.virtual()
                         if v.name and not v.folder and "\\" not in v.name and "/" not in v.name]
        if offer.virtual:
            offer.url = data.url()
    return offer


# --------------------------------------------------------------------------- #
#  The target
# --------------------------------------------------------------------------- #
def _point(pt: int) -> Tuple[int, int]:
    return ctypes.c_int32(pt & 0xFFFFFFFF).value, ctypes.c_int32(pt >> 32).value


class DropTarget:
    """An IDropTarget for one window. Windows calls it on the thread that
    registered it - the GUI thread - so the handler can touch widgets.

    The handler has ``drag_enter(data, keys, x, y, allowed)``,
    ``drag_over(keys, x, y, allowed)``, ``drag_leave()`` and
    ``drop(data, keys, x, y, allowed)``. The enter, over and drop calls return
    the effect wanted; whatever they return is cut down to what the drag
    allows, and Move is never let through. ``x``, ``y`` are physical screen
    pixels; the data object is only good during the call.
    """

    def __init__(self, handler) -> None:
        self.handler = handler
        self.hwnd = 0
        self.failures = 0
        self._refs = 1
        self._callbacks = (_QI(self._qi), _REF(self._add_ref), _REF(self._release),
                           _ENTER(self._enter), _OVER(self._over), _LEAVE(self._leave),
                           _ENTER(self._drop))
        self._vtable = _VTABLE(*self._callbacks)
        self._object = _OBJECT(ctypes.pointer(self._vtable))

    @property
    def pointer(self) -> int:
        return ctypes.addressof(self._object)

    def register(self, hwnd: int) -> bool:
        """Become ``hwnd``'s drop target, in place of any Qt registered."""
        if not WINDOWS:
            return False
        _ole32.OleInitialize(None)          # Qt has already; this only counts
        _ole32.RevokeDragDrop(hwnd)
        if _ole32.RegisterDragDrop(hwnd, self.pointer) != S_OK:
            return False
        self.hwnd = hwnd
        return True

    def revoke(self) -> None:
        if self.hwnd:
            _ole32.RevokeDragDrop(self.hwnd)
            self.hwnd = 0

    # -- IUnknown -------------------------------------------------------- #
    def _qi(self, this, riid, out):
        try:
            iid = ctypes.string_at(riid, 16)
            if iid in (_IID_IUNKNOWN, _IID_IDROPTARGET):
                out[0] = this
                self._refs += 1
                return S_OK
            out[0] = None
        except Exception:
            pass
        return E_NOINTERFACE

    def _add_ref(self, _this):
        self._refs += 1
        return self._refs

    def _release(self, _this):
        # The object lives as long as this Python one; the count is only
        # reported, never acted on.
        self._refs = max(1, self._refs - 1)
        return self._refs

    # -- IDropTarget ----------------------------------------------------- #
    def _answer(self, effect, wanted: int) -> None:
        if effect:
            allowed = effect[0]
            effect[0] = pick_effect(allowed & wanted) if wanted else NONE

    def _failed(self, effect) -> int:
        self.failures += 1
        traceback.print_exc()
        if effect:
            effect[0] = NONE
        return S_OK

    def _enter(self, _this, data, keys, pt, effect):
        try:
            x, y = _point(pt)
            allowed = effect[0] if effect else 0
            self._answer(effect, self.handler.drag_enter(DataObject(data), keys, x, y, allowed))
            return S_OK
        except Exception:
            return self._failed(effect)

    def _over(self, _this, keys, pt, effect):
        try:
            x, y = _point(pt)
            allowed = effect[0] if effect else 0
            self._answer(effect, self.handler.drag_over(keys, x, y, allowed))
            return S_OK
        except Exception:
            return self._failed(effect)

    def _leave(self, _this):
        try:
            self.handler.drag_leave()
        except Exception:
            self._failed(None)
        return S_OK

    def _drop(self, _this, data, keys, pt, effect):
        try:
            x, y = _point(pt)
            allowed = effect[0] if effect else 0
            self._answer(effect, self.handler.drop(DataObject(data), keys, x, y, allowed))
            return S_OK
        except Exception:
            return self._failed(effect)

    # -- for the selftest ------------------------------------------------ #
    def call(self, method: str, data=None, keys: int = 1, x: int = 0, y: int = 0,
             allowed: int = COPY | MOVE | LINK) -> Tuple[int, int]:
        """Call one of this object's own IDropTarget methods through its
        vtable, as Windows would: (HRESULT, effect)."""
        effect = wt.DWORD(allowed)
        pt = (y & 0xFFFFFFFF) << 32 | (x & 0xFFFFFFFF)
        fn = getattr(self._vtable, method)
        if method in ("DragEnter", "Drop"):
            hr = fn(self.pointer, data, keys, pt, ctypes.byref(effect))
        elif method == "DragOver":
            hr = fn(self.pointer, keys, pt, ctypes.byref(effect))
        else:
            hr = fn(self.pointer)
        return hr, effect.value


def _global_from(blob: bytes):
    handle = _kernel32.GlobalAlloc(_GMEM_MOVEABLE, max(1, len(blob)))
    if not handle:
        raise MemoryError("GlobalAlloc")
    ptr = _kernel32.GlobalLock(handle)
    ctypes.memmove(ptr, blob, len(blob))
    _kernel32.GlobalUnlock(handle)
    return handle


def make_data_object(paths: Sequence[str] = (),
                     virtual: Sequence[Tuple[str, bytes, bool]] = (),
                     url: str = ""):
    """A shell data object carrying ``paths`` as CF_HDROP and ``virtual``
    files - (name, bytes, whether the descriptor gives the size) - as a
    browser hands them over. Release it with ``release``."""
    ptr = ctypes.c_void_p()
    iid = GUID.from_buffer_copy(_IID_IDATAOBJECT)
    hr = _shell32.SHCreateDataObject(None, 0, None, None, ctypes.byref(iid), ctypes.byref(ptr))
    if hr != S_OK or not ptr:
        raise OSError(f"SHCreateDataObject failed: {hr:#x}")
    setdata = _method(ptr, 7, HRESULT, ctypes.POINTER(FORMATETC), ctypes.POINTER(STGMEDIUM),
                      wt.BOOL)

    def put(cf: int, blob: bytes, lindex: int = -1) -> None:
        handle = _global_from(blob)
        fe = FORMATETC(cf, None, DVASPECT_CONTENT, lindex, TYMED_HGLOBAL)
        med = STGMEDIUM(TYMED_HGLOBAL, handle, None)
        if setdata(ptr, ctypes.byref(fe), ctypes.byref(med), True) != S_OK:
            _kernel32.GlobalFree(handle)
            raise OSError("SetData failed")

    try:
        if paths:
            put(CF_HDROP, dropfiles_blob(paths))
        if virtual:
            put(CF_FILEDESCRIPTORW,
                descriptor_blob([(n, len(b) if sized else None) for n, b, sized in virtual]))
            for i, (_n, data, _s) in enumerate(virtual):
                put(CF_FILECONTENTS, data, lindex=i)
        if url:
            put(CF_URLW, (url + "\x00").encode("utf-16-le"))
    except Exception:
        release(ptr)
        raise
    return ptr
