"""
thumbs.py
=========
The pictures of files on the Shelf: Explorer's own thumbnail where a file has
one - a photo, a video's frame, a PDF's first page - and its icon where it
doesn't.

The shell is asked on a thread of its own. Making a thumbnail can take seconds
for a big video or a file on a sleeping disk, and the shell's objects pump
messages while they work, which inside a paint handler re-enters paint (see
dock_shell.py). So ``get`` never waits: it hands back what it has, or None, and
``ready`` says when there is something new to draw.

A picture is good for one version of a file: its modified time and size are
read on the thread too, since even that can block on a disk that has gone. A
picture on screen is looked at again every few seconds at most, so a file
saved over gets its new picture, and one that can't be read is not asked for
on every paint.
"""
from __future__ import annotations

import ctypes as C
import os
import queue
import threading
import time
from collections import OrderedDict
from ctypes import wintypes as W
from typing import Dict, Optional, Tuple

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QImage

from . import dock_shell as shell

SIZE = 128              # pixels: a 64 px tile at 200%
KEEP = 128              # pictures kept
LOOK_AGAIN = 5.0        # seconds before a file still being drawn is checked again

_ICONONLY = 0x4         # SIIGBF
_THUMBNAILONLY = 0x8

# A library of our own, so the argument types set here can't change how
# another module's calls are made.
_gdi = C.WinDLL("gdi32")
_gdi.CreateCompatibleDC.argtypes = [W.HDC]
_gdi.CreateCompatibleDC.restype = W.HDC
_gdi.DeleteDC.argtypes = [W.HDC]
_gdi.GetDIBits.argtypes = [W.HDC, W.HBITMAP, W.UINT, W.UINT, C.c_void_p, C.c_void_p, W.UINT]
_gdi.GetDIBits.restype = C.c_int

Picture = Tuple[QImage, bool]


def _bitmap_image(hbm) -> Optional[QImage]:
    """A bitmap from the shell as a QImage, the right way up.

    The shell's icons are stored bottom row first and its thumbnails top row
    first, and both describe themselves as bottom-up, so reading the memory
    directly turns one of the two over. GetDIBits knows which is which. The
    alpha of both is straight, not premultiplied; a thumbnail with none
    anywhere is a solid picture that never filled it in.
    """
    ds = shell.DIBSECTION()
    if not shell.gdi.GetObjectW(hbm, C.sizeof(ds), C.byref(ds)):
        return None
    w, h = ds.dsBm.bmWidth, abs(ds.dsBm.bmHeight)
    if w <= 0 or h <= 0:
        return None
    head = shell.BITMAPINFOHEADER(C.sizeof(shell.BITMAPINFOHEADER), w, -h, 1, 32, 0)
    buf = C.create_string_buffer(w * h * 4)
    dc = _gdi.CreateCompatibleDC(None)
    try:
        if _gdi.GetDIBits(dc, hbm, 0, h, buf, C.byref(head), 0) != h:
            return None
    finally:
        _gdi.DeleteDC(dc)
    raw = buf.raw
    fmt = QImage.Format_ARGB32 if any(raw[3::4]) else QImage.Format_RGB32
    return QImage(raw, w, h, w * 4, fmt).convertToFormat(QImage.Format_ARGB32_Premultiplied)


def _ask(path: str, flags: int) -> Optional[QImage]:
    factory = C.c_void_p()
    try:
        shell._shell.SHCreateItemFromParsingName(
            path, None, C.byref(shell.IID_IShellItemImageFactory), C.byref(factory))
    except OSError:
        return None
    try:
        hbm = W.HBITMAP()
        get = shell._method(factory, 3, C.c_long, shell.SIZE, C.c_int, C.POINTER(W.HBITMAP))
        if get(factory, shell.SIZE(SIZE, SIZE), flags, C.byref(hbm)) < 0 or not hbm:
            return None
        try:
            return _bitmap_image(hbm)
        finally:
            shell.gdi.DeleteObject(hbm)
    finally:
        shell._release(factory)


