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

A photo takes about a second, on a thread of its own, once: the result is kept,
and fits any crop of the photo. The network answers on a 320 px square, so it
looks again, closer, at the subject's upper half, and the soft outline is then
pulled onto the photo's own edges with a guided filter (He, Sun and Tang, 2010).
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


def _look(network, photo: QImage, lift: float = 1.0):
    """The network's outline of ``photo``, SIDE square and 0 to 1, or None if
    it's sure of nothing. A ``lift`` below 1 brings the shadows up first."""
    x = _rgb(photo.scaled(SIDE, SIDE, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)) ** lift
    # Prepared as the network was trained: brightest at 1, then ImageNet's
    # averages taken off.
    x = x / max(1e-6, float(x.max()))
    x = (x - np.array([0.485, 0.456, 0.406])) / np.array([0.229, 0.224, 0.225])
    y = network.run(x.transpose(2, 0, 1)[None])
    low, high = float(y.min()), float(y.max())
    return None if high < 0.5 else (y - low) / (high - low)


def _look_again(network, photo: QImage, rough):
    """The outline with what stands up from the subject added: a car's raised
    doors, a hand in the air. At a look at the whole photo the network can miss
    such parts altogether, and they are just what crosses the figures. So it
    looks closer at the subject's upper half, left and right, and what it finds
    there counts where the two looks otherwise agree and it joins the subject."""
    sure = rough > 0.5
    if not sure.any():
        return rough
    # The box of its bulk: a twig caught with it would stretch the plain one.
    down, across = sure.sum(axis=1), sure.sum(axis=0)
    rows = np.nonzero(down > 0.15 * down.max())[0]
    cols = np.nonzero(across > 0.15 * across.max())[0]
    top, tall = rows[0], rows[-1] + 1 - rows[0]
    left, wide = cols[0], cols[-1] + 1 - cols[0]
    y0, y1 = max(0, int(top - 0.5 * tall)), min(SIDE, int(top + 0.55 * tall))
    out = rough
    for x0, x1 in ((left - 0.1 * wide, left + 0.72 * wide), (left + 0.28 * wide, left + 1.1 * wide)):
        x0, x1 = max(0, int(x0)), min(SIDE, int(x1))
        if x1 - x0 < SIDE // 8 or y1 - y0 < SIDE // 8:
            continue
        fx, fy = photo.width() / SIDE, photo.height() / SIDE
        part = photo.copy(int(x0 * fx), int(y0 * fy), max(1, int((x1 - x0) * fx)),
                          max(1, int((y1 - y0) * fy)))
        seen = _look(network, part, 0.5)
        if seen is None:
            continue
        seen = _resized(seen, x1 - x0, y1 - y0)
        here = sure[y0:y1, x0:x1]
        if not here.any() or (seen[here] > 0.5).mean() < 0.85:
            continue                      # taken by something else
        whole = np.zeros_like(rough)
        whole[y0:y1, x0:x1] = seen
        joined = _joined(sure, whole > 0.4)
        if joined.sum() > 1.6 * sure.sum():
            continue                      # that's the scenery
        out = np.maximum(out, np.where(joined, whole, 0.0))
    return out


def _resized(a, w: int, h: int):
    g = np.ascontiguousarray((a * 255.0).astype(np.uint8))
    img = QImage(g.data, g.shape[1], g.shape[0], g.shape[1], QImage.Format_Grayscale8).copy()
    return _rgb(img.scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation))[..., 0]


def _joined(start, area):
    """``start`` and every part of ``area`` reached from it."""
    area = area | start
    got = start
    while True:
        more = got.copy()
        more[1:] |= got[:-1]
        more[:-1] |= got[1:]
        more[:, 1:] |= got[:, :-1]
        more[:, :-1] |= got[:, 1:]
        more &= area
        if (more == got).all():
            return got
        got = more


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
    own = network is None
    network = network or _Network()
    try:
        rough = _look(network, work)
        if rough is not None:
            rough = _look_again(network, work, rough)
    finally:
        if own:
            network.close()
    if rough is None:                     # sure of nothing
        return None
    alpha = _sharpen(work, rough)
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
