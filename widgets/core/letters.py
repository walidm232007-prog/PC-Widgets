"""
letters.py - big figures made of glass.

A card can set its largest text - the clock's time, the processor's percentage,
the agenda's date - as glass instead of ink. What shows inside a letter is
what's behind the card, without the card's tint: brightened towards the text's
colour so it still reads, bent where the letter's edge curves away, and lit
along that edge from the top left, as the card's own rim is.

:class:`Glass` is one piece of text worked out once: where each of its pixels
looks, how much of the picture it lets through and how much light it adds.
Turning a new picture into letters is then a lookup, a multiply and an add,
cheap enough for a live wallpaper's frames. The card keeps one per piece of
text (see WidgetCard.figure) and draws them over the rest of its content.

Without numpy there is no glass text, and cards draw plain text.
"""

from __future__ import annotations

import math
from typing import Optional, Tuple

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPainterPathStroker, QTransform

try:
    import numpy as np
except Exception:                     # the card falls back to plain text
    np = None

# How much of the text's colour is mixed into the picture, at the top of the
# letters and at the bottom. That is what keeps large text at 3:1 or better
# against a card's tinted glass from a black desktop to a white one (the
# selftest measures it); less looks clearer and stops being readable.
WASH_TOP = 0.50
WASH_BOTTOM = 0.38
WASH_MOST = 0.92
# Dark letters, on a light card, take more of their colour and far less light
# and shadow: white along the edge of a dark stroke makes it look thinner.
DARK_WASH = 0.20
DARK_SHINE = 0.45
DARK_SHADE = 0.35
# A gauge's glass: the empty track barely tinted, the filled part well over
# half its colour, since the colour is what it says.
TRACK_WASH = -0.26
FILL_WASH = 0.34
# Figures under this many px tall, Storage's percentage, take more as well:
# type that small needs more contrast to read.
SMALL_HEIGHT = 15.0
SMALL_WASH = 0.20
# And more of it over a photo, where no tint sets the letters off.
PHOTO_WASH = 0.24
# Large text's contrast, on a card of one flat colour, where it can be known.
CONTRAST = 3.5

BEND = 5.0            # px the picture is pushed at a letter's edge
BEVEL = 2.0           # px over which the edge curves
SHINE = 0.95          # the lit edge at its brightest
SHADE = 0.34          # the shadow the letters cast on the card
FULL_HEIGHT = 44.0    # px tall, from which the edge is drawn at full strength
PAD = 10              # px round the text: room to look outward, and for the shadow


def available() -> bool:
    return np is not None


def _blur(a, radius: int, passes: int = 2):
    """A box blur of a 2-D array, the same size, dark beyond its edges."""
    k = radius * 2 + 1
    for _ in range(passes):
        for axis in (0, 1):
            width = [(0, 0), (0, 0)]
            width[axis] = (radius + 1, radius)
            c = np.cumsum(np.pad(a, width), axis=axis, dtype=np.float32)
            a = ((c[k:] - c[:-k]) if axis == 0 else (c[:, k:] - c[:, :-k])) / k
    return a


