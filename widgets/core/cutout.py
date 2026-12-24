"""
cutout.py - finding the subject of a photo.

The clock's Photo face puts the time behind whatever the photo is of. Telling
that from the background takes a small neural network, U-2-Net's 4.6 MB "p"
model (assets/cutout, Apache 2.0), run on this PC: no photo goes anywhere.

Windows runs it. Windows 10 (1809) and 11 come with ``onnxruntime.dll`` for
their own use, and its C interface only ever grows at the end, so the calls made
here - all from its first version - are at the same places in every copy. That
spares the app a run-time several times the model's size. Where Windows has no
such file, or it can't run the model, there is no cut-out and the time is simply
drawn on the photo.

A photo takes about a quarter of a second, on a thread of its own, once: the
result is kept, and fits any crop of the photo. The network answers on a 320 px
square, so its soft outline is then pulled onto the photo's own edges with a
guided filter (He, Sun and Tang, 2010).
"""

from __future__ import annotations

import ctypes
import os
import threading
from collections import OrderedDict
from typing import Optional

from PySide6.QtCore import QObject, QSize, Qt, Signal
from PySide6.QtGui import QImage

try:
    import numpy as np
except Exception:
    np = None

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MODEL = os.path.join(_ROOT, "assets", "cutout", "u2netp.onnx")
SIDE = 320                    # the network's square
WORK = 1000                   # px: the longest side of the finished outline
THREADS = 2                   # enough, and it leaves a game its processor
# A subject smaller than this share of the photo is a stray scrap of scenery,
# and one larger than that is the whole picture: neither is worth a cut-out.
LEAST, MOST = 0.03, 0.92
_KEEP = 4

_P = ctypes.c_void_p


class _Base(ctypes.Structure):
    _fields_ = [("GetApi", ctypes.WINFUNCTYPE(_P, ctypes.c_uint32)),
                ("GetVersionString", ctypes.WINFUNCTYPE(ctypes.c_char_p))]


def _library() -> str:
    """Windows' own copy, by its full path, never one from the search path."""
    buf = ctypes.create_unicode_buffer(260)
    ctypes.windll.kernel32.GetSystemDirectoryW(buf, 260)
    return os.path.join(buf.value, "onnxruntime.dll")


def available() -> bool:
    return np is not None and os.path.isfile(MODEL) and os.path.isfile(_library())