def load(path: str, folder: bool = False) -> Optional[Picture]:
    """(image, whether it shows what is in the file rather than its icon), or
    None. Blocks, and needs a COM apartment: for the thread."""
    if not folder:              # a folder's "thumbnail" is only a folder again
        img = _ask(path, _THUMBNAILONLY)
        if img is not None:
            return img, True
    img = _ask(path, _ICONONLY)
    return None if img is None else (img, False)


class _Entry:
    __slots__ = ("stamp", "picture", "looked")

    def __init__(self, stamp, picture: Optional[Picture]) -> None:
        self.stamp = stamp                  # (modified, size), None when it can't be read
        self.picture = picture
        self.looked = time.monotonic()


class Thumbs(QObject):
    ready = Signal(str)                     # a path whose picture has changed
    _loaded = Signal(object)                # from the thread: (path, token, stamp, picture)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._kept: "OrderedDict[str, _Entry]" = OrderedDict()
        self._asked: Dict[str, object] = {}     # path -> the token of its request
        self._jobs: "queue.SimpleQueue" = queue.SimpleQueue()
        self._thread: Optional[threading.Thread] = None
        self._stopped = False
        self._loaded.connect(self._land, Qt.QueuedConnection)

    def get(self, path: str) -> Optional[Picture]:
        """What there is to draw for a file now. None while it's being fetched,
        and for a file with nothing to show."""
        entry = self._kept.get(path)
        if entry is None:
            self._queue(path, None)
            return None
        self._kept.move_to_end(path)
        if time.monotonic() - entry.looked >= LOOK_AGAIN:
            self._queue(path, entry)
        return entry.picture

    def forget(self, path: str) -> None:
        """Drop a file's picture, and one on its way."""
        self._kept.pop(path, None)
        self._asked.pop(path, None)

    def shutdown(self) -> None:
        self._stopped = True
        self._kept.clear()
        self._asked.clear()
        if self._thread is not None:
            self._jobs.put(None)
            self._thread.join(0.5)          # a daemon: one stuck on a disk is left behind
            self._thread = None

    def _queue(self, path: str, entry: Optional[_Entry]) -> None:
        if self._stopped or path in self._asked:
            return
        token = self._asked[path] = object()
        # A picture that is there is only made again if the file has changed.
        self._jobs.put((path, token, entry.stamp if entry else None, entry is not None))
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, daemon=True, name="shelf-thumbs")
            self._thread.start()

    def _land(self, result) -> None:
        path, token, stamp, picture, same = result
        if self._stopped or self._asked.get(path) is not token:
            return                          # forgotten since
        del self._asked[path]
        old = self._kept.get(path)
        if same and old is not None:
            old.looked = time.monotonic()
            return
        self._kept[path] = _Entry(stamp, picture)
        self._kept.move_to_end(path)
        while len(self._kept) > KEEP:
            self._kept.popitem(last=False)
        if picture is not None or (old is not None and old.picture is not None):
            self.ready.emit(path)

    # -- the thread ------------------------------------------------------- #
    def _run(self) -> None:
        com = shell.com_thread()
        try:
            while True:
                job = self._jobs.get()
                if job is None or self._stopped:
                    return
                path, token, known, had = job
                stamp = picture = None
                same = False
                try:
                    st = os.stat(path)
                    stamp = (st.st_mtime_ns, st.st_size)
                except (OSError, ValueError):
                    pass
                if had and stamp == known:
                    same = True
                elif stamp is not None:
                    try:
                        picture = load(path, os.path.isdir(path))
                    except Exception:
                        picture = None
                try:
                    self._loaded.emit((path, token, stamp, picture, same))
                except RuntimeError:        # the owner has been deleted
                    return
        finally:
            if com:
                shell.com_done()