def _linear(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def luminance(rgb) -> float:
    return sum(k * _linear(v / 255.0) for k, v in zip((0.2126, 0.7152, 0.0722), rgb))


def contrast(a, b) -> float:
    x, y = sorted((luminance(a), luminance(b)), reverse=True)
    return (x + 0.05) / (y + 0.05)


def wash_on(flat: QColor, ink: QColor) -> float:
    """How much more of ``ink`` letters on a card of one flat colour need."""
    base = (flat.red(), flat.green(), flat.blue())
    top = (ink.red(), ink.green(), ink.blue())
    w = WASH_BOTTOM
    while w < WASH_MOST:
        if contrast([b + (t - b) * w for b, t in zip(base, top)], base) >= CONTRAST:
            break
        w += 0.03
    return w - WASH_BOTTOM


class Glass:
    """One piece of text as glass, for painters scaled like ``p``."""

    def __init__(self, path: QPainterPath, colour: QColor, p: QPainter,
                 extra: float = 0.0) -> None:
        self.dpr = p.device().devicePixelRatioF()
        t = p.worldTransform()
        full = t * QTransform.fromScale(self.dpr, self.dpr)
        dev = self.dev = math.hypot(full.m11(), full.m12()) or 1.0
        b = full.mapRect(path.boundingRect())
        pad = int(math.ceil(PAD * dev))
        # Whole device pixels, so nothing is resampled when it's laid down.
        # Small letters get a finer edge, or it would be all there is of them.
        small = max(0.45, min(1.0, path.boundingRect().height() / FULL_HEIGHT))
        dark = luminance((colour.red(), colour.green(), colour.blue())) < 0.18
        shine = SHINE * (DARK_SHINE if dark else 1.0) * (0.4 + 0.6 * small)
        shade = SHADE * (DARK_SHADE if dark else 1.0)
        if dark and extra >= 0.0:            # a gauge's empty track stays clear
            extra = max(extra, DARK_WASH)
        if path.boundingRect().height() < SMALL_HEIGHT:
            extra += SMALL_WASH
        self.x, self.y = math.floor(b.left()) - pad, math.floor(b.top()) - pad
        self.w = max(1, math.ceil(b.right()) + pad - self.x)
        self.h = max(1, math.ceil(b.bottom()) + pad - self.y)
        self._made = None                    # (what it shows, image)

        shape = QImage(self.w, self.h, QImage.Format_Alpha8)
        shape.fill(0)
        q = QPainter(shape)
        q.setRenderHint(QPainter.Antialiasing, True)
        q.setTransform(full * QTransform.fromTranslate(-self.x, -self.y))
        q.setPen(Qt.NoPen)
        q.setBrush(QColor(0, 0, 0))
        q.drawPath(path)
        q.end()
        bpl = shape.bytesPerLine()
        a = (np.frombuffer(shape.constBits(), np.uint8, bpl * self.h)
             .reshape(self.h, bpl)[:, :self.w].astype(np.float32) / 255.0)

        # The edge: where the softened shape falls away, and which way.
        def slope(radius: float):
            soft = _blur(a, max(1, int(round(radius * dev))))
            gy, gx = np.gradient(soft)
            top = float(np.hypot(gx, gy).max()) or 1.0
            return -gx / top, -gy / top      # outward, 1 at the steepest

        nx, ny = slope(BEVEL * small)
        col = np.arange(self.w, dtype=np.float32)[None, :]
        row = np.arange(self.h, dtype=np.float32)[:, None]
        push = BEND * small * dev
        sx = np.clip(np.rint(col + nx * push), 0, self.w - 1).astype(np.int64)
        sy = np.clip(np.rint(row + ny * push), 0, self.h - 1).astype(np.int64)
        self.inside = np.flatnonzero(a.ravel() > 0.0)
        self.look = (sy * self.w + sx).ravel()[self.inside]

        # Light from the top left, and a fainter answer from the far edge.
        ex, ey = slope(0.8)
        facing = -(ex * 0.55 + ey * 0.83)
        light = np.where(facing > 0, facing, -facing * 0.45) * shine
        light = np.clip(light, 0.0, 1.0)

        down = np.clip((row - pad) / max(1.0, self.h - 2.0 * pad), 0.0, 1.0)
        wash = np.minimum(WASH_MOST, WASH_TOP + (WASH_BOTTOM - WASH_TOP) * down + extra)
        wash = np.broadcast_to(wash, a.shape)
        cover = a.ravel()[self.inside]
        light = light.ravel()[self.inside]
        wash = wash.ravel()[self.inside]
        ink = np.array([colour.blue(), colour.green(), colour.red()], np.float32)
        through = cover * (1.0 - wash) * (1.0 - light)
        added = cover[:, None] * (ink[None, :] * (wash * (1.0 - light))[:, None]
                                  + 255.0 * light[:, None])
        # In 256ths, four to a pixel: blue, green, red, alpha.
        self.keep = np.zeros((len(cover), 4), np.uint32)
        self.keep[:, :3] = np.rint(through * 256.0)[:, None]
        self.add = np.empty((len(cover), 4), np.uint32)
        self.add[:, :3] = np.rint(added * 256.0)
        self.add[:, 3] = np.rint(cover * 255.0) * 256.0

        s = _blur(a, max(1, int(round(2.0 * small * dev))))
        drop = int(round(1.5 * small * dev))
        s = np.vstack([np.zeros((drop, self.w), np.float32), s[:self.h - drop]])
        out = np.zeros((self.h, self.w, 4), np.uint8)
        out[..., 3] = np.clip(s * shade * 255.0, 0, 255)
        self.shadow = QImage(out.data, self.w, self.h, self.w * 4,
                             QImage.Format_ARGB32_Premultiplied).copy()

    # ------------------------------------------------------------------ #
    def picture(self, world: QTransform, draw) -> QImage:
        """What's behind the letters: ``draw(painter)`` in the card's own
        coordinates, cut to the part they need."""
        img = QImage(self.w, self.h, QImage.Format_RGB32)
        img.fill(Qt.black)
        img.setDevicePixelRatio(self.dpr)
        q = QPainter(img)
        q.setRenderHint(QPainter.Antialiasing, True)
        q.setRenderHint(QPainter.SmoothPixmapTransform, True)
        q.setTransform(world * QTransform.fromTranslate(-self.x / self.dpr, -self.y / self.dpr))
        draw(q)
        q.end()
        return img

    def made(self, img: QImage) -> QImage:
        """The letters showing ``img`` (from picture), premultiplied."""
        src = np.frombuffer(img.constBits(), np.uint8, self.w * self.h * 4).reshape(-1, 4)
        px = (src[self.look] * self.keep + self.add + 128) >> 8
        out = np.zeros((self.w * self.h, 4), np.uint8)
        out[self.inside] = np.minimum(px, px[:, 3:4])
        return QImage(out.data, self.w, self.h, self.w * 4,
                      QImage.Format_ARGB32_Premultiplied).copy()

    def lay(self, p: QPainter, img: QImage) -> None:
        """Draw one of this text's images where it goes, pixel for pixel."""
        p.save()
        p.setWorldTransform(QTransform())
        p.drawImage(QRectF(self.x / self.dpr, self.y / self.dpr,
                           self.w / self.dpr, self.h / self.dpr), img)
        p.restore()

    def paint(self, p: QPainter, what: Optional[Tuple], draw) -> None:
        """Draw the letters. ``what`` says what ``draw`` would show; the same
        as last time, and the letters made then are used again. None is
        always new."""
        kept = self._made
        if kept is None or what is None or kept[0] != what:
            kept = self._made = (what, self.made(self.picture(p.worldTransform(), draw)))
        self.lay(p, kept[1])


def band(rect: QRectF, width: float, frac: float) -> QPainterPath:
    """A gauge's ring as a shape: ``frac`` of a turn round ``rect`` from the
    top, clockwise, ``width`` across, with round ends unless it's whole."""
    line = QPainterPath()
    if frac >= 1.0:
        line.addEllipse(rect)
    else:
        line.arcMoveTo(rect, 90.0)
        line.arcTo(rect, 90.0, -360.0 * max(0.0, frac))
    pen = QPainterPathStroker()
    pen.setWidth(width)
    pen.setCapStyle(Qt.RoundCap)
    pen.setCurveThreshold(0.05)
    path = pen.createStroke(line)
    # A whole ring keeps its hole; an arc's stroke may cross itself.
    path.setFillRule(Qt.OddEvenFill if frac >= 1.0 else Qt.WindingFill)
    return path


def outline(f, text: str, at: QPointF) -> QPainterPath:
    """``text`` in the font ``f`` as a shape, its baseline starting at ``at``."""
    path = QPainterPath()
    path.addText(at, f, text)
    path.setFillRule(Qt.WindingFill)      # a variable font's strokes overlap
    return path