class _Network:
    """The model, loaded. Raises if Windows' copy can't take it."""

    # Where each call sits in ONNX Runtime's table of them (OrtApi).
    ERROR_TEXT, CREATE_ENV, CREATE_SESSION, RUN, CREATE_OPTIONS = 2, 3, 7, 9, 10
    SET_THREADS, INPUT_NAME, OUTPUT_NAME, TENSOR, TENSOR_DATA = 24, 36, 37, 49, 51
    CPU_MEMORY, ALLOCATOR = 69, 78
    FREE_ENV, FREE_STATUS, FREE_MEMORY, FREE_SESSION, FREE_VALUE = 92, 93, 94, 95, 96
    FREE_OPTIONS = 100

    def __init__(self) -> None:
        self.env, self.options, self.session, self.memory = _P(), _P(), _P(), _P()
        lib = ctypes.WinDLL(_library())
        lib.OrtGetApiBase.restype = ctypes.POINTER(_Base)
        api = lib.OrtGetApiBase().contents.GetApi(1)
        if not api:
            raise OSError("this onnxruntime.dll offers no version 1 interface")
        self._table = ctypes.cast(api, ctypes.POINTER(_P))
        try:
            size_t, by = ctypes.c_size_t, ctypes.byref
            self._call(self.CREATE_ENV, (ctypes.c_int, ctypes.c_char_p, _P),
                       3, b"cutout", by(self.env))
            self._call(self.CREATE_OPTIONS, (_P,), by(self.options))
            self._call(self.SET_THREADS, (_P, ctypes.c_int), self.options, THREADS)
            self._call(self.CREATE_SESSION, (_P, ctypes.c_wchar_p, _P, _P),
                       self.env, MODEL, self.options, by(self.session))
            allocator = _P()
            self._call(self.ALLOCATOR, (_P,), by(allocator))
            names = []
            for index in (self.INPUT_NAME, self.OUTPUT_NAME):
                name = ctypes.c_char_p()
                self._call(index, (_P, size_t, _P, _P), self.session, 0, allocator, by(name))
                names.append(name.value)
            self.input, self.output = names
            self._call(self.CPU_MEMORY, (ctypes.c_int, ctypes.c_int, _P), 1, 0, by(self.memory))
        except Exception:
            self.close()
            raise

    def _at(self, index: int, result, *types):
        return ctypes.WINFUNCTYPE(result, *types)(self._table[index])

    def _call(self, index: int, types, *args) -> None:
        status = self._at(index, _P, *types)(*args)
        if status:
            text = self._at(self.ERROR_TEXT, ctypes.c_char_p, _P)(status) or b""
            said = text.decode("utf-8", "replace")
            self._at(self.FREE_STATUS, None, _P)(status)
            raise OSError(said)

    def run(self, x):
        """The network's first answer for ``x``, (1, 3, SIDE, SIDE) floats."""
        x = np.ascontiguousarray(x, np.float32)
        shape = (ctypes.c_int64 * 4)(*x.shape)
        value, out = _P(), _P()
        try:
            self._call(self.TENSOR, (_P, _P, ctypes.c_size_t, _P, ctypes.c_size_t, ctypes.c_int, _P),
                       self.memory, x.ctypes.data, x.nbytes, shape, 4, 1, ctypes.byref(value))
            self._call(self.RUN, (_P, _P, _P, _P, ctypes.c_size_t, _P, ctypes.c_size_t, _P),
                       self.session, None, (ctypes.c_char_p * 1)(self.input), (_P * 1)(value), 1,
                       (ctypes.c_char_p * 1)(self.output), 1, ctypes.byref(out))
            data = _P()
            self._call(self.TENSOR_DATA, (_P, _P), out, ctypes.byref(data))
            floats = ctypes.cast(data, ctypes.POINTER(ctypes.c_float))
            return np.ctypeslib.as_array(floats, (SIDE, SIDE)).copy()
        finally:
            for v in (value, out):
                if v:
                    self._at(self.FREE_VALUE, None, _P)(v)

    def close(self) -> None:
        for index, held in ((self.FREE_MEMORY, self.memory), (self.FREE_SESSION, self.session),
                            (self.FREE_OPTIONS, self.options), (self.FREE_ENV, self.env)):
            if held:
                self._at(index, None, _P)(held)
                held.value = None


# --------------------------------------------------------------------------- #
#  From a photo to its outline
# --------------------------------------------------------------------------- #
def _rgb(img: QImage):
    img = img.convertToFormat(QImage.Format_RGB888)
    w, h, bpl = img.width(), img.height(), img.bytesPerLine()
    raw = np.frombuffer(img.constBits(), np.uint8, bpl * h).reshape(h, bpl)
    return raw[:, :w * 3].reshape(h, w, 3).astype(np.float32) / 255.0


def _mean(a, radius: int):
    """Each pixel's average with its neighbours ``radius`` away, edges repeated."""
    k = radius * 2 + 1
    for axis in (0, 1):
        width = [(0, 0), (0, 0)]
        width[axis] = (radius + 1, radius)
        c = np.cumsum(np.pad(a, width, mode="edge"), axis=axis, dtype=np.float64)
        a = ((c[k:] - c[:-k]) if axis == 0 else (c[:, k:] - c[:, :-k])) / k
    return a


def _sharpen(photo: QImage, rough):
    """The network's outline, pulled onto the edges in the photo itself."""
    side = rough.shape[0]
    g = np.ascontiguousarray((rough * 255.0).astype(np.uint8))
    small = QImage(g.data, side, side, side, QImage.Format_Grayscale8).copy()
    mask = _rgb(small.scaled(photo.size(), Qt.IgnoreAspectRatio, Qt.SmoothTransformation))[..., 0]
    light = _rgb(photo) @ np.array([0.299, 0.587, 0.114], np.float32)
    radius = max(2, max(photo.width(), photo.height()) // 110)
    ml, mm = _mean(light, radius), _mean(mask, radius)
    slope = (_mean(light * mask, radius) - ml * mm) / (_mean(light * light, radius) - ml * ml + 1e-4)
    base = mm - slope * ml
    fine = _mean(slope, radius) * light + _mean(base, radius)
    return np.clip((fine - 0.25) / 0.5, 0.0, 1.0)


def find(photo: QImage, network=None) -> Optional[QImage]:
    """The photo's subject as an Alpha8 image - 255 on it, 0 off it - at most
    WORK px a side, or None if the photo isn't of any one thing."""
    if photo.isNull():
        return None
    longest = max(photo.width(), photo.height())
    size = QSize(photo.width(), photo.height())
    if longest > WORK:
        size = QSize(max(1, round(photo.width() * WORK / longest)),
                     max(1, round(photo.height() * WORK / longest)))
    work = photo.scaled(size, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    x = _rgb(work.scaled(SIDE, SIDE, Qt.IgnoreAspectRatio, Qt.SmoothTransformation))
    # Prepared as the network was trained: brightest at 1, then ImageNet's
    # averages taken off.
    x = x / max(1e-6, float(x.max()))
    x = (x - np.array([0.485, 0.456, 0.406])) / np.array([0.229, 0.224, 0.225])
    own = network is None
    network = network or _Network()
    try:
        y = network.run(x.transpose(2, 0, 1)[None])
    finally:
        if own:
            network.close()
    low, high = float(y.min()), float(y.max())
    if high < 0.5:                        # sure of nothing
        return None
    alpha = _sharpen(work, (y - low) / (high - low))
    share = float(alpha.mean())
    if not LEAST <= share <= MOST:
        return None
    a = np.ascontiguousarray((alpha * 255.0 + 0.5).astype(np.uint8))
    return QImage(a.data, a.shape[1], a.shape[0], a.shape[1], QImage.Format_Alpha8).copy()


# --------------------------------------------------------------------------- #
#  One at a time, off the interface's thread
# --------------------------------------------------------------------------- #
class _Finder(QObject):
    """Finds subjects on a thread. ``ready`` is emitted, on the interface's
    thread, with the path of a photo whose answer has come."""

    ready = Signal(str)
    _done = Signal(object, object)

    def __init__(self) -> None:
        super().__init__()
        self._kept: "OrderedDict[tuple, Optional[QImage]]" = OrderedDict()
        self._asked: set = set()
        self._turn = threading.Lock()
        self._done.connect(self._land)

    def subject(self, path: str, photo: QImage) -> Optional[QImage]:
        """The subject of the photo at ``path``, already decoded as ``photo``:
        its outline if known, or None - and, the first time, it's looked for."""
        try:
            key = (path, os.path.getmtime(path))
        except OSError:
            return None
        if key in self._kept:
            self._kept.move_to_end(key)
            return self._kept[key]
        if key not in self._asked and available():
            self._asked.add(key)
            photo = QImage(photo)
            threading.Thread(target=self._work, args=(key, photo), daemon=True).start()
        return None

    def _work(self, key, photo: QImage) -> None:
        found = None
        try:
            with self._turn:
                found = find(photo)
        except Exception as exc:
            from .store import report
            report(f"photo clock: no cut-out - {type(exc).__name__}: {exc}")
        try:
            self._done.emit(key, found)
        except RuntimeError:
            pass                          # the app closed meanwhile

    def _land(self, key, found) -> None:
        self._asked.discard(key)
        self._kept[key] = found
        while len(self._kept) > _KEEP:
            self._kept.popitem(last=False)
        self.ready.emit(key[0])


_finder: Optional[_Finder] = None


def finder() -> _Finder:
    global _finder
    if _finder is None:
        _finder = _Finder()
    return _finder
